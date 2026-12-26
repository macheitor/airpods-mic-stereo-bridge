"""Linux audio backend: virtual PipeWire devices for the bridge.

  * LivePcm: a virtual speaker (pw-record acting as an Audio/Sink) feeding the A2DP encoder.
  * LiveMic: a virtual microphone (pw-cat acting as an Audio/Source) fed by the AirPods uplink.

A Windows backend would offer the same two classes on top of VB-CABLE devices.
"""

from __future__ import annotations

import functools
import pathlib
import queue
import subprocess
import sys
import threading
import time

import numpy as np

from limiter import Compensator

SINK_NAME = "airpods_ub500"
SINK_DESC = "AirPods (UB500)"
MIC_NAME = "airpods_ub500_mic"
MIC_DESC = "AirPods (UB500) Micrófono"
ELD_DECODER = pathlib.Path(__file__).resolve().parent / "eld_decoder.py"


# ---- media keys (the AirPods' stem presses, via AVRCP) -------------------------------------------
# Sent to the media player over MPRIS (D-Bus), which every Linux player and desktop speaks: Spotify,
# browsers, VLC... jeepney is pure Python (pip), so nothing has to be installed on the system.
MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"
MPRIS_METHOD = {"play_pause": "PlayPause", "next": "Next", "previous": "Previous", "stop": "Stop"}
_mpris_lock = threading.Lock()
_mpris_conn = None
_last_player: str | None = None  # the one we controlled last: preferred among paused players
_media_error_said = False


def _mpris_call(conn, bus_name: str, interface: str, member: str, signature: str = "", body: tuple = ()):
    from jeepney import DBusAddress, new_method_call

    address = DBusAddress(MPRIS_PATH if bus_name != "org.freedesktop.DBus" else "/org/freedesktop/DBus",
                          bus_name=bus_name, interface=interface)
    return conn.send_and_get_reply(new_method_call(address, member, signature, body), timeout=2).body


def _pick_player(conn) -> str | None:
    """Like playerctl: the player that is playing; else the one we used last; else any paused one."""
    names = _mpris_call(conn, "org.freedesktop.DBus", "org.freedesktop.DBus", "ListNames")[0]
    players = [n for n in names if n.startswith(MPRIS_PREFIX)]
    status = {}
    for name in players:
        try:
            status[name] = _mpris_call(
                conn, name, "org.freedesktop.DBus.Properties", "Get", "ss", (MPRIS_PLAYER, "PlaybackStatus")
            )[0][1]
        except Exception:  # noqa: BLE001 - a player that does not answer
            status[name] = "Stopped"
    for wanted in ("Playing", "Paused"):
        candidates = [n for n in players if status[n] == wanted]
        if _last_player in candidates:
            return _last_player
        if candidates:
            return candidates[0]
    return _last_player if _last_player in players else (players[0] if players else None)


def media_key(name: str) -> None:
    """Sends play/pause, next... to the active media player over MPRIS."""
    global _mpris_conn, _last_player, _media_error_said
    with _mpris_lock:
        for _ in range(2):  # a stale connection (session bus restarted): reconnect once
            try:
                if _mpris_conn is None:
                    from jeepney.io.blocking import open_dbus_connection

                    _mpris_conn = open_dbus_connection(bus="SESSION")
                player = _pick_player(_mpris_conn)
                if player is None:
                    print("stem press: no media player is open")
                    return
                _mpris_call(_mpris_conn, player, MPRIS_PLAYER, MPRIS_METHOD[name])
                _last_player = player
                return
            except Exception as error:  # noqa: BLE001 - no session bus, player gone...
                last_error = error
                try:
                    if _mpris_conn is not None:
                        _mpris_conn.close()
                except Exception:  # noqa: BLE001
                    pass
                _mpris_conn = None
        if not _media_error_said:
            _media_error_said = True
            print(f"stem presses: cannot reach the media player over D-Bus ({last_error!r})")


@functools.cache
def _raw() -> list[str]:
    """--raw if this pw-cat has it. Without it, recent PipeWire (1.6) treats "-" as an audio file with
    a header (AU), both ways; older ones (1.2) always use bare samples there and refuse the option."""
    try:
        usage = subprocess.run(["pw-cat", "--help"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return ["--raw"] if "--raw" in usage.stdout + usage.stderr else []


def _ended(name: str, process: subprocess.Popen) -> str | None:
    code = process.poll()
    return None if code is None else f"{name} ended ({code})"


AUDIBLE = 0.001  # samples below this (-60 dBFS) count as silence


class LivePcm:
    """Jitter buffer between the virtual speaker (pw-record) and the A2DP encoder.

    The A2DP pump pulls one SBC frame of PCM at a time on its own clock. We hand out what the
    system played, padded with silence on underrun, and drop the excess when we fall behind.
    """

    def __init__(self, rate: int, prefill_ms: int = 60, max_ms: int = 250) -> None:
        self.bytes_per_ms = rate * 4 // 1000
        self.prefill = prefill_ms * self.bytes_per_ms
        self.max = max_ms * self.bytes_per_ms
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.primed = False
        self.underruns = 0
        self.dropped_ms = 0
        # PipeWire scales what we capture by the speaker volume (cubic). The volume is sent to the
        # AirPods instead (AVRCP), so we undo PipeWire's gain here: capture float, divide, convert.
        self.compensation = 1.0
        self.compensator = Compensator(rate)
        self.last_sound = float("-inf")
        self._pending = b""
        cmd = [
            "pw-record",
            "-P", f'{{ media.class=Audio/Sink node.name={SINK_NAME} node.description="{SINK_DESC}" }}',
            "--rate", str(rate), "--channels", "2", "--format", "f32", "--latency", "20ms", *_raw(), "-",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._reader, daemon=True).start()

    def set_volume(self, volume: float, muted: bool, hardware: bool = True) -> None:
        """volume as wpctl shows it (0..1.5); PipeWire applies gain volume**3 to what we capture.

        hardware=True: the AirPods apply the volume (AVRCP), so undo PipeWire's attenuation here.
        hardware=False: no AVRCP, keep PipeWire's software volume as it is.
        """
        if not hardware:
            self.compensation = 1.0
            return
        gain = 0.0 if muted else volume**3
        # Above 100% PipeWire boosts digitally; keep that boost, undo only the attenuation.
        self.compensation = 0.0 if gain < 1e-6 else 1.0 / min(gain, 1.0)

    def silent_for(self) -> float:
        """Seconds since something audible last played (above -60 dBFS)."""
        return time.monotonic() - self.last_sound

    def _reader(self) -> None:
        while raw := self.proc.stdout.read1(8192):
            raw = self._pending + raw
            usable = len(raw) - len(raw) % 8  # whole stereo f32 frames
            self._pending = raw[usable:]
            samples = np.frombuffer(raw[:usable], dtype=np.float32)
            samples = self.compensator.apply(samples, self.compensation)
            if samples.size and np.abs(samples).max() > AUDIBLE:
                self.last_sound = time.monotonic()
            chunk = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            with self.lock:
                self.buf += chunk
                if len(self.buf) > self.max:
                    excess = len(self.buf) - self.prefill
                    excess -= excess % 4
                    del self.buf[:excess]
                    self.dropped_ms += excess // self.bytes_per_ms

    def chunks(self, codesize: int):
        silence = bytes(codesize)
        while True:
            with self.lock:
                if not self.primed:
                    if len(self.buf) >= self.prefill:
                        self.primed = True
                    else:
                        out = silence
                if self.primed:
                    if len(self.buf) >= codesize:
                        out = bytes(self.buf[:codesize])
                        del self.buf[:codesize]
                    else:
                        out = bytes(self.buf) + bytes(codesize - len(self.buf))
                        self.buf.clear()
                        self.primed = False  # refill before resuming, avoids crackle
                        self.underruns += 1
            yield out

    def broken(self) -> str | None:
        """Why it does not work any more, or None."""
        return _ended("pw-record", self.proc)

    def close(self) -> None:
        self.proc.terminate()


def mic_in_use(listing: str | None = None) -> bool | None:
    """True while some app is linked to the virtual microphone. None: could not tell.

    `pw-link -l` prints each port and, indented below it, what it is linked to:
        airpods_ub500_mic:capture_MONO
          |-> firefox:input_MONO
    Any link counts, whatever its state: it may only become active once audio flows.
    """
    if listing is None:
        try:
            done = subprocess.run(["pw-link", "-l"], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode != 0:
            return None
        listing = done.stdout
    ours = False
    for line in listing.splitlines():
        if not line[:1].isspace():
            ours = line.startswith(MIC_NAME + ":")
        elif ours and "|->" in line:
            return True
    return False


class LiveMic:
    """AAC-ELD units from the AirPods -> eld_decoder.py -> pw-cat exposing a virtual microphone.

    write() is called from the Bluetooth event loop and must never block it: units go into a
    bounded queue drained by a thread. If the decoder or PipeWire fall behind, old units are dropped.
    """

    def __init__(self, max_units: int = 40) -> None:  # 40 units = 300 ms
        self.decoder = subprocess.Popen(
            [sys.executable, str(ELD_DECODER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        try:
            self.player = subprocess.Popen(
                [
                    "pw-cat", "--playback",
                    "-P", f'{{ media.class=Audio/Source node.name={MIC_NAME} node.description="{MIC_DESC}" }}',
                    "--rate", "64000", "--channels", "1", "--format", "s16", "--latency", "20ms", *_raw(), "-",
                ],
                stdin=self.decoder.stdout,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self.decoder.terminate()
            raise
        self.decoder.stdout.close()
        self.queue: queue.Queue[bytes | None] = queue.Queue(maxsize=max_units)
        self.dropped = 0
        threading.Thread(target=self._writer, daemon=True).start()

    def write(self, unit: bytes) -> None:
        try:
            self.queue.put_nowait(unit)
        except queue.Full:
            self.dropped += 1
            try:
                self.queue.get_nowait()
                self.queue.put_nowait(unit)
            except (queue.Empty, queue.Full):
                pass

    def _writer(self) -> None:
        while (unit := self.queue.get()) is not None:
            try:
                self.decoder.stdin.write(unit)
                self.decoder.stdin.flush()
            except (BrokenPipeError, ValueError):
                return

    def broken(self) -> str | None:
        """Why it does not work any more, or None."""
        return _ended("the decoder", self.decoder) or _ended("pw-cat", self.player)

    def close(self) -> None:
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        for p in (self.decoder, self.player):
            p.terminate()

