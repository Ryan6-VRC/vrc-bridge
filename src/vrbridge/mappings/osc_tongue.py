"""The tongue feed: tongue direction and roll from a separate tracker onto the face sender's blob.

A headset's own face tracking may report how far the tongue is out (`TongueOut`) and nothing of where
it points. A separate tracker (a model reading the headset's mouth cameras, say) can supply the rest;
this mapping puts its values on the native blob through the face sender's feed, so the client and the
avatar see one face.

* **Input.** One UDP socket bound to `127.0.0.1:[tongue] port`. Each datagram is one JSON object,
  `{"tongue": 1, "keys": {name: value, ...}}`, with names from `KEYS` and values in 0..1, raw: the
  smoothing is here. Anything else is dropped, logged once per kind.
* **Smoothing.** One `face_blob.OneEuro` per key under `[face]`'s knobs, stepped on each datagram with
  its real period, so the tongue keeps the face's feel. The filters restart from 0 whenever the values
  stop landing, so a tongue that comes back eases in rather than jumping from where it was.
* **The gate.** Values land only while the face source's own `TongueOut` (the sender's `held`,
  filtered, before any override) is at or above `open_at`, and stop once it falls to `close_at` or
  below, or the source goes inactive. `TongueOut` itself is never written. A threshold and not a
  product, because an avatar that already scales its tongue shapes by `TongueOut` would otherwise be
  scaled twice; many avatars do not, and on them this gate is what keeps a direction from bending a
  tongue that is not out.
* **Expiry.** Each write carries a `ttl` of `[tongue] ttl_secs`, so the sender drops the values by
  itself when the tracker stops, stalls or dies, whatever state this mapping is in. The keys are also
  cleared at once when the gate closes, on an avatar change and on stop.
* **Where it runs.** Registered by a router only beside a running face sender (`routers._register_face`
  returned one) and only when `[tongue] enabled`, since it opens a socket. With no tracker sending it
  does nothing.
"""
from __future__ import annotations

import json
import math
import select
import socket
import threading
import time
from typing import Optional

from vrbridge import VRBridge
from vrbridge.face_blob import OneEuro
from vrbridge.mappings.mapping_base import Mapping
from vrbridge.settings import settings

KEYS = ("TongueUp", "TongueDown", "TongueLeft", "TongueRight", "TongueRoll")
AVATAR_CHANGE_ADDR = "/avatar/change"
LISTEN_HOST = "127.0.0.1"
_POLL = 0.05
_MIN_DT, _MAX_DT, _FIRST_DT = 0.001, 0.1, 1.0 / 36
_JOIN_SECS = 1.0


class TongueFeedMapping(Mapping):
    """Receive, gate, smooth and hand to the face sender; the module docstring is the contract."""
    name = "osc_tongue"

    def __init__(self, bridge: VRBridge, sender, tuning=None, face_tuning=None):
        super().__init__(bridge)
        self._sender = sender
        self._tune = tuning if tuning is not None else settings().tongue
        face = face_tuning if face_tuning is not None else settings().face
        self._knobs = (face.min_cutoff, face.beta, face.d_cutoff)
        self._lock = threading.Lock()        # the filters and the written flag: worker and callbacks
        self._filters = {k: OneEuro() for k in KEYS}
        self._open = False
        self._written = False
        self._last_rx: Optional[float] = None
        self._warned: set[str] = set()
        self._sock: Optional[socket.socket] = None
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        #: The bound port, once listening.
        self.port: Optional[int] = None

    # ---- lifecycle -------------------------------------------------------

    def _attach(self) -> None:
        self.bridge.on_osc(AVATAR_CHANGE_ADDR, self._on_avatar_change)
        self.bridge.on_stop(self._on_stop)

    def activate(self) -> None:
        super().activate()
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((LISTEN_HOST, self._tune.port))
        except OSError as e:
            sock.close()
            self.bridge.log.error("osc_tongue: cannot listen on %s:%d (%s); the tongue feed is off.",
                                  LISTEN_HOST, self._tune.port, e)
            return
        stop = threading.Event()
        self._sock, self._stop = sock, stop
        self.port = sock.getsockname()[1]
        self._thread = threading.Thread(target=self._run, args=(sock, stop), daemon=True,
                                        name="vrbridge-tongue-feed")
        self._thread.start()
        self.bridge.log.info("osc_tongue: listening for tongue values on %s:%d", LISTEN_HOST, self.port)

    def deactivate(self) -> None:
        super().deactivate()
        self._shutdown()

    def _on_stop(self, ctx) -> None:
        self._shutdown()

    def _shutdown(self) -> None:
        sock, stop, thread = self._sock, self._stop, self._thread
        self._sock = self._stop = self._thread = None
        if stop is not None:
            stop.set()
            sock.close()
            thread.join(timeout=_JOIN_SECS)
        with self._lock:
            self._release()

    def _on_avatar_change(self, ctx, address: str, value) -> None:
        with self._lock:
            self._release()

    # ---- the worker --------------------------------------------------------

    def _run(self, sock: socket.socket, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                readable, _, _ = select.select([sock], [], [], _POLL)
                data = sock.recv(65535) if readable else None
            except (OSError, ValueError):
                return  # closed under us: shutdown
            try:
                now = time.monotonic()
                if data is not None:
                    self._on_datagram(data, now)
                self._expire(now)
            except Exception:
                self.bridge.log.exception("osc_tongue: error in the tongue feed; it keeps running")

    def _warn_once(self, kind: str, msg: str, *args) -> None:
        if kind not in self._warned:
            self._warned.add(kind)
            self.bridge.log.warning("osc_tongue: " + msg + " Logged once.", *args)

    def _parse(self, data: bytes) -> Optional[dict[str, float]]:
        try:
            msg = json.loads(data)
        except ValueError:
            self._warn_once("json", "a datagram that is not JSON was dropped.")
            return None
        keys = msg.get("keys") if isinstance(msg, dict) and msg.get("tongue") == 1 else None
        if not isinstance(keys, dict):
            self._warn_once("shape", "a datagram without {\"tongue\": 1, \"keys\": {...}} was dropped.")
            return None
        out = {}
        for k, v in keys.items():
            if k not in KEYS:
                self._warn_once("key:" + str(k), "key %r is not one of %s and is ignored.", k, KEYS)
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                self._warn_once("value", "a non-numeric value was dropped.")
                return None
            out[k] = min(max(float(v), 0.0), 1.0)
        return out

    def _on_datagram(self, data: bytes, now: float) -> None:
        values = self._parse(data)
        if values is None:
            return
        dt = _FIRST_DT if self._last_rx is None else min(max(now - self._last_rx, _MIN_DT), _MAX_DT)
        if self._last_rx is None:
            self.bridge.log.info("osc_tongue: tongue values arriving")
        self._last_rx = now
        g = self._sender.held("TongueOut")
        with self._lock:
            self._open = g is not None and (g >= self._tune.open_at or (self._open and g > self._tune.close_at))
            if not (self._open and self.enabled):
                self._release()
                return
            smoothed = {k: f.step(values.get(k, 0.0), dt, *self._knobs) for k, f in self._filters.items()}
            self._sender.set_keys(smoothed, ttl=self._tune.ttl_secs)
            self._written = True

    def _expire(self, now: float) -> None:
        """Once nothing has arrived for the ttl, the sender has dropped the values by itself; start the
        filters afresh for whenever the tracker comes back."""
        if self._last_rx is not None and now - self._last_rx > self._tune.ttl_secs:
            self._last_rx = None
            self.bridge.log.info("osc_tongue: tongue values stopped")
            with self._lock:
                self._release()

    def _release(self) -> None:
        """Under `_lock`: hand the keys back to the source and restart the filters."""
        if self._written:
            self._sender.clear_keys(KEYS)
            self._written = False
        self._open = False
        for f in self._filters.values():
            f.x = f.dx = 0.0
