"""AAC-ELD decoder for the AirPods microphone, in Python + numpy (no compiled .exe).

Port of pods-aac, the Rust decoder of Pods (MIT, see third_party/pods-LICENSE), limited like it to the
AirPods' format: ER AAC-ELD, mono,
480-sample frames, no SBR.

  python eld_decoder.py                    what the bridge runs: reads `stamp u32 LE, len u8, unit`
                                           records on stdin, writes 64 kHz mono 16-bit PCM on stdout
  python eld_decoder.py IN.eld OUT.wav     converts a capture of airpods_spike.py
  python eld_decoder.py --check            checks that it works on this system
"""

from __future__ import annotations

import math
import struct
import sys
import wave

import numpy as np

from eld_tables import CODEBOOKS, ELD_WINDOW_480

RATE = 64000
M = 480
NUM_SWB = 35
TNS_MAX_BANDS = 31
TNS_MAX_ORDER = 12
BAND_EDGES = (
    0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 64, 72, 80, 88, 96, 108, 120, 132,
    144, 156, 172, 188, 212, 240, 272, 304, 336, 368, 400, 432, 480,
)  # fmt: skip


class DecodeError(ValueError):
    pass


# ---- tables ---------------------------------------------------------------------------------------
def _lookup(book: tuple[tuple[int, int], ...], values: list) -> tuple[int, int, list]:
    """(width, mask, table): the next `width` bits index the table, which gives (bits used, value)."""
    width = max(n for n, _ in book)
    table: list = [None] * (1 << width)
    for (n, code), value in zip(book, values):
        span = 1 << (width - n)
        table[code * span : (code + 1) * span] = [(n, value)] * span
    return width, (1 << width) - 1, table


POW43 = [q ** (4 / 3) for q in range(8192)]


def _signed43(q: int) -> float:
    return math.copysign(POW43[abs(q)], q) if q else 0.0


def _build_spectral() -> tuple[tuple, list]:
    books = CODEBOOKS
    sf = _lookup(books["HCOD_SF"], [i - 60 for i in range(121)])
    spectral: list = [None]
    for cb in range(1, 12):
        symbols = range(len(books[f"CB{cb}"]))
        if cb <= 4:
            offset = 1 if cb <= 2 else 0
            quads = [(s // 27 - offset, s // 9 % 3 - offset, s // 3 % 3 - offset, s % 3 - offset) for s in symbols]
            values = [tuple(map(_signed43, q)) for q in quads]
        elif cb <= 6:
            values = [(_signed43(s // 9 - 4), _signed43(s % 9 - 4)) for s in symbols]
        elif cb <= 10:
            base = 8 if cb <= 8 else 13
            values = [(POW43[s // base], POW43[s % base]) for s in symbols]
        else:
            values = [(s // 17, s % 17) for s in symbols]  # magnitudes: 16 means an escape follows
        spectral.append(_lookup(books[f"CB{cb}"], values))
    return sf, spectral


SF_TABLE, SPECTRAL = _build_spectral()
SF_GAIN = [2.0 ** ((sf - 160) / 4) for sf in range(256)]
WINDOW = np.concatenate([ELD_WINDOW_480, np.zeros(120)]).reshape(4, M)
_n = np.arange(M) + 0.5
DCT4 = np.cos(np.pi / M * np.outer(_n, _n)) / M


# ---- decoder --------------------------------------------------------------------------------------
class Decoder:
    def __init__(self) -> None:
        self.overlap = np.zeros((3, M))
        self.seed = 0x1F2E3D4C

    def decode(self, unit: bytes) -> np.ndarray:
        """480 float samples. A malformed unit raises DecodeError and leaves the state untouched."""
        if not unit:
            raise DecodeError("empty unit")
        spec, seed = self._parse(unit)
        self.seed = seed
        c = DCT4 @ np.array(spec)
        x0 = np.concatenate([-c[119::-1], -c[:360]])
        x1 = np.concatenate([-c[360:], c[:119:-1]])
        out = x0 * WINDOW[0] + self.overlap[0]
        self.overlap[0] = x1 * WINDOW[1] + self.overlap[1]
        self.overlap[1] = -x0 * WINDOW[2] + self.overlap[2]
        self.overlap[2] = -x1 * WINDOW[3]
        return out

    def _parse(self, unit: bytes) -> tuple[list[float], int]:
        total = len(unit) * 8
        # One big integer, zero-padded so that reads near the end stay valid; overruns are checked.
        size = total + 64
        data = int.from_bytes(unit, "big") << 64
        pos = 0

        def bits(n: int) -> int:
            nonlocal pos
            pos += n
            if pos > total:
                raise DecodeError("truncated")
            return (data >> (size - pos)) & ((1 << n) - 1)

        def huff(table: tuple) -> int:
            nonlocal pos
            width, mask, entries = table
            entry = entries[(data >> (size - pos - width)) & mask]
            if entry is None:
                raise DecodeError("invalid code")
            pos += entry[0]
            if pos > total:
                raise DecodeError("truncated")
            return entry[1]

        gain = bits(8)
        max_sfb = bits(6)
        if max_sfb > NUM_SWB:
            raise DecodeError("max_sfb")

        codebooks: list[int] = []
        while len(codebooks) < max_sfb:
            cb = bits(4)
            if cb == 12:
                raise DecodeError("reserved codebook")
            length = 0
            while True:
                step = bits(5)
                length += step
                if length > max_sfb:
                    raise DecodeError("section")
                if step != 31:
                    break
            if length == 0 or len(codebooks) + length > max_sfb:
                raise DecodeError("section")
            codebooks += [cb] * length

        scales = []
        sf = gain
        noise = gain - 90
        first_noise = True
        for cb in codebooks:
            if cb == 0:
                scales.append(0)
            elif cb == 13:
                if first_noise:
                    noise += bits(9) - 256
                    first_noise = False
                else:
                    noise += huff(SF_TABLE)
                scales.append(noise)
            elif cb >= 14:
                huff(SF_TABLE)
                scales.append(0)
            else:
                sf += huff(SF_TABLE)
                if not 0 <= sf <= 255:
                    raise DecodeError("scalefactor")
                scales.append(sf)

        filters = []
        if bits(1):
            count = bits(2)
            resolution = 3 + bits(1) if count else 0
            for _ in range(count):
                length, order = bits(6), bits(5)
                if order > TNS_MAX_ORDER:
                    raise DecodeError("TNS order")
                down, coefs = 0, []
                if order:
                    down = bits(1)
                    width = resolution - bits(1)
                    for _ in range(order):
                        raw = bits(width)
                        coefs.append(raw - (1 << width) if raw >> (width - 1) else raw)
                filters.append((length, down, coefs, resolution))

        spec = [0.0] * M
        seed = self.seed
        for sfb, cb in enumerate(codebooks):
            if cb == 0 or cb >= 14:
                continue
            start, end = BAND_EDGES[sfb], BAND_EDGES[sfb + 1]
            if cb == 13:
                seed = self._noise(spec, start, end, scales[sfb], seed)
                continue
            scale = SF_GAIN[scales[sfb]]
            width, mask, entries = SPECTRAL[cb]
            step = 4 if cb <= 4 else 2
            signed = cb in (1, 2, 5, 6)
            for k in range(start, end, step):
                entry = entries[(data >> (size - pos - width)) & mask]
                if entry is None:
                    raise DecodeError("invalid code")
                pos += entry[0]
                if pos > total:
                    raise DecodeError("truncated")
                values = entry[1]
                if signed:
                    for i, v in enumerate(values, k):
                        spec[i] = v * scale
                    continue
                # Unsigned books: one sign bit after the code for each non-zero value
                signs = [bits(1) if v else 0 for v in values]
                if cb == 11:
                    magnitudes = []
                    for v in values:
                        if v == 16:
                            n = 4
                            while bits(1):
                                n += 1
                                if n > 12:
                                    raise DecodeError("escape")
                            v = (1 << n) | bits(n)
                        magnitudes.append(POW43[v])
                    values = magnitudes
                for i, (v, negative) in enumerate(zip(values, signs), k):
                    spec[i] = -v * scale if negative else v * scale

        self._tns(spec, filters, max_sfb)
        return spec, seed

    @staticmethod
    def _noise(spec: list[float], start: int, end: int, energy: int, seed: int) -> int:
        band = []
        for _ in range(start, end):
            seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
            band.append(float(seed - (1 << 32) if seed >> 31 else seed))
        power = sum(v * v for v in band)
        if power > 0:
            scale = 2.0 ** ((min(max(energy, -100), 155) - 60) / 4) / math.sqrt(power)
            spec[start:end] = [v * scale for v in band]
        return seed

    @staticmethod
    def _tns(spec: list[float], filters: list, max_sfb: int) -> None:
        limit = min(max_sfb, TNS_MAX_BANDS)
        bottom = NUM_SWB
        for length, down, coefs, resolution in filters:
            top = bottom
            bottom = max(top - length, 0)
            start, end = BAND_EDGES[min(bottom, limit)], BAND_EDGES[min(top, limit)]
            if not coefs or start >= end:
                continue
            half = 1 << (resolution - 1)
            lpc: list[float] = []
            for coef in coefs:
                rc = math.sin(coef * (math.pi / 2) / (half - 0.5 if coef >= 0 else half + 0.5))
                lpc = [a + rc * b for a, b in zip(lpc, reversed(lpc))] + [rc]
            state = [0.0] * len(lpc)
            for i in range(end - 1, start - 1, -1) if down else range(start, end):
                y = spec[i]
                for a, s in zip(lpc, state):
                    y -= a * s
                spec[i] = y
                state.insert(0, y)
                state.pop()


def decode_stream(source, sink) -> tuple[int, int]:
    """Decodes records until the source ends. Returns (units, units that could not be decoded)."""
    decoder = Decoder()
    silence = bytes(M * 2)
    last = None
    units = errors = 0
    while len(head := source.read(5)) == 5:
        stamp, length = struct.unpack("<IB", head)
        unit = source.read(length)
        if len(unit) < length:
            break
        if last is not None:
            step = (stamp - last) & 0xFFFFFFFF
            missing = max(step // 180 - 1, 0)
            if step != 180 and missing <= 8:  # fill short gaps so timing stays steady
                sink.write(silence * missing)
        last = stamp
        units += 1
        try:
            pcm = (np.clip(decoder.decode(unit), -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        except DecodeError:
            errors += 1
            pcm = silence
        sink.write(pcm)
        sink.flush()
    return units, errors


class _WavSink:
    def __init__(self, wav: wave.Wave_write) -> None:
        self.write = wav.writeframesraw

    def flush(self) -> None:
        pass


def to_wav(capture: str, out: str) -> None:
    with open(capture, "rb") as source, wave.open(out, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", ""))
        units, errors = decode_stream(source, _WavSink(wav))
        seconds = wav.tell() / RATE
    print(f"{out}: {seconds:.2f} s, {units} units, {errors} with errors")


def check() -> None:
    """Known units (from the tests of pods-aac): silence, a tone, and a cut one that must be refused."""
    decoder = Decoder()
    if decoder.decode(bytes(2)).any():
        raise SystemExit("microphone decoder: silence does not decode to silence")
    peak = np.abs(decoder.decode(bytes.fromhex("b4044250"))).max()
    if not 0.06 < peak < 0.08:
        raise SystemExit(f"microphone decoder: wrong level in the test tone ({peak:.3f})")
    try:
        decoder.decode(bytes.fromhex("b404"))
    except DecodeError:
        return
    raise SystemExit("microphone decoder: it accepts a cut unit")


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        check()
        sys.exit(0)
    if len(sys.argv) == 3:
        to_wav(*sys.argv[1:])
        sys.exit(0)
    if len(sys.argv) != 1:
        sys.exit(__doc__)
    try:
        decode_stream(sys.stdin.buffer, sys.stdout.buffer)
    except (BrokenPipeError, OSError, KeyboardInterrupt):
        pass
