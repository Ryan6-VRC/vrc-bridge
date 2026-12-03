from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from vrbridge.mappings import MappingRouter
from vrbridge import VRBridge
from vrbridge.utils import ParamState

if TYPE_CHECKING:
    from vrbridge.mappings import FaceSenderMapping

VIRTUALLENS_ENABLE_ADDR = "/avatar/parameters/VirtualLens2_Enable"
VRCL_FEATURE_TOGGLE_ADDR = "/avatar/parameters/VRCLFeatureToggle"
USERCAMERA_MODE_ADDR = "/usercamera/Mode"
AVATAR_CHANGE_ADDR = "/avatar/change"


def _register_persist(router: MappingRouter, bridge: VRBridge) -> None:
    """Register BridgePersist always-on, outside the router's managed set.

    Every shipped router carries it because a swap can happen in any mode, so it must never
    take part in mode switching; `evaluate()` touches only managed names and leaves it alone.
    Safe everywhere because it is inert on an avatar that declares no `BridgePersist`
    namespace: it watches one address shape, and nothing arrives there to act on.
    `treat_reload_as_swap` is test-only and never set here.
    """
    from vrbridge.mappings import BridgePersistMapping
    persist = BridgePersistMapping(bridge)
    router.register(persist)
    persist.activate()


def _register_leash(router: MappingRouter, bridge: VRBridge) -> None:
    """Register the leash always-on, outside mode switching, when `[leash] enabled` is true.

    Off by default because it moves the wearer. Outside mode switching because a leash can be
    held in any mode; inert on an avatar that publishes no leash parameters.
    """
    from vrbridge.mappings import LeashMapping
    from vrbridge.settings import settings
    if not settings().leash.enabled:
        return
    leash = LeashMapping(bridge)
    router.register(leash)
    leash.activate()


def _register_external_ai(router: MappingRouter, bridge: VRBridge) -> None:
    """Register the external AI socket always-on, outside mode switching, when
    `[external_ai] enabled` is true.

    Off by default because it opens a listening socket. Outside mode switching because a client
    reads and writes in any mode; inert until a client connects.
    """
    from vrbridge.mappings import ExternalAIMapping
    from vrbridge.settings import settings
    if not settings().external_ai.enabled:
        return
    ext = ExternalAIMapping(bridge)
    router.register(ext)
    ext.activate()


def _register_face(router: MappingRouter, bridge: VRBridge) -> Optional[FaceSenderMapping]:
    """Register the face sender and its toggles always-on, outside mode switching, when
    `FaceSettings.sender_on` (`--face on`, or `[face] enabled` with no `--face`) and its port binds.
    Returns the sender, or None when it did not, so `index_puppet` gets the sender whose feed it
    writes. A held port (VRCFaceTracking running) registers no toggles and returns None, so a router
    carrying `VRCFTMapping` keeps VRCFT's toggles.

    `--face off` is a headset without face tracking: no sender, so ALVR's port stays unbound and no
    blob is sent, and `NoFaceTrackingToggles` holds the toggles false. A router carrying
    `VRCFTMapping` registers it only when no `osc_face_toggles` is registered, so it is left out
    here too: anything VRCFaceTracking relayed from this headset would be the same untracked face.

    Off by default because it binds ALVR's face port, which VRCFaceTracking also binds. Outside
    mode switching because a face is tracked in every mode.
    """
    from vrbridge.mappings import FaceSenderMapping, FaceTrackingToggles, NoFaceTrackingToggles
    from vrbridge.settings import settings
    tune = settings().face
    if tune.launch == "off":
        held = NoFaceTrackingToggles(bridge)
        router.register(held)
        held.activate()
        bridge.log.info("--face off: no face sender, and EyeTrackingActive/LipTrackingActive "
                        "are held false.")
        return None
    if not tune.sender_on:
        return None
    face = FaceSenderMapping(bridge)
    router.register(face)
    face.activate()
    if face.port is None:
        return None
    toggles = FaceTrackingToggles(bridge, face)
    router.register(toggles)
    toggles.activate()
    return face


def _register_tongue(router: MappingRouter, bridge: VRBridge,
                     face: Optional[FaceSenderMapping]) -> None:
    """Register the tongue feed always-on, outside mode switching, beside a running face sender
    (`face`, from `_register_face`) when `[tongue] enabled` is true.

    Off by default because it opens a socket. It writes only through the sender's feed, so with no
    sender there is nothing for it to do; inert until a tracker sends.
    """
    from vrbridge.mappings import TongueFeedMapping
    from vrbridge.settings import settings
    if face is None or not settings().tongue.enabled:
        return
    tongue = TongueFeedMapping(bridge, face)
    router.register(tongue)
    tongue.activate()


class DefaultRouter(MappingRouter):
    """
    Switch between:
      - index_puppet       when /usercamera/Mode == 0
      - index_usercamera   when /usercamera/Mode != 0

    MuteProxy and BridgePersist are always-on, the leash when `[leash] enabled`, and the
    external AI socket when `[external_ai] enabled`. With the face sender on, it and its toggles are
    always-on in place of VRCFT, and with `--face off` the toggles held false are; otherwise VRCFT is.
    Beside a running face sender, the tongue feed when `[tongue] enabled`.
    """

    def __init__(self, bridge: VRBridge):
        super().__init__(bridge)
        self.log = bridge.log

        # Mirror the camera mode param so we can query its last value at any time.
        # Default to 0.0 so the initial state is "puppet" until a non-zero update arrives.
        self._cam_mode = ParamState(USERCAMERA_MODE_ADDR, default=0.0, bridge=bridge)

        # Re-evaluate immediately whenever /usercamera/Mode changes.
        self.bridge.on_osc(USERCAMERA_MODE_ADDR, self._on_mode_change)

        # We manage exactly these two mappings.
        self._managed_names = {"index_puppet", "index_usercamera"}

        # Lazy imports to avoid circulars when running single-mapping scripts.
        from vrbridge.mappings import (IndexPuppetMapping, MuteProxyMapping,
                              UserCameraMapping, VRCFTMapping)

        # Register MuteProxy (always on)
        mute = MuteProxyMapping(bridge)
        self.register(mute)
        mute.activate()

        # Face toggles of either kind replace VRCFTMapping's: never two sources for one parameter.
        face = _register_face(self, bridge)
        _register_tongue(self, bridge, face)
        if "osc_face_toggles" not in self._mappings:
            vrcft = VRCFTMapping(bridge)
            self.register(vrcft)
            vrcft.activate()

        _register_persist(self, bridge)
        _register_leash(self, bridge)
        _register_external_ai(self, bridge)

        # Register the managed mappings (router will activate exactly one)
        self.register(IndexPuppetMapping(bridge, face=face))
        self.register(UserCameraMapping(bridge))

        # Track what we last enabled to avoid redundant (de)activations.
        self._current: Optional[str] = None

    # ---- events -----------------------------------------------------------

    def _on_mode_change(self, ctx, address: str, value):
        self.evaluate()

    # ---- selection logic --------------------------------------------------

    def _desired(self) -> str:
        """
        Decide which mapping should be active *right now* based only on /usercamera/Mode.
        Non-zero => index_usercamera; zero/None => index_puppet.
        """
        mode_val = self._cam_mode.get()
        # Treat None the same as 0 (default/unknown -> puppet)
        if (mode_val or 0) != 0:
            return "index_usercamera"
        return "index_puppet"

    def evaluate(self) -> None:
        desired = self._desired()
        if desired == self._current:
            return

        # Only touch our managed mappings; leave others (e.g., muteproxy) alone.
        managed_present = self._managed_names & set(self._mappings.keys())
        for name in managed_present:
            m = self._mappings[name]
            if name == desired:
                if not m.enabled:
                    m.activate()
            else:
                if m.enabled:
                    m.deactivate()

        if desired != self._current:
            self.log.info("DefaultRouter selected mapping: %s", desired)
            self._current = desired


class CameraPrefabRouter(MappingRouter):
    """
    Chooses and toggles mappings based on VRChat state.

    Selection policy (managed set):
      - index_puppet: default when neither VirtualLens nor VRCLens is active.
        (Does not latch; can be replaced any time.)
      - index_virtuallens: Enable if VirtualLens_Enable != 0; remain enabled
        until avatar changes (latching).
      - index_vrclens: Enable if VRCLFeatureToggle != 0; remain enabled
        until avatar changes (latching).

    Always on:
      - muteproxy: Convert MuteProxy changes to /input/voice presses.
      - osc_persist: BridgePersist namespaces across an avatar swap.
      - osc_leash: when `[leash] enabled`, a held or planted leash pulls the wearer.
      - external_ai: when `[external_ai] enabled`, the socket an external program connects to.
      - osc_face, osc_face_toggles: when the face sender is on, the face-tracking sender; with
        `--face off`, osc_face_toggles alone, holding the toggles false.
    """
    def __init__(self, bridge: VRBridge):
        super().__init__(bridge)
        self.log = bridge.log

        # Track decisive VRChat parameters
        self.vl_enable = ParamState(VIRTUALLENS_ENABLE_ADDR, default=0.0, bridge=bridge)
        self.vrcl_toggle = ParamState(VRCL_FEATURE_TOGGLE_ADDR, default=0.0, bridge=bridge)

        # Observe param changes so we can re-evaluate immediately
        self.bridge.on_osc(VIRTUALLENS_ENABLE_ADDR, self._on_param_change)
        self.bridge.on_osc(VRCL_FEATURE_TOGGLE_ADDR, self._on_param_change)

        # Avatar changes
        self.bridge.on_osc(AVATAR_CHANGE_ADDR, self._on_avatar_change)

        # Latch for VL/VRCL until avatar changes
        self._latched: Optional[str] = None

        # Which mapping names are managed by this router (enable exactly one)
        self._managed_names = {"index_puppet", "index_virtuallens", "index_vrclens"}

        # ---- instantiate & register the default set here ----
        # (lazy imports to avoid any accidental circularity with standalone scripts)
        from vrbridge.mappings import (IndexPuppetMapping, MuteProxyMapping,
                              VirtualLensMapping, VRCLensMapping)

        # Register MuteProxy (always on)
        mute = MuteProxyMapping(bridge)
        self.register(mute)
        mute.activate()

        _register_persist(self, bridge)
        _register_leash(self, bridge)
        _register_external_ai(self, bridge)
        face = _register_face(self, bridge)
        _register_tongue(self, bridge, face)

        # Managed group
        self.register(IndexPuppetMapping(bridge, face=face))
        self.register(VirtualLensMapping(bridge))
        self.register(VRCLensMapping(bridge))

    # ---- events -----------------------------------------------------------

    def _on_param_change(self, ctx, address: str, value):
        # Re-evaluate mapping choice promptly
        self.evaluate()

    def _on_avatar_change(self, ctx, address: str, value):
        avatar_id = value
        self.log.info("Avatar changed: %s", avatar_id)

        # Reset latching and param mirrors
        self._latched = None
        self.vl_enable.reset(send=False)
        self.vrcl_toggle.reset(send=False)
        self.evaluate()

    # ---- selection logic --------------------------------------------------

    def _choose(self) -> str:
        """
        Return mapping name that should be enabled now (managed group only),
        respecting latching rules. If both toggles are non-zero (undefined),
        prefer VRCLens.
        """
        if self._latched:
            return self._latched

        vrcl = self.vrcl_toggle.get()
        vl = self.vl_enable.get()

        if (vrcl or 0) != 0:
            self._latched = "index_vrclens"
            return "index_vrclens"
        if (vl or 0) != 0:
            self._latched = "index_virtuallens"
            return "index_virtuallens"

        return "index_puppet"

    def evaluate(self) -> None:
        desired = self._choose()
        # Only touch managed mappings; leave others alone
        managed_present = self._managed_names & set(self._mappings.keys())
        for name in managed_present:
            m = self._mappings[name]
            if name == desired:
                if not m.enabled:
                    m.activate()
            else:
                if m.enabled:
                    m.deactivate()
