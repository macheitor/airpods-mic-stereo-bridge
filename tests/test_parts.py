"""Checks the pieces the simulator replaces with fakes: hanging up, the volume compensation, the
default devices (Windows) and the virtual microphone. No adapter, and your audio is not touched.

  python tests/test_parts.py        exit code 0 when all pass
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import pathlib
import subprocess
import sys
import tempfile
import types
from unittest import mock

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import airpods_spike as spike  # noqa: E402
import pw_backend as pw  # noqa: E402
from limiter import Compensator  # noqa: E402

RATE = 48000


def tone(seconds: float, level: float) -> np.ndarray:
    t = np.repeat(np.arange(int(RATE * seconds)), 2)
    return (level * np.sin(2 * np.pi * 440 * t / RATE)).astype(np.float32)


def blocks(samples: np.ndarray):
    return np.split(samples, range(960, samples.size, 960))


def test_failed_authentication_hangs_up() -> None:
    for error in (RuntimeError("PIN_OR_KEY_MISSING"), asyncio.CancelledError("abort: disconnection event occurred.")):
        for hang_up_error in (None, RuntimeError("unknown connection")):
            hung_up = []

            class Conn:
                async def authenticate(self):
                    raise error

                async def disconnect(self):
                    hung_up.append(1)
                    if hang_up_error:
                        raise hang_up_error

            class Device:
                async def connect(self, *_, **__):
                    return Conn()

            async def run():
                try:
                    await spike.connect(Device(), "AA:BB:CC:DD:EE:01")
                except (RuntimeError, asyncio.CancelledError) as raised:
                    return raised

            assert asyncio.run(run()) is error, "the original error must come out"
            assert hung_up == [1], "the link must be closed"


def test_compensation_is_exact_when_steady() -> None:
    slider = 0.34**3
    comp, music = Compensator(RATE), tone(0.5, 0.95)
    out = np.concatenate([comp.apply(b * np.float32(slider), 1 / slider) for b in blocks(music)])
    assert np.abs(out - music).max() < 1e-5
    boosted = tone(0.1, 1.5)  # over 100 % on Linux: the boost is left alone, as before
    assert np.array_equal(Compensator(RATE).apply(boosted, 1.0), boosted)
    assert not Compensator(RATE).apply(music, 0.0).any(), "muted"


def test_raising_the_slider_does_not_clip() -> None:
    old, new = 0.34**3, 1.0
    comp, out = Compensator(RATE), []
    for i, block in enumerate(blocks(tone(1.0, 0.5))):  # the slider jumps at 0.3 s and is read at 0.55 s
        level, gain = (old if i < 30 else new), (1 / old if i < 55 else 1 / new)
        out.append(comp.apply(block * np.float32(level), gain))
    peaks = [float(np.abs(b).max()) for b in out]
    assert max(peaks) <= 1.00001, f"clipped: {max(peaks)}"
    assert all(abs(p - 0.5) < 0.01 for p in peaks[:30] + peaks[55:]), "the right level before and after"


def test_raw_only_if_pw_cat_has_it() -> None:
    for usage, wanted in (("  -a, --raw    RAW mode\n", ["--raw"]), ("  -q  quality\n", [])):
        pw._raw.cache_clear()
        with mock.patch.object(pw.subprocess, "run", return_value=types.SimpleNamespace(stdout=usage, stderr="")):
            assert pw._raw() == wanted
    pw._raw.cache_clear()


def test_linux_notices_a_dead_process() -> None:
    with subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"]) as process:
        process.wait()
        assert pw._ended("pw-record", process) == "pw-record ended (3)"
    process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    assert pw._ended("pw-record", process) is None
    process.kill()
    process.communicate()


class FakeWindows:
    """The endpoints of one direction and which one is the default."""

    def __init__(self, win, default: str, **endpoints: tuple[str, int]) -> None:
        self.win, self.endpoints = win, endpoints
        self.default = {role: default for role in win.ROLES}

    def list(self, flow):
        for dev_id, (name, form) in self.endpoints.items():
            yield dev_id, name, types.SimpleNamespace(properties={self.win.FORM_FACTOR: form})

    def set(self, dev_id, role):
        if dev_id in self.endpoints:
            self.default[role] = dev_id


def windows_defaults(change) -> set[str]:
    import win_backend as win

    fake = FakeWindows(win, "usb", hdmi=("TV (HDMI)", 9), usb=("USB headset", 5), pc=("Altavoces (Realtek)", 1),
                       cable=("Hi-Fi Cable Input (VB-Audio Hi-Fi Cable)", 1),
                       mic=("CABLE Input (VB-Audio Virtual Cable)", 1))
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(win.DefaultSwitch, "FILE", pathlib.Path(tmp) / "d.json"), \
            mock.patch.object(win.DefaultSwitch, "_set", staticmethod(fake.set)), \
            mock.patch.object(win, "_endpoints", fake.list), \
            mock.patch.object(win, "_default_id", lambda flow, role: fake.default[role]):
        switch = win.DefaultSwitch("cable", win.RENDER)
        assert set(fake.default.values()) == {"cable"}
        change(fake, switch)
        switch.restore()
        return set(fake.default.values())


def test_windows_goes_back_to_a_real_device() -> None:
    assert windows_defaults(lambda fake, switch: None) == {"usb"}, "the previous one"
    assert windows_defaults(lambda fake, switch: fake.endpoints.pop("usb")) == {"pc"}, "unplugged: the speakers"
    assert windows_defaults(lambda fake, switch: switch.previous.clear()) == {"pc"}, "never noted: the speakers"
    assert windows_defaults(lambda fake, switch: fake.default.update({r: "hdmi" for r in fake.default})) == {"hdmi"}, \
        "the user chose another meanwhile: left alone"


def test_windows_microphone_cleans_up() -> None:
    import win_backend as win

    restored, streams = [], []

    class Stream:
        fails = 0

        def __init__(self, **_):
            self.active = self.is_open = False
            streams.append(self)

        def start(self):
            if Stream.fails:
                Stream.fails -= 1
                raise RuntimeError("PortAudioError")
            self.active = self.is_open = True

        def stop(self):
            self.active = False

        def close(self):
            self.is_open = False

    class Switch:
        def __init__(self, *_):
            pass

        def restore(self):
            restored.append(1)

    started = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    with mock.patch.multiple(win.sd, RawOutputStream=Stream, _terminate=lambda: None, _initialize=lambda: None), \
            mock.patch.multiple(win, DefaultSwitch=Switch, _mic_output_device=lambda: 0, _mic_endpoint=lambda flow: None), \
            mock.patch.object(win.subprocess, "Popen", start):
        Stream.fails = 2
        try:
            win.LiveMic()
            raise AssertionError("it must fail")
        except RuntimeError:
            pass
        assert started[0].wait(5) is not None and not any(s.is_open for s in streams), "nothing left behind"
        Stream.fails = 1
        mic = win.LiveMic()  # the second attempt, after looking for devices again
        assert mic.broken() is None
        mic.stream.active = False
        assert "cable" in mic.broken()
        mic.stream.active = True
        mic.decoder.terminate()
        mic.decoder.wait(5)
        assert "decoder" in mic.broken()
        mic.close()
        mic.close()
        assert mic.broken() and restored and not any(s.is_open for s in streams)


def main() -> int:
    failed = 0
    for name, test in list(globals().items()):
        if not name.startswith("test_") or ("windows" in name and sys.platform != "win32"):
            continue
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                test()
            print(f"ok   {name}")
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {error!r}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
