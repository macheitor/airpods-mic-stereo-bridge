"""Volume sync between the virtual speaker "AirPods (UB500)" and the AirPods' own volume (AVRCP).

The system volume is the virtual speaker's slider: PipeWire's on Linux (wpctl), the speaker
cable's on Windows (Core Audio, win_backend.SystemVolume). Like BlueZ does for real headphones:
  * moving the system volume slider sends AVRCP SetAbsoluteVolume to the AirPods (hardware volume),
    and the bridge undoes PipeWire's software gain so the volume is not applied twice;
  * changing the volume on the AirPods (stem swipe) comes back as an AVRCP VolumeChanged event and
    moves the system slider.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys

from bumble import avc, avrcp


AVRCP_MAX = 0x7F
POLL_S = 0.25


def ts() -> str:
    import time

    return time.strftime("%H:%M:%S")


def sdp_records(handle: int) -> dict:
    """AVRCP records: controller (category 2: amplifier/volume), so the AirPods know we drive their
    volume, and target (category 1: player), so they send us their stem presses (play/pause...)."""
    controller = avrcp.ControllerServiceSdpRecord(handle, supported_features=avrcp.ControllerFeatures.CATEGORY_2)
    target = avrcp.TargetServiceSdpRecord(handle + 1, supported_features=avrcp.TargetFeatures.CATEGORY_1)
    return {handle: controller.to_service_attributes(), handle + 1: target.to_service_attributes()}


KEYS = {
    avc.PassThroughFrame.OperationId.PLAY: "play_pause",  # a toggle: the AirPods guess play or pause,
    avc.PassThroughFrame.OperationId.PAUSE: "play_pause",  # the system knows which one is right
    avc.PassThroughFrame.OperationId.FORWARD: "next",
    avc.PassThroughFrame.OperationId.BACKWARD: "previous",
    avc.PassThroughFrame.OperationId.STOP: "stop",
}


class StemKeys(avrcp.Delegate):
    """The AirPods' stem presses (AVRCP pass-through) -> the system's media keys."""

    def __init__(self, press) -> None:
        super().__init__()
        self.press = press  # callable(name): the backend's media_key

    async def on_key_event(self, key, pressed: bool, data: bytes) -> None:
        name = KEYS.get(key)
        if name and pressed:  # act on the press; the release that follows is ignored
            print(f"[{ts()}] AirPods stem: {name.replace('_', '/')}")
            await asyncio.to_thread(self.press, name)


class PwVolume:
    """Reads and writes the virtual speaker's volume with wpctl."""

    def __init__(self) -> None:
        self.node_id: int | None = None

    def _find(self) -> int | None:
        from pw_backend import SINK_NAME

        try:
            dump = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        for obj in dump:
            props = (obj.get("info") or {}).get("props") or {}
            if props.get("node.name") == SINK_NAME and props.get("media.class") == "Audio/Sink":
                return obj["id"]
        return None

    def get(self) -> tuple[float, bool] | None:
        if self.node_id is None:
            self.node_id = self._find()
            if self.node_id is None:
                return None
        out = subprocess.run(["wpctl", "get-volume", str(self.node_id)], capture_output=True, text=True).stdout
        m = re.search(r"Volume:\s*([0-9.]+)", out)
        if not m:
            self.node_id = None
            return None
        return float(m.group(1)), "MUTED" in out

    def set(self, volume: float) -> None:
        if self.node_id is not None:
            subprocess.run(["wpctl", "set-volume", str(self.node_id), f"{volume:.3f}"], capture_output=True)



if sys.platform == "win32":
    from win_backend import SystemVolume, media_key  # (slider, muted, dB) of the speaker cable
else:
    from pw_backend import media_key

    SystemVolume = PwVolume

class VolumeSync:
    def __init__(self, speaker) -> None:
        self.speaker = speaker
        self.pw = SystemVolume()
        self.current: tuple[float, bool] | None = None
        self.protocol: avrcp.Protocol | None = None
        self.sent: int | None = None
        self.from_airpods: int | None = None
        self.hardware = False  # True while the AirPods accept AVRCP absolute volume

    def use(self, speaker) -> None:
        """The speaker was opened again: this is the new one."""
        self.speaker = speaker
        self.current = None  # so poll_system tells it the volume

    def to_avrcp(self, volume: float, muted: bool, *_) -> int:
        return 0 if muted else max(0, min(AVRCP_MAX, round(volume * AVRCP_MAX)))

    async def poll_system(self) -> None:
        """Follows the system slider: applies compensation and tells the AirPods."""
        while True:
            state = await asyncio.to_thread(self.pw.get)
            if state and state != self.current:
                self.current = state
                self.speaker.set_volume(*state, hardware=self.hardware)
                level = self.to_avrcp(*state)
                if level == self.from_airpods:
                    self.from_airpods = None  # this change came from the AirPods: don't echo it
                elif self.protocol and level != self.sent:
                    await self.send(level)
            await asyncio.sleep(POLL_S)

    async def send(self, level: int) -> None:
        try:
            await asyncio.wait_for(
                self.protocol.send_avrcp_command(
                    avc.CommandFrame.CommandType.CONTROL, avrcp.SetAbsoluteVolumeCommand(level)
                ),
                2,
            )
            self.sent = level
        except Exception as error:  # noqa: BLE001 - volume is best effort
            print(f"[{ts()}] volume: could not set {level}: {error!r}")

    async def follow_airpods(self) -> None:
        async for level in self.protocol.monitor_volume():
            if level == self.sent:
                continue
            self.from_airpods = level
            self.sent = level
            print(f"[{ts()}] volume changed on the AirPods: {round(level * 100 / AVRCP_MAX)}%")
            await asyncio.to_thread(self.pw.set, level / AVRCP_MAX)

    async def run(self, conn) -> None:
        """Runs for one connection. Without AVRCP the volume stays software-only (still works)."""
        poll = asyncio.create_task(self.poll_system())
        try:
            protocol = avrcp.Protocol(StemKeys(media_key))
            started = asyncio.Event()
            protocol.on(protocol.EVENT_START, started.set)
            await protocol.connect(conn)
            await asyncio.wait_for(started.wait(), 5)
            self.protocol = protocol
            self.hardware = True
            state = self.current or await asyncio.to_thread(self.pw.get)
            if state:
                self.speaker.set_volume(*state, hardware=True)
                await self.send(self.to_avrcp(*state))
            print(f"[{ts()}] volume control linked to the AirPods (AVRCP)")
            await self.follow_airpods()
        except Exception as error:  # noqa: BLE001
            print(f"[{ts()}] volume: AVRCP unavailable ({error!r}); using software volume")
            self.protocol = None
            self.hardware = False
            self.speaker.set_volume(1.0, False, hardware=False)  # keep PipeWire's software volume
            await asyncio.Future()  # keep the task alive until the session ends
        finally:
            poll.cancel()
            self.protocol = None
