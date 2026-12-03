"""User-tunable settings, resolved from a TOML file over built-in defaults.

Retuning must not require editing installed source. Every default here is the
literal that used to live at the top of the module that consumed it, unchanged
-- `tests/test_settings.py` pins that, so "no config file present" is provably
the behavior this repo shipped before the file existed.

Two rules the layout enforces rather than documents:

* **Addresses are not settings.** OSC addresses and the SteamVR binding JSON are
  contracts with other products, not taste. They stay in source, where a typo is
  a diff rather than a silent runtime miss.
* **Smooth-scroll tuning is per-mapping, even though the three sets of numbers
  are identical.** They do not mean the same thing: the lens mappings add the
  emitted delta straight to a 0..1 parameter, while `index_usercamera` multiplies
  it by a log-range width first. Collapsing them into one shared table would
  preserve the numbers and silently change the feel of two of them.

Consumers must read settings at construction time, never at import time. A value
read into a module constant at import cannot be reconfigured, and a ladder
derived at import crashes the whole package on a bad range instead of the one
mapping that owns it.
"""
from __future__ import annotations

import math
import os
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from typing import Any

try:  # 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.10
    import tomli as tomllib  # type: ignore[no-redef]


#: Metadata for a field set at launch, from the command line, and never from the file: `_build`
#: treats its name as unknown, so a file cannot set what the launcher decides.
LAUNCH_ONLY = {"launch_only": True}


class ConfigError(Exception):
    """A settings file is unusable. Always names the offending key and the file."""


# --------------------------- Section defaults -------------------------------

@dataclass(frozen=True)
class ControllerSettings:
    """SteamVR polling and trackpad feel. Feel-tuned against Index controllers."""
    poll_interval: float = 0.02          # seconds between input polls
    v_scroll_step: float = 0.35          # y travel accumulated per stepped event
    h_scroll_step: float = 0.70          # x travel accumulated per stepped event
    deadzone: float = 0.01               # ignore trackpad jitter below this
    max_steps_per_frame: int = 2         # clamp burstiness
    invert_vscroll: int = 1              # -1 to invert
    invert_hscroll: int = 1
    raw_scroll_min_delta: float = 0.0005  # below this, emit no raw sample
    long_press_threshold: float = 0.40   # seconds held to count as a long press

    def validate(self, at: str) -> None:
        _positive(self.poll_interval, f"{at}.poll_interval")
        _positive(self.v_scroll_step, f"{at}.v_scroll_step")
        _positive(self.h_scroll_step, f"{at}.h_scroll_step")
        _non_negative(self.deadzone, f"{at}.deadzone")
        _positive(self.max_steps_per_frame, f"{at}.max_steps_per_frame")
        _one_of(self.invert_vscroll, (-1, 1), f"{at}.invert_vscroll")
        _one_of(self.invert_hscroll, (-1, 1), f"{at}.invert_hscroll")
        _non_negative(self.raw_scroll_min_delta, f"{at}.raw_scroll_min_delta")
        _positive(self.long_press_threshold, f"{at}.long_press_threshold")


@dataclass(frozen=True)
class SmoothScrollSettings:
    """Feeds utils.SmoothScroller. Units are mapping-specific -- see module docstring."""
    sensitivity: float = 0.15
    max_delta: float = 0.10
    sticky_abs: float = 0.06
    sticky_reset_gap: float = 0.20
    reset_sticky_on_step: bool = True

    def validate(self, at: str) -> None:
        _positive(self.sensitivity, f"{at}.sensitivity")
        _positive(self.max_delta, f"{at}.max_delta")
        _non_negative(self.sticky_abs, f"{at}.sticky_abs")
        _positive(self.sticky_reset_gap, f"{at}.sticky_reset_gap")


#: The puppet's four output axes, by the names its outputs and its `face_*` settings share.
PUPPET_AXES = ("left_x", "left_y", "right_x", "right_y")


@dataclass(frozen=True)
class PuppetSettings:
    quant_level: int = 3                 # magnitude bits for the OSCmooth-style codec
    # Feel values: they move on a wear test, not an argument. The two answer different
    # complaints and are worth telling apart before either moves -- this one is how long
    # `IndexPuppet/Enable` stays asserted after the last pad contact ("it keeps responding
    # after I let go"), the tau below is the float's ease back to rest ("it drifts back too
    # slowly").
    touch_active_idle_secs: float = 0.1
    single_touch_mode: str = "together"  # "together" mirrors one pad to both sides
    invert_x: int = 1
    invert_y: int = 1
    # Mirrored by the quant-channel entry's index-puppet manifest, which `osc_quant`
    # cross-checks against this value: retuning here without regenerating that manifest
    # refuses the arm.
    float_smooth_tau_secs: float = 0.05  # <= 0 disables float smoothing
    # The face-feed transport: which `/tracking/face/v1` key carries each value. Any one set selects
    # the face feed in place of quant, for every avatar; all empty (the default) is quant, as before.
    # A signed axis takes two keys, its positive direction in `_pos` and its magnitude below zero in
    # `_neg`, so silence and the client's 2 s timeout both read as rest. The names are the operator's
    # avatar layout, which is why they are settings: the bridge carries no avatar's key table.
    face_active: str = ""                # 1 while the puppet is in use, else 0
    face_left_x_pos: str = ""
    face_left_x_neg: str = ""
    face_left_y_pos: str = ""
    face_left_y_neg: str = ""
    face_right_x_pos: str = ""
    face_right_x_neg: str = ""
    face_right_y_pos: str = ""
    face_right_y_neg: str = ""

    def face_bindings(self) -> dict[str, str]:
        """The bound `face_*` settings, setting name to key; empty when the transport is quant."""
        names = ["face_active"] + [f"face_{a}_{d}" for a in PUPPET_AXES for d in ("pos", "neg")]
        return {n: getattr(self, n) for n in names if getattr(self, n)}

    def validate(self, at: str) -> None:
        # Bounded by the codec, and enforced here so a bad value is a ConfigError naming
        # the key -- unbounded, it would surface as QuantChannel's ValueError traceback
        # inside IndexPuppetMapping's constructor instead.
        from vrbridge.quant_channel import MAX_BITS
        if not 0 <= self.quant_level <= MAX_BITS:
            raise ConfigError(f"{at}.quant_level is {self.quant_level!r}; expected "
                              f"0-{MAX_BITS} (0 = float only)")
        _non_negative(self.touch_active_idle_secs, f"{at}.touch_active_idle_secs")
        _one_of(self.single_touch_mode, ("together", "separate"), f"{at}.single_touch_mode")
        _one_of(self.invert_x, (-1, 1), f"{at}.invert_x")
        _one_of(self.invert_y, (-1, 1), f"{at}.invert_y")
        from vrbridge.face_blob import BLOB_KEYS
        seen: dict[str, str] = {}
        for name, key in self.face_bindings().items():
            if key not in BLOB_KEYS:
                raise ConfigError(f"{at}.{name} is {key!r}; expected a /tracking/face/v1 key "
                                  "(vrbridge.face_blob.BLOB_KEYS), such as 'SoftPalateClose'")
            if key in seen:
                raise ConfigError(f"{at}.{name} and {at}.{seen[key]} both name {key!r}; one key "
                                  "carries one value")
            seen[key] = name
        for axis in PUPPET_AXES:
            pos, neg = getattr(self, f"face_{axis}_pos"), getattr(self, f"face_{axis}_neg")
            if bool(pos) != bool(neg):
                unset = f"face_{axis}_neg" if pos else f"face_{axis}_pos"
                raise ConfigError(f"{at}.{unset} is empty while its other direction is bound; "
                                  "bind an axis in both directions or neither")


@dataclass(frozen=True)
class UserCameraSettings:
    """VRChat's built-in camera. The four ranges are VRChat's slider bounds, not
    taste; the exposure pair is this mapping's chosen working range and is
    deliberately narrower than VRChat's -10..4.

    `zoom_max_mm` is **measured, and disagrees with VRChat's published table**:
    the in-client slider echoes `/usercamera/Zoom` up to 300 with the bridge
    sending nothing. Re-check it that way only — driving zoom from the pad reads
    back a ceiling of exactly `zoom_max_mm`, our own clamp echoed home."""
    zoom_min_mm: float = 20.0
    zoom_max_mm: float = 300.0
    focaldist_min: float = 0.0
    focaldist_max: float = 10.0
    aperture_min_f: float = 1.4
    aperture_max_f: float = 32.0
    exposure_min_ev: float = -3.0
    exposure_max_ev: float = 3.0
    focaldist_log_eps: float = 0.10      # metres; widens/narrows feel near zero
    zoom_steps_mm: tuple[float, ...] = (20, 22, 26, 30, 35, 45, 55, 70, 85, 105, 135, 200, 300)
    aperture_steps_f: tuple[float, ...] = (1.4, 1.8, 2.2, 2.8, 4.0, 5.6, 8.0, 11.0, 16.0, 22.0, 32.0)
    exposure_step_ev: float = 1.0 / 3.0
    smooth_scroll: SmoothScrollSettings = SmoothScrollSettings()

    def validate(self, at: str) -> None:
        _log_safe_range(self.zoom_min_mm, self.zoom_max_mm, f"{at}.zoom_min_mm", f"{at}.zoom_max_mm")
        _ordered(self.focaldist_min, self.focaldist_max, f"{at}.focaldist_min", f"{at}.focaldist_max")
        _ordered(self.aperture_min_f, self.aperture_max_f, f"{at}.aperture_min_f", f"{at}.aperture_max_f")
        _ordered(self.exposure_min_ev, self.exposure_max_ev, f"{at}.exposure_min_ev", f"{at}.exposure_max_ev")
        _positive(self.focaldist_log_eps, f"{at}.focaldist_log_eps")
        # index_usercamera takes log(focaldist_min + focaldist_log_eps) as the floor of
        # its focus mapping. _ordered alone would accept a negative min, which loads
        # clean and then raises a math domain error inside a controller callback --
        # swallowed to DEBUG, so focus scroll just stops working.
        if self.focaldist_min + self.focaldist_log_eps <= 0:
            raise ConfigError(
                f"{at}.focaldist_min ({self.focaldist_min!r}) + {at}.focaldist_log_eps "
                f"({self.focaldist_log_eps!r}) must be greater than 0; the focus mapping "
                "takes the log of their sum")
        _non_empty(self.zoom_steps_mm, f"{at}.zoom_steps_mm")
        _non_empty(self.aperture_steps_f, f"{at}.aperture_steps_f")
        _positive(self.exposure_step_ev, f"{at}.exposure_step_ev")
        self.smooth_scroll.validate(f"{at}.smooth_scroll")


@dataclass(frozen=True)
class VirtualLensSettings:
    """VirtualLens2. The optical ranges must match the VL2 prefab's own configuration
    -- they are the domain of its parameter encoding, so a mismatch mis-encodes every
    value rather than merely feeling wrong. These match VL2's own defaults, but they
    are per-install on its side: an avatar whose author widened a range needs them
    changed to match. VL2 publishes its configured values as `VirtualLens2_Zoom_Min`,
    `_Zoom_Max`, `_Aperture_Min`, `_Aperture_Max` and `_Exposure_Range`, so this is
    checkable against a live avatar rather than only against a prefab."""
    focal_min_mm: float = 12.0
    focal_max_mm: float = 300.0
    fnumber_min: float = 1.0
    fnumber_max: float = 22.0
    exposure_range_ev: float = 3.0
    aperture_min_x: float = 0.0001       # holds the f-max rung off the x==0 no-blur rung
    # No press_duration: VL2 clears its own command channel, so toggle_drop latches
    # rather than pulsing. Its docstring carries the mechanism.
    zoom_steps_mm: tuple[float, ...] = (12, 16, 20, 24, 28, 35, 50, 70, 85, 105, 135, 200, 300)
    aperture_steps_f: tuple[float, ...] = (1.0, 1.4, 1.8, 2.2, 2.8, 4.0, 5.6, 8.0, 11.0, 16.0, 22.0)
    exposure_step_ev: float = 1.0 / 3.0
    # Startup mirrors, named as the optical value rather than as an index into a
    # ladder: an index silently re-points when the ladder is retuned.
    default_zoom_mm: float = 35.0
    default_aperture_f: float = 8.0
    smooth_scroll: SmoothScrollSettings = SmoothScrollSettings()

    def validate(self, at: str) -> None:
        _log_safe_range(self.focal_min_mm, self.focal_max_mm, f"{at}.focal_min_mm", f"{at}.focal_max_mm")
        _log_safe_range(self.fnumber_min, self.fnumber_max, f"{at}.fnumber_min", f"{at}.fnumber_max")
        _positive(self.exposure_range_ev, f"{at}.exposure_range_ev")
        # Not merely positive: at >= 1 the floor in aperture_f_to_x returns the same
        # value for every finite f-number (one flat ladder), and above 1 it leaves
        # VL2's 0..1 parameter domain entirely.
        if not 0.0 < self.aperture_min_x < 1.0:
            raise ConfigError(
                f"{at}.aperture_min_x is {self.aperture_min_x!r}; expected a value "
                "between 0 and 1, exclusive")
        _non_empty(self.zoom_steps_mm, f"{at}.zoom_steps_mm")
        _non_empty(self.aperture_steps_f, f"{at}.aperture_steps_f")
        _positive(self.exposure_step_ev, f"{at}.exposure_step_ev")
        _in_range(self.default_zoom_mm, self.focal_min_mm, self.focal_max_mm, f"{at}.default_zoom_mm")
        _in_range(self.default_aperture_f, self.fnumber_min, self.fnumber_max, f"{at}.default_aperture_f")
        self.smooth_scroll.validate(f"{at}.smooth_scroll")


@dataclass(frozen=True)
class VRCLensSettings:
    """VRCLens. Its feature codes are opaque command identifiers from that
    product and stay in source -- they are not tuning."""
    press_duration: float = 0.1
    zoom_steps: tuple[float, ...] = (0.00, 0.12, 0.25, 0.38, 0.50, 0.60, 0.65, 0.75, 0.82, 0.90, 1.00)
    default_zoom: float = 0.12           # a value on the ladder, not an index into it
    smooth_scroll: SmoothScrollSettings = SmoothScrollSettings()

    def validate(self, at: str) -> None:
        _positive(self.press_duration, f"{at}.press_duration")
        _non_empty(self.zoom_steps, f"{at}.zoom_steps")
        for i, v in enumerate(self.zoom_steps):
            if not 0.0 <= v <= 1.0:
                raise ConfigError(f"{at}.zoom_steps[{i}] is {v!r}; VRCLens radials take 0.0..1.0")
        if not 0.0 <= self.default_zoom <= 1.0:
            raise ConfigError(f"{at}.default_zoom is {self.default_zoom!r}; expected 0.0..1.0")
        self.smooth_scroll.validate(f"{at}.smooth_scroll")


@dataclass(frozen=True)
class MuteProxySettings:
    press_duration: float = 1.0 / 30

    def validate(self, at: str) -> None:
        _positive(self.press_duration, f"{at}.press_duration")


@dataclass(frozen=True)
class VRCFTSettings:
    """`osc_vrcft`'s detection and timing. The load delay and poll interval also time the
    face sender's `EyeTrackingActive`/`LipTrackingActive` toggles (`osc_face`), which reuse that
    mapping with a different source."""
    service_name: str = "VRCFT"          # substring matched against discovered mDNS names
    avatar_load_delay_secs: float = 1.0
    # New with the mapping's service poll rather than moved, so pinned against its docstring:
    # how often to re-check whether VRCFT has appeared or gone.
    service_poll_secs: float = 2.0

    def validate(self, at: str) -> None:
        if not self.service_name:
            raise ConfigError(f"{at}.service_name is empty; nothing would ever match")
        _non_negative(self.avatar_load_delay_secs, f"{at}.avatar_load_delay_secs")
        _positive(self.service_poll_secs, f"{at}.service_poll_secs")


@dataclass(frozen=True)
class WardrobeSettings:
    """Where wardrobe manifests live, and how long to wait on one marker read. The slot
    table itself is not here -- it is user data in its own file (`wardrobe.py`), and this
    loader cannot hold a list of strings anyway."""
    manifest_dir: str = ""               # empty -> app_base_dir()/wardrobe
    # There is deliberately no settling or retry timing here. The marker is read on the
    # first press after an avatar change rather than on the change, so nothing is ever read
    # mid-transition and there is no window to size -- which matters because a cold avatar
    # download runs 30-60 s while the client acknowledges the change immediately, so no
    # window could have been sized honestly anyway. `osc_wardrobe`'s docstring holds the
    # reasoning; do not add a schedule back.
    fetch_timeout_secs: float = 2.0

    def validate(self, at: str) -> None:
        _positive(self.fetch_timeout_secs, f"{at}.fetch_timeout_secs")

    def resolved_manifest_dir(self) -> Path:
        if self.manifest_dir:
            return Path(self.manifest_dir).expanduser()
        return app_base_dir() / "wardrobe"


@dataclass(frozen=True)
class QuantChannelSettings:
    """Where quant-channel manifests live, and how long one sentinel read may block.

    The manifest tables themselves are `quant_manifest`'s -- generated files, not tuning --
    and the id ranges are that module's docstring's. Named apart from the wardrobe's
    `manifest_dir` on purpose: `wardrobe/` also holds manifests, and the two kinds share
    neither a directory nor a schema."""
    manifest_dir: str = ""               # empty -> app_base_dir()/manifests
    fetch_timeout_secs: float = 2.0

    def validate(self, at: str) -> None:
        _positive(self.fetch_timeout_secs, f"{at}.fetch_timeout_secs")

    def resolved_manifest_dir(self) -> Path:
        if self.manifest_dir:
            return Path(self.manifest_dir).expanduser()
        return app_base_dir() / "manifests"


@dataclass(frozen=True)
class LeashSettings:
    """`osc_leash`: the avatar's sensing geometry and the ratchet's feel. Its module docstring
    owns the arithmetic and the client facts it rests on.

    The geometry (`ratio`, `span`, `sender_radius`) is the prototype avatar's, and an avatar
    declares its own: a mismatch mis-decodes every reading rather than merely feeling
    wrong. `slack`, `ramp` and `u_max` were run live against a desktop wearer and are unfelt in
    a headset; `axis_min` is the share of a pull under which an axis is left to the wearer.
    `slack` is the fallback in metres. An avatar's `<prefix>/Slack`, and `<prefix>/SlackPlanted`
    while the leash is planted, are fractions in 0..1 (an expression-menu radial) mapped linearly
    onto `slack_min`..`slack_max` metres. `horizontal_min` is the ground distance under which a
    pull writes zeros, the wearer being under a raised stake."""
    enabled: bool = False                # registered by every shipped router when true
    prefix: str = "Leash"                # parameters are /avatar/parameters/<prefix>/<Name>
    ratio: float = 10.0                  # sender placed a tenth of the way to the far end
    span: float = 6.0                    # box receiver span, metres
    sender_radius: float = 0.05          # metres
    slack: float = 0.8                   # metres of free travel, while the avatar sends no Slack
    slack_min: float = 0.5               # metres a Slack of 0.0 means
    slack_max: float = 4.0               # metres a Slack of 1.0 means
    ramp: float = 0.6                    # metres past slack to full strength
    u_max: float = 1.0                   # strength cap, a fraction of the world's speed
    axis_min: float = 0.25               # an axis under this share of the pull stays the wearer's
    horizontal_min: float = 0.2          # metres of ground distance under which a pull writes zeros
    # Steps per second, at most. The step runs on the router's tick, so a router ticking slower
    # (the CLI's run_forever ticks at 45 Hz) steps at its own rate.
    rate: float = 60.0

    def validate(self, at: str) -> None:
        if not self.prefix or self.prefix.startswith("/") or self.prefix.endswith("/"):
            raise ConfigError(f"{at}.prefix is {self.prefix!r}; expected a parameter prefix "
                              "such as 'Leash', with no leading or trailing '/'")
        _positive(self.ratio, f"{at}.ratio")
        _positive(self.span, f"{at}.span")
        _non_negative(self.sender_radius, f"{at}.sender_radius")
        _non_negative(self.slack, f"{at}.slack")
        for key in ("slack_min", "slack_max"):
            v = getattr(self, key)
            if not math.isfinite(v):
                raise ConfigError(f"{at}.{key} is {v!r}; expected a finite value")
            _non_negative(v, f"{at}.{key}")
        if self.slack_min > self.slack_max:
            raise ConfigError(f"{at}.slack_min is {self.slack_min!r}, over {at}.slack_max "
                              f"{self.slack_max!r}; expected slack_min <= slack_max")
        _positive(self.ramp, f"{at}.ramp")
        if not 0.0 < self.u_max <= 1.0:
            raise ConfigError(f"{at}.u_max is {self.u_max!r}; expected a value in (0, 1]")
        if not 0.0 <= self.axis_min < 1.0:
            raise ConfigError(f"{at}.axis_min is {self.axis_min!r}; expected a value in [0, 1)")
        if not math.isfinite(self.horizontal_min):
            raise ConfigError(f"{at}.horizontal_min is {self.horizontal_min!r}; expected a finite value")
        _non_negative(self.horizontal_min, f"{at}.horizontal_min")
        _positive(self.rate, f"{at}.rate")


@dataclass(frozen=True)
class ExternalAISettings:
    """`external_ai`: the socket an external program connects to. Its module docstring owns the
    wire. Exposure, not feel: loopback by default, and a LAN bind is the operator's choice,
    since the socket has no authentication."""
    enabled: bool = False                # registered by every shipped router when true
    bind: str = "127.0.0.1"              # the interface to listen on; "0.0.0.0" for the LAN
    port: int = 9002                     # 0 takes any free port, for embedding and tests
    log_dir: str = ""                    # the client's log directory, osc_persist's too; empty is roster.DEFAULT_LOG_DIR

    def validate(self, at: str) -> None:
        if not self.bind:
            raise ConfigError(f"{at}.bind is empty; expected an interface address such as "
                              "'127.0.0.1'")
        _in_range(self.port, 0, 65535, f"{at}.port")

    def resolved_log_dir(self) -> Path:
        if self.log_dir:
            return Path(self.log_dir).expanduser()
        from vrbridge.roster import DEFAULT_LOG_DIR
        return DEFAULT_LOG_DIR


@dataclass(frozen=True)
class FaceSettings:
    """`osc_face`: ALVR's face datagram in, the native `/tracking/face/v1` blob out. Its module
    docstring owns the contract; `face_blob`'s owns the mapping and the filter.

    The filter defaults reproduce VRCFaceTracking's Data Filter at its defaults as its 100 Hz
    pipeline runs it (`face_blob`'s docstring has the arithmetic), so turning this on changes the
    sender and not the feel; retune them only on a wear test. Cutoffs are Hz, beta is Hz per unit
    of change per second."""
    enabled: bool = False                # registered by every shipped router when true
    port: int = 41463                    # ALVR's VRCFaceTracking sink port; 0 takes any free port, for tests
    rate: float = 60.0                   # blob sends per second
    presence_timeout_secs: float = 1.0   # face data older than this means no headset is tracking
    gate_poll_secs: float = 2.0          # re-read of the avatar's full-face-tracking flag while data flows
    smoothing: bool = True
    min_cutoff: float = 10.0
    beta: float = 0.5
    d_cutoff: float = 1.0
    # `--face on|off`: "" leaves `enabled` to decide; "on" runs the sender whatever `enabled` says;
    # "off" is a headset without face tracking, so no sender and the EyeTrackingActive /
    # LipTrackingActive toggles held false in place of osc_vrcft's (routers._register_face).
    launch: str = field(default="", metadata=LAUNCH_ONLY)

    @property
    def sender_on(self) -> bool:
        """Whether a router runs the face sender: `--face` when it was given, else `enabled`."""
        return self.launch == "on" or (self.launch == "" and self.enabled)

    def validate(self, at: str) -> None:
        _one_of(self.launch, ("", "on", "off"), f"{at}.launch")
        _in_range(self.port, 0, 65535, f"{at}.port")
        _positive(self.rate, f"{at}.rate")
        _positive(self.presence_timeout_secs, f"{at}.presence_timeout_secs")
        _positive(self.gate_poll_secs, f"{at}.gate_poll_secs")
        _positive(self.min_cutoff, f"{at}.min_cutoff")
        _non_negative(self.beta, f"{at}.beta")
        _positive(self.d_cutoff, f"{at}.d_cutoff")


@dataclass(frozen=True)
class TongueSettings:
    """`osc_tongue`: tongue direction and roll from a separate tracker onto the face sender's blob,
    gated on the source's own `TongueOut`. Its module docstring owns the wire, the gate and why its
    smoothing is slower than the face's; the knobs are `[face]`'s kind, cutoffs in Hz."""
    enabled: bool = False                # registered beside a running face sender when true
    port: int = 9024                     # loopback UDP; 0 takes any free port, for tests
    open_at: float = 0.15                # the source's TongueOut at which tongue values start to land
    close_at: float = 0.05               # ... and below which they stop
    ttl_secs: float = 0.25               # a value not renewed within this is dropped from the blob
    hold_at: float = 0.5                 # the tracker's `seen` that, with the tongue pointing up ...
    hold_up: float = 0.3                 # ... (smoothed TongueUp at least this), holds an open gate ...
    hold_secs: float = 1.5               # ... for at most this long after the source last read open_at
    hold_out: float = 0.3                # TongueOut's least while the gate is open
    peak_decay: float = 1.0              # TongueOut's fall a second from its recent peak while held
    min_cutoff: float = 2.5              # the tongue's One-Euro filter
    beta: float = 0.1
    d_cutoff: float = 1.0

    def validate(self, at: str) -> None:
        _in_range(self.port, 0, 65535, f"{at}.port")
        _in_range(self.open_at, 0.0, 1.0, f"{at}.open_at")
        _in_range(self.close_at, 0.0, self.open_at, f"{at}.close_at")
        _positive(self.ttl_secs, f"{at}.ttl_secs")
        _in_range(self.hold_at, 0.0, 1.0, f"{at}.hold_at")
        _in_range(self.hold_up, 0.0, 1.0, f"{at}.hold_up")
        _non_negative(self.hold_secs, f"{at}.hold_secs")
        _in_range(self.hold_out, 0.0, 1.0, f"{at}.hold_out")
        _non_negative(self.peak_decay, f"{at}.peak_decay")
        _positive(self.min_cutoff, f"{at}.min_cutoff")
        _non_negative(self.beta, f"{at}.beta")
        _positive(self.d_cutoff, f"{at}.d_cutoff")


@dataclass(frozen=True)
class Settings:
    controller: ControllerSettings = ControllerSettings()
    puppet: PuppetSettings = PuppetSettings()
    usercamera: UserCameraSettings = UserCameraSettings()
    virtuallens: VirtualLensSettings = VirtualLensSettings()
    vrclens: VRCLensSettings = VRCLensSettings()
    muteproxy: MuteProxySettings = MuteProxySettings()
    vrcft: VRCFTSettings = VRCFTSettings()
    wardrobe: WardrobeSettings = WardrobeSettings()
    quantchannel: QuantChannelSettings = QuantChannelSettings()
    leash: LeashSettings = LeashSettings()
    external_ai: ExternalAISettings = ExternalAISettings()
    face: FaceSettings = FaceSettings()
    tongue: TongueSettings = TongueSettings()

    def validate(self) -> None:
        for f in fields(self):
            getattr(self, f.name).validate(f.name)


# ------------------------------ Validators ----------------------------------

def _positive(v: float, key: str) -> None:
    if not v > 0:
        raise ConfigError(f"{key} is {v!r}; expected a value greater than 0")


def _non_negative(v: float, key: str) -> None:
    if v < 0:
        raise ConfigError(f"{key} is {v!r}; expected 0 or greater")


def _one_of(v: Any, allowed: tuple, key: str) -> None:
    if v not in allowed:
        raise ConfigError(f"{key} is {v!r}; expected one of {', '.join(repr(a) for a in allowed)}")


def _non_empty(v: tuple, key: str) -> None:
    if not v:
        raise ConfigError(f"{key} is empty; a step ladder needs at least one rung")


def _in_range(v: float, lo: float, hi: float, key: str) -> None:
    if not lo <= v <= hi:
        raise ConfigError(f"{key} is {v!r}; expected a value within {lo!r}..{hi!r}")


def _ordered(lo: float, hi: float, lo_key: str, hi_key: str) -> None:
    if not lo < hi:
        raise ConfigError(f"{lo_key} ({lo!r}) must be less than {hi_key} ({hi!r})")


def _log_safe_range(lo: float, hi: float, lo_key: str, hi_key: str) -> None:
    """A range fed to a log-space encoder. Both ends must be positive and distinct.

    Guarding here rather than at the call site is deliberate: the encoders run
    `log(hi/lo)` as a divisor, so lo == hi is a ZeroDivisionError and lo <= 0 is a
    math domain error -- both raised from inside math, naming neither key.
    """
    if lo <= 0:
        raise ConfigError(f"{lo_key} is {lo!r}; a log-scaled range needs a value greater than 0")
    if hi <= 0:
        raise ConfigError(f"{hi_key} is {hi!r}; a log-scaled range needs a value greater than 0")
    if lo == hi:
        raise ConfigError(f"{lo_key} and {hi_key} are both {lo!r}; a log-scaled range needs two distinct ends")
    _ordered(lo, hi, lo_key, hi_key)


# ------------------------------- Loading ------------------------------------

def _user_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "vrbridge"
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "vrbridge"


def app_base_dir() -> Path:
    """Root for anything generated or hand-edited at runtime.

    A source checkout uses the checkout root, where .gitignore already covers
    these. An installed package cannot: two levels up from site-packages/vrbridge
    is inside the Python tree, which is the wrong place to write runtime state and
    may not be writable at all.
    """
    here = Path(__file__).resolve().parent
    repo_root = here.parent.parent  # src/vrbridge -> src -> checkout root
    if (repo_root / "pyproject.toml").is_file():
        return repo_root
    return _user_data_dir()


def get_config_path() -> Path:
    """Where the settings file lives. Override with VRBRIDGE_CONFIG."""
    env = os.environ.get("VRBRIDGE_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    return app_base_dir() / "vrbridge.toml"


def _coerce(value: Any, default: Any, key: str) -> Any:
    """Fit a TOML value to the shape of the default it replaces."""
    if isinstance(default, tuple):
        if not isinstance(value, list):
            raise ConfigError(f"{key} is {value!r}; expected an array")
        out = []
        for i, v in enumerate(value):
            # float(v) on its own raises a bare ValueError naming neither the key
            # nor the file, and the path re-wrap at load_settings only catches
            # ConfigError -- so the message would name nothing at all.
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ConfigError(f"{key}[{i}] is {v!r}; expected a number")
            out.append(float(v))
        return tuple(out)
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{key} is {value!r}; expected true or false")
        return value
    if isinstance(default, int) and not isinstance(default, bool):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{key} is {value!r}; expected a whole number")
        return value
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{key} is {value!r}; expected a number")
        return float(value)
    if isinstance(default, str):
        if not isinstance(value, str):
            raise ConfigError(f"{key} is {value!r}; expected a string")
        return value
    raise ConfigError(f"{key} cannot be set from a config file")


def _build(cls, raw: dict, at: str):
    """Instantiate a settings dataclass from a raw TOML table.

    An unrecognised key is an error, not a shrug. A silently ignored setting is
    indistinguishable from one that does nothing, which is how three dead knobs
    survived in this repo unnoticed.
    """
    if not isinstance(raw, dict):
        raise ConfigError(f"[{at}] is {raw!r}; expected a table")
    known = {f.name: f for f in fields(cls) if not f.metadata.get("launch_only")}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ConfigError(
            f"[{at}] has no setting named {', '.join(unknown)}. "
            f"Valid keys: {', '.join(sorted(known))}"
        )
    kwargs = {}
    for name, f in known.items():
        if name not in raw:
            continue
        default = f.default if f.default is not MISSING else None
        if isinstance(default, SmoothScrollSettings):
            kwargs[name] = _build(SmoothScrollSettings, raw[name], f"{at}.{name}")
        else:
            kwargs[name] = _coerce(raw[name], default, f"{at}.{name}")
    return cls(**kwargs)


def load_settings(path: Path | None = None) -> Settings:
    """Read the settings file if it exists, else return the built-in defaults.

    A missing file is normal and silent. A malformed or unreadable one is not:
    it raises, because a user who wrote a config file and got default behavior
    has no way to tell that their file was skipped.
    """
    path = path if path is not None else get_config_path()
    if not path.is_file():
        settings = Settings()
        settings.validate()
        return settings

    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"cannot read settings file {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"settings file {path} is not valid TOML: {exc}") from exc

    known = {f.name for f in fields(Settings)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"{path} has no section named {', '.join('[' + u + ']' for u in unknown)}. "
            f"Valid sections: {', '.join('[' + k + ']' for k in sorted(known))}"
        )

    # `from __future__ import annotations` makes f.type a string, so take the
    # class off the default instance instead.
    try:
        kwargs = {f.name: _build(type(f.default), raw[f.name], f.name)
                  for f in fields(Settings) if f.name in raw}
        settings = Settings(**kwargs)
        settings.validate()
    except ConfigError as exc:
        # _build and the constructor must be inside this too, not just validate():
        # ConfigError promises to name the key *and* the file, and a coercion error
        # raised above the wrapper reported only the key.
        raise ConfigError(f"{path}: {exc}") from None
    return settings


_cached: Settings | None = None


def settings() -> Settings:
    """Process-wide settings, loaded once on first use."""
    global _cached
    if _cached is None:
        _cached = load_settings()
    return _cached


def set_settings(value: Settings | None) -> None:
    """Replace (or clear, with None) the cached settings. For tests and embedders."""
    global _cached
    _cached = value


# ---------------------------- Derived ladders -------------------------------
# Pure functions over settings, called at mapping construction rather than at
# import. Each returns the rungs that survive its range filter, plus the rungs it
# dropped, so a caller can say which ones went missing instead of silently
# shortening the ladder under the user.

def exposure_ev_rungs(lo_ev: float, hi_ev: float, step_ev: float) -> list[float]:
    """Inclusive EV ladder from lo to hi. Counts in whole steps so the top rung
    cannot be lost to a float division landing just under an integer."""
    n = int(round((hi_ev - lo_ev) / step_ev))
    return [round(lo_ev + i * step_ev, 6) for i in range(n + 1)]


def filter_to_range(rungs, lo: float, hi: float) -> tuple[list[float], list[float]]:
    """Split rungs into (kept, dropped) against an inclusive range."""
    kept = [float(v) for v in rungs if lo <= v <= hi]
    dropped = [float(v) for v in rungs if not lo <= v <= hi]
    return kept, dropped


def log_unlerp(value: float, vmin: float, vmax: float) -> float:
    """Position of `value` in [vmin, vmax] on a log scale, clamped to 0..1.

    Callers must have validated the range (see _log_safe_range); this does no
    guarding of its own so that a bad range fails at config load with a named
    key rather than here with a math domain error.
    """
    value = max(min(value, vmax), vmin)
    return max(0.0, min(1.0, math.log(value / vmin) / math.log(vmax / vmin)))
