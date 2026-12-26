"""AirPods bridge daemon: AirPods on a dedicated USB adapter (UB500 + Bumble) <-> virtual audio devices.

What the system sees, for as long as the AirPods are connected:
  * a speaker    -> played to the AirPods over A2DP (stereo, SBC 48 kHz)
  * a microphone -> the AirPods' high-quality uplink mic (64 kHz, no HFP)
Linux (pw_backend): virtual PipeWire devices "AirPods (UB500)" and "AirPods (UB500) Micrófono".
Windows (win_backend): loopback of an unused output (S/PDIF) and VB-CABLE, made the
default devices while connected.

Connection policy (the bridge always claims the AirPods, without fighting other devices):
  * It watches the AirPods' BLE proximity adverts (identified with their identity key).
  * It connects when a bud is worn and the AirPods are free, or right after they leave the case.
  * If the AirPods leave the bridge for another device while worn (e.g. you pick them on the iPhone),
    it backs off until they have been back in the case.
  * If the link is lost (out of range), it reconnects as soon as they are worn and free again.

  * On request (--claim) it takes them now, even from another device.

Usage:
  .venv/bin/python airpods_bridge.py [AA:BB:CC:DD:EE:FF]          (Linux)
  .venv/Scripts/python airpods_bridge.py [AA:BB:CC:DD:EE:FF]      (Windows)
Without an address it uses the AirPods paired in spike-keys.json.

  .venv/bin/python airpods_bridge.py --claim
asks the running bridge to connect the AirPods now, even if they are on the iPhone.
  .venv/bin/python airpods_bridge.py --mic on|off|auto
keeps the AirPods' microphone on, off, or on only while an app records (auto, the default) until
the bridge restarts. --mic alone says how it is.
Stop with Ctrl+C (or SIGTERM on Linux).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
import traceback

from bumble import hci, l2cap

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
RETRY_S = 3  # minimum time between connection attempts (a failed page already takes seconds)
WORN_DEBOUNCE_S = 1.0  # a bud must stay out of the case and in an ear this long before we claim
NO_KEYS_RETRY_S = 10  # until we know the identity key we can only retry on a timer
HEALTH_TICK_S = 0.02  # event-loop stall probe
STALL_MS = 100  # log stalls longer than this
HEALTH_REPORT_S = 1.0  # how often buffer counters are checked (logged only when they change)
CLOCK_REPORT_S = 300  # how often the speaker clock correction is logged
STALE_BACKLOG = 16  # A2DP packets waiting beyond what the controller holds: drop new ones past this
JAM_DROPS = 15  # after a radio jam that lost at least this many packets, restart the audio stream...
JAM_CLEAR_S = 0.5  # ...once none has been lost for this long...
JAM_RETRY_S = 30  # ...at most this often
ADAPTER_CHECK_S = 2  # ask the adapter something this often...
ADAPTER_TIMEOUT_S = 2  # ...expecting an answer within this (it answers in milliseconds)...
ADAPTER_DEAD_S = 6  # ...and give up (exit, to be restarted) after this long without one
STARTUP_GRACE_S = 20  # opening takes < 1 s, but ~10 s when the Realtek firmware load retries its reset
RESUME_S = 30  # after an abrupt restart, take back the AirPods the bridge had this recently
RESUME_IDLE_S = 300  # ...and for this long, if they only show an idle link (likely the dead bridge's)
STATE_SAVE_S = 2  # while connected, note it this often (for the resume above)
AAP_SETTLE_S = 0.5  # after the AAP handshake, before opening A2DP
SWAP_WINDOW_S = 10  # both worn again this long after taking the primary out: the roles may have swapped
SWAP_SETTLE_S = 0.2  # then wait this long before restarting the audio stream
EAR_IN = 0x00
INCOMING_ENCRYPT_WAIT_S = 3  # when the AirPods call us, give them this long to encrypt the link themselves
COLLISION_ERRORS = (0x23, 0x2A)  # LMP error transaction collision / different transaction collision
CLAIM_PORT = int(os.environ.get("PODS_CLAIM_PORT", "47811"))  # --claim talks to the bridge here (localhost)
MIC_ALWAYS = os.environ.get("PODS_MIC_ALWAYS", "0") == "1"  # start in --mic on: on even if no app uses it
MIC_MODES = {"on": "always on", "off": "always off", "auto": "on only while an app records"}
MIC_POLL_S = 0.2  # how often to check whether an app is using the microphone
MIC_OFF_DELAY_S = 5  # turn it off this long after the last app lets go of it
MIC_OFF_SILENCE_S = 1.0  # ...and once nothing has played for this long (turning it off cuts the sound)
MIC_OFF_SETTLE_S = 0.5  # after turning it off, wait this long before restarting the audio stream
MIC_STALL_S = 1.5  # no mic audio for this long while wanted: ask for it again...
MIC_RESTART_S = 2.5  # ...at most this often
CLAIM_S = 30  # --claim keeps trying to connect for this long
SETUP_TIMEOUT_S = 40  # to have the sound running once linked (the AAP handshake alone may take ~20 s)
AUDIO_CHECK_S = 1  # look this often whether the virtual speaker and microphone still work...
AUDIO_REOPEN_S = 10  # ...and open one that stopped again at most this often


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
        self.stale_dropped = 0  # A2DP packets not sent because the radio was jammed
        self.adapter_ok_at: float | None = None  # last time the adapter answered
        self.state_file = spike.HERE / "bridge-state.json"
        self.resume_until = 0.0  # claim like fresh from the case until then
        self.resume_idle_until = 0.0  # claim from an idle link (no audio) until then
        self.claim_until = 0.0  # --claim: connect now, whatever the AirPods are doing, until then
        self.mic_mode = "on" if MIC_ALWAYS else "auto"  # --mic: on | off | auto
        self.mic_on = False
        self.audio_restart = asyncio.Lock()
        self.audio_restarted_at = 0.0
        self.ready = asyncio.Event()  # set while connected with audio running
        self.resume_window()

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
        if not state.any_in_ear:
            self.worn_since = None
            if state.this_pod_in_case:  # put away: this bud in the case and nothing worn
                self.last_in_case = now
                if not self.armed:
                    print(f"[{ts()}] back in the case: the bridge will claim them when you wear them")
                self.armed = True
            return
        # A bud is worn: this one, or the other one while this one sits in the case (one bud in
        # use). An advert from a bud in the case must not count as "back in the case" then:
        # that would re-arm and refresh the fresh-from-case window, fighting the phone.
        if self.worn_since is None:
            self.worn_since = now
        if self.connected or not self.armed or now - self.worn_since < WORN_DEBOUNCE_S:
            return
        fresh = now - self.last_in_case < FRESH_FROM_CASE_S or now < self.resume_until or self.claiming()
        if now < self.resume_idle_until and state.connection == proximity.LINK_IDLE:
            fresh = True  # probably still the link to the bridge that died, not a device using them
        if state.connected_somewhere and not fresh:
            return  # worn and in use by another device: leave them alone
        if now - self.last_attempt >= RETRY_S:
            self.wake.set()

    # ---- --claim: connect now, on request ---------------------------------------------------------
    def claiming(self) -> bool:
        return time.monotonic() < self.claim_until

    async def serve_claims(self) -> None:
        """Listens on localhost for --claim and --mic, and answers the command."""

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                request = (await asyncio.wait_for(reader.readline(), 5)).strip()
                if request.startswith(b"mic "):
                    reply = self.set_mic_mode(request[4:].decode(errors="replace"))
                elif request != b"claim":
                    return
                elif self.ready.is_set():
                    reply = "already connected to this PC"
                else:
                    print(f"[{ts()}] claim requested: connecting to the AirPods now")
                    self.claim_until = time.monotonic() + CLAIM_S
                    self.armed = True  # an explicit request overrides "they went to another device"
                    self.wake.set()
                    writer.write(f"connecting (up to {CLAIM_S} s)...\n".encode())
                    await writer.drain()
                    try:
                        await asyncio.wait_for(self.ready.wait(), CLAIM_S + 15)
                        reply = "connected to this PC"
                    except TimeoutError:
                        reply = "could not reach them: are they out of the case and nearby?"
                    self.claim_until = 0.0
                writer.write(f"{reply}\n".encode())
                await writer.drain()
            except (OSError, TimeoutError):
                pass
            finally:
                writer.close()

        try:
            server = await asyncio.start_server(handle, "127.0.0.1", CLAIM_PORT)
        except OSError as error:
            print(f"[{ts()}] --claim and --mic unavailable: cannot listen on port {CLAIM_PORT} ({error})")
            return
        async with server:
            await server.serve_forever()

    def set_mic_mode(self, mode: str) -> str:
        """--mic: how the microphone works from now on ("status": only ask). Returns the answer."""
        if mode in MIC_MODES:
            if mode != self.mic_mode:
                print(f"[{ts()}] microphone mode: {MIC_MODES[mode]}")
            self.mic_mode = mode  # run_mic_on_demand applies it
        elif mode != "status":
            return f"unknown microphone mode: {mode}"
        reply = f"microphone: {MIC_MODES[self.mic_mode]}"
        if not self.ready.is_set():
            return reply + " (the AirPods are not connected to this PC now)"
        if mode == "status":
            reply += f" (now {'on' if self.mic_on else 'off'})"
        return reply

    # ---- resume after the bridge itself died -----------------------------------------------------
    def resume_window(self) -> None:
        """If the previous bridge process had the AirPods until moments ago and died without a clean
        disconnect (stuck USB, crash), take them back as if fresh from the case, even if the phone
        grabbed them meanwhile: you never chose the phone.

        For longer, take them back too when their advert only shows an idle link (no music, no
        call): after the bridge dies they can keep believing for minutes that they are linked to
        it (seen on 22-12: link=idle for 2 min with nothing else connected).
        """
        try:  # kept, not deleted: if this process dies too before reconnecting, the next still resumes
            saved = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        age = time.time() - float(saved.get("connected_at", 0))
        if saved.get("address") != self.address or not 0 <= age < RESUME_IDLE_S:
            return
        now = time.monotonic()
        self.resume_idle_until = now + RESUME_IDLE_S - age
        if age < RESUME_S:
            self.resume_until = now + RESUME_S
        print(f"[{ts()}] the bridge had the AirPods {age:.0f} s ago: taking them back if you wear them")

    async def remember_connected(self) -> None:
        while True:
            try:
                self.state_file.write_text(json.dumps({"address": self.address, "connected_at": time.time()}))
            except OSError:
                pass
            await asyncio.sleep(STATE_SAVE_S)

    def forget_connected(self) -> None:
        try:
            self.state_file.unlink()
        except OSError:
            pass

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
                await self.secure_incoming(conn)
            else:
                self.connecting = True
                try:
                    conn = await spike.connect(device, self.address)  # hangs up by itself if it fails
                finally:
                    self.connecting = False
        except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - page timeout, refused, ...
            if self.shutting_down(error):
                raise
            print(f"[{ts()}] could not connect: {error}")
            if conn is not None:
                await spike.quietly(conn.disconnect(), spike.HANG_UP_S)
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

        async def set_up() -> None:
            nonlocal aap, stream, pump
            # Virtual devices live only while connected, like real Bluetooth headphones: when the
            # AirPods are elsewhere the system falls back to another output instead of going silent.
            # One at a time: if the microphone fails, the speaker is already ours to close.
            self.speaker = LivePcm(RATE)
            self.mic = LiveMic()
            channel = await conn.create_l2cap_channel(
                spec=l2cap.ClassicChannelSpec(psm=spike.CONTROL_PSM, mtu=2048)
            )
            aap = spike.Aap(channel)
            aap.capture = self.mic
            await aap.handshake()
            aap.send(proximity.REQUEST_PROXIMITY_KEYS)  # every time: resetting the AirPods may change them
            tasks.append(asyncio.create_task(self.drain_reports(aap)))
            await asyncio.sleep(AAP_SETTLE_S)
            stream, pump = await spike.start_a2dp(
                conn,
                "system audio",
                0,
                pcm_factory=lambda rate, size: self.speaker_chunks(size),
                skip=self.radio_jammed,
            )
            tasks.append(asyncio.create_task(self.run_mic_on_demand(aap, stream, conn)))
            tasks.append(asyncio.create_task(self.restart_audio_on_swap(aap, stream, conn)))
            tasks.append(asyncio.create_task(self.restart_audio_after_jam(stream, conn)))
            volume_sync = VolumeSync(self.speaker)
            tasks.append(asyncio.create_task(volume_sync.run(conn)))
            tasks.append(asyncio.create_task(self.watch_audio(aap, volume_sync)))
            tasks.append(asyncio.create_task(self.watch_health()))
            tasks.append(asyncio.create_task(self.remember_connected()))
            print(f"[{ts()}] bridge connected: speaker '{SINK_DESC}', microphone '{MIC_DESC}'")
            self.claim_until = 0.0
            self.armed = True  # they are here: whatever took them before is over
            self.ready.set()

        # Bumble leaves some requests (SDP, AVDTP) waiting forever if the link drops before the answer:
        # so the setup runs apart, and ends when the link does.
        setup = asyncio.create_task(set_up())
        waiters = [asyncio.create_task(gone.wait()), asyncio.create_task(self.stop.wait())]
        try:
            done, _ = await asyncio.wait([setup, *waiters], timeout=SETUP_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise TimeoutError(f"the sound was not running {SETUP_TIMEOUT_S} s after connecting")
            if setup in done:
                setup.result()  # raises what went wrong, if anything
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            elif gone.is_set():
                print(f"[{ts()}] the link dropped while setting up the sound")
        except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - keep the daemon alive
            # Bumble aborts pending requests with CancelledError when the link drops mid-setup
            # ("abort: disconnection event occurred"): a failed session, not our shutdown.
            if self.shutting_down(error):
                raise
            print(f"[{ts()}] session error: {error!r}")
            if not isinstance(error, asyncio.CancelledError):
                traceback.print_exc()
        finally:
            try:
                for t in (setup, *waiters, *tasks):
                    t.cancel()
                await asyncio.wait([setup])
                if not setup.cancelled():
                    setup.exception()  # seen: asyncio would complain about it otherwise
                if pump:
                    await spike.quietly(pump.stop(), 2)
                if not gone.is_set():
                    if aap:
                        try:
                            aap.send(spike.UPLINK_STOP)
                        except Exception:  # noqa: BLE001 - its channel may already be gone
                            pass
                    if stream:
                        await spike.quietly(stream.stop(), 2)
                    await spike.quietly(conn.disconnect(), spike.HANG_UP_S)
            finally:
                self.close_audio()
                self.connected = False
                self.ready.clear()
        return reason_box[0] if reason_box else None

    @staticmethod
    def shutting_down(error: BaseException) -> bool:
        """True if error is our own cancellation (Ctrl+C), not Bumble's CancelledError for a lost link."""
        return isinstance(error, asyncio.CancelledError) and asyncio.current_task().cancelling() > 0

    # ---- the virtual speaker and microphone -------------------------------------------------------
    def close_audio(self) -> None:
        devices = (self.speaker, self.mic)
        self.speaker = self.mic = None
        for device in devices:
            self.close_device(device)

    @staticmethod
    def close_device(device) -> None:
        if device:
            try:
                device.close()
            except Exception as error:  # noqa: BLE001 - e.g. the cable is gone: must not stop the bridge
                print(f"[{ts()}] could not close {type(device).__name__}: {error!r}")

    def speaker_chunks(self, size: int):
        """PCM of whatever self.speaker is now: watch_audio() may replace it while the stream runs."""
        speaker = chunks = None
        while True:
            if speaker is not self.speaker:
                speaker = self.speaker
                chunks = speaker.chunks(size) if speaker else None
            yield next(chunks) if chunks else bytes(size)

    async def watch_audio(self, aap: spike.Aap, volume_sync: VolumeSync) -> None:
        """The capture or the microphone can die while the link carries on (format changed, audio
        service restarted, decoder gone): only silence would flow. Opens that one again."""
        not_before = {"speaker": 0.0, "mic": 0.0}
        while True:
            await asyncio.sleep(AUDIO_CHECK_S)
            for name, make in (("speaker", lambda: LivePcm(RATE)), ("mic", lambda: LiveMic())):
                old = getattr(self, name)
                why = old.broken()
                now = time.monotonic()
                if not why or now < not_before[name]:
                    continue
                not_before[name] = now + AUDIO_REOPEN_S
                print(f"[{ts()}] the virtual {name} stopped ({why}): opening it again")
                self.close_device(old)  # the system goes back to the previous device meanwhile
                try:
                    new = make()
                except Exception as error:  # noqa: BLE001 - not there yet: old stays broken, so tried again
                    print(f"[{ts()}] could not open the virtual {name}: {error!r}; trying again in {AUDIO_REOPEN_S} s")
                    continue
                setattr(self, name, new)
                if name == "speaker":
                    volume_sync.use(new)
                else:
                    aap.capture = new
                print(f"[{ts()}] the virtual {name} works again")

    async def secure_incoming(self, conn) -> None:
        """The AirPods called us: they start authentication and encryption themselves. Starting it
        from our side at the same moment collides (DIFFERENT_TRANSACTION_COLLISION) and the
        connection was lost; so wait for theirs, and only then do it ourselves, retrying a
        collision once instead of dropping the link."""
        deadline = time.monotonic() + INCOMING_ENCRYPT_WAIT_S
        while not conn.is_encrypted and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if conn.is_encrypted:
            print(f"[{ts()}] link encrypted by the AirPods")
            return
        for attempt in (1, 2):
            try:
                if not conn.authenticated:
                    await conn.authenticate()
                if not conn.is_encrypted:
                    await conn.encrypt()
                print(f"[{ts()}] link encrypted")
                return
            except hci.HCI_Error as error:
                if attempt == 2 or error.error_code not in COLLISION_ERRORS:
                    raise
                print(f"[{ts()}] collided with the AirPods' own request: retrying")
                await asyncio.sleep(0.3)

    async def drain_reports(self, aap: spike.Aap) -> None:
        while True:
            sdu = await aap.queue.get()
            keys = proximity.parse_keys_reply(sdu)
            if keys and keys[0] != self.irk:
                self.irk = keys[0]
                self.ours.clear()  # sorted out with the previous key
                self.not_ours.clear()
                self.keys.save(self.address, *keys)
                print(f"[{ts()}] got the AirPods' proximity keys: automatic reconnection enabled")

    def radio_jammed(self) -> bool:
        """True when A2DP packets pile up (radio or USB not keeping up): new ones are dropped then.

        Sending them late only delays the audio and bursts later; dropping them lets the AirPods
        conceal the gap and keeps the audio on time once the link recovers.
        """
        queue = self.device.host.acl_packet_queue
        if queue is None or queue.pending <= queue.max_in_flight + STALE_BACKLOG:
            return False
        self.stale_dropped += 1
        return True

    async def watch_health(self) -> None:
        """Logs what makes the music cut out, with the time, to match against what you heard.

        A2DP packets leave just in time (Bumble's pump has no lead), so an event-loop stall
        starves the AirPods; so does a radio that cannot keep up (packets pile up in the queue).
        The speaker buffer pads with silence on underrun and skips audio on overrun.
        """
        queue = self.device.host.acl_packet_queue
        last = time.monotonic()
        next_report = last + HEALTH_REPORT_S
        before = devices = None
        peak = 0
        next_clock = last + CLOCK_REPORT_S
        while True:
            await asyncio.sleep(HEALTH_TICK_S)
            now = time.monotonic()
            late_ms = (now - last - HEALTH_TICK_S) * 1000
            last = now
            if late_ms > STALL_MS:
                print(f"[{ts()}] health: event loop stalled {late_ms:.0f} ms")
            if queue is not None:
                peak = max(peak, queue.pending)
            if now < next_report:
                continue
            next_report = now + HEALTH_REPORT_S
            if devices != (self.speaker, self.mic):  # opened again: their counters start from zero
                devices, before = (self.speaker, self.mic), None
            counts = (self.speaker.underruns, self.speaker.dropped_ms, self.mic.dropped, self.stale_dropped)
            if before is not None and counts != before:
                underruns, dropped_ms, mic_dropped, stale = (a - b for a, b in zip(counts, before))
                print(
                    f"[{ts()}] health: speaker underruns +{underruns}, speaker skipped +{dropped_ms} ms,"
                    f" mic units dropped +{mic_dropped}, late A2DP packets dropped +{stale}"
                )
            before = counts
            clock = getattr(self.speaker, "clock", None)  # Windows: drift correction (JitterBuffer)
            if clock is not None and now >= next_clock:
                next_clock = now + CLOCK_REPORT_S
                print(f"[{ts()}] health: speaker {clock()}")
            if queue is not None and peak > queue.max_in_flight:
                print(f"[{ts()}] health: Bluetooth backlog {peak} packets (controller holds {queue.max_in_flight})")
            peak = 0

    async def check_adapter(self) -> None:
        """Asks the adapter for its address every few seconds; watchdog() acts if it stops answering.

        A USB adapter can stall without the transport noticing (transfers that never complete):
        the bridge would wait forever, deaf and mute.
        """
        failing = False
        while True:
            try:
                await self.device.host.send_sync_command(
                    hci.HCI_Read_BD_ADDR_Command(), response_timeout=ADAPTER_TIMEOUT_S
                )
                self.adapter_ok_at = time.monotonic()
                if failing:
                    print(f"[{ts()}] the Bluetooth adapter answers again")
                failing = False
            except Exception as error:  # noqa: BLE001 - timeout, transport lost...
                if not failing:
                    print(f"[{ts()}] the Bluetooth adapter does not answer: {error!r}")
                failing = True
            await asyncio.sleep(ADAPTER_CHECK_S)

    def watchdog(self, done: threading.Event) -> None:
        """A thread, so it works even if the event loop hangs: exits the process if the adapter is
        stuck. The launcher (Windows) or systemd (Linux) starts the bridge again."""
        started = time.monotonic()
        while not done.wait(2):
            now = time.monotonic()
            ok_at = self.adapter_ok_at
            if ok_at is None:
                if now - started < STARTUP_GRACE_S:
                    continue
                why = f"no answer from the Bluetooth adapter {STARTUP_GRACE_S} s after starting"
            elif now - ok_at > ADAPTER_DEAD_S:
                why = f"the Bluetooth adapter has not answered for {now - ok_at:.0f} s (USB stuck?)"
            else:
                continue
            print(f"[{ts()}] {why}: exiting so the bridge restarts", flush=True)
            os._exit(3)  # a clean shutdown could hang on the stuck USB transfers

    async def restart_audio_on_swap(self, aap: spike.Aap, stream, conn) -> None:
        """Taking out the primary bud (the one linked to us) hands its role to the other one, and
        the bud left in the ear then stays silent although the link and the stream carry on
        (seen on 22-12: audio back only after reconnecting). Restart the stream (A2DP suspend +
        start) when that happens; if that fails, drop the link so the bridge reconnects."""
        swaps: asyncio.Queue[float] = asyncio.Queue()
        watcher = asyncio.create_task(self.watch_swaps(aap, swaps))  # apart: they can swap again meanwhile
        try:
            while True:
                seen_at = await swaps.get()
                await asyncio.sleep(SWAP_SETTLE_S)
                while not swaps.empty():  # this restart covers those too
                    swaps.get_nowait()
                print(f"[{ts()}] the other bud took over: restarting the audio stream")
                if not await self.restart_audio(stream, conn):
                    return
                print(f"[{ts()}] audio back {(time.monotonic() - seen_at) * 1000:.0f} ms after the hand-over")
        finally:
            watcher.cancel()

    async def watch_swaps(self, aap: spike.Aap, swaps: asyncio.Queue[float]) -> None:
        """Puts in swaps the time of each hand-over between the buds."""
        primary_out_at: float | None = None
        last = aap.ear
        while True:
            await asyncio.sleep(0.05)
            ear = aap.ear
            if ear == last:
                continue
            (was_p, was_s), (now_p, now_s) = last, ear
            last = ear
            now = time.monotonic()
            if was_p == EAR_IN and now_p != EAR_IN and was_s == EAR_IN:
                primary_out_at = now  # the primary left the ear while the other one is worn
            elif now_p == EAR_IN and primary_out_at is not None:
                # The primary worn and the secondary not, right after the opposite: the roles swapped, however
                # late (seen 18 s after taking the primary out). With both worn it cannot be told apart from
                # putting the same bud back in, so only soon after.
                swapped = now_s != EAR_IN or now - primary_out_at < SWAP_WINDOW_S
                primary_out_at = None
                if swapped:
                    swaps.put_nowait(now)

    async def restart_audio_after_jam(self, stream, conn) -> None:
        """After a radio jam the AirPods can stay silent although packets flow again (seen on 25-12:
        28 packets lost, then no sound until they went back in the case). Restart the stream then."""
        handled = last = self.stale_dropped
        changed = 0.0
        not_before = 0.0
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            if self.stale_dropped != last:
                last, changed = self.stale_dropped, now
            elif self.audio_restart.locked():
                continue
            elif self.audio_restarted_at >= changed:
                handled = last  # already restarted since (a bud hand-over jams the radio too)
            elif last != handled and now - changed >= JAM_CLEAR_S and now >= not_before:
                lost, handled = last - handled, last
                if lost < JAM_DROPS:
                    continue
                print(f"[{ts()}] the radio jammed ({lost} packets lost): restarting the audio stream")
                if not await self.restart_audio(stream, conn):
                    return
                not_before = time.monotonic() + JAM_RETRY_S

    async def restart_audio(self, stream, conn) -> bool:
        """A2DP suspend + start, so the AirPods share the sound between both buds again. If that
        fails, drops the link (the bridge reconnects) and returns False."""
        async with self.audio_restart:  # a bud hand-over and the mic going off can coincide
            began = time.monotonic()
            try:
                await asyncio.wait_for(stream.stop(), 3)
                await asyncio.wait_for(stream.start(), 3)
            except Exception as error:  # noqa: BLE001
                print(f"[{ts()}] could not restart the audio stream ({error!r}): reconnecting")
                await spike.quietly(conn.disconnect(), spike.HANG_UP_S)
                return False
            self.audio_restarted_at = time.monotonic()
            print(f"[{ts()}] audio stream restarted ({(time.monotonic() - began) * 1000:.0f} ms)")
            return True

    async def run_mic_on_demand(self, aap: spike.Aap, stream, conn) -> None:
        """Turns the AirPods' microphone on while an app records from ours, and off after that
        (battery, and nobody expects an open mic). While on, asks again if the audio stalls.

        Turning it off leaves the secondary bud silent (seen on 23-12 with either bud as the
        secondary; it came back on turning the mic on), so the audio stream is restarted then.
        That cuts the sound for ~0.4 s, so it waits for a silence (a pause, the gap between songs).

        --mic on / off overrides all this, without waiting."""
        on = self.mic_on = False
        missed = False  # an app records but the user keeps the microphone off
        last_used = float("-inf")
        started = 0.0
        heard = True  # audio arrived since the last switch-on
        waiting = False  # nobody uses it, but something is playing
        while True:
            used = await asyncio.to_thread(backend.mic_in_use)
            mode = self.mic_mode
            now = time.monotonic()
            if used is None or used:  # None: cannot tell, so better on than a dead microphone
                last_used = now
            wanted = now - last_used < MIC_OFF_DELAY_S
            if mode != "auto":
                wanted, waiting = mode == "on", False
            elif on and not wanted and self.speaker.silent_for() < MIC_OFF_SILENCE_S:
                if not waiting:
                    print(f"[{ts()}] microphone not used any more: off at the next silence")
                wanted = waiting = True
            else:
                waiting = False
            if mode == "off" and used and not missed:
                print(f"[{ts()}] an app is recording, but the microphone is off: turn it on with --mic on or auto")
            missed = mode == "off" and bool(used)
            if wanted and not on:
                why = " (--mic on)" if mode == "on" else "" if used else " (cannot tell whether an app uses it)"
                print(f"[{ts()}] microphone on{why}")
                on, heard, started = True, False, now
                self.mic_on = True
                aap.send(spike.UPLINK_START)
            elif on and not wanted:
                print(f"[{ts()}] microphone off: " + ("--mic off" if mode == "off" else "no app is using it"))
                on = self.mic_on = False
                aap.send(spike.UPLINK_STOP)
                await asyncio.sleep(MIC_OFF_SETTLE_S)
                if not await self.restart_audio(stream, conn):
                    return
            elif on:
                if not heard and aap.last_audio > started:
                    heard = True
                    print(f"[{ts()}] microphone: first audio after {(aap.last_audio - started) * 1000:.0f} ms")
                if now - max(aap.last_audio, started) > MIC_STALL_S and now - started > MIC_RESTART_S:
                    started = now
                    aap.send(spike.UPLINK_START)
            await asyncio.sleep(MIC_POLL_S)

    # ---- main loop ------------------------------------------------------------------------------------
    async def run(self) -> None:
        async with await spike.open_transport(spike.TRANSPORT) as (src, sink):
            self.device = await spike.open_device(src, sink, le=True)
            self.device.sdp_service_records.update(volume.sdp_records(0x00010002))
            self.device.on("advertisement", self.on_advertisement)
            self.device.on("connection", self.on_connection)
            adapter_check = asyncio.create_task(self.check_adapter())
            claims = asyncio.create_task(self.serve_claims())
            if self.irk is None:
                print(f"[{ts()}] no proximity keys yet: will connect on a timer until the AirPods hand them over")
                self.wake.set()  # try once at start
            else:
                print(f"[{ts()}] watching for the AirPods: they connect when you wear them")
            while not self.stop.is_set():
                await self.device.start_scanning(active=False, filter_duplicates=False)
                timeout = NO_KEYS_RETRY_S if self.irk is None else None
                if self.claiming():  # keep paging until they answer or the claim runs out
                    timeout = max(0.0, self.last_attempt + RETRY_S - time.monotonic())
                waiters = [asyncio.create_task(self.wake.wait()), asyncio.create_task(self.stop.wait())]
                await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                for w in waiters:
                    w.cancel()
                if self.stop.is_set():
                    break
                self.wake.clear()
                reason = await self.session()
                if self.incoming is None:
                    self.wake.clear()  # e.g. --claim while already connecting: served, must not page again now
                # 0x00: the adapter went away under us (USB), not the AirPods. None: never connected
                if reason:
                    self.forget_connected()  # an orderly end: nothing to resume after a restart
                if reason is None:
                    continue
                if reason == HCI_REMOTE_USER_TERMINATED and self.worn_at_disconnect:
                    # They left us while worn: another device took them. Back off until the case.
                    self.armed = False
                    print(f"[{ts()}] AirPods went to another device: waiting until they are back in the case")
                else:
                    print(f"[{ts()}] AirPods disconnected (reason 0x{reason:02x}): will reconnect when worn")
            adapter_check.cancel()
            claims.cancel()
            await self.device.stop_scanning()

    def close(self) -> None:
        self.close_audio()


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


async def restore_left_defaults(bridge: Bridge) -> None:
    """Windows: if the previous bridge died connected, the default audio devices are still ours and
    nobody hears them. Put the others back, unless the AirPods return soon (then session() needs them)."""
    await asyncio.sleep(max(0.0, bridge.resume_until - time.monotonic()))
    if bridge.speaker is None:
        backend.DefaultSwitch.restore_left()


async def main_async(address: str | None = None) -> None:
    address = address or paired_address()
    if sys.platform == "win32":
        backend.check()
    else:
        for tool in ("pw-record", "pw-cat"):
            if not shutil.which(tool):
                raise SystemExit(f"{tool} not found (PipeWire tools)")
    bridge = Bridge(address)
    loop = asyncio.get_running_loop()
    if sys.platform != "win32":  # Windows has no loop signal handlers: Ctrl+C cancels asyncio.run
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, bridge.stop.set)
    print(f"[{ts()}] bridge started")
    done = threading.Event()
    threading.Thread(target=bridge.watchdog, args=(done,), daemon=True).start()
    leftovers = asyncio.create_task(restore_left_defaults(bridge)) if sys.platform == "win32" else None
    try:
        await bridge.run()
    finally:
        if leftovers:
            leftovers.cancel()
        done.set()
        bridge.close()
        print(f"[{ts()}] bye")


async def ask_bridge(request: str) -> int:
    """--claim, --mic: sends the request to the running bridge and prints what it answers."""
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", CLAIM_PORT)
    except OSError:
        print("the bridge is not running (or is restarting): try again in a few seconds")
        return 2
    writer.write(f"{request}\n".encode())
    await writer.drain()
    last = ""
    try:
        while line := (await asyncio.wait_for(reader.readline(), CLAIM_S + 30)).decode().strip():
            print(line)
            last = line
    except (OSError, TimeoutError):
        print("no answer from the bridge")
        return 1
    finally:
        writer.close()
    return 0 if last.startswith(("connected", "already connected", "microphone:")) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("address", nargs="?", help="AirPods address (default: the paired one in spike-keys.json)")
    parser.add_argument("--claim", action="store_true", help="ask the running bridge to connect the AirPods now")
    parser.add_argument("--mic", nargs="?", const="status", choices=[*MIC_MODES, "status"],
                        help="the running bridge's microphone: always on, always off, or only while an app records")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.claim:
        raise SystemExit(asyncio.run(ask_bridge("claim")))
    if args.mic:
        raise SystemExit(asyncio.run(ask_bridge(f"mic {args.mic}")))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    if sys.platform == "win32":
        backend.raise_priority()
    try:
        asyncio.run(main_async(args.address))
    except KeyboardInterrupt:  # Windows: Ctrl+C
        pass


if __name__ == "__main__":
    main()
