"""Simulates the AirPods' everyday situations against the bridge's real connection logic.

No adapter, no audio: the bridge (airpods_bridge.Bridge, unchanged) runs against a fake Bluetooth
device and a model of the AirPods (buds in the case / in an ear / in a hand, lid, range, a phone
that also wants them). Times are scaled down so every scenario takes a few seconds.

  .venv/Scripts/python tests/sim_airpods.py        (Windows)
  .venv/bin/python tests/sim_airpods.py            (Linux)
Exit code 0 when every scenario behaves as the connection policy says (see README / HANDOFF).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import pathlib
import socket
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import airpods_bridge as ab  # noqa: E402
import airpods_spike as spike  # noqa: E402
import proximity  # noqa: E402

ADDRESS = "AA:BB:CC:DD:EE:01"
IRK = bytes(range(16))
SCALE = 0.1  # 1 s of policy time = 0.1 s here

# The policy's timings, scaled (the order of events is what matters, not the seconds)
ab.WORN_DEBOUNCE_S *= SCALE
ab.FRESH_FROM_CASE_S *= SCALE
ab.RETRY_S *= SCALE
ab.NO_KEYS_RETRY_S *= SCALE
if hasattr(ab, "RESUME_S"):
    ab.RESUME_S *= SCALE
if hasattr(ab, "STATE_SAVE_S"):
    ab.STATE_SAVE_S *= SCALE
if hasattr(ab, "RESUME_IDLE_S"):
    ab.RESUME_IDLE_S *= SCALE
if hasattr(ab, "AAP_SETTLE_S"):
    ab.AAP_SETTLE_S *= SCALE
for name in ("AUDIO_CHECK_S", "AUDIO_REOPEN_S"):
    if hasattr(ab, name):
        setattr(ab, name, getattr(ab, name) * SCALE)
for name in ("MIC_POLL_S", "MIC_OFF_DELAY_S", "MIC_OFF_SETTLE_S", "MIC_STALL_S", "MIC_RESTART_S"):
    setattr(ab, name, getattr(ab, name) * SCALE)
if hasattr(ab, "INCOMING_ENCRYPT_WAIT_S"):
    ab.INCOMING_ENCRYPT_WAIT_S *= SCALE

ADVERT_EVERY = 0.02  # the AirPods advertise several times a second
PAGE_TIME = 0.03


def resolvable_address(irk: bytes) -> str:
    prand = bytes([0x40 | 0x12, 0x34, 0x56])
    hash_ = proximity._aes_encrypt(irk[::-1], bytes(13) + prand)[-3:]
    return ":".join(f"{b:02X}" for b in prand + hash_)


RPA = resolvable_address(IRK)


# ---- the AirPods ------------------------------------------------------------------------------
class AirPods:
    """Where the buds are and who they are connected to, with the behaviour that matters here:
    closing them in the case drops every link (reason 0x13), they call their last host back when
    they come out, they accept a page whenever they are reachable (and switch from the phone)."""

    def __init__(self) -> None:
        self.buds = {"L": "case", "R": "case"}  # case | ear | hand
        self.primary = "L"  # the bud that holds the link
        self.lid_open = False
        self.in_range = True
        self.host: str | None = None  # None | "bridge" | "phone"
        self.last_host = "phone"
        self.phone_nearby = False  # a phone that grabs them when it can (auto-connect)
        self.phone_playing = False  # the phone plays audio on them (advert link=music)
        self.ghost_for = 0.0  # after the bridge dies: they still believe they are linked to it
        self.advertiser = "alternate"  # which bud advertises: alternate | case | out
        self.bridge_device: FakeDevice | None = None
        self.conn: FakeConn | None = None
        self.pages = 0
        self._tick = 0
        self.adapter_dead = False  # the bridge process died: its adapter sends nothing any more
        self.drop_during_setup = 0
        self.app_records: bool | None = False  # an app on the PC uses the microphone (None: unknown)
        self.mic_orders: list[str] = []  # what the bridge asked for: on / off
        self.audio_restarts = 0
        self.restart_fails = 0  # refuse this many restarts of the audio stream
        self.mic_deaf = 0  # ignore this many "on" orders (audio stalls)
        self.setup_hangs = 0  # this many A2DP setups never get an answer
        self.drop_during_auth = 0  # drop the link this many times while it is being encrypted
        self.restart_takes = 0.0  # seconds to restart the audio stream
        self.irk = IRK

    # -- what the user does
    def put(self, lid: bool | None = None, **buds: str) -> None:
        was_all_in_case = self.all_in_case_closed
        if lid is not None:
            self.lid_open = lid
        self.buds.update(buds)
        if self.all_in_case_closed and not was_all_in_case:
            self._drop_all(0x13)  # closed in the case: they disconnect from everything
        elif was_all_in_case and not self.all_in_case_closed:
            asyncio.get_running_loop().call_later(0.05, self._come_back)

    def phone_takes_them(self) -> None:
        """You pick the AirPods on the phone: they leave the bridge (0x13) while worn."""
        if self.host == "bridge":
            self._drop_bridge(0x13)
        self.host = self.last_host = "phone"

    def phone_lets_go(self) -> None:
        if self.host == "phone":
            self.host = None

    def walk_away(self) -> None:
        self.in_range = False
        if self.host == "bridge":
            self._drop_bridge(0x08)
        if self.phone_nearby and self.any_out and self.host is None:  # the phone comes with you
            self.host = self.last_host = "phone"

    def come_back(self) -> None:
        self.in_range = True

    # -- state
    @property
    def all_in_case_closed(self) -> bool:
        return all(b == "case" for b in self.buds.values()) and not self.lid_open

    @property
    def any_out(self) -> bool:
        return any(b != "case" for b in self.buds.values())

    def ear_report(self) -> tuple[int, int]:  # AAP: 00 in ear, 01 out, 02 in case
        code = {"ear": 0x00, "hand": 0x01, "case": 0x02}
        secondary = "R" if self.primary == "L" else "L"
        return code[self.buds[self.primary]], code[self.buds[secondary]]

    def advert(self) -> bytes | None:
        if not self.in_range:
            return None
        self._tick += 1
        names = ["L", "R"]
        in_case = [n for n in names if self.buds[n] == "case"]
        out = [n for n in names if self.buds[n] != "case"]
        if self.advertiser == "case" and in_case:
            this = in_case[0]
        elif self.advertiser == "out" and out:
            this = out[0]
        else:
            this = names[self._tick % 2]
        other = "R" if this == "L" else "L"
        this_in_case = self.buds[this] == "case"
        status = 0x40 if this_in_case else 0x00
        primary_bit, secondary_bit = (0x08, 0x02) if this_in_case else (0x02, 0x08)
        if self.buds[this] == "ear":
            status |= primary_bit
        if self.buds[other] == "ear":
            status |= secondary_bit
        lid = 0x00 if self.lid_open else 0x08
        connection = {None: 0x00, "bridge": 0x05, "ghost": 0x04,
                      "phone": 0x05 if self.phone_playing else 0x04}[self.host]
        payload = bytearray(27)
        payload[0], payload[1], payload[2] = 0x07, 25, 0x01
        payload[3], payload[4] = 0x24, 0x20
        payload[5], payload[8], payload[10] = status, lid, connection
        mfr = bytes([0x4C, 0x00]) + bytes(payload)
        return bytes([len(mfr) + 1, 0xFF]) + mfr

    # -- links
    def page(self) -> bool:
        """The bridge pages them: they answer if they are reachable (and leave the phone)."""
        self.pages += 1
        if not self.in_range or self.all_in_case_closed:
            return False
        self.phone_playing = False
        self.host = self.last_host = "bridge"
        return True

    def _come_back(self) -> None:
        """Out of the case (or lid open): they reconnect on their own to the last host."""
        if self.host is not None or not self.in_range:
            return
        if self.last_host == "bridge" and self.bridge_device and self.bridge_device.listening:
            self.host = "bridge"
            self.bridge_device.incoming()
        elif self.last_host == "phone" and self.phone_nearby:
            self.host = "phone"

    def _drop_bridge(self, reason: int) -> None:
        conn, self.conn = self.conn, None
        self.host = None if self.host == "bridge" else self.host
        if conn:
            conn.lost(reason)

    def _drop_all(self, reason: int) -> None:
        self._drop_bridge(reason)
        self.host = None


# ---- the fake Bluetooth stack -----------------------------------------------------------------
class FakeConn:
    def __init__(self, pods: AirPods) -> None:
        self.pods = pods
        self.peer_address = ADDRESS + "/P"
        self.handlers: dict[str, list] = {}
        self.up = True
        self.authenticated = False
        self.is_encrypted = False
        pods.conn = self

    def on(self, event, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def lost(self, reason: int) -> None:
        if self.up:
            self.up = False
            for h in self.handlers.get("disconnection", []):
                h(reason)

    async def authenticate(self) -> None:
        await asyncio.sleep(0.005)
        self.authenticated = True

    async def encrypt(self) -> None:
        await asyncio.sleep(0.005)
        self.is_encrypted = True

    async def disconnect(self) -> None:
        if self.pods.adapter_dead:
            return
        if self.pods.conn is self:
            self.pods.conn = None
            if self.pods.host == "bridge":
                self.pods.host = None
        self.lost(0x16)

    async def create_l2cap_channel(self, spec):
        if not self.up:
            raise ConnectionError("link gone")
        if self.pods.drop_during_setup:  # the AirPods drop the link while the bridge sets up
            self.pods.drop_during_setup -= 1
            self.pods._drop_bridge(0x13)
            raise asyncio.CancelledError("abort: disconnection event occurred")  # what Bumble does
        return object()


class FakeHost:
    acl_packet_queue = None

    async def send_sync_command(self, command, response_timeout=None):
        return None


class FakeDevice:
    def __init__(self, pods: AirPods) -> None:
        self.pods = pods
        pods.bridge_device = self
        self.host = FakeHost()
        self.handlers: dict[str, list] = {}
        self.scanning = False
        self.listening = True
        self.sdp_service_records: dict = {}
        self.task = asyncio.create_task(self._advertise())

    def on(self, event, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, event, *args) -> None:
        for h in self.handlers.get(event, []):
            h(*args)

    async def start_scanning(self, **_) -> None:
        self.scanning = True

    async def stop_scanning(self) -> None:
        self.scanning = False

    def incoming(self) -> None:
        self.emit("connection", FakeConn(self.pods))

    async def _advertise(self) -> None:
        while True:
            await asyncio.sleep(ADVERT_EVERY)
            data = self.pods.advert()
            if self.scanning and data:
                adv = type("Adv", (), {"address": RPA + "/R", "data_bytes": data})
                self.emit("advertisement", adv)


class FakeAap:
    def __init__(self, pods: AirPods) -> None:
        self.pods = pods
        self.queue: asyncio.Queue = asyncio.Queue()
        self.capture = None
        self.last_audio = 0.0
        self.audio: asyncio.Task | None = None
        self.uplink_running = asyncio.Event()

    @property
    def ear(self):
        return self.pods.ear_report()

    async def handshake(self) -> None:
        await asyncio.sleep(0.005)

    def send(self, pdu: bytes) -> None:
        if pdu == proximity.REQUEST_PROXIMITY_KEYS:
            self.queue.put_nowait(proximity.KEYS_REPLY_PREFIX + b"\x02\x01\x00\x10\x00" + self.pods.irk
                                  + b"\x04\x00\x10\x00" + bytes(16))
        elif pdu == spike.UPLINK_START:
            self.pods.mic_orders.append("on")
            if self.pods.mic_deaf:
                self.pods.mic_deaf -= 1
                return
            if self.audio is None:
                self.audio = asyncio.create_task(self._talk())
        elif pdu == spike.UPLINK_STOP:
            self.pods.mic_orders.append("off")
            if self.audio:
                self.audio.cancel()
                self.audio = None

    async def _talk(self) -> None:
        while self.pods.host == "bridge":
            await asyncio.sleep(0.01)
            self.last_audio = time.monotonic()


class FakePump:
    async def stop(self) -> None:
        pass


class FakeStream(FakePump):
    def __init__(self, pods) -> None:
        self.pods = pods

    async def start(self) -> None:
        if self.pods.restart_fails:
            self.pods.restart_fails -= 1
            raise ConnectionError("suspend refused")
        await asyncio.sleep(self.pods.restart_takes)
        self.pods.audio_restarts += 1


class FakeAudio:  # LivePcm / LiveMic
    underruns = dropped_ms = dropped = 0
    playing = False  # something audible is playing on the PC
    open: list[FakeAudio] = []
    close_fails = False

    def __init__(self, *args, **kwargs) -> None:
        self.why = None
        FakeAudio.open.append(self)

    def broken(self) -> str | None:
        return self.why

    def silent_for(self) -> float:
        return 0.0 if FakeAudio.playing else float("inf")

    def close(self) -> None:
        if self in FakeAudio.open:
            FakeAudio.open.remove(self)
        if FakeAudio.close_fails:
            raise OSError("PortAudioError")


class FakeMic(FakeAudio):
    fails = 0  # this many attempts to open it fail

    def __init__(self, *args, **kwargs) -> None:
        if FakeMic.fails:
            FakeMic.fails -= 1
            raise RuntimeError("microphone cable not found")
        super().__init__()


class FakeVolumeSync:
    def __init__(self, speaker) -> None:
        self.speaker = speaker

    def use(self, speaker) -> None:
        self.speaker = speaker

    async def run(self, conn) -> None:
        await asyncio.Event().wait()


# ---- wiring -----------------------------------------------------------------------------------
class World:
    """One bridge process against the AirPods. restart() = the bridge process dies and starts again."""

    def __init__(self, pods: AirPods, workdir: pathlib.Path) -> None:
        self.pods = pods
        self.workdir = workdir
        self.bridge: ab.Bridge | None = None
        self.task: asyncio.Task | None = None
        self.log = io.StringIO()

    async def start(self) -> None:
        pods = self.pods

        @contextlib.asynccontextmanager
        async def transport():
            yield (None, None)

        async def open_transport(_):
            return transport()

        async def open_device(src, sink, le=False):
            return FakeDevice(pods)

        async def connect(device, address):
            await asyncio.sleep(PAGE_TIME)
            if not pods.page():
                raise ConnectionError("page timeout")
            if pods.drop_during_auth:  # what Bumble does then
                pods.drop_during_auth -= 1
                pods.host = None
                raise asyncio.CancelledError("abort: disconnection event occurred.")
            return FakeConn(pods)

        async def start_a2dp(conn, play, seconds, pcm_factory=None, skip=None):
            if pods.setup_hangs:
                pods.setup_hangs -= 1
                await asyncio.Event().wait()
            return FakeStream(pods), FakePump()

        spike.HERE = self.workdir
        spike.open_transport = open_transport
        spike.open_device = open_device
        spike.connect = connect
        spike.start_a2dp = start_a2dp
        spike.Aap = lambda channel: FakeAap(pods)
        ab.LivePcm, ab.LiveMic = FakeAudio, FakeMic
        ab.VolumeSync = FakeVolumeSync
        ab.backend.mic_in_use = lambda: pods.app_records
        ab.volume.sdp_records = lambda handle: {}
        with socket.socket() as probe:  # a free port each time: the "dead" bridge may still hold its own
            probe.bind(("127.0.0.1", 0))
            ab.CLAIM_PORT = probe.getsockname()[1]
        self.bridge = ab.Bridge(ADDRESS)
        with contextlib.redirect_stdout(self.log):
            self.task = asyncio.create_task(self._run(self.bridge))
        await asyncio.sleep(0.05)

    async def _run(self, bridge) -> None:
        with contextlib.redirect_stdout(self.log):
            await bridge.run()

    async def kill(self) -> None:
        """The process dies abruptly (watchdog exit, crash): no clean disconnect."""
        self.pods.adapter_dead = True
        state = self.workdir / "bridge-state.json"
        saved = state.read_bytes() if state.exists() else None  # os._exit runs no cleanup
        if self.pods.bridge_device:
            self.pods.bridge_device.task.cancel()
            self.pods.bridge_device.listening = False
        self.task.cancel()
        with contextlib.suppress(BaseException):
            await self.task
        if self.pods.host == "bridge":  # the link dies with the adapter's USB session
            self.pods._drop_bridge(0x08)
            if self.pods.ghost_for:  # they keep believing they are linked to the bridge for a while
                self.pods.host = "ghost"
                loop = asyncio.get_running_loop()
                loop.call_later(self.pods.ghost_for * SCALE, lambda: setattr(self.pods, "host", None)
                                if self.pods.host == "ghost" else None)
            elif self.pods.phone_nearby:  # and the phone grabs them meanwhile
                self.pods.host = self.pods.last_host = "phone"
        self.pods.adapter_dead = False
        if saved is not None:
            state.write_bytes(saved)
        elif state.exists():
            state.unlink()

    async def restart(self, down_for: float = 0.3) -> None:
        await self.kill()
        await asyncio.sleep(down_for)
        await self.start()

    async def stop(self) -> None:
        await self.kill()


# ---- scenarios -------------------------------------------------------------------------------
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))


async def wait(seconds_policy: float) -> None:
    await asyncio.sleep(seconds_policy * SCALE)


def connected(pods: AirPods) -> bool:
    return pods.host == "bridge"


async def scenario(name: str, body, *, phone=False, advertiser="alternate", keys=True) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp)
        if keys:
            (work / "airpods-keys.json").write_text(json.dumps({ADDRESS: {"irk": IRK.hex(), "payload": "00" * 16}}))
        pods = AirPods()
        pods.phone_nearby = phone
        pods.advertiser = advertiser
        world = World(pods, work)
        await world.start()
        try:
            await body(pods, world)
        except AssertionError as error:
            check(name, False, f"{error}\n--- bridge log ---\n{world.log.getvalue()[-3000:]}")
        else:
            check(name, True)
        finally:
            await world.stop()


def expect(cond: bool, what: str) -> None:
    if not cond:
        raise AssertionError(what)


async def s_case_lid_hand(pods: AirPods, world: World) -> None:
    await wait(3)
    expect(not connected(pods) and pods.pages == 0, "in the closed case: must not connect")
    pods.put(lid=True)
    await wait(3)
    expect(not connected(pods), "lid open, buds in the case: must not connect (not worn)")
    pods.put(L="hand", R="hand", lid=False)
    await wait(4)
    expect(not connected(pods), "buds in the hand, not worn: must not connect")


async def s_wear_one_then_other(pods: AirPods, world: World) -> None:
    pods.put(lid=True)
    pods.put(L="ear")
    await wait(1)
    expect(not connected(pods), "worn for less than the debounce: not yet")
    await wait(4)
    expect(connected(pods), "one bud worn: must connect")
    pages = pods.pages
    pods.put(R="ear", lid=False)
    await wait(4)
    expect(connected(pods) and pods.pages == pages, "second bud in: stays connected, no new attempts")


async def s_remove_one_case_one(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "both worn: connected")
    pods.put(R="hand")
    await wait(3)
    expect(connected(pods), "one bud out of the ear: stays connected")
    pods.put(R="case")
    await wait(3)
    expect(connected(pods), "one bud back in the case, the other worn: stays connected")
    pods.put(L="hand")
    await wait(3)
    expect(connected(pods), "no bud worn but out of the case: stays connected")
    pods.put(L="case", lid=False)
    await wait(3)
    expect(not connected(pods), "both in the closed case: disconnected")
    pages = pods.pages
    await wait(10)
    expect(pods.pages == pages, "in the closed case: no connection attempts")
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "out of the case and worn again: reconnects")


async def s_phone_takes_over(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "worn: connected")
    pods.put(lid=False)
    pods.phone_takes_them()
    await wait(1)
    pages = pods.pages
    await wait(20)
    expect(pods.host == "phone" and pods.pages == pages, "taken by the phone while worn: leave them alone")
    pods.phone_lets_go()
    await wait(20)
    expect(pods.pages == pages, "phone lets go but not back in the case yet: still leave them alone")
    pods.put(L="case", R="case")
    await wait(2)
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "back in the case and out again: the bridge claims them")


async def s_fresh_from_case_beats_phone(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")  # the phone (last host) grabs them as they come out
    await wait(5)
    expect(connected(pods), "fresh from the case: claimed even though the phone grabbed them")


async def s_phone_keeps_them_when_worn_later(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="hand", R="hand")  # out of the case, the phone takes them
    await wait(1)
    expect(pods.host == "phone", "setup: the phone has them")
    await wait(20)  # well after the fresh-from-case window
    pods.put(L="ear", R="ear")
    await wait(6)
    expect(pods.host == "phone", "worn long after leaving the case while on the phone: leave them alone")


async def s_one_bud_on_phone_other_in_case(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear")  # R stays in the case
    await wait(5)
    expect(connected(pods), "one bud worn: connected")
    pods.phone_takes_them()  # you switch to the phone, still with one bud on
    await wait(1)
    pages = pods.pages
    await wait(25)
    expect(pods.host == "phone" and pods.pages == pages,
           f"one bud on the phone, the other in the open case: must not fight the phone ({pods.pages - pages} attempts)")
    pods.put(lid=False)
    await wait(25)
    expect(pods.host == "phone" and pods.pages == pages,
           f"one bud on the phone, the other in the case: must not fight the phone ({pods.pages - pages} attempts)")


async def s_single_bud(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear")
    await wait(1)
    pods.put(lid=False)  # R stays in the closed case
    await wait(6)
    expect(connected(pods), "only one bud used (other in the case): must connect")


async def s_out_of_range(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "connected")
    pods.walk_away()
    await wait(5)
    expect(not connected(pods), "out of range: link lost")
    pods.come_back()
    await wait(6)
    expect(connected(pods), "back in range, worn and free: reconnects")


async def s_out_of_range_phone_grabs(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.phone_lets_go()
    expect(connected(pods), "connected")
    pods.put(lid=False)
    pods.walk_away()  # the phone (in your pocket) grabs them
    await wait(20)
    pods.come_back()
    await wait(8)
    expect(pods.host == "phone", "back in range but on the phone: leave them alone (policy)")


async def s_bridge_restart_they_call_back(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "connected")
    await world.restart()
    pods._come_back()  # the AirPods call their last host (the bridge) back
    await wait(5)
    expect(connected(pods), "bridge restarted, the AirPods call back: connected again")


async def s_bridge_restart_phone_grabs(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(lid=False)
    expect(connected(pods), "connected")
    await world.restart(down_for=0.5)  # meanwhile the phone grabs them
    await wait(8)
    expect(connected(pods), "the bridge restarted (USB stuck, crash) while you had them on: it takes them back")


async def s_bridge_restart_after_phone(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(lid=False)
    pods.phone_takes_them()  # you chose the phone...
    await wait(3)
    await world.restart()  # ...and later the bridge restarts: it must not take them back
    await wait(10)
    expect(pods.host == "phone", "bridge restarted after you moved them to the phone: leave them alone")


async def s_page_fails_then_works(pods: AirPods, world: World) -> None:
    pods.in_range = False
    pods.put(lid=True, L="ear", R="ear")
    pods.in_range = True
    original = pods.page
    fails = {"n": 3}

    def flaky() -> bool:
        if fails["n"]:
            fails["n"] -= 1
            pods.pages += 1
            return False
        return original()

    pods.page = flaky
    await wait(25)
    expect(connected(pods), "the first pages fail: keeps trying and connects")
    expect(pods.pages <= 8, f"retries spaced out, not hammering ({pods.pages} pages)")


async def s_no_keys_yet(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(25)
    expect(connected(pods), "without the identity key yet: connects on the timer")


async def s_in_case_lid_open_calls_bridge(pods: AirPods, world: World) -> None:
    pods.last_host = "bridge"
    pods.put(lid=True)  # they call the bridge back from the open case: accepted
    await wait(3)
    expect(connected(pods), "the AirPods call the bridge: always accepted")
    pods.put(lid=False)
    await wait(3)
    expect(not connected(pods), "lid closed: disconnected")
    pages = pods.pages
    await wait(10)
    expect(pods.pages == pages, "closed case: no attempts")


async def s_collision(pods: AirPods, world: World) -> None:
    """They call the bridge just as it pages them: both attempts fail, then it must still connect."""
    original = pods.page
    collided = {"done": False}

    def colliding() -> bool:
        if not collided["done"]:
            collided["done"] = True
            pods.pages += 1
            pods.host = "bridge"  # their own call arrives meanwhile...
            pods.bridge_device.incoming()
            loop = asyncio.get_running_loop()
            loop.call_later(0.03, lambda: pods._drop_bridge(0x13))  # ...and dies with the collision
            raise ConnectionError("hci/DIFFERENT_TRANSACTION_COLLISION_ERROR [0x2A]")
        return original()

    pods.page = colliding
    pods.put(lid=True, L="ear", R="ear")
    await wait(15)
    expect(connected(pods), "after a connection collision: connects anyway")


async def s_they_hang_up_in_hand(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "connected")
    pods.put(L="hand", R="hand", lid=False)
    await wait(2)
    pods._drop_bridge(0x13)  # idle on the desk for a long time: they hang up (not worn)
    await wait(5)
    expect(not connected(pods), "they hung up")
    pods.put(L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "worn again (they left while not worn, free): reconnects")


async def s_restart_with_them_in_case(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(L="case", R="case", lid=False)
    await wait(3)
    await world.restart()
    pages = pods.pages
    await wait(15)
    expect(not connected(pods) and pods.pages == pages, "restarted with the AirPods in the closed case: no attempts")
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "taken out afterwards: connects")


async def s_old_resume_ignored(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="hand", R="hand")  # the phone has them, worn long after leaving the case
    await wait(20)
    pods.put(L="ear", R="ear", lid=False)
    (world.workdir / "bridge-state.json").write_text(
        json.dumps({"address": ADDRESS, "connected_at": time.time() - 10 * ab.RESUME_S}))
    await world.restart()
    await wait(10)
    expect(pods.host == "phone", "a resume note from long ago must not take them from the phone")


async def s_drop_during_setup(pods: AirPods, world: World) -> None:
    pods.drop_during_setup = 2
    pods.put(lid=True, L="ear", R="ear")
    await wait(15)
    expect(not world.task.done(), "the bridge must survive the link dropping during setup")
    expect(connected(pods), "the link dropped twice during setup: it retries and connects")


async def s_restart_then_drop_during_setup(pods: AirPods, world: World) -> None:
    """What happened on 22-12: restart while worn, the first reconnection dies during setup."""
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(lid=False)
    expect(connected(pods), "connected")
    pods.drop_during_setup = 1
    await world.restart(down_for=0.5)  # the phone grabs them meanwhile
    await wait(10)
    expect(connected(pods), "after a restart and a failed first reconnection: it takes them back")


async def s_ghost_link_after_crash(pods: AirPods, world: World) -> None:
    """The bridge dies; the AirPods keep advertising link=idle (a link to the dead bridge) for minutes."""
    pods.ghost_for = 150
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(lid=False)
    expect(connected(pods), "connected")
    await world.restart(down_for=4.0)  # down longer than RESUME_S would allow on its own
    await wait(45)  # past the 30 s resume window, ghost still there
    expect(connected(pods), "a leftover link to the dead bridge (idle) must not keep it away")


async def s_phone_playing_after_crash(pods: AirPods, world: World) -> None:
    """The bridge died a while ago and you started music on the phone: leave it alone."""
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(lid=False)
    await world.kill()  # the phone grabs them
    pods.phone_playing = True
    await asyncio.sleep(ab.RESUME_S + 0.5)  # restarts after the 30 s window
    await world.start()
    await wait(15)
    expect(pods.host == "phone", "music on the phone after the window: the bridge must not take them")


async def s_phone_idle_without_crash(pods: AirPods, world: World) -> None:
    """No crash: the phone holds them idle (silent background link). Policy: leave them alone."""
    pods.put(lid=True, L="hand", R="hand")
    await wait(20)
    pods.put(L="ear", R="ear")
    await wait(10)
    expect(pods.host == "phone", "phone holds them (idle), no recent crash: leave them alone (current policy)")


async def s_mic_on_demand(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(10)
    expect(connected(pods) and pods.mic_orders == [], f"no app records: the mic stays off ({pods.mic_orders})")
    pods.app_records = True
    await wait(3)
    expect(pods.mic_orders == ["on"], f"an app records: on, asked once ({pods.mic_orders})")
    pods.app_records = False
    await wait(2)
    pods.app_records = True  # e.g. the app reopens the mic between two calls
    await wait(8)
    expect(pods.mic_orders == ["on"], f"a short pause must not switch it off ({pods.mic_orders})")
    pods.app_records = False
    await wait(8)
    expect(pods.mic_orders == ["on", "off"], f"the app is done: off ({pods.mic_orders})")
    expect(pods.audio_restarts == 1, f"mic off: restart the sound, or a bud stays silent ({pods.audio_restarts})")
    pods.app_records = True
    await wait(3)
    expect(pods.mic_orders == ["on", "off", "on"], f"used again: on again ({pods.mic_orders})")


async def ask(world: World, request: str) -> str:
    """What the --claim / --mic command does: ask the bridge over localhost."""
    reader, writer = await asyncio.open_connection("127.0.0.1", ab.CLAIM_PORT)
    writer.write(f"{request}\n".encode())
    answer = (await reader.read()).decode().strip()
    writer.close()
    return answer


async def s_mic_commands(pods: AirPods, world: World) -> None:
    FakeAudio.playing = True  # the commands do not wait for a silence
    try:
        answer = await ask(world, "mic status")
        expect("only while" in answer and "not connected" in answer, f"auto by default ({answer})")
        pods.put(lid=True, L="ear", R="ear")
        await wait(10)
        expect(pods.mic_orders == [], "auto, no app: off")
        await ask(world, "mic on")
        await wait(10)
        expect(pods.mic_orders == ["on"], f"--mic on with no app: on and stays on ({pods.mic_orders})")
        expect("now on" in await ask(world, "mic status"), "status says on")
        pods.app_records = True
        await ask(world, "mic off")
        await wait(8)
        expect(pods.mic_orders == ["on", "off"], f"--mic off: off at once even if an app records ({pods.mic_orders})")
        expect(pods.audio_restarts == 1, "and the sound restarted")
        expect("an app is recording" in world.log.getvalue(), "the log says why the app hears nothing")
        await ask(world, "mic auto")
        await wait(3)
        expect(pods.mic_orders == ["on", "off", "on"], f"--mic auto with an app: on ({pods.mic_orders})")
        expect("unknown" in await ask(world, "mic loud"), "an unknown mode is refused")
        expect(world.bridge.mic_mode == "auto", "and changes nothing")
    finally:
        FakeAudio.playing = False


async def s_mic_off_waits_for_silence(pods: AirPods, world: World) -> None:
    FakeAudio.playing = True
    try:
        pods.app_records = True
        pods.put(lid=True, L="ear", R="ear")
        await wait(10)
        pods.app_records = False
        await wait(20)
        expect(pods.mic_orders == ["on"], f"music playing: do not cut it ({pods.mic_orders})")
        expect(pods.audio_restarts == 0, "music playing: no restart")
        pods.app_records = True
        await wait(3)
        FakeAudio.playing = False
        await wait(5)
        expect(pods.mic_orders == ["on"], f"used again when the silence comes: stays on ({pods.mic_orders})")
        pods.app_records = False
        await wait(8)
        expect(pods.mic_orders == ["on", "off"], f"silence: off ({pods.mic_orders})")
        expect(pods.audio_restarts == 1, "and the sound restarted")
    finally:
        FakeAudio.playing = False


async def s_mic_off_restart_fails(pods: AirPods, world: World) -> None:
    pods.restart_fails = 1
    pods.app_records = True
    pods.put(lid=True, L="ear", R="ear")
    await wait(10)
    pods.app_records = False
    await wait(20)
    expect(pods.restart_fails == 0, "the restart was tried")
    expect(connected(pods), "the sound could not restart: reconnected")


async def s_late_hand_over(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(10)
    pods.put(R="hand")
    await wait(3)
    pods.put(R="ear")
    await wait(3)
    expect(pods.audio_restarts == 0, f"the secondary out and in: no restart ({pods.audio_restarts})")
    pods.put(L="hand")
    await asyncio.sleep(ab.SWAP_WINDOW_S + 1)  # they can take 18 s to swap roles
    expect(pods.audio_restarts == 0, "not swapped yet: no restart")
    pods.primary = "R"
    world.bridge.stale_dropped += 2  # the hand-over jams the radio a little: not enough to restart by itself
    await asyncio.sleep(1.5)
    expect(pods.audio_restarts == 1, f"roles swapped: the sound restarts ({pods.audio_restarts})")
    pods.put(L="ear")
    await wait(5)
    expect(pods.audio_restarts == 1, "both worn again: no other restart")
    pods.put(R="hand")
    await wait(3)
    pods.primary = "L"
    world.bridge.stale_dropped += 28  # now a real jam at the same time
    await asyncio.sleep(1.5)
    expect(pods.audio_restarts == 2, f"hand-over and jam together: one restart, not two ({pods.audio_restarts})")


async def s_radio_jam(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(10)
    world.bridge.stale_dropped += 4
    await asyncio.sleep(1.5)  # JAM_CLEAR_S and polling, in real time
    expect(pods.audio_restarts == 0, f"a few packets lost: do not cut the sound ({pods.audio_restarts})")
    for _ in range(4):
        world.bridge.stale_dropped += 7
        await asyncio.sleep(0.05)
    await asyncio.sleep(1.5)
    expect(pods.audio_restarts == 1, f"a real jam: the sound restarts, once ({pods.audio_restarts})")
    world.bridge.stale_dropped += 28
    await asyncio.sleep(1.5)
    expect(pods.audio_restarts == 1 and connected(pods), "another jam right after: not cut again yet")


async def s_mic_stall_and_unknown(pods: AirPods, world: World) -> None:
    pods.app_records = None  # the system cannot say: keep the mic on rather than dead
    pods.mic_deaf = 2
    pods.put(lid=True, L="ear", R="ear")
    await wait(15)
    expect(pods.mic_orders == ["on"] * 3, f"no audio after asking: asks again, and stops once it flows ({pods.mic_orders})")


async def s_drop_while_setup_waits(pods: AirPods, world: World) -> None:
    """Bumble leaves some requests waiting forever if the link drops before the answer."""
    pods.setup_hangs = 1
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods) and not world.bridge.ready.is_set(), "setup: linked, waiting for an answer")
    pods._drop_bridge(0x08)
    await wait(8)
    expect(connected(pods) and world.bridge.ready.is_set(), "the link dropped while waiting: starts over and connects")
    pods._drop_bridge(0x08)
    pods.setup_hangs = 1
    await wait(8)
    world.bridge.stop.set()
    await wait(5)
    expect(world.task.done(), "asked to stop while waiting: stops")


async def s_drop_during_auth(pods: AirPods, world: World) -> None:
    pods.drop_during_auth = 2
    pods.put(lid=True, L="ear", R="ear")
    await wait(15)
    expect(not world.task.done(), "the bridge must survive the link dropping while it is encrypted")
    expect(connected(pods), "and connect afterwards")


async def s_microphone_does_not_open(pods: AirPods, world: World) -> None:
    FakeMic.fails = 3
    pods.put(lid=True, L="ear", R="ear")
    await wait(25)
    expect(connected(pods) and world.bridge.ready.is_set(), "the microphone opens at the 4th attempt: connected")
    expect(len(FakeAudio.open) == 2, f"nothing left open by the failed attempts ({len(FakeAudio.open)})")


async def s_close_fails(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    before = list(FakeAudio.open)
    FakeAudio.close_fails = True
    pods._drop_bridge(0x08)
    await wait(1)
    expect(not world.task.done(), "a virtual device that cannot be closed must not stop the bridge")
    expect(not any(device in FakeAudio.open for device in before), "and the other one is closed too")
    await wait(5)
    expect(connected(pods), "and it reconnects")


async def s_audio_dies(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pages, bridge = pods.pages, world.bridge
    speaker, mic = bridge.speaker, bridge.mic
    speaker.why = "loopback: format changed"
    await wait(3)
    expect(bridge.speaker is not speaker and bridge.mic is mic, "the speaker is opened again, only that one")
    FakeMic.fails = 1
    mic.why = "the decoder ended"
    await wait(5)
    expect(bridge.mic is mic and connected(pods), "the microphone cannot be opened yet: the music goes on")
    await wait(10)
    expect(bridge.mic is not mic, "and it is tried again")
    expect(len(FakeAudio.open) == 2, f"the old ones are closed ({len(FakeAudio.open)})")
    expect(connected(pods) and pods.pages == pages, "without dropping the link")


async def s_claim_while_connecting(pods: AirPods, world: World) -> None:
    original = pods.page

    def page() -> bool:  # the command comes while the bridge is already paging
        world.bridge.claim_until = time.monotonic() + ab.CLAIM_S
        world.bridge.wake.set()
        return original()

    pods.page = page
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    expect(connected(pods), "connected")
    pods.page = original
    pods.put(lid=False)
    pods.phone_takes_them()
    pages = pods.pages
    await wait(10)
    expect(pods.host == "phone" and pods.pages == pages, "you pick the phone later: an old --claim must not take them back")


async def s_call_back_after_phone(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.phone_takes_them()
    await wait(3)
    pods.phone_lets_go()
    pods.last_host = "bridge"
    pods._come_back()  # they come back to the PC by themselves, without going through the case
    await wait(5)
    expect(connected(pods), "they call the bridge: accepted")
    pods.walk_away()
    await wait(20)
    pods.come_back()
    await wait(6)
    expect(connected(pods), "out of range and back: reconnects, the phone no longer counts")


async def s_identity_key_changed(pods: AirPods, world: World) -> None:
    world.bridge.irk = bytes(16)  # the saved one is from before resetting the AirPods
    world.bridge.ours.clear()
    pods.put(lid=True, L="ear", R="ear")
    await wait(6)
    expect(not connected(pods), "setup: their adverts are not recognised")
    world.bridge.claim_until = time.monotonic() + ab.CLAIM_S  # connected by hand
    world.bridge.wake.set()
    await wait(5)
    expect(connected(pods), "connected on request")
    pods._drop_bridge(0x08)
    await wait(8)
    expect(connected(pods), "with the new key it recognises them again")


async def s_two_hand_overs(pods: AirPods, world: World) -> None:
    pods.restart_takes = 0.5
    pods.put(lid=True, L="ear", R="ear")
    await wait(10)
    pods.put(L="hand")
    await asyncio.sleep(0.15)
    pods.primary = "R"
    await asyncio.sleep(0.3)  # the sound is restarting...
    pods.put(L="ear")
    await asyncio.sleep(0.1)
    pods.put(R="hand")  # ...and you change buds again
    await asyncio.sleep(0.6)
    pods.primary = "L"
    await asyncio.sleep(1.2)
    expect(pods.audio_restarts == 2, f"two hand-overs: two restarts ({pods.audio_restarts})")


async def s_resume_note_survives_a_failure(pods: AirPods, world: World) -> None:
    pods.put(lid=True, L="ear", R="ear")
    await wait(5)
    pods.put(lid=False)
    page, pods.page = pods.page, lambda: False
    await world.restart(down_for=0.2)
    await wait(6)
    expect(pods.host == "phone" and "could not connect" in world.log.getvalue(), "setup: the first attempts fail")
    pods.page = page
    expect((world.workdir / "bridge-state.json").exists(), "a failed attempt keeps the note for the next restart")


SCENARIOS = [
    ("in the case, lid open, in the hand: no connection", s_case_lid_hand, {}),
    ("wear one bud, then the other", s_wear_one_then_other, {}),
    ("remove one, case one, case both, wear again", s_remove_one_case_one, {}),
    ("the phone takes them while worn", s_phone_takes_over, {"phone": True}),
    ("fresh from the case beats the phone", s_fresh_from_case_beats_phone, {"phone": True}),
    ("worn long after the phone took them", s_phone_keeps_them_when_worn_later, {"phone": True}),
    ("one bud on the phone, the other in the case", s_one_bud_on_phone_other_in_case, {"phone": True}),
    ("one bud on the phone, the other in the case (case bud advertises)", s_one_bud_on_phone_other_in_case, {"phone": True, "advertiser": "case"}),
    ("single bud, the other stays in the case", s_single_bud, {}),
    ("single bud (case bud advertises)", s_single_bud, {"advertiser": "case"}),
    ("out of range and back", s_out_of_range, {}),
    ("out of range, the phone grabs them", s_out_of_range_phone_grabs, {"phone": True}),
    ("bridge restart, the AirPods call back", s_bridge_restart_they_call_back, {}),
    ("bridge restart, the phone grabs them meanwhile", s_bridge_restart_phone_grabs, {"phone": True}),
    ("bridge restart after you moved to the phone", s_bridge_restart_after_phone, {"phone": True}),
    ("pages fail at first", s_page_fails_then_works, {}),
    ("no identity key yet", s_no_keys_yet, {"keys": False}),
    ("lid open, they call the bridge, lid closed", s_in_case_lid_open_calls_bridge, {}),
    ("connection collision", s_collision, {}),
    ("they hang up while in the hand, then worn", s_they_hang_up_in_hand, {}),
    ("bridge restart with them in the case", s_restart_with_them_in_case, {}),
    ("old resume note ignored", s_old_resume_ignored, {"phone": True}),
    ("link drops during setup", s_drop_during_setup, {}),
    ("restart, then the link drops during setup", s_restart_then_drop_during_setup, {"phone": True}),
    ("leftover (ghost) link after a crash", s_ghost_link_after_crash, {}),
    ("music on the phone after a crash", s_phone_playing_after_crash, {"phone": True}),
    ("phone idle, no crash", s_phone_idle_without_crash, {"phone": True}),
    ("microphone only while an app records", s_mic_on_demand, {}),
    ("microphone commands: on, off, auto", s_mic_commands, {}),
    ("microphone off waits for a silence", s_mic_off_waits_for_silence, {}),
    ("microphone off, the sound cannot restart", s_mic_off_restart_fails, {}),
    ("a bud takes over late", s_late_hand_over, {}),
    ("radio jam restarts the sound", s_radio_jam, {}),
    ("microphone stalls, or usage unknown", s_mic_stall_and_unknown, {}),
    ("link drops while the setup waits for an answer", s_drop_while_setup_waits, {}),
    ("link drops while it is encrypted", s_drop_during_auth, {}),
    ("the virtual microphone does not open", s_microphone_does_not_open, {}),
    ("a virtual device cannot be closed", s_close_fails, {}),
    ("the capture or the decoder dies", s_audio_dies, {}),
    ("--claim while already connecting, then the phone", s_claim_while_connecting, {"phone": True}),
    ("they come back from the phone, then out of range", s_call_back_after_phone, {}),
    ("the identity key changed", s_identity_key_changed, {}),
    ("two hand-overs in a row", s_two_hand_overs, {}),
    ("the resume note survives a failed attempt", s_resume_note_survives_a_failure, {"phone": True}),
]


async def run_parallel(names: list[str], jobs: int) -> int:
    """One process per scenario, up to jobs at a time (they mostly wait, so more than the cores is fine)."""
    slots = asyncio.Semaphore(jobs)

    async def one(name: str) -> bool:
        async with slots:
            child = await asyncio.create_subprocess_exec(
                sys.executable, __file__, f"={name}", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out = (await child.communicate())[0].decode(errors="replace")
        ok = child.returncode == 0
        print(f"ok   {name}" if ok else out.rsplit("\n\n", 1)[0].rstrip(), flush=True)
        return ok

    passed = await asyncio.gather(*(one(name) for name in names))
    print(f"\n{sum(passed)}/{len(passed)} scenarios ok")
    return 0 if all(passed) else 1


async def main() -> int:
    """sim_airpods.py [-j N] [words in the name, or =exact name]..."""
    only = sys.argv[1:]
    jobs = 1
    if only[:1] == ["-j"]:
        jobs, only = int(only[1]), only[2:]
    chosen = [s for s in SCENARIOS
              if not only or any(s[0] == o[1:] if o.startswith("=") else o.lower() in s[0].lower() for o in only)]
    if jobs > 1:
        return await run_parallel([s[0] for s in chosen], jobs)
    for name, body, opts in chosen:
        await scenario(name, body, **opts)
        ok, detail = results[-1][1], results[-1][2]
        print(f"{'ok  ' if ok else 'FAIL'} {name}", flush=True)
        if not ok and os.environ.get("SIM_VERBOSE"):
            print("     " + detail.replace("\n", "\n     "))
        elif not ok:
            print("     " + detail.splitlines()[0])
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} scenarios ok")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
