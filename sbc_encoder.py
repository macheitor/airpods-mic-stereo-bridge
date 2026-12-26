"""SBC encoder for the A2DP source: libsbc (the one BlueZ and PipeWire use) or, without it, numpy.

On Linux the library is libsbc.so.1 (package libsbc1). Windows needs nothing: PythonSbcEncoder covers
the only format the bridge sends. A locally built sbc.dll next to this file (tools/sbc-win) is used if
it is there and Windows lets it load; it only saves some CPU.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import functools
import math
import pathlib

import numpy as np

FREQ = {16000: 0, 32000: 1, 44100: 2, 48000: 3}
BLOCKS = {4: 0, 8: 1, 12: 2, 16: 3}
SUBBANDS = {4: 0, 8: 1}
MODE = {"mono": 0, "dual": 1, "stereo": 2, "joint": 3}
ALLOCATION = {"loudness": 0, "snr": 1}
SBC_LE = 0x00


class _Sbc(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_ulong),
        ("frequency", ctypes.c_uint8),
        ("blocks", ctypes.c_uint8),
        ("subbands", ctypes.c_uint8),
        ("mode", ctypes.c_uint8),
        ("allocation", ctypes.c_uint8),
        ("bitpool", ctypes.c_uint8),
        ("endian", ctypes.c_uint8),
        ("priv", ctypes.c_void_p),
        ("priv_alloc_base", ctypes.c_void_p),
    ]


def _load() -> ctypes.CDLL | None:
    # Windows: Python does not search the script's folder for DLLs, so give the full path.
    local = pathlib.Path(__file__).resolve().parent / "sbc.dll"
    for name in ("libsbc.so.1", ctypes.util.find_library("sbc"), str(local)):
        if name:
            try:
                return ctypes.CDLL(name)
            except OSError:  # missing, or blocked by Smart App Control
                continue
    return None


_lib = _load()
if _lib:
    _lib.sbc_init.argtypes = [ctypes.POINTER(_Sbc), ctypes.c_ulong]
    _lib.sbc_encode.argtypes = [
        ctypes.POINTER(_Sbc),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_ssize_t),
    ]
    _lib.sbc_encode.restype = ctypes.c_ssize_t
    _lib.sbc_get_codesize.argtypes = [ctypes.POINTER(_Sbc)]
    _lib.sbc_get_codesize.restype = ctypes.c_size_t
    _lib.sbc_get_frame_length.argtypes = [ctypes.POINTER(_Sbc)]
    _lib.sbc_get_frame_length.restype = ctypes.c_size_t
    _lib.sbc_finish.argtypes = [ctypes.POINTER(_Sbc)]


class LibSbcEncoder:
    """Encodes interleaved 16-bit little-endian PCM into SBC frames."""

    def __init__(
        self,
        rate: int = 48000,
        mode: str = "joint",
        bitpool: int = 53,
        blocks: int = 16,
        subbands: int = 8,
        allocation: str = "loudness",
    ) -> None:
        self._sbc = _Sbc()
        if _lib.sbc_init(ctypes.byref(self._sbc), 0) != 0:
            raise OSError("sbc_init failed")
        self._sbc.frequency = FREQ[rate]
        self._sbc.blocks = BLOCKS[blocks]
        self._sbc.subbands = SUBBANDS[subbands]
        self._sbc.mode = MODE[mode]
        self._sbc.allocation = ALLOCATION[allocation]
        self._sbc.bitpool = bitpool
        self._sbc.endian = SBC_LE
        self.rate = rate
        self.channels = 1 if mode == "mono" else 2
        self.codesize = _lib.sbc_get_codesize(ctypes.byref(self._sbc))  # PCM bytes per frame
        self.frame_length = _lib.sbc_get_frame_length(ctypes.byref(self._sbc))  # SBC bytes per frame
        self.samples_per_frame = blocks * subbands
        self._out = ctypes.create_string_buffer(self.frame_length + 16)

    def encode_frame(self, pcm: bytes) -> bytes:
        """Encode exactly one frame's worth of PCM (self.codesize bytes)."""
        assert len(pcm) == self.codesize
        written = ctypes.c_ssize_t(0)
        consumed = _lib.sbc_encode(
            ctypes.byref(self._sbc), pcm, len(pcm), self._out, len(self._out), ctypes.byref(written)
        )
        if consumed < 0:
            raise OSError(f"sbc_encode failed: {consumed}")
        return self._out.raw[: written.value]

    def close(self) -> None:
        _lib.sbc_finish(ctypes.byref(self._sbc))

    @property
    def bitrate(self) -> float:
        return self.frame_length * 8 * self.rate / self.samples_per_frame


# ---- the same in numpy ----------------------------------------------------------------------------
# A2DP specification, appendix B: 8-subband prototype filter and loudness offsets per sampling rate
PROTO_8 = np.array([
    0.00000000e+00, 1.56575398e-04, 3.43256425e-04, 5.54620202e-04, 8.23919506e-04,
    1.13992507e-03, 1.47640169e-03, 1.78371725e-03, 2.01182542e-03, 2.10371989e-03,
    1.99454554e-03, 1.61656283e-03, 9.02154502e-04, -1.78805361e-04, -1.64973098e-03,
    -3.49717454e-03, 5.65949473e-03, 8.02941163e-03, 1.04584443e-02, 1.27472335e-02,
    1.46525263e-02, 1.59045603e-02, 1.62208471e-02, 1.53184106e-02, 1.29371806e-02,
    8.85757540e-03, 2.92408442e-03, -4.91578024e-03, -1.46404076e-02, -2.61098752e-02,
    -3.90751381e-02, -5.31873032e-02, 6.79989431e-02, 8.29847578e-02, 9.75753918e-02,
    1.11196689e-01, 1.23264548e-01, 1.33264415e-01, 1.40753505e-01, 1.45389847e-01,
    1.46955068e-01, 1.45389847e-01, 1.40753505e-01, 1.33264415e-01, 1.23264548e-01,
    1.11196689e-01, 9.75753918e-02, 8.29847578e-02, -6.79989431e-02, -5.31873032e-02,
    -3.90751381e-02, -2.61098752e-02, -1.46404076e-02, -4.91578024e-03, 2.92408442e-03,
    8.85757540e-03, 1.29371806e-02, 1.53184106e-02, 1.62208471e-02, 1.59045603e-02,
    1.46525263e-02, 1.27472335e-02, 1.04584443e-02, 8.02941163e-03, -5.65949473e-03,
    -3.49717454e-03, -1.64973098e-03, -1.78805361e-04, 9.02154502e-04, 1.61656283e-03,
    1.99454554e-03, 2.10371989e-03, 2.01182542e-03, 1.78371725e-03, 1.47640169e-03,
    1.13992507e-03, 8.23919506e-04, 5.54620202e-04, 3.43256425e-04, 1.56575398e-04,
])  # fmt: skip
OFFSET_8 = {
    16000: (-2, 0, 0, 0, 0, 0, 0, 1),
    32000: (-3, 0, 0, 0, 0, 0, 1, 2),
    44100: (-4, 0, 0, 0, 0, 0, 1, 2),
    48000: (-4, 0, 0, 0, 0, 0, 1, 2),
}
# Analysis filterbank as one matrix: 80 samples, newest first -> 8 subbands
ANALYSIS = PROTO_8[:, None] * np.cos(np.pi / 16 * np.outer(np.arange(80) % 16 - 4, 2 * np.arange(8) + 1))
HISTORY = 72
WINDOWS = HISTORY + 7 + 8 * np.arange(16)[:, None] - np.arange(80)


def _crc8(data: bytes) -> int:
    crc = 0x0F
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1D if crc & 0x80 else crc << 1) & 0xFF
    return crc


def _allocate(scale_factors: tuple[int, ...], offsets: tuple[int, ...], bitpool: int) -> list[int]:
    """Bits per sample of each subband, left channel first (joint stereo, loudness allocation)."""
    need = []
    for i, sf in enumerate(scale_factors):
        loudness = sf - offsets[i % 8]
        need.append(-5 if sf == 0 else loudness // 2 if loudness > 0 else loudness)
    # Lower the threshold one bit at a time while everything above it still fits in the bitpool
    used = 0
    level = max(max(need), 0)
    while True:
        cost = sum(1 if level + 1 < n < level + 16 else 2 if n == level + 1 else 0 for n in need)
        if used + cost > bitpool:
            break
        used += cost
        level -= 1
        if used == bitpool:
            break
    bits = [min(n - level, 16) if n >= level + 2 else 0 for n in need]
    # Hand out what is left, from the lowest subband up, alternating channels
    order = [sb + 8 * ch for sb in range(8) for ch in range(2)]
    for i in order:
        if used >= bitpool:
            break
        if 2 <= bits[i] < 16:
            bits[i] += 1
            used += 1
        elif need[i] == level + 1 and bitpool > used + 1:
            bits[i] = 2
            used += 2
    for i in order:
        if used >= bitpool:
            break
        if bits[i] < 16:
            bits[i] += 1
            used += 1
    return bits


class PythonSbcEncoder:
    """Same interface, for joint stereo, 16 blocks, 8 subbands and loudness allocation only."""

    def __init__(
        self,
        rate: int = 48000,
        mode: str = "joint",
        bitpool: int = 53,
        blocks: int = 16,
        subbands: int = 8,
        allocation: str = "loudness",
    ) -> None:
        if (mode, blocks, subbands, allocation) != ("joint", 16, 8, "loudness") or not 2 <= bitpool <= 250:
            raise ValueError("SBC format not supported without libsbc")
        self.rate = rate
        self.channels = 2
        self.bitpool = bitpool
        self.samples_per_frame = blocks * subbands
        self.codesize = self.samples_per_frame * 4
        self.frame_length = 4 + 8 + math.ceil((subbands + blocks * bitpool) / 8)
        self._header = bytes([FREQ[rate] << 6 | BLOCKS[blocks] << 4 | MODE[mode] << 2 | SUBBANDS[subbands], bitpool])
        self._history = np.zeros((HISTORY + self.samples_per_frame, 2))
        self._layout = functools.lru_cache(maxsize=4096)(self._make_layout)

    def _make_layout(self, scale_factors: tuple[int, ...]):
        """What depends only on the scale factors: levels, step sizes and where every bit goes."""
        bits = np.array(_allocate(scale_factors, OFFSET_8[self.rate], self.bitpool))
        levels = (1 << bits) - 1.0
        steps = 2.0 ** (np.array(scale_factors) + 1)
        which = np.repeat(np.arange(16), bits)
        shifts = np.concatenate([np.arange(n - 1, -1, -1) for n in bits])
        return levels / (2 * steps), steps, levels, which, shifts

    def encode_frame(self, pcm: bytes) -> bytes:
        """Encode exactly one frame's worth of PCM (self.codesize bytes)."""
        assert len(pcm) == self.codesize
        history = self._history
        history[:HISTORY] = history[-HISTORY:]
        history[HISTORY:] = np.frombuffer(pcm, "<i2").reshape(-1, 2)
        # samples[block, channel, subband]
        samples = np.stack([history[:, 0][WINDOWS] @ ANALYSIS, history[:, 1][WINDOWS] @ ANALYSIS], axis=1)

        mid_side = np.stack([samples[:, 0] + samples[:, 1], samples[:, 0] - samples[:, 1]], axis=1) / 2
        plain = np.clip(np.frexp(np.abs(samples).max(axis=0))[1] - 1, 0, 15)
        joint = np.clip(np.frexp(np.abs(mid_side).max(axis=0))[1] - 1, 0, 15)
        use_joint = plain.sum(axis=0) > joint.sum(axis=0)
        use_joint[7] = False  # the last subband never uses joint stereo
        scale_factors = np.where(use_joint, joint, plain).ravel().tolist()
        samples = np.where(use_joint, mid_side, samples).reshape(16, 16)

        side_info = np.packbits(use_joint).tobytes() + bytes(
            scale_factors[i] << 4 | scale_factors[i + 1] for i in range(0, 16, 2)
        )
        gain, steps, levels, which, shifts = self._layout(tuple(scale_factors))
        quantized = np.minimum((samples + steps) * gain, levels).astype(np.int64)
        body = np.packbits(((quantized[:, which] >> shifts) & 1).astype(np.uint8)).tobytes()
        return b"\x9c" + self._header + bytes([_crc8(self._header + side_info)]) + side_info + body

    def close(self) -> None:
        pass

    @property
    def bitrate(self) -> float:
        return self.frame_length * 8 * self.rate / self.samples_per_frame


SbcEncoder = LibSbcEncoder if _lib else PythonSbcEncoder
