"""AirPods proof of concept on a dedicated USB Bluetooth adapter (TP-Link UB500), using Bumble.

Goal: prove that without the OS Bluetooth stack we can (1) pair and connect AirPods,
(2) open Apple's control channel (L2CAP PSM 0x1001) and read battery / ear state, and
(3) start the AirPods' high-quality microphone uplink (opcode 0x58, AAC-ELD) without HFP.

The protocol bytes come from Pods (github.com/superultrainc/pods, MIT), crates/proto.

Usage (from the project folder):
  .venv/bin/python airpods_spike.py scan
  .venv/bin/python airpods_spike.py pair <AA:BB:CC:DD:EE:FF>
  .venv/bin/python airpods_spike.py run  <AA:BB:CC:DD:EE:FF> [--mic SECONDS] [--play tone|FILE.wav] [--anc ...]
Then decode a microphone capture with:
  .venv/bin/python eld_decoder.py capture.eld capture.wav
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import pathlib
import struct
import time

from bumble import l2cap
from bumble.a2dp import A2DP_SBC_CODEC_TYPE, SbcMediaCodecInformation, make_audio_source_service_sdp_records
from bumble.avdtp import (
    AVDTP_AUDIO_MEDIA_TYPE,
    AVDTP_DELAY_REPORTING_SERVICE_CATEGORY,
    MediaCodecCapabilities,
    MediaPacketPump,
    find_avdtp_service_with_connection,
)
from bumble.avdtp import Protocol as AvdtpProtocol
from bumble.rtp import MediaPacket
from bumble.core import PhysicalTransport
from bumble.device import Device, DeviceConfiguration
from bumble.hci import Address
from bumble.keys import JsonKeyStore
from bumble.transport import open_transport

from sbc_encoder import SbcEncoder

HERE = pathlib.Path(__file__).resolve().parent
PAGE_TIMEOUT_S = 10
HANG_UP_S = 3  # to close a link that may already be gone
TRANSPORT = os.environ.get("SPIKE_TRANSPORT", "usb:2357:0604")  # TP-Link UB500
KEYS_FILE = HERE / "spike-keys.json"
os.environ.setdefault("BUMBLE_RTK_FIRMWARE_DIR", str(HERE / "firmware"))

# --- Apple Accessory Protocol (from Pods crates/proto/src/packets.rs, uplink.rs, noise.rs) ---
CONTROL_PSM = 0x1001
HEADER = bytes.fromhex("04000400")
HANDSHAKE = bytes.fromhex("00000400010002000000000000000000")
HANDSHAKE_ACK_PREFIX = bytes.fromhex("01000400")
SET_SPECIFIC_FEATURES = bytes.fromhex("040004004d00d70000000000 0000".replace(" ", ""))
FEATURES_ACK_PREFIX = bytes.fromhex("040004002b00")
REQUEST_NOTIFICATIONS = bytes.fromhex("040004000f00ffffffffff")
UPLINK_START = bytes.fromhex("04000400580000000900000182000000049600")
UPLINK_STOP = bytes.fromhex("040004005800000002000301")
ALLOW_OFF = bytes.fromhex("0400040009003401000000")
NOISE = {"off": 0x01, "anc": 0x02, "transparency": 0x03, "adaptive": 0x04}

OP_BATTERY, OP_EAR, OP_CONTROL, OP_UPLINK_STATE, OP_METADATA = 0x04, 0x06, 0x09, 0x0E, 0x1D
OP_UPLINK_SESSION, OP_UPLINK = 0x55, 0x58

BATTERY_KIND = {0x01: "headset", 0x02: "right", 0x04: "left", 0x08: "case"}
BATTERY_STATUS = {0x01: "charging", 0x02: "", 0x04: "disconnected"}
EAR_STATE = {0x00: "in ear", 0x01: "out of ear", 0x02: "in case"}

log = logging.getLogger("spike")


def _accept_flush_timeout() -> None:
    """AirPods ask for an L2CAP Flush Timeout (option 0x02, 30 ms) when the control channel opens.

    Bumble 0.0.236 rejects any option it does not implement, so the AirPods give up on the channel.
    Linux accepts it. Accepting it here just means not echoing it back (an omitted option is accepted).
    """
    original = l2cap.ClassicChannel.on_configure_request
    flush_timeout = 0x02

    def on_configure_request(self, request):
        options = l2cap.L2CAP_Control_Frame.decode_configuration_options(request.options)
        kept = [o for o in options if int(o[0]) != flush_timeout]
        if len(kept) != len(options):
            request.options = l2cap.L2CAP_Control_Frame.encode_configuration_options(kept)
        return original(self, request)

    l2cap.ClassicChannel.on_configure_request = on_configure_request


_accept_flush_timeout()


def ts() -> str:
    return time.strftime("%H:%M:%S")


async def open_device(hci_source, hci_sink, le: bool = False) -> Device:
    config = DeviceConfiguration()
    config.name = "Pods spike"
    config.address = Address("F0:F1:F2:F3:F4:F5")  # unused on BR/EDR; the controller's public address is used
    config.classic_enabled = True
    config.le_enabled = le
    config.class_of_device = 0x20010C  # computer / laptop, with the audio service bit
    device = Device.from_config_with_hci(config, hci_source, hci_sink)
    device.sdp_service_records = {0x00010001: make_audio_source_service_sdp_records(0x00010001)}
    device.keystore = JsonKeyStore(namespace=None, filename=str(KEYS_FILE))
    await device.power_on()
    print(f"[{ts()}] adapter ready: {device.public_address}")
    return device


async def cmd_scan(seconds: float) -> None:
    async with await open_transport(TRANSPORT) as (src, sink):
        device = await open_device(src, sink)
        seen: dict[str, str] = {}

        def on_inquiry_result(address, class_of_device, data, rssi):
            name = ""
            try:
                from bumble.core import AdvertisingData

                n = data.get(AdvertisingData.COMPLETE_LOCAL_NAME) or data.get(
                    AdvertisingData.SHORTENED_LOCAL_NAME
                )
                name = n.decode(errors="replace") if isinstance(n, bytes) else (n or "")
            except Exception:  # noqa: BLE001 - names are best effort
                pass
            key = str(address).replace("/P", "")
            if key not in seen or (name and not seen[key]):
                seen[key] = name
                print(f"  {key}  rssi={rssi:4}  cod=0x{class_of_device:06X}  {name}")

        device.on("inquiry_result", on_inquiry_result)
        print(f"[{ts()}] scanning for {seconds:.0f} s: open the AirPods case next to the PC")
        await device.start_discovery()
        await asyncio.sleep(seconds)
        await device.stop_discovery()
        if not seen:
            print("nothing found")


async def quietly(step, timeout: float) -> None:
    """Runs one step of hanging up. Whatever goes wrong with it (the link may already be gone) must not
    skip the next ones. Bumble also raises CancelledError when the link drops: only ours goes on."""
    try:
        await asyncio.wait_for(step, timeout)
    except Exception:  # noqa: BLE001
        pass
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise


async def connect(device: Device, address: str):
    print(f"[{ts()}] connecting to {address} ...")
    # Reachable AirPods answer a page in 1-2 s; meanwhile the bridge cannot take their own call
    conn = await device.connect(address, transport=PhysicalTransport.BR_EDR, timeout=PAGE_TIMEOUT_S)
    print(f"[{ts()}] ACL up, authenticating (pairs on first run) ...")
    try:
        await conn.authenticate()
        await conn.encrypt()
    except BaseException:  # the caller never gets conn, so nobody else could close the link
        await quietly(conn.disconnect(), HANG_UP_S)
        raise
    print(f"[{ts()}] link encrypted")
    return conn


async def cmd_pair(address: str) -> None:
    async with await open_transport(TRANSPORT) as (src, sink):
        device = await open_device(src, sink)
        conn = await connect(device, address)
        print(f"[{ts()}] paired; keys saved to {KEYS_FILE}")
        await conn.disconnect()


class Aap:
    """The AAP control channel: framing, handshake and report printing."""

    def __init__(self, channel: l2cap.ClassicChannel):
        self.channel = channel
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.uplink_running = asyncio.Event()
        self.capture = None
        self.units = 0
        self.sdus = 0
        self.last_audio = 0.0
        self.ear = (0xFF, 0xFF)  # last ear report: 00 in ear, 01 out, 02 in case
        channel.sink = self.on_sdu

    def send(self, pdu: bytes) -> None:
        self.channel.send_pdu(pdu)

    async def expect(self, prefix: bytes, timeout: float = 2.0) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no reply starting {prefix.hex()}")
            sdu = await asyncio.wait_for(self.queue.get(), left)
            if sdu.startswith(prefix):
                return sdu

    def on_sdu(self, sdu: bytes) -> None:
        sdu = bytes(sdu)
        if sdu.startswith(HEADER) and len(sdu) >= 6:
            op = struct.unpack_from("<H", sdu, 4)[0]
            if op == OP_UPLINK and len(sdu) >= 8 and sdu[6] == 0x01:
                self.on_audio(sdu)
                return
            self.report(op, sdu)
        self.queue.put_nowait(sdu)

    def report(self, op: int, sdu: bytes) -> None:
        if op == OP_BATTERY and len(sdu) >= 7:
            parts = []
            for i in range(sdu[6]):
                o = 7 + 5 * i
                if o + 5 > len(sdu):
                    break
                kind, _, level, status, _ = sdu[o : o + 5]
                lvl = f"{level}%" if level <= 100 else "?"
                parts.append(f"{BATTERY_KIND.get(kind, hex(kind))} {lvl} {BATTERY_STATUS.get(status, '')}".strip())
            print(f"[{ts()}] battery: " + ", ".join(parts))
        elif op == OP_EAR and len(sdu) >= 8:
            self.ear = (sdu[6], sdu[7])
            print(f"[{ts()}] ear: primary={EAR_STATE.get(sdu[6], 'gone')} secondary={EAR_STATE.get(sdu[7], 'gone')}")
        elif op == OP_METADATA:
            fields = sdu[11:].split(b"\x00")
            name, model = (fields + [b"", b""])[:2]
            print(f"[{ts()}] device: {name.decode(errors='replace')!r} model={model.decode(errors='replace')}")
        elif op == OP_CONTROL and len(sdu) >= 8:
            if sdu[6] == 0x0D:
                mode = {v: k for k, v in NOISE.items()}.get(sdu[7], hex(sdu[7]))
                print(f"[{ts()}] noise control: {mode}")
        elif op == OP_UPLINK_STATE and len(sdu) >= 13:
            running = sdu[-1] == 0x22
            print(f"[{ts()}] uplink state: {'running' if running else 'stopped'} (0x{sdu[-1]:02x})")
            if running:
                self.uplink_running.set()
        elif op == OP_UPLINK_SESSION and len(sdu) >= 10:
            running = sdu[9] == 0x32
            print(f"[{ts()}] uplink session: {'running' if running else 'stopped'} (0x{sdu[9]:02x})")
            if running:
                self.uplink_running.set()
        elif op == OP_UPLINK:
            print(f"[{ts()}] uplink control reply: {sdu.hex(' ')}")

    def on_audio(self, sdu: bytes) -> None:
        # 04 00 04 00 58 00 01 00 + 14 opaque bytes + units of <stamp u32 LE><len u8><data>
        self.sdus += 1
        self.last_audio = time.monotonic()
        self.uplink_running.set()
        o = 22
        while o + 5 <= len(sdu):
            n = sdu[o + 4]
            unit = sdu[o : o + 5 + n]
            if len(unit) < 5 + n:
                break
            if self.capture:
                self.capture.write(unit)
            self.units += 1
            o += 5 + n

    async def _request(self, pdu: bytes, reply: bytes, name: str, attempts: int) -> None:
        for attempt in range(1, attempts + 1):
            self.send(pdu)
            try:
                await self.expect(reply)
                return
            except TimeoutError:
                if attempt == attempts:
                    raise
                print(f"[{ts()}] AAP {name}: no answer yet, retrying ({attempt}/{attempts - 1})")

    async def handshake(self, attempts: int = 5) -> None:
        # Right after a previous session ends (e.g. the bridge restarted), the AirPods can take
        # tens of seconds before they answer. Hanging up and redialling seems to restart that wait,
        # so keep the link and resend each request instead (~2 s apart, ~10 s per step).
        await self._request(HANDSHAKE, HANDSHAKE_ACK_PREFIX, "handshake", attempts)
        print(f"[{ts()}] AAP handshake ok")
        await self._request(SET_SPECIFIC_FEATURES, FEATURES_ACK_PREFIX, "features", attempts)
        self.send(REQUEST_NOTIFICATIONS)
        print(f"[{ts()}] notifications requested")


def pcm_source(play: str, rate: int, seconds: float):
    """Yields 16-bit LE stereo PCM chunks at `rate`. 'tone' alternates a tone between ears each second."""
    import math
    import wave

    if play == "tone":
        total = int(rate * seconds)
        chunk = rate // 10
        for start in range(0, total, chunk):
            frames = bytearray()
            for i in range(start, min(start + chunk, total)):
                t = i / rate
                left_on = int(t) % 2 == 0
                v = int(2500 * math.sin(2 * math.pi * (440 if left_on else 660) * t))
                frames += struct.pack("<hh", v if left_on else 0, 0 if left_on else v)
            yield bytes(frames)
        return
    with wave.open(play, "rb") as w:
        if w.getsampwidth() != 2 or w.getframerate() != rate or w.getnchannels() not in (1, 2):
            raise SystemExit(f"{play}: need 16-bit PCM at {rate} Hz, mono or stereo")
        mono = w.getnchannels() == 1
        while True:
            data = w.readframes(rate // 10)
            if not data:
                return
            if mono:
                data = b"".join(data[i : i + 2] * 2 for i in range(0, len(data), 2))
            yield data


class PacedPump(MediaPacketPump):
    """Bumble's MediaPacketPump (each packet sent when its time comes), plus an optional skip():
    if it is true when a packet's time comes, that packet is dropped instead of queued behind a
    jammed radio. Its sequence number and time are used up all the same, so the AirPods see a
    lost packet and the stream stays on time. Deciding at send time keeps the pacing: a packet is
    never dropped before its time (dropping in the generator once ran it minutes ahead)."""

    def __init__(self, make_packets, skip=None) -> None:
        # make_packets() builds a fresh packet generator: a stopped stream can be started again
        # (A2DP suspend + start), and a generator cancelled by stop() cannot be resumed.
        super().__init__(None)
        self.make_packets = make_packets
        self.skip = skip

    async def start(self, rtp_channel) -> None:
        self.packets = self.make_packets()
        self.completed.clear()

        async def pump_packets():
            start_time = start_timestamp = None
            try:
                async for packet in self.packets:
                    if start_time is None:
                        start_time, start_timestamp = self.clock.now(), packet.timestamp_seconds
                    delay = start_time + (packet.timestamp_seconds - start_timestamp) - self.clock.now()
                    if delay > 0:
                        await self.clock.sleep(delay)
                    if self.skip is None or not self.skip():
                        rtp_channel.write(bytes(packet))
            except asyncio.CancelledError:
                pass
            finally:
                self.completed.set()

        self.pump_task = asyncio.create_task(pump_packets())


def sbc_packets(encoder: SbcEncoder, pcm_chunks, mtu: int):
    """Turns PCM into A2DP media packets (RTP header + SBC payload header + frames)."""

    async def generate():
        per_packet = max(1, min(15, (mtu - 12 - 1) // encoder.frame_length))
        pending = b""
        frames: list[bytes] = []
        seq = 0
        samples = 0
        for chunk in pcm_chunks:
            pending += chunk
            while len(pending) >= encoder.codesize:
                frames.append(encoder.encode_frame(pending[: encoder.codesize]))
                pending = pending[encoder.codesize :]
                if len(frames) == per_packet:
                    packet = MediaPacket(2, 0, 0, 0, seq, samples, 0, [], 96, bytes([len(frames)]) + b"".join(frames))
                    packet.timestamp_seconds = samples / encoder.rate
                    yield packet
                    seq = (seq + 1) & 0xFFFF
                    samples += per_packet * encoder.samples_per_frame
                    frames = []
            await asyncio.sleep(0)

    return generate()


async def start_a2dp(conn, play: str, seconds: float, pcm_factory=None, skip=None):
    """Opens AVDTP, picks the AirPods' SBC sink and starts streaming. Returns (stream, pump)."""
    version = await find_avdtp_service_with_connection(conn)
    if not version:
        raise RuntimeError("the AirPods offer no A2DP service")
    protocol = await AvdtpProtocol.connect(conn, version)
    endpoints = await protocol.discover_remote_endpoints()
    for ep in endpoints:
        codecs = [c for c in ep.capabilities if isinstance(c, MediaCodecCapabilities)]
        names = ", ".join(type(c.media_codec_information).__name__.replace("MediaCodecInformation", "") for c in codecs)
        print(f"[{ts()}] A2DP endpoint seid={ep.seid} {'sink' if ep.tsep == 1 else 'source'}: {names}")
    sink = protocol.find_remote_sink_by_codec(AVDTP_AUDIO_MEDIA_TYPE, A2DP_SBC_CODEC_TYPE)
    if sink is None:
        raise RuntimeError("no SBC sink on the AirPods")
    info = next(c.media_codec_information for c in sink.capabilities if isinstance(c, MediaCodecCapabilities))
    rate = 48000 if info.sampling_frequency & SbcMediaCodecInformation.SamplingFrequency.SF_48000 else 44100
    # 53 is the usual high-quality SBC setting; PODS_BITPOOL lowers it (less airtime, more margin)
    bitpool = min(int(os.environ.get("PODS_BITPOOL", "53")), info.maximum_bitpool_value)
    encoder = SbcEncoder(rate=rate, mode="joint", bitpool=bitpool)
    print(f"[{ts()}] SBC {rate} Hz joint stereo, bitpool {bitpool} ({encoder.bitrate / 1000:.0f} kbps)")
    caps = MediaCodecCapabilities(
        media_type=AVDTP_AUDIO_MEDIA_TYPE,
        media_codec_type=A2DP_SBC_CODEC_TYPE,
        media_codec_information=SbcMediaCodecInformation(
            sampling_frequency=SbcMediaCodecInformation.SamplingFrequency.from_int(rate),
            channel_mode=SbcMediaCodecInformation.ChannelMode.JOINT_STEREO,
            block_length=SbcMediaCodecInformation.BlockLength.BL_16,
            subbands=SbcMediaCodecInformation.Subbands.S_8,
            allocation_method=SbcMediaCodecInformation.AllocationMethod.LOUDNESS,
            minimum_bitpool_value=info.minimum_bitpool_value,
            maximum_bitpool_value=bitpool,
        ),
    )
    delay_reporting = any(
        c.service_category == AVDTP_DELAY_REPORTING_SERVICE_CATEGORY for c in sink.capabilities
    )
    def make_packets():
        chunks = pcm_factory(rate, encoder.codesize) if pcm_factory else pcm_source(play, rate, seconds)
        return sbc_packets(encoder, chunks, protocol.l2cap_channel.peer_mtu)

    pump = PacedPump(make_packets, skip)
    source = protocol.add_source(caps, pump, delay_reporting)
    stream = await protocol.create_stream(source, sink)
    await stream.start()
    print(f"[{ts()}] A2DP streaming ({play})")
    return stream, pump


async def cmd_run(address: str, mic_seconds: float, anc: str | None, listen: float, play: str | None = None) -> None:
    async with await open_transport(TRANSPORT) as (src, sink):
        device = await open_device(src, sink)
        conn = await connect(device, address)
        channel = await conn.create_l2cap_channel(spec=l2cap.ClassicChannelSpec(psm=CONTROL_PSM, mtu=2048))
        print(f"[{ts()}] control channel open (PSM 0x1001, peer MTU {channel.peer_mtu})")
        aap = Aap(channel)
        await aap.handshake()
        await asyncio.sleep(2.0)  # let the first burst of reports print

        if anc:
            if anc == "off":
                aap.send(ALLOW_OFF)
            aap.send(HEADER + bytes([0x09, 0x00, 0x0D, NOISE[anc], 0, 0, 0]))
            print(f"[{ts()}] asked for noise control: {anc}")
            await asyncio.sleep(1.0)

        stream = pump = None
        if play:
            seconds = max(mic_seconds, listen) + 3
            stream, pump = await start_a2dp(conn, play, seconds)
            await asyncio.sleep(2.0)

        if mic_seconds > 0:
            path = HERE / f"capture-{time.strftime('%Y%m%d-%H%M%S')}.eld"
            with open(path, "wb") as capture:
                aap.capture = capture
                print(f"[{ts()}] microphone START (wear at least one bud, and speak)")
                for attempt in range(3):
                    aap.uplink_running.clear()
                    aap.send(UPLINK_START)
                    try:
                        await asyncio.wait_for(aap.uplink_running.wait(), 1.5)
                        break
                    except TimeoutError:
                        print(f"[{ts()}] no answer to START (try {attempt + 1}/3)")
                else:
                    print("the AirPods did not start the microphone uplink")
                started = time.monotonic()
                while time.monotonic() - started < mic_seconds:
                    await asyncio.sleep(1.0)
                    stalled = aap.last_audio and time.monotonic() - aap.last_audio > 1.0
                    print(f"[{ts()}] audio: {aap.sdus} packets, {aap.units} units" + ("  (stalled)" if stalled else ""))
                aap.send(UPLINK_STOP)
                print(f"[{ts()}] microphone STOP")
                await asyncio.sleep(1.0)
                aap.capture = None
            print(f"[{ts()}] capture saved: {path}")
            print(f"   decode: python eld_decoder.py {path.name} {path.with_suffix('.wav').name}")
        elif listen > 0:
            await asyncio.sleep(listen)

        if stream is not None:
            await pump.stop()
            try:
                await asyncio.wait_for(stream.stop(), 2)
            except Exception as error:  # noqa: BLE001 - best effort on the way out
                print(f"[{ts()}] A2DP stop: {error!r}")
            print(f"[{ts()}] A2DP stopped")
        await conn.disconnect()
        print(f"[{ts()}] disconnected")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="store_true", help="Bumble debug logs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--seconds", type=float, default=15)
    p = sub.add_parser("pair")
    p.add_argument("address")
    p = sub.add_parser("run")
    p.add_argument("address")
    p.add_argument("--mic", type=float, default=0, help="record the microphone uplink for N seconds")
    p.add_argument("--anc", choices=list(NOISE))
    p.add_argument("--listen", type=float, default=10, help="seconds to print reports when not recording")
    p.add_argument("--play", help="stream stereo audio over A2DP: 'tone' or a 16-bit WAV at 48 kHz")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    if args.cmd == "scan":
        asyncio.run(cmd_scan(args.seconds))
    elif args.cmd == "pair":
        asyncio.run(cmd_pair(args.address))
    else:
        asyncio.run(cmd_run(args.address, args.mic, args.anc, args.listen, args.play))


if __name__ == "__main__":
    main()
