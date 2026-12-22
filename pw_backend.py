"""Linux audio backend: virtual PipeWire devices for the bridge.

  * LivePcm: a virtual speaker (pw-record acting as an Audio/Sink) feeding the A2DP encoder.
  * LiveMic: a virtual microphone (pw-cat acting as an Audio/Source) fed by the AirPods uplink.

A Windows backend would offer the same two classes on top of VB-CABLE devices.
"""

from __future__ import annotations

import pathlib
import queue
import subprocess
import threading

import numpy as np

SINK_NAME = "airpods_ub500"
SINK_DESC = "AirPods (UB500)"
MIC_NAME = "airpods_ub500_mic"
MIC_DESC = "AirPods (UB500) Micrófono"
ELD2PCM = pathlib.Path(__file__).resolve().parent / "tools/eld2wav/target/release/eld2pcm"


# ---- media keys (the AirPods' stem presses, via AVRCP) -------------------------------------------
PLAYERCTL = {"play_pause": "play-pause", "next": "next", "previous": "previous", "stop": "stop"}
_no_playerctl_said = False


def media_key(name: str) -> None:
    """Sends the command to the active media player over MPRIS (playerctl: apt install playerctl)."""
    global _no_playerctl_said
    try:
        subprocess.run(["playerctl", PLAYERCTL[name]], capture_output=True, timeout=3)
    except FileNotFoundError:
        if not _no_playerctl_said:
            _no_playerctl_said = True
            print("stem presses need playerctl: sudo apt install playerctl")
    except subprocess.TimeoutExpired:
        pass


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
        self._pending = b""
        cmd = [
            "pw-record",
            "-P", f'{{ media.class=Audio/Sink node.name={SINK_NAME} node.description="{SINK_DESC}" }}',
            "--rate", str(rate), "--channels", "2", "--format", "f32", "--latency", "20ms", "-",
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

    def _reader(self) -> None:
        while raw := self.proc.stdout.read1(8192):
            raw = self._pending + raw
            usable = len(raw) - len(raw) % 8  # whole stereo f32 frames
            self._pending = raw[usable:]
            samples = np.frombuffer(raw[:usable], dtype=np.float32) * self.compensation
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

    def close(self) -> None:
        self.proc.terminate()


class LiveMic:
    """AAC-ELD units from the AirPods -> eld2pcm -> pw-cat exposing a virtual microphone.

    write() is called from the Bluetooth event loop and must never block it: units go into a
    bounded queue drained by a thread. If the decoder or PipeWire fall behind, old units are dropped.
    """

    def __init__(self, max_units: int = 40) -> None:  # 40 units = 300 ms
        self.decoder = subprocess.Popen([str(ELD2PCM)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.player = subprocess.Popen(
            [
                "pw-cat", "--playback",
                "-P", f'{{ media.class=Audio/Source node.name={MIC_NAME} node.description="{MIC_DESC}" }}',
                "--rate", "64000", "--channels", "1", "--format", "s16", "--latency", "20ms", "-",
            ],
            stdin=self.decoder.stdout,
            stderr=subprocess.DEVNULL,
        )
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

    def close(self) -> None:
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        for p in (self.decoder, self.player):
            p.terminate()

