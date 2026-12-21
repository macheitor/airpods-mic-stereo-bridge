"""Minimal ctypes binding to libsbc (the SBC encoder BlueZ and PipeWire use), for an A2DP source.

On Linux the library is libsbc.so.1 (package libsbc1). On Windows a build of libsbc (sbc.dll)
next to the program would do the same job.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import pathlib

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


def _load() -> ctypes.CDLL:
    # Windows: sbc.dll next to this file (built by tools/sbc-win/build-sbc.cmd). Python does not
    # search the script's folder for DLLs, so give the full path.
    local = pathlib.Path(__file__).resolve().parent / "sbc.dll"
    for name in ("libsbc.so.1", ctypes.util.find_library("sbc"), str(local)):
        if name:
            try:
                return ctypes.CDLL(name)
            except OSError:
                continue
    raise OSError("libsbc not found (Linux: install libsbc1; Windows: run tools\\sbc-win\\build-sbc.cmd)")


_lib = _load()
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


class SbcEncoder:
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
