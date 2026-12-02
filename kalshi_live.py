"""Live Kalshi data for KalshiBot over Kalshi's authenticated WebSocket (read-only).

Copied from KalshiBTCTrader (that folder is untouched):
  * Signer  <- src/kbot/kalshi/auth.py   (request signing, verbatim apart from Python 3.9 typing)
  * hosts   <- src/kbot/kalshi/hosts.py  (production market-data host and WS path)
  * connect / reconnect / stale-stream loop <- src/kbot/recorder/stream.py
  * subscription rules <- src/kbot/recorder/markets.py: one subscription per channel per connection;
    a repeated `subscribe` for a channel ADDS markets to it (server replies `ok`); never `unsubscribe`.

Channels used (both verified in KalshiBTCTrader's VERIFIED_FACTS):
  * `ticker`              -> live yes_bid / yes_ask for the markets we track
  * `cfbenchmarks_value`  -> CF Benchmarks BRTI once per second, the index Kalshi settles on

It never places orders and only sends `subscribe` commands. Keys are read from KalshiBot/.env or
the environment; the key itself is held in memory only and never logged.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

# ----------------------------------------------------------------- hosts (from kbot/kalshi/hosts.py)
WS_MARKET_PROD = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"


# ----------------------------------------------------------------- signing (from kbot/kalshi/auth.py)
class KeyFileError(ValueError):
    pass


class Signer:
    """message = timestamp_ms + METHOD + path (query stripped). RSA-PSS/SHA-256 (salt = digest
    length) or Ed25519. The private key object is held in memory only; never logged or serialized."""

    def __init__(self, key_id: str, key_path: Path, now_ms: Optional[Callable[[], int]] = None):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
        if not key_id:
            raise KeyFileError("empty key id")
        data = Path(key_path).expanduser().read_bytes()
        if data.lstrip().startswith(b"{\\rtf"):
            raise KeyFileError(f"{key_path} is an RTF file, not a plain-text PEM key")
        try:
            key = serialization.load_pem_private_key(data, password=None)
        except (ValueError, TypeError):
            # Do not chain: the original exception could echo file content.
            raise KeyFileError(f"{key_path} is not a readable unencrypted PEM private key") from None
        if isinstance(key, rsa.RSAPrivateKey):
            self.kind = "rsa"
        elif isinstance(key, ed25519.Ed25519PrivateKey):
            self.kind = "ed25519"
        else:
            raise KeyFileError("unsupported key type (need RSA or Ed25519)")
        self._key = key
        self.key_id = key_id
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))

    def __repr__(self) -> str:  # never expose key material
        return f"Signer(kind={self.kind}, key_id=…{self.key_id[-4:]})"

    def sign(self, message: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        if self.kind == "rsa":
            return self._key.sign(
                message,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        return self._key.sign(message)

    def headers(self, method: str, path: str) -> dict:
        ts = str(self._now_ms())
        msg = (ts + method.upper() + path.split("?", 1)[0]).encode()
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(self.sign(msg)).decode(),
            "KALSHI-ACCESS-TIMESTAMP": ts,
        }


# ----------------------------------------------------------------- config
def load_env(path: Path) -> dict:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes. Values never printed."""
    out = {}
    if path.exists():
        for ln in path.read_text().splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def signer_from_config(here: str) -> tuple:
    """Returns (Signer or None, message). Uses KALSHI_PROD_KEY_ID / KALSHI_PROD_PRIVATE_KEY_PATH,
    the same names KalshiBTCTrader uses, from KalshiBot/.env or the environment."""
    env = load_env(Path(here) / ".env")
    key_id = os.environ.get("KALSHI_PROD_KEY_ID") or env.get("KALSHI_PROD_KEY_ID", "")
    key_path = os.environ.get("KALSHI_PROD_PRIVATE_KEY_PATH") or env.get("KALSHI_PROD_PRIVATE_KEY_PATH", "")
    if not key_id or not key_path:
        return None, "no Kalshi key configured (KALSHI_PROD_KEY_ID / KALSHI_PROD_PRIVATE_KEY_PATH in .env)"
    try:
        s = Signer(key_id, Path(key_path))
        return s, f"Kalshi key loaded ({s!r})"
    except FileNotFoundError:
        return None, f"Kalshi key file not found at the KALSHI_PROD_PRIVATE_KEY_PATH in .env"
    except (KeyFileError, ImportError) as e:
        return None, f"Kalshi key not usable: {e}"


# ----------------------------------------------------------------- live feed
class LiveFeed(threading.Thread):
    """Background thread running one WebSocket connection (asyncio) with automatic reconnect.

    Thread-safe reads for the bot:
      quote(ticker)  -> (yes_bid, yes_ask, ts_ms) or None
      brti_buffer()  -> list of (second_ms, value), last ~2 hours
      healthy()      -> connected and a frame arrived in the last 10 s
    """

    def __init__(self, signer: Signer, url: str = WS_MARKET_PROD, stale_after_s: float = 30.0,
                 log: Callable[[str], None] = print):
        super().__init__(daemon=True)
        self.signer = signer
        self.url = url
        self.stale_after_s = stale_after_s
        self.log = log
        self.lock = threading.Lock()
        self._quotes: dict = {}
        self._brti = deque(maxlen=7200)
        self._tracked: set = set()
        self._added_this_conn: set = set()
        self._last_frame = 0.0
        self._connected = False
        self._next_id = 1
        self._ws = None
        self.connects = 0
        self.errors: list = []

    # -- API for the bot (any thread)
    def track(self, tickers) -> None:
        with self.lock:
            self._tracked.update(tickers)
            if len(self._tracked) > 6:      # keep it small; old windows have settled
                self._tracked = set(sorted(self._tracked)[-6:])

    def quote(self, ticker):
        with self.lock:
            return self._quotes.get(ticker)

    def brti_buffer(self):
        with self.lock:
            return list(self._brti)

    def healthy(self) -> bool:
        return self._connected and (time.time() - self._last_frame) < 10

    # -- message handling (pure; unit-tested)
    def handle(self, raw: str) -> None:
        self._last_frame = time.time()
        try:
            m = json.loads(raw)
        except ValueError:
            return
        typ = m.get("type")
        body = m.get("msg") or {}
        if typ == "ticker" and body.get("market_ticker"):
            try:
                yb = float(body["yes_bid_dollars"])
                ya = float(body["yes_ask_dollars"])
            except (KeyError, TypeError, ValueError):
                return
            with self.lock:
                self._quotes[body["market_ticker"]] = (yb, ya, int(body.get("ts_ms") or time.time() * 1000))
        elif typ == "cfbenchmarks_value" and body.get("index_id") == "BRTI":
            try:
                d = json.loads(body["data"]) if isinstance(body.get("data"), str) else body.get("data") or {}
                t, v = int(d["time"]), float(d["value"])
            except (KeyError, TypeError, ValueError):
                return
            if t % 1000:
                return                       # whole seconds only, as in the training data
            with self.lock:
                if not self._brti or self._brti[-1][0] < t:
                    self._brti.append((t, v))
        elif typ == "error":
            self.errors.append(body)
            self.log(f"Kalshi stream error: {body}")

    # -- connection (pattern from kbot/recorder/stream.py)
    async def _send(self, cmd: str, params: dict) -> None:
        cid = self._next_id
        self._next_id += 1
        await self._ws.send(json.dumps({"id": cid, "cmd": cmd, "params": params}))

    async def _add_new_markets(self) -> None:
        with self.lock:
            new = sorted(self._tracked - self._added_this_conn)
        if new:
            # A repeated subscribe on a held channel adds markets to its sid (server replies `ok`).
            await self._send("subscribe", {"channels": ["ticker"], "market_tickers": new})
            self._added_this_conn.update(new)

    async def _run(self) -> None:
        import websockets
        backoff = 1.0
        while True:
            headers = self.signer.headers("GET", WS_PATH)
            try:
                async with websockets.connect(self.url, additional_headers=headers, ping_interval=None,
                                              max_size=2**24, max_queue=None, open_timeout=15) as ws:
                    self._ws = ws
                    self.connects += 1
                    self._added_this_conn = set()
                    self._connected = True
                    self._last_frame = time.time()
                    await self._send("subscribe", {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]})
                    await self._add_new_markets()
                    self.log("Kalshi live stream: CONNECTED (live Kalshi prices + BTC index)")
                    backoff = 1.0
                    last = time.monotonic()
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                            last = time.monotonic()
                            self.handle(raw if isinstance(raw, str) else raw.decode())
                        except asyncio.TimeoutError:
                            if time.monotonic() - last > self.stale_after_s:
                                raise ConnectionError(f"no frames for {self.stale_after_s:.0f}s")
                        await self._add_new_markets()
            except Exception as e:  # noqa: BLE001  (reconnect on anything, like the recorder)
                reason = f"{type(e).__name__}: {str(e)[:200]}"
            finally:
                self._ws = None
                self._connected = False
            self.log(f"Kalshi live stream: DISCONNECTED ({reason}); reconnecting in {backoff:.0f}s "
                     "(no paper bets until it's back)")
            await asyncio.sleep(backoff * (0.5 + random.random()))
            backoff = min(30.0, backoff * 2)

    def run(self) -> None:
        asyncio.run(self._run())
