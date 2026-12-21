"""AirPods bridge daemon: AirPods on a dedicated USB adapter (UB500 + Bumble) <-> virtual audio devices.

What the system sees, for as long as the AirPods are connected:
  * a speaker    -> played to the AirPods over A2DP (stereo, SBC 48 kHz)
  * a microphone -> the AirPods' high-quality uplink mic (64 kHz, no HFP)
Linux (pw_backend): virtual PipeWire devices "AirPods (UB500)" and "AirPods (UB500) Micrófono".
Windows (win_backend): two virtual audio cables, made the default devices while connected.

Connection policy (the bridge always claims the AirPods, without fighting other devices):
  * It watches the AirPods' BLE proximity adverts (identified with their identity key).
  * It connects when a bud is worn and the AirPods are free, or right after they leave the case.
  * If the AirPods leave the bridge for another device while worn (e.g. you pick them on the iPhone),
    it backs off until they have been back in the case.
  * If the link is lost (out of range), it reconnects as soon as they are worn and free again.

Usage:
  .venv/bin/python airpods_bridge.py [AA:BB:CC:DD:EE:FF]          (Linux)
  .venv/Scripts/python airpods_bridge.py [AA:BB:CC:DD:EE:FF]      (Windows)
Without an address it uses the AirPods paired in spike-keys.json.
Stop with Ctrl+C (or SIGTERM on Linux).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import signal
import sys
import time
import traceback

from bumble import l2cap

import airpods_spike as spike
import proximity
if sys.platform == "win32":
    import win_backend as backend
    from win_backend import MIC_DESC, SINK_DESC, LiveMic, LivePcm
else:
    import pw_backend as backend
    from pw_backend import MIC_DESC, SINK_DESC, LiveMic, LivePcm
import volume
from volume import VolumeSync

ts = spike.ts
RATE = 48000

HCI_CONNECTION_TIMEOUT = 0x08  # link lost (out of range)
HCI_REMOTE_USER_TERMINATED = 0x13  # the AirPods left (case, or another device took them)
FRESH_FROM_CASE_S = 15  # after leaving the case, claim even if another device is grabbing them
RETRY_S = 5  # minimum time between connection attempts
WORN_DEBOUNCE_S = 2.0  # a bud must stay out of the case and in an ear this long before we claim
NO_KEYS_RETRY_S = 10  # until we know the identity key we can only retry on a timer


def apple_proximity(data_bytes: bytes) -> bytes | None:
    """Returns the Apple manufacturer payload (after the company id) from raw advertising data."""
    i = 0
    while i + 1 < len(data_bytes):
        length = data_bytes[i]
        if length == 0 or i + 1 + length > len(data_bytes):
            return None
        ad_type, value = data_bytes[i + 1], data_bytes[i + 2 : i + 1 + length]
        if ad_type == 0xFF and len(value) > 2 and value[0] | value[1] << 8 == proximity.APPLE_COMPANY_ID:
            return value[2:]
        i += 1 + length
    return None


class Bridge:
    def __init__(self, address: str) -> None:
        self.address = address.upper()
        self.keys = proximity.KeyFile(spike.HERE / "airpods-keys.json")
        self.irk = self.keys.load(self.address)
        self.stop = asyncio.Event()
        self.wake = asyncio.Event()  # set when the policy wants a connection attempt
        self.connected = False
        self.armed = True  # may claim the AirPods (cleared when they leave us for another device)
        self.last_in_case = 0.0
        self.last_attempt = 0.0
        self.ours: set[str] = set()
        self.not_ours: set[str] = set()
        self.last_state = ""
        self.worn_at_disconnect = False
        self.worn_since: float | None = None  # debounce: worn continuously since
        self.incoming = None  # a connection the AirPods opened to us
        self.connecting = False
        self.speaker: LivePcm | None = None
        self.mic: LiveMic | None = None
        self.device = None

    # ---- BLE proximity -> policy ---------------------------------------------------------------
    def on_advertisement(self, adv) -> None:
        if self.irk is None:
            return
        payload = apple_proximity(adv.data_bytes)
        if payload is None:
            return
        state = proximity.parse(payload)
        if state is None:
            return
        addr = str(adv.address).split("/")[0]
        if addr not in self.ours:
            if addr in self.not_ours:
                return
            if not proximity.resolves(addr, self.irk):
                if len(self.not_ours) > 500:
                    self.not_ours.clear()
                self.not_ours.add(addr)
                return
            self.ours.add(addr)
        self.on_state(state)

    def on_state(self, state: proximity.Advert) -> None:
        now = time.monotonic()
        text = state.describe()
        if text != self.last_state:
            self.last_state = text
            print(f"[{ts()}] AirPods: {text}")
        if state.this_pod_in_case:
            self.last_in_case = now
            if not self.armed:
                print(f"[{ts()}] back in the case: the bridge will claim them when you wear them")
            self.armed = True
            if not state.any_in_ear:  # this bud is in the case and the other is not worn
                self.worn_since = None
            return
        if not state.any_in_ear:
            self.worn_since = None
            return
        if self.worn_since is None:
            self.worn_since = now
        if self.connected or not self.armed or now - self.worn_since < WORN_DEBOUNCE_S:
            return
        fresh = now - self.last_in_case < FRESH_FROM_CASE_S
        if state.connected_somewhere and not fresh:
            return  # worn and in use by another device: leave them alone
        if now - self.last_attempt >= RETRY_S:
            self.wake.set()

    def on_connection(self, conn) -> None:
        """The AirPods reconnect on their own to the last host they used: take that connection."""
        peer = str(conn.peer_address).split("/")[0].upper()
        if peer != self.address or self.connected or self.connecting:
            return  # not ours, or it is the connection we are making ourselves
        print(f"[{ts()}] the AirPods connected to the bridge")
        self.incoming = conn
        self.wake.set()

    # ---- one connection ---------------------------------------------------------------------------
    async def session(self) -> int | None:
        """Connects and runs until the AirPods disconnect or we stop. Returns the disconnect reason."""
        device = self.device
        self.last_attempt = time.monotonic()
        await device.stop_scanning()
        conn, self.incoming = self.incoming, None
        try:
            if conn is not None:
                await conn.authenticate()
                await conn.encrypt()
            else:
                self.connecting = True
                try:
                    conn = await spike.connect(device, self.address)
                finally:
                    self.connecting = False
        except Exception as error:  # noqa: BLE001 - page timeout, refused, ...
            print(f"[{ts()}] could not connect: {error}")
            if conn is not None:
                try:
                    await asyncio.wait_for(conn.disconnect(), 3)
                except Exception:  # noqa: BLE001
                    pass
            return None
        self.connected = True
        self.worn_at_disconnect = False
        gone = asyncio.Event()
        reason_box: list[int] = []

        def on_disconnection(reason):
            reason_box.append(int(reason))
            self.worn_at_disconnect = bool(aap and 0x00 in aap.ear)
            gone.set()

        conn.on("disconnection", on_disconnection)
        tasks: list[asyncio.Task] = []
        stream = pump = None
        aap = None
        try:
            # Virtual devices live only while connected, like real Bluetooth headphones: when the
            # AirPods are elsewhere the system falls back to another output instead of going silent.
            self.speaker, self.mic = LivePcm(RATE), LiveMic()
            channel = await conn.create_l2cap_channel(
                spec=l2cap.ClassicChannelSpec(psm=spike.CONTROL_PSM, mtu=2048)
            )
            aap = spike.Aap(channel)
            aap.capture = self.mic
            await aap.handshake()
            if self.irk is None:
                aap.send(proximity.REQUEST_PROXIMITY_KEYS)
            tasks.append(asyncio.create_task(self.drain_reports(aap)))
            await asyncio.sleep(0.5)
            stream, pump = await spike.start_a2dp(
                conn, "system audio", 0, pcm_factory=lambda rate, size: self.speaker.chunks(size)
            )
            tasks.append(asyncio.create_task(self.keep_mic_running(aap)))
            tasks.append(asyncio.create_task(VolumeSync(self.speaker).run(conn)))
            print(f"[{ts()}] bridge connected: speaker '{SINK_DESC}', microphone '{MIC_DESC}'")
            waiters = [asyncio.create_task(gone.wait()), asyncio.create_task(self.stop.wait())]
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            for w in waiters:
                w.cancel()
        except Exception as error:  # noqa: BLE001 - keep the daemon alive
            print(f"[{ts()}] session error: {error!r}")
            traceback.print_exc()
        finally:
            for t in tasks:
                t.cancel()
            if pump:
                try:
                    await pump.stop()
                except Exception:  # noqa: BLE001
                    pass
            if not gone.is_set():
                try:
                    if aap:
                        aap.send(spike.UPLINK_STOP)
                    if stream:
                        await asyncio.wait_for(stream.stop(), 2)
                    await asyncio.wait_for(conn.disconnect(), 3)
                except Exception:  # noqa: BLE001 - the link may already be gone
                    pass
            for obj in (self.speaker, self.mic):
                if obj:
                    obj.close()
            self.speaker = self.mic = None
            self.connected = False
        return reason_box[0] if reason_box else None

    async def drain_reports(self, aap: spike.Aap) -> None:
        while True:
            sdu = await aap.queue.get()
            keys = proximity.parse_keys_reply(sdu)
            if keys:
                self.irk = keys[0]
                self.keys.save(self.address, *keys)
                print(f"[{ts()}] got the AirPods' proximity keys: automatic reconnection enabled")

    async def keep_mic_running(self, aap: spike.Aap) -> None:
        # START the uplink, and START again if audio stalls while a bud is worn (Pods does the same).
        while True:
            if not aap.last_audio or time.monotonic() - aap.last_audio > 1.5:
                aap.uplink_running.clear()
                aap.send(spike.UPLINK_START)
                try:
                    await asyncio.wait_for(aap.uplink_running.wait(), 1.5)
                except TimeoutError:
                    pass
                await asyncio.sleep(1.0)
            await asyncio.sleep(0.5)

    # ---- main loop ------------------------------------------------------------------------------------
    async def run(self) -> None:
        async with await spike.open_transport(spike.TRANSPORT) as (src, sink):
            self.device = await spike.open_device(src, sink, le=True)
            self.device.sdp_service_records.update(volume.sdp_records(0x00010002))
            self.device.on("advertisement", self.on_advertisement)
            self.device.on("connection", self.on_connection)
            if self.irk is None:
                print(f"[{ts()}] no proximity keys yet: will connect on a timer until the AirPods hand them over")
                self.wake.set()  # try once at start
            else:
                print(f"[{ts()}] watching for the AirPods: they connect when you wear them")
            while not self.stop.is_set():
                await self.device.start_scanning(active=False, filter_duplicates=False)
                timeout = NO_KEYS_RETRY_S if self.irk is None else None
                waiters = [asyncio.create_task(self.wake.wait()), asyncio.create_task(self.stop.wait())]
                await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                for w in waiters:
                    w.cancel()
                if self.stop.is_set():
                    break
                self.wake.clear()
                reason = await self.session()
                if reason is None:
                    continue
                if reason == HCI_REMOTE_USER_TERMINATED and self.worn_at_disconnect:
                    # They left us while worn: another device took them. Back off until the case.
                    self.armed = False
                    print(f"[{ts()}] AirPods went to another device: waiting until they are back in the case")
                else:
                    print(f"[{ts()}] AirPods disconnected (reason 0x{reason:02x}): will reconnect when worn")
            await self.device.stop_scanning()

    def close(self) -> None:
        for obj in (self.speaker, self.mic):
            if obj:
                obj.close()


def paired_address() -> str:
    """The AirPods' address from the pairing file (spike-keys.json), so no config has to name it."""
    import json

    try:
        namespaces = json.loads((spike.HERE / "spike-keys.json").read_text())
    except (OSError, ValueError):
        raise SystemExit("no pairing yet: pair first with  airpods_spike.py pair <AA:BB:CC:DD:EE:FF>")
    addresses = sorted({key.split("/")[0].upper() for ns in namespaces.values() for key in ns})
    if len(addresses) != 1:
        raise SystemExit(f"spike-keys.json holds {len(addresses)} devices: pass the AirPods' address")
    return addresses[0]


async def main_async(address: str | None = None) -> None:
    address = address or paired_address()
    if sys.platform == "win32":
        backend.check()
    else:
        for tool in ("pw-record", "pw-cat"):
            if not shutil.which(tool):
                raise SystemExit(f"{tool} not found (PipeWire tools)")
        if not backend.ELD2PCM.exists():
            raise SystemExit("build the decoder first: cargo build --release --manifest-path tools/eld2wav/Cargo.toml")
    bridge = Bridge(address)
    loop = asyncio.get_running_loop()
    if sys.platform != "win32":  # Windows has no loop signal handlers: Ctrl+C cancels asyncio.run
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, bridge.stop.set)
    print(f"[{ts()}] bridge started")
    try:
        await bridge.run()
    finally:
        bridge.close()
        print(f"[{ts()}] bye")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("address", nargs="?", help="AirPods address (default: the paired one in spike-keys.json)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    try:
        asyncio.run(main_async(args.address))
    except KeyboardInterrupt:  # Windows: Ctrl+C
        pass


if __name__ == "__main__":
    main()
