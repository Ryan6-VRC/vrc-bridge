"""`osc_tongue`, and the two things it needs from `osc_face`: `held` and a `ttl` on `set_keys`.

A synthetic ALVR datagram whose only nonzero weight is `TongueOut` keeps the face source flowing at a
chosen TongueOut; tongue values go to the mapping's real socket; the client's blob is read off a fake
VRChat. So the path under test is the production one from both sockets to `/tracking/face/v1`.
"""
import contextlib
import json
import socket
import struct
import threading
import time

import pytest

from vrbridge.engine import VRBridge
from vrbridge.face_blob import BLOB_KEYS, FB_NAMES, TAG_FACE2
from vrbridge.mappings import FaceSenderMapping, TongueFeedMapping
from vrbridge.mappings.osc_face import FACE_ADDR, FULL_FACE_ADDR
from vrbridge.settings import FaceSettings, Settings, TongueSettings, set_settings

from .fake_vrchat import FakeVRChat
from .test_wardrobe import peer

FACE = FaceSettings(enabled=True, port=0, rate=100.0, presence_timeout_secs=0.3, gate_poll_secs=0.05)
TONGUE = TongueSettings(enabled=True, port=0, open_at=0.15, close_at=0.05, ttl_secs=0.15, hold_at=0.5, hold_secs=0.6,
                        hold_out=0.3, peak_decay=5.0)   # the peak falls to hold_out in about 0.14 s here
_TONGUE_OUT = FB_NAMES.index("TongueOut")


def _face(tongue_out: float) -> bytes:
    w = [0.0] * len(FB_NAMES)
    w[_TONGUE_OUT] = tongue_out
    return TAG_FACE2 + struct.pack(f"<{len(w)}f", *w)


class _Rig:
    def __init__(self, vrc: FakeVRChat):
        self.vrc = vrc
        self.bridge = VRBridge(enable_steamvr=False, advertise=False, discover=False)
        peer(self.bridge.osc, vrc)
        self.face = FaceSenderMapping(self.bridge, tuning=FACE)
        self.face.register()
        self.face.activate()
        self.tongue = TongueFeedMapping(self.bridge, self.face, tuning=TONGUE)
        self.tongue.register()
        self.tongue.activate()
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tongue_out = 0.0
        self.values = None                      # what the tracker sends every 10 ms; None sends nothing
        self.seen = None                        # its "seen", when not None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        vrc.set_node(FULL_FACE_ADDR, True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            self.tx.sendto(_face(self.tongue_out), ("127.0.0.1", self.face.port))
            if self.values is not None:
                msg = {"tongue": 1, "keys": self.values}
                if self.seen is not None:
                    msg["seen"] = self.seen
                self.tx.sendto(json.dumps(msg).encode(),
                               ("127.0.0.1", self.tongue.port))
            time.sleep(0.01)

    def byte(self, key: str) -> int:
        blobs = self.vrc.values_for(FACE_ADDR)
        return blobs[-1][BLOB_KEYS.index(key)] if blobs else -1

    def close(self):
        self._stop.set()
        self._thread.join()
        self.tongue.deactivate()
        self.face.deactivate()
        self.tx.close()


@pytest.fixture
def rig():
    with FakeVRChat() as vrc:
        r = _Rig(vrc)
        yield r
        r.close()


def _wait(pred, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _hold(pred, secs=0.3):
    """pred stays true for secs."""
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if not pred():
            return False
        time.sleep(0.01)
    return True


LEFT = {"TongueLeft": 1.0, "TongueRight": 0.0, "TongueUp": 0.0, "TongueDown": 0.0, "TongueRoll": 0.0}
UP = dict(LEFT, TongueLeft=0.0, TongueUp=1.0)


def test_a_direction_lands_while_the_sources_tongue_is_out(rig):
    rig.tongue_out = 1.0
    rig.values = LEFT
    assert _wait(lambda: rig.byte("TongueLeft") > 200)


def test_nothing_lands_while_the_sources_tongue_is_in(rig):
    rig.tongue_out = 0.0
    rig.values = LEFT
    assert _wait(lambda: rig.byte("TongueLeft") == 0)
    assert _hold(lambda: rig.byte("TongueLeft") == 0)
    assert rig.face._overrides == {}


def test_the_gate_has_hysteresis(rig):
    rig.values = LEFT
    rig.tongue_out = 0.1                                   # between close_at and open_at, from closed
    assert _wait(lambda: rig.byte("TongueLeft") == 0)
    assert _hold(lambda: rig.byte("TongueLeft") == 0)
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.tongue_out = 0.1                                   # the same value, from open
    assert _hold(lambda: rig.byte("TongueLeft") > 200)
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueLeft") == 0)


def test_tongue_out_is_never_written_by_the_feed(rig):
    rig.tongue_out = 0.5
    assert _wait(lambda: rig.byte("TongueOut") > 0)
    time.sleep(0.3)                                        # the source's own filter settles
    source = rig.byte("TongueOut")
    rig.values = dict(LEFT, TongueOut=0.0)
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    assert rig.byte("TongueOut") == source
    assert BLOB_KEYS.index("TongueOut") not in rig.face._overrides


def test_a_tracker_that_stops_leaves_nothing_on_the_blob(rig):
    rig.tongue_out = 1.0
    rig.values = LEFT
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.values = None
    assert _wait(lambda: rig.byte("TongueLeft") == 0, timeout=1.0)


def test_a_feed_that_dies_is_expired_by_the_sender_itself(rig):
    """The ttl lives in the sender: with the feed's thread gone, its last write still goes."""
    rig.tongue_out = 1.0
    rig.values = LEFT
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.tongue._stop.set()                                 # the worker exits without clearing anything
    rig.tongue._thread.join()
    rig.values = None
    assert _wait(lambda: rig.byte("TongueLeft") == 0, timeout=1.0)


def test_an_avatar_change_clears_the_keys(rig):
    rig.tongue_out = 1.0
    rig.values = LEFT
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.values = None                                      # so nothing re-writes them after the clear
    rig.tongue._on_avatar_change(None, "/avatar/change", "avtr_x")
    assert rig.face._overrides == {}


def test_the_filters_restart_after_the_gate_closes(rig):
    rig.values = LEFT
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueLeft") == 0)
    assert all(f.x == 0.0 for f in rig.tongue._filters.values())


def test_held_reads_the_source_and_is_none_while_it_is_silent():
    with FakeVRChat() as vrc:
        bridge = VRBridge(enable_steamvr=False, advertise=False, discover=False)
        peer(bridge.osc, vrc)
        face = FaceSenderMapping(bridge, tuning=FACE)
        face.register()
        face.activate()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            assert face.held("TongueOut") is None
            with pytest.raises(ValueError):
                face.held("NotAShape")
            end = time.monotonic() + 0.5
            while time.monotonic() < end:
                tx.sendto(_face(0.8), ("127.0.0.1", face.port))
                time.sleep(0.01)
            assert face.held("TongueOut") == pytest.approx(0.8, abs=0.02)
            assert _wait(lambda: face.held("TongueOut") is None, timeout=1.0)
        finally:
            face.deactivate()
            tx.close()


def test_an_override_with_a_ttl_goes_and_one_without_stays(rig):
    rig.face.set_keys({"SoftPalateClose": 1.0}, ttl=0.1)
    rig.face.set_keys({"NasalDilationLeft": 1.0})
    assert _wait(lambda: rig.byte("SoftPalateClose") == 255)
    assert _wait(lambda: rig.byte("SoftPalateClose") == 0, timeout=1.0)
    assert rig.byte("NasalDilationLeft") == 255


@pytest.mark.parametrize("router_name", ["default", "camera"])
@pytest.mark.parametrize("enabled", [True, False])
def test_routers_register_the_feed_beside_a_sender_only_when_enabled(router_name, enabled):
    from vrbridge.cli import ROUTERS
    set_settings(Settings(face=FaceSettings(enabled=True, port=0),
                          tongue=TongueSettings(enabled=enabled, port=0)))
    router = None
    try:
        bridge = VRBridge(enable_steamvr=False, advertise=False, discover=False)
        router = ROUTERS[router_name](bridge)
        assert ("osc_tongue" in router._mappings) is enabled
    finally:
        if router is not None:
            for name in ("osc_tongue", "osc_face"):
                if name in router._mappings:
                    router._mappings[name].deactivate()
        set_settings(None)


def test_no_feed_without_a_sender():
    from vrbridge.cli import ROUTERS
    set_settings(Settings(face=FaceSettings(enabled=True, port=0, launch="off"),
                          tongue=TongueSettings(enabled=True, port=0)))
    try:
        bridge = VRBridge(enable_steamvr=False, advertise=False, discover=False)
        router = ROUTERS["default"](bridge)
        assert "osc_tongue" not in router._mappings
    finally:
        set_settings(None)


# ---- the hold: the source opens the gate, the tracker can only keep it open ---------------------

def test_the_trackers_seen_holds_an_open_gate_when_the_source_loses_the_tongue(rig):
    rig.values, rig.seen = dict(LEFT, TongueLeft=0.0, TongueUp=1.0), 0.9
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueUp") > 200)
    rig.tongue_out = 0.0                                   # the source reads a tongue pointed up as not out
    assert _hold(lambda: rig.byte("TongueUp") > 200, secs=0.3)
    assert _wait(lambda: rig.byte("TongueOut") == int(0.3 * 255))   # held at hold_out so the avatar's own gate stays open


def test_seen_alone_never_opens_the_gate(rig):
    rig.values, rig.seen = LEFT, 1.0
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueLeft") == 0)
    assert _hold(lambda: rig.byte("TongueLeft") == 0 and rig.byte("TongueOut") == 0)


def test_the_hold_runs_out_after_hold_secs(rig):
    rig.values, rig.seen = UP, 1.0
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueUp") > 200)
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueUp") == 0 and rig.byte("TongueOut") == 0, timeout=2.0)


def test_seen_without_the_tongue_pointing_up_holds_nothing(rig):
    """A camera can read a smile just after the tongue goes in as a tongue still out; only up is held."""
    rig.values, rig.seen = LEFT, 1.0
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueLeft") == 0, timeout=0.5)
    assert BLOB_KEYS.index("TongueOut") not in rig.face._overrides


def test_without_seen_the_gate_closes_with_the_source(rig):
    rig.values, rig.seen = LEFT, 0.2
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueLeft") > 200)
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueLeft") == 0, timeout=0.5)
    assert _wait(lambda: rig.byte("TongueOut") == 0)        # the source's own filter settling, not a hold
    assert BLOB_KEYS.index("TongueOut") not in rig.face._overrides


def test_tongue_out_goes_back_to_the_source_when_it_returns(rig):
    rig.values, rig.seen = UP, 0.9
    rig.tongue_out = 1.0
    assert _wait(lambda: rig.byte("TongueUp") > 200)
    rig.tongue_out = 0.0
    assert _wait(lambda: rig.byte("TongueOut") == int(0.3 * 255))
    rig.tongue_out = 0.6
    assert _wait(lambda: rig.byte("TongueOut") > int(0.3 * 255) + 5)
    assert BLOB_KEYS.index("TongueOut") not in rig.face._overrides


def test_tongue_out_falls_slowly_from_its_peak_while_the_tracker_sees_the_tongue():
    """The source's TongueOut dips while the tongue points away; the floor keeps the avatar's mouth from following."""
    tune = TongueSettings(enabled=True, port=0, ttl_secs=0.15, hold_at=0.5, hold_secs=5.0, hold_out=0.3, peak_decay=0.5)
    with FakeVRChat() as vrc:
        r = _Rig(vrc)
        r.tongue.deactivate()
        r.tongue = TongueFeedMapping(r.bridge, r.face, tuning=tune)
        r.tongue.register(); r.tongue.activate()
        try:
            r.values, r.seen, r.tongue_out = UP, 0.9, 1.0
            assert _wait(lambda: r.byte("TongueUp") > 200 and r.byte("TongueOut") == 255)
            r.tongue_out = 0.5                              # the source dips
            time.sleep(0.4)
            assert r.byte("TongueOut") > int(0.7 * 255)     # about 1.0 less 0.5 a second, not the source's 0.5
            r.seen = 0.1                                    # the tracker loses the tongue: the source's own again
            assert _wait(lambda: abs(r.byte("TongueOut") - int(0.5 * 255)) <= 3)
        finally:
            r.close()
