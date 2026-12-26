"""Windows audio backend: the bridge's speaker and microphone, with no driver of our own.

Windows apps cannot create audio devices without a driver, so:
  * Speaker: an output nobody listens to (default: the PC's unused S/PDIF output). Windows plays
    to it as usual and LivePcm records it with WASAPI loopback, then feeds the A2DP encoder.
    Any output works, e.g. a virtual cable's Input. Rename it to "AirPods" in Windows if you like
    (then set PODS_SPEAKER to the new name).
  * Microphone: one virtual cable (free VB-CABLE). LiveMic plays the AirPods' microphone into
    "CABLE Input"; apps record from "CABLE Output".

Settings (environment variables):
  PODS_SPEAKER       text in the speaker output's name, or its endpoint id (default "S/PDIF")
  PODS_MIC_CABLE     driver name of the microphone cable, the part in brackets (default
                     "VB-Audio Virtual Cable"), so its endpoints can be renamed freely
  PODS_SWITCH_DEFAULT=0  do not make them the default devices while connected

Unlike PipeWire's virtual nodes these devices always exist. So while the AirPods are connected
we make them the default speaker and microphone, and restore the previous defaults afterwards;
otherwise Windows would play into a dead output while the AirPods are on the iPhone.

  python win_backend.py devices   lists the audio endpoints and which ones the bridge uses
  python win_backend.py volume    checks that the speaker's volume slider scales what we record
                                  by the dB Windows reports (that is what the bridge undoes)
"""

from __future__ import annotations

import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time
import warnings

# soundcard and comtypes must agree on the COM threading model (multithreaded), or importing the
# second one fails with "cannot change thread mode after it is set".
# Import order matters. soundcard initialises COM (multithreaded) on import and fails if COM is
# already initialised in this thread, so it goes first. comtypes then joins the same mode, and
# PortAudio (sounddevice) tolerates whatever it finds.
sys.coinit_flags = 0  # COINIT_MULTITHREADED, read by comtypes on import

import soundcard  # noqa: E402
import comtypes  # noqa: E402, F401
import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

from limiter import Compensator  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
SPEAKER = os.environ.get("PODS_SPEAKER", "S/PDIF")
MIC_CABLE = os.environ.get("PODS_MIC_CABLE", "VB-Audio Virtual Cable")
SWITCH_DEFAULT = os.environ.get("PODS_SWITCH_DEFAULT", "1") != "0"
SINK_DESC = f"{SPEAKER} (loopback)"
MIC_DESC = f"CABLE Output ({MIC_CABLE})"
# Microphone decoder in Python: Smart App Control can block locally built programs (WinError 4551).
# python.exe and not sys.executable, which is pythonw.exe under the logon task.
ELD_DECODER = HERE / "eld_decoder.py"
PYTHON = pathlib.Path(sys.executable).with_name("python.exe")
MIC_RATE = 64000
RENDER, CAPTURE = 0, 1


# ---- finding the endpoints ------------------------------------------------------------------------
_com_state = threading.local()


def _com() -> None:
    """COM must be initialised in every thread that talks to Core Audio (asyncio.to_thread pools)."""
    if getattr(_com_state, "ready", False):
        return
    import comtypes

    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError:
        pass  # already initialised in this thread
    _com_state.ready = True


def _endpoints(flow: int):
    """(id, friendly name, AudioDevice) of the active endpoints of one direction."""
    from pycaw.constants import DEVICE_STATE
    from pycaw.utils import AudioUtilities

    _com()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # pycaw warns about properties it cannot read
        for dev in AudioUtilities.GetAllDevices(flow, DEVICE_STATE.ACTIVE.value):
            if dev is not None:
                yield dev.id, dev.FriendlyName or "", dev


def _is_mic_cable(name: str) -> bool:
    # VB-CABLE also has "CABLE In 16ch", which feeds the same cable: either would do, prefer the plain one
    return name.lower().endswith(f"({MIC_CABLE})".lower()) and "16ch" not in name.lower()


def _speaker():
    """(id, name, AudioDevice) of the output we record by loopback, or None."""
    for dev_id, name, dev in _endpoints(RENDER):
        if SPEAKER == dev_id or SPEAKER.lower() in name.lower():
            return dev_id, name, dev
    return None


def _volume_in_driver(dev) -> bool:
    """True if the output's driver applies the volume, not Windows: loopback then records before it."""
    return bool(dev.EndpointVolume.QueryHardwareSupport() & 0x1)  # ENDPOINT_HARDWARE_SUPPORT_VOLUME


def _mic_endpoint(flow: int):
    for dev_id, name, dev in _endpoints(flow):
        if _is_mic_cable(name):
            return dev_id, name, dev
    return None


def _mic_output_device() -> int:
    """PortAudio (WASAPI) index of the cable's playback side, where we play the microphone."""
    hostapi = next(i for i, h in enumerate(sd.query_hostapis()) if "WASAPI" in h["name"])
    for index, dev in enumerate(sd.query_devices()):
        if dev["hostapi"] == hostapi and dev["max_output_channels"] > 0 and _is_mic_cable(dev["name"]):
            return index
    raise RuntimeError(f"microphone cable not found: the playback side of '{MIC_CABLE}'. Is VB-CABLE installed?")


def _default_id(flow: int, role: int) -> str | None:
    import comtypes
    from pycaw.utils import AudioUtilities

    _com()
    try:
        return AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(flow, role).GetId()
    except comtypes.COMError:
        return None  # no default device for that role


FORM_FACTOR = "{1DA5D803-D492-4EDD-8C23-E0C0FFEE7F0E} 0"  # PKEY_AudioEndpoint_FormFactor
# What people listen to or talk into, best first: speakers, headphones, headset, line, HDMI / microphone, headset, line
REAL_FORMS = {RENDER: (1, 3, 5, 2, 9), CAPTURE: (4, 5, 2)}


def _real_endpoints(flow: int) -> list[str]:
    """Ids of the active endpoints somebody can really hear or talk into (no cables), best first."""
    forms = REAL_FORMS[flow]
    found = []
    for dev_id, name, dev in _endpoints(flow):
        form = dev.properties.get(FORM_FACTOR)
        ours = dev_id == SPEAKER or SPEAKER.lower() in name.lower() or MIC_CABLE.lower() in name.lower()
        if form in forms and not ours and "vb-audio" not in name.lower():
            found.append((forms.index(form), dev_id))
    return [dev_id for _, dev_id in sorted(found, key=lambda f: f[0])]


ROLES = (0, 1, 2)  # eConsole, eMultimedia, eCommunications


class DefaultSwitch:
    """Makes an endpoint the default for every role, and puts back the previous defaults later.

    The previous ones are also kept in a file: if the bridge dies without putting them back (task
    stopped, stuck USB), the next one finds its own device as the default and could not tell.
    """

    FILE = HERE / "default-devices.json"  # {flow: {"ours": id, "previous": {role: id}}}

    def __init__(self, dev_id: str | None, flow: int) -> None:
        self.flow = flow
        self.previous: dict[int, str] = {}
        self.ours = dev_id if SWITCH_DEFAULT else None
        if not self.ours:
            return
        left = self._load().get(str(flow), {})
        for role in ROLES:
            current = _default_id(flow, role)
            if current in (self.ours, left.get("ours")):  # left by a bridge that died
                current = left.get("previous", {}).get(str(role))
            if current and current != self.ours:
                self.previous[role] = current
        self._save(flow, {"ours": self.ours, "previous": self.previous})
        for role in ROLES:
            self._set(self.ours, role)

    @classmethod
    def _load(cls) -> dict:
        try:
            saved = json.loads(cls.FILE.read_text(encoding="utf-8"))
            return saved if isinstance(saved, dict) else {}
        except (OSError, ValueError):
            return {}

    @classmethod
    def _save(cls, flow: int, entry: dict | None) -> None:
        saved = cls._load()
        saved.pop(str(flow), None)
        if entry:
            saved[str(flow)] = entry
        try:
            if saved:
                new = cls.FILE.with_suffix(".tmp")  # replaced whole: dying halfway must not lose it
                new.write_text(json.dumps(saved), encoding="utf-8")
                new.replace(cls.FILE)
            else:
                cls.FILE.unlink(missing_ok=True)
        except OSError as error:
            print(f"could not note the previous audio devices: {error}")

    @staticmethod
    def _set(dev_id: str, role: int) -> None:
        from pycaw.constants import ERole
        from pycaw.utils import AudioUtilities

        try:
            AudioUtilities.SetDefaultDevice(dev_id, [ERole(role)])
        except (OSError, comtypes.COMError) as error:  # COMError: that device is gone
            print(f"could not change the default audio device: {error}")

    def restore(self) -> None:
        if not self.ours:
            return
        others = None
        for role in ROLES:
            if _default_id(self.flow, role) != self.ours:  # the user picked another meanwhile
                continue
            if role in self.previous:
                self._set(self.previous[role], role)
                if _default_id(self.flow, role) != self.ours:
                    continue
            # The previous one is gone (unplugged) or was never noted: any real one is better than
            # a cable nobody hears.
            if others is None:
                others = _real_endpoints(self.flow)
            for dev_id in others:
                self._set(dev_id, role)
                if _default_id(self.flow, role) != self.ours:
                    break
            else:
                print("no other audio device to go back to: choose one in Windows")
        self.ours = None
        self._save(self.flow, None)

    @classmethod
    def restore_left(cls) -> None:
        """Puts back the defaults that a bridge that died left changed. Only while not connected."""
        for flow, entry in cls._load().items():
            left = cls.__new__(cls)
            left.flow, left.ours = int(flow), entry["ours"]
            left.previous = {int(role): dev_id for role, dev_id in entry["previous"].items()}
            left.restore()


def raise_priority() -> None:
    """A2DP packets leave just in time: if Windows holds the bridge back, the music cuts out.
    Scheduled tasks start below normal priority; ask for above normal, like audio apps do."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE  # a 64-bit pseudo-handle: not a C int
    kernel32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    if not kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x8000):  # ABOVE_NORMAL_PRIORITY_CLASS
        print(f"could not raise the priority (error {ctypes.get_last_error()})")


# ---- jitter buffer --------------------------------------------------------------------------------
class JitterBuffer:
    """Bytes in on one clock, out on another.

    The two clocks never run at exactly the same speed (e.g. the S/PDIF output vs. the system
    clock that paces A2DP; typically tens of ppm). The buffer keeps its average level near the
    prefill by taking out or repeating a single sample frame now and then (at most 0.1 %: inaudible),
    instead of letting it run dry (a gap of silence) or overflow (a skip). Underrun and overrun
    handling stay as the safety net.
    """

    DRIFT_TAU_S = 2.0  # averaging time of the buffer level
    DRIFT_GAIN = 20.0  # ppm of correction per ms the average level is off the target
    DRIFT_MAX_PPM = 1000.0

    def __init__(self, bytes_per_ms: int, frame: int, prefill_ms: int, max_ms: int) -> None:
        self.bytes_per_ms = bytes_per_ms
        self.frame = frame
        self.prefill = prefill_ms * bytes_per_ms
        self.target_ms = float(prefill_ms)
        self.max = max_ms * bytes_per_ms
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.primed = False
        self.underruns = 0
        self.dropped_ms = 0
        self.level_ms: float | None = None  # average buffer level
        self.ppm = 0.0  # current correction: >0 plays faster (takes frames out)
        self.owed = 0.0  # fractional frames still to take out (>0) or repeat (<0)
        self.adjusted = 0  # frames taken out or repeated so far

    def push(self, data: bytes) -> None:
        with self.lock:
            self.buf += data
            if len(self.buf) > self.max:
                excess = len(self.buf) - self.prefill
                excess -= excess % self.frame
                del self.buf[:excess]
                self.dropped_ms += excess // self.bytes_per_ms

    def pull(self, size: int) -> bytes:
        with self.lock:
            if not self.primed:
                if len(self.buf) < self.prefill:
                    return bytes(size)
                self.primed = True
            if len(self.buf) >= size + self.frame:
                return self._pull_adjusted(size)
            if len(self.buf) >= size:
                out = bytes(self.buf[:size])
                del self.buf[:size]
                return out
            out = bytes(self.buf) + bytes(size - len(self.buf))
            self.buf.clear()
            self.primed = False  # refill before resuming, avoids crackle
            self.underruns += 1
            self.level_ms = None
            self.owed = 0.0
            return out

    def _pull_adjusted(self, size: int) -> bytes:
        """Takes size bytes, first nudging the drift correction (lock held, enough data buffered)."""
        level = len(self.buf) / self.bytes_per_ms
        pulled_ms = size / self.bytes_per_ms
        if self.level_ms is None:
            self.level_ms = level
        else:
            self.level_ms += (level - self.level_ms) * min(1.0, pulled_ms / (self.DRIFT_TAU_S * 1000))
        error = self.level_ms - self.target_ms
        self.ppm = max(-self.DRIFT_MAX_PPM, min(self.DRIFT_MAX_PPM, error * self.DRIFT_GAIN))
        self.owed += self.ppm * 1e-6 * (size // self.frame)
        f = self.frame
        if self.owed >= 1.0:  # buffer too full: take one frame out (output size+f, minus the middle one)
            self.owed -= 1.0
            self.adjusted += 1
            middle = (size // f // 2) * f
            out = bytes(self.buf[:middle]) + bytes(self.buf[middle + f : size + f])
            del self.buf[: size + f]
            return out
        if self.owed <= -1.0:  # buffer running low: repeat one frame (input size-f)
            self.owed += 1.0
            self.adjusted += 1
            middle = (size // f // 2) * f
            out = bytes(self.buf[:middle]) + bytes(self.buf[middle - f : size - f])
            del self.buf[: size - f]
            return out
        out = bytes(self.buf[:size])
        del self.buf[:size]
        return out

    def clock(self) -> str:
        level = "?" if self.level_ms is None else f"{self.level_ms:.0f}"
        return f"clock correction {self.ppm:+.0f} ppm, buffer {level} ms (target {self.target_ms:.0f}), {self.adjusted} frames adjusted"


# ---- speaker: loopback of the speaker output -> A2DP ----------------------------------------------
AUDIBLE = 0.001  # samples below this (-60 dBFS) count as silence


class LivePcm:
    """Records the speaker output by loopback and hands 16-bit stereo PCM to the A2DP encoder."""

    BLOCK = 480  # frames per read (10 ms at 48 kHz)

    def __init__(self, rate: int, prefill_ms: int = 60, max_ms: int = 250) -> None:
        found = _speaker()
        if not found:
            raise RuntimeError(f"speaker output '{SPEAKER}' not found")
        self.rate = rate
        self.jitter = JitterBuffer(rate * 4 // 1000, 4, prefill_ms, max_ms)
        # The volume is sent to the AirPods (AVRCP), so the slider must not change what we send.
        # Usually loopback records after the slider (exactly the dB Windows reports): we undo it.
        # But if the output's driver applies the volume itself (VB-Audio Hi-Fi Cable), loopback
        # records before it: undoing it would amplify and clip the sound.
        self.scaled = not _volume_in_driver(found[2])
        self.slider_gain = 1.0
        self.compensation = 1.0
        self.compensator = Compensator(rate)
        self.failure: str | None = None
        self.last_sound = float("-inf")
        self.loopback = soundcard.get_microphone(found[0], include_loopback=True)
        self.stopping = threading.Event()
        self.switch = DefaultSwitch(found[0], RENDER)
        threading.Thread(target=self._reader, daemon=True).start()

    def set_volume(self, volume: float, muted: bool, db: float | None = None, hardware: bool = True) -> None:
        """volume is the slider (0..1); db is the gain Windows applies for it (Core Audio).

        hardware=True: the AirPods apply the volume (AVRCP), so undo Windows' attenuation here.
        hardware=False: no AVRCP, the sound must carry Windows' volume.
        """
        if db is not None:  # without it, it is not the slider's position (AVRCP just failed)
            self.slider_gain = 0.0 if muted else min(10 ** (db / 20), 1.0)
        if not hardware:
            self.compensation = 1.0 if self.scaled else self.slider_gain
            return
        gain = 0.0 if muted else (self.slider_gain if db is not None else min(volume, 1.0))
        if gain < 1e-6:
            self.compensation = 0.0
        else:
            self.compensation = 1.0 / gain if self.scaled else 1.0

    def _reader(self) -> None:
        # With nothing playing, WASAPI loopback delivers no packets; soundcard returns zeros at the
        # normal pace instead (measured), so the A2DP side keeps getting steady silence.
        try:
            with self.loopback.recorder(samplerate=self.rate, channels=2, blocksize=self.BLOCK) as rec:
                while not self.stopping.is_set():
                    samples = rec.record(numframes=self.BLOCK).reshape(-1)
                    samples = self.compensator.apply(samples, self.compensation)
                    if np.abs(samples).max() > AUDIBLE:
                        self.last_sound = time.monotonic()
                    self.jitter.push((np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
        except Exception as error:  # noqa: BLE001 - endpoint removed, format change...
            self.failure = f"loopback: {error!r}"

    def broken(self) -> str | None:
        """Why it does not work any more, or None."""
        return self.failure

    def silent_for(self) -> float:
        """Seconds since something audible last played (above -60 dBFS)."""
        return time.monotonic() - self.last_sound

    @property
    def underruns(self) -> int:
        return self.jitter.underruns

    @property
    def dropped_ms(self) -> int:
        return self.jitter.dropped_ms

    def clock(self) -> str:
        return self.jitter.clock()

    def chunks(self, codesize: int):
        while True:
            yield self.jitter.pull(codesize)

    def close(self) -> None:
        self.stopping.set()
        self.switch.restore()


# ---- microphone: AirPods uplink -> eld_decoder.py -> mic cable -------------------------------------------
class LiveMic:
    """AAC-ELD units from the AirPods -> eld_decoder.py -> played into the mic cable (same API as Linux).

    write() is called from the Bluetooth event loop and must never block it: units go into a
    bounded queue drained by a thread. If the decoder falls behind, old units are dropped.
    """

    def __init__(self, max_units: int = 40, prefill_ms: int = 60, max_ms: int = 300) -> None:
        self.stream = self.switch = None  # so close() works however far we get
        self.decoder = subprocess.Popen(
            [str(PYTHON), str(ELD_DECODER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # Under pythonw (logon task) there is no valid stderr to inherit: DuplicateHandle fails
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.queue: queue.Queue[bytes | None] = queue.Queue(maxsize=max_units)
        self.dropped = 0
        self.jitter = JitterBuffer(MIC_RATE * 2 // 1000, 2, prefill_ms, max_ms)
        try:
            try:
                self._open()
            except Exception:  # noqa: BLE001 - PortAudio only looks for devices when it starts: again
                sd._terminate()
                sd._initialize()
                self._open()
            found = _mic_endpoint(CAPTURE)
            self.switch = DefaultSwitch(found[0] if found else None, CAPTURE)
        except BaseException:
            self.close()
            raise
        threading.Thread(target=self._writer, daemon=True).start()
        threading.Thread(target=self._reader, daemon=True).start()

    def _open(self) -> None:
        stream = sd.RawOutputStream(
            device=_mic_output_device(),
            samplerate=MIC_RATE,
            channels=1,
            dtype="int16",
            latency="low",
            extra_settings=sd.WasapiSettings(auto_convert=True),  # Windows resamples to the cable's rate
            callback=self._callback,
        )
        try:
            stream.start()
        except BaseException:
            stream.close()
            raise
        self.stream = stream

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
            except (BrokenPipeError, OSError, ValueError):
                return

    def _reader(self) -> None:
        while pcm := self.decoder.stdout.read1(4096):
            self.jitter.push(pcm)

    def _callback(self, outdata, frames, time, status) -> None:  # PortAudio's thread
        outdata[:] = self.jitter.pull(len(outdata))

    def close(self) -> None:
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        stream, self.stream = self.stream, None  # it may be called twice
        try:
            if stream:
                stream.stop()
                stream.close()
        finally:
            try:
                self.decoder.terminate()
            finally:
                if self.switch:
                    self.switch.restore()

    def broken(self) -> str | None:
        """Why it does not work any more, or None."""
        if self.decoder.poll() is not None:
            return f"the decoder ended ({self.decoder.returncode})"
        if self.stream is None or not self.stream.active:
            return "the cable does not take sound any more"
        return None


# ---- system volume of the speaker output (Core Audio) ---------------------------------------------
_mic_sessions = threading.local()  # COM interfaces belong to the thread that made them


def mic_in_use() -> bool | None:
    """True while some app is recording from the mic cable ("CABLE Output"). None: could not tell."""
    from ctypes import POINTER, cast

    from pycaw.pycaw import IAudioSessionManager2

    manager = getattr(_mic_sessions, "manager", None)
    try:
        if manager is None:
            found = _mic_endpoint(CAPTURE)
            if not found:
                return None
            unknown = found[2]._dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
            manager = _mic_sessions.manager = cast(unknown, POINTER(IAudioSessionManager2))
        sessions = manager.GetSessionEnumerator()
        # AudioSessionStateActive = 1: a stream of that app is running (not just opened once)
        return any(sessions.GetSession(i).GetState() == 1 for i in range(sessions.GetCount()))
    except (comtypes.COMError, OSError):
        _mic_sessions.manager = None  # endpoint went away: look it up again next time
        return None


class SystemVolume:
    """Reads and writes the speaker output's volume slider (same role as wpctl on Linux)."""

    def __init__(self) -> None:
        self.local = threading.local()  # COM interfaces belong to the thread that made them

    def _volume(self):
        vol = getattr(self.local, "volume", None)
        if vol is None:
            found = _speaker()
            if not found:
                return None
            vol = self.local.volume = found[2].EndpointVolume
        return vol

    def get(self) -> tuple[float, bool, float] | None:
        """(slider 0..1, muted, gain in dB)."""
        import comtypes

        try:
            vol = self._volume()
            if vol is None:
                return None
            return vol.GetMasterVolumeLevelScalar(), bool(vol.GetMute()), vol.GetMasterVolumeLevel()
        except comtypes.COMError:
            self.local.volume = None  # endpoint went away: look it up again next time
            return None

    def set(self, volume: float) -> None:
        import comtypes

        try:
            vol = self._volume()
            if vol is not None:
                vol.SetMasterVolumeLevelScalar(max(0.0, min(1.0, volume)), None)
        except comtypes.COMError:
            self.local.volume = None


# ---- media keys (the AirPods' stem presses, via AVRCP) ---------------------------------------------
MEDIA_KEYS = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2}  # VK_MEDIA_*


def media_key(name: str) -> None:
    """Presses a media key, like a keyboard's: Windows hands it to the app playing (browser, Spotify...)."""
    import ctypes

    vk = MEDIA_KEYS[name]
    user32 = ctypes.WinDLL("user32")
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x1, 0x2
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)


def check() -> None:
    """Fails early, with a useful message, if something the backend needs is missing."""
    if not ELD_DECODER.exists():
        raise SystemExit(f"microphone decoder not found: {ELD_DECODER}")
    if not _speaker():
        raise SystemExit(f"speaker output '{SPEAKER}' not found (set PODS_SPEAKER; see: python win_backend.py devices)")
    if not _mic_endpoint(CAPTURE):
        raise SystemExit(f"microphone cable '{MIC_CABLE}' not found. Is VB-CABLE installed?")
    try:
        _mic_output_device()
    except RuntimeError as error:
        raise SystemExit(str(error)) from None


# ---- diagnostics ----------------------------------------------------------------------------------
def _cmd_devices() -> None:
    speaker = _speaker()
    for flow, label in ((RENDER, "Playback"), (CAPTURE, "Recording")):
        print(f"{label} endpoints:")
        for dev_id, name, _ in _endpoints(flow):
            tag = ""
            if flow == RENDER and speaker and dev_id == speaker[0]:
                tag = "   <- bridge speaker (Windows plays here, the bridge records it)"
            elif _is_mic_cable(name):
                tag = "   <- mic cable" + (" (the bridge plays the mic here)" if flow == RENDER else " (apps record here)")
            print(f"  {name}{tag}")
    try:
        check()
        print("\neverything found: the bridge can run")
    except SystemExit as error:
        print(f"\n{error}")


def _cmd_volume() -> None:
    """Plays a tone to the speaker at two slider positions and measures what loopback records."""
    import time

    found = _speaker()
    if not found:
        raise SystemExit(f"speaker output '{SPEAKER}' not found")
    volume = SystemVolume()
    original = volume.get()
    rate = 48000
    tone = (0.25 * np.sin(2 * np.pi * 440 * np.arange(rate * 2) / rate)).astype(np.float32)
    player = soundcard.get_speaker(found[0])
    loopback = soundcard.get_microphone(found[0], include_loopback=True)

    def measure() -> float:
        got: list[np.ndarray] = []
        done = threading.Event()

        def record() -> None:
            with loopback.recorder(samplerate=rate, channels=1, blocksize=480) as rec:
                while not done.is_set():
                    got.append(rec.record(numframes=480))

        thread = threading.Thread(target=record)
        thread.start()
        time.sleep(0.3)
        player.play(tone, samplerate=rate, channels=1)
        done.set()
        thread.join(3)
        data = np.concatenate(got).reshape(-1)
        data = data[data != 0][rate // 2 : rate * 3 // 2]
        return float(np.sqrt((data**2).mean())) if len(data) else 0.0

    try:
        volume.set(1.0)
        full = measure()
        volume.set(0.5)
        half = measure()
        _, _, db = volume.get()
    finally:
        if original:
            volume.set(original[0])
    if full < 1e-4:
        raise SystemExit("recorded silence: is the speaker output muted?")
    measured = 20 * np.log10(max(half, 1e-9) / full)
    print(f"slider 100% -> rms {full:.4f}; slider 50% -> rms {half:.4f} ({measured:+.1f} dB; Windows reports {db:+.1f} dB)")
    in_driver = _volume_in_driver(found[2])
    if abs(measured - (0.0 if in_driver else db)) < 1.0:
        what = "the driver applies the volume, nothing to undo" if in_driver else "undo the reported dB"
        print(f"ok: the bridge's compensation ({what}) is right")
    else:
        print("unexpected: the slider does not scale loopback by the reported dB; compensation needs a look")


if __name__ == "__main__":
    {"devices": _cmd_devices, "volume": _cmd_volume}.get(sys.argv[1] if len(sys.argv) > 1 else "devices", _cmd_devices)()
