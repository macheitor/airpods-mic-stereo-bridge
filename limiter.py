"""Undoes the system's volume on the captured sound without ever clipping it (both backends use it)."""

from __future__ import annotations

import numpy as np


class Compensator:
    """samples * gain, gain being what undoes the slider's attenuation.

    The slider is only read a few times a second: right after it goes up, what we capture is already
    louder while gain is still the old, larger one, and the product would be far over full scale (a
    burst of distortion). Undoing the attenuation cannot give more than full scale, so when it does
    the gain is held down to what fits, and let go little by little.
    """

    RELEASE_S = 0.5

    def __init__(self, rate: int, channels: int = 2) -> None:
        self.release = 1.0 / (self.RELEASE_S * rate * channels)  # per sample
        self.gain = 1.0
        self.limit = 1.0  # extra gain that keeps it within full scale

    def apply(self, samples: np.ndarray, gain: float) -> np.ndarray:
        if gain != self.gain:  # the slider was read again: lower, so keep the level where the limit had it
            self.limit = min(1.0, self.limit * self.gain / gain) if 0 < gain < self.gain else 1.0
            self.gain = gain
        if gain <= 1.0 or not samples.size:
            self.limit = 1.0
            return samples * gain
        out = samples * gain
        peak = float(np.abs(out).max())
        fits = 1.0 / peak if peak > 1.0 else 1.0
        if fits < self.limit:
            self.limit = fits  # at once, for the whole block
        if self.limit >= 1.0:
            return out
        end = min(fits, self.limit + self.release * samples.size)
        out = out * np.linspace(self.limit, end, samples.size, dtype=np.float32)
        self.limit = end
        return out
