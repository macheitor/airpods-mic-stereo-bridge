"""AAC-ELD decoder for the AirPods microphone, in Python + numpy (no compiled .exe).

Port of third_party/pods-aac (MIT, from Pods), limited like it to the AirPods' format: ER AAC-ELD, mono,
480-sample frames, no SBR. Run as a script it is a drop-in replacement for eld2pcm: it reads
`stamp u32 LE, len u8, unit` records on stdin and writes 64 kHz mono 16-bit PCM on stdout.

The Huffman codebooks and the window are read from the Rust sources in third_party/pods-aac.
"""

from __future__ import annotations

import math
import pathlib
import re
import struct
import sys

import numpy as np

M = 480
NUM_SWB = 35
TNS_MAX_BANDS = 31
TNS_MAX_ORDER = 12
BAND_EDGES = (
    0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 64, 72, 80, 88, 96, 108, 120, 132,
    144, 156, 172, 188, 212, 240, 272, 304, 336, 368, 400, 432, 480,
)  # fmt: skip
TABLES = pathlib.Path(__file__).resolve().parent / "third_party/pods-aac/src/tables"


class DecodeError(ValueError):
    pass


# ---- tables ---------------------------------------------------------------------------------------
def _load_codebooks() -> dict[str, list[tuple[int, int]]]:
    text = (TABLES / "huffman.rs").read_text(encoding="utf-8")
    books = {}
    for name, count, body in re.findall(r"const (\w+): \[\(u8, u\d+\); (\d+)\] = \[(.*?)\];", text, re.S):
        books[name] = [(int(n), int(code, 16)) for n, code in re.findall(r"\((\d+), 0x([0-9a-f]+)\)", body)]
        if len(books[name]) != int(count):
            raise RuntimeError(f"unexpected contents in {TABLES / 'huffman.rs'}: {name}")
    return books


def _load_window() -> np.ndarray:
    text = (TABLES / "window.rs").read_text(encoding="utf-8")
    body = re.search(r"ELD_WINDOW_480: \[f64; 1800\] = \[(.*?)\];", text, re.S).group(1)
    window = np.array([float(x) for x in re.findall(r"-?\d+\.\d+", body)])
    if len(window) != 1800:
        raise RuntimeError(f"unexpected contents in {TABLES / 'window.rs'}")
    return np.concatenate([window, np.zeros(120)]).reshape(4, M)


def _lookup(book: list[tuple[int, int]], values: list) -> tuple[int, int, list]:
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
    books = _load_codebooks()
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
WINDOW = _load_window()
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


def main() -> None:
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    decoder = Decoder()
    silence = bytes(M * 2)
    last = None
    while len(head := stdin.read(5)) == 5:
        stamp, length = struct.unpack("<IB", head)
        unit = stdin.read(length)
        if len(unit) < length:
            return
        if last is not None:
            step = (stamp - last) & 0xFFFFFFFF
            missing = max(step // 180 - 1, 0)
            if step != 180 and missing <= 8:  # fill short gaps so timing stays steady
                stdout.write(silence * missing)
        last = stamp
        try:
            pcm = (np.clip(decoder.decode(unit), -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        except DecodeError:
            pcm = silence
        stdout.write(pcm)
        stdout.flush()


if __name__ == "__main__":
    if "--check" in sys.argv:  # reaching this line means numpy and the tables loaded
        sys.exit(0)
    try:
        main()
    except (BrokenPipeError, OSError, KeyboardInterrupt):
        pass
