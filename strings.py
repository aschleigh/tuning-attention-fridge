"""Bowed-string voice for compose.py. numpy only.

THE MAPPING (one door opening -> one bowed note)
------------------------------------------------
  how FAR the door opens   (extent_deg)     -> PITCH
  how FAST it is pulled    (peak_open_dps)  -> LOUDNESS + BRIGHTNESS (bow pressure)
  how LONG it stays open   (duration)       -> NOTE LENGTH
  how HARD it is shut      (close_decel)    -> PIZZICATO SNAP at the end

Defaults are absolute, so the same gesture always gives the same note:

  pitch:  every 22.5 deg of swing = one octave, 0 deg = C2 (65 Hz)
          -> 1 deg is about half a semitone, so small differences are audible
  speed:  10 deg/s = pianissimo, dark (sul tasto)
          300 deg/s = fortissimo, bright and gritty (sul ponticello)

With --curve stretch|rank in compose.py, pitch and speed are instead spread over
the session's own range (see compose.normalize).
"""

import numpy as np

C2 = 65.41


def controls_absolute(e, deg_per_octave=22.5, v_lo=10.0, v_hi=300.0):
    """Gesture -> (pitch Hz, effort 0..1) on fixed physical scales."""
    f0 = C2 * 2 ** (float(e.get("extent_deg", 45.0)) / deg_per_octave)
    v = max(float(e.get("peak_open_dps", 50.0)), 1e-3)
    effort = np.clip(np.log(v / v_lo) / np.log(v_hi / v_lo), 0.0, 1.0)
    return float(f0), float(effort)


def _body(x, sr):
    """Violin-family body: a few resonances plus the 2-3 kHz 'bridge hill'."""
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / sr)
    resp = 0.35 * np.ones_like(f)
    for fc, bw, g in ((280, 60, 1.0), (460, 90, 0.8), (1000, 250, 0.45),
                      (2600, 700, 0.9), (4500, 1200, 0.3)):
        resp += g * np.exp(-0.5 * ((f - fc) / bw) ** 2)
    resp *= 1.0 / (1.0 + (f / 9000.0) ** 4)          # top-end rolloff
    resp *= np.clip(f / 60.0, 0, 1)                  # no sub-rumble
    return np.fft.irfft(X * resp, n=len(x))


def _bowed(f0, n, sr, effort, rng, detune_cents=0.0):
    t = np.arange(n) / sr
    f = f0 * 2 ** (detune_cents / 1200)
    # vibrato fades in after the bow settles, like a player
    vib_on = np.clip((t - 0.25) / 0.4, 0, 1)
    vib = 1 + vib_on * 0.0045 * np.sin(2 * np.pi * (5.3 + rng.normal(0, 0.15)) * t)
    phase = 2 * np.pi * f * np.cumsum(vib) / sr
    # bow pressure: soft -> steep harmonic rolloff (dark), hard -> sawtooth-ish
    rolloff = 2.2 - 1.3 * effort
    x = np.zeros(n)
    k_max = int(min(60, (sr * 0.45) // f))
    for k in range(1, k_max + 1):
        a = k ** -rolloff * (1 + 0.15 * rng.standard_normal())
        x += a * np.sin(k * phase + rng.uniform(0, 2 * np.pi))
    # bow hair noise, more of it when pressing hard
    noise = rng.standard_normal(n)
    noise = np.convolve(noise, [1, -0.9], mode="same")  # crude highpass
    x += (0.004 + 0.03 * effort ** 2) * noise * np.abs(np.sin(phase / 2))
    return x


def _pizz(f0, sr, strength, rng):
    """Karplus-Strong pluck: the door shutting, as a snapped string."""
    n = int(1.2 * sr)
    p = max(int(sr / f0), 2)
    buf = rng.uniform(-1, 1, p)
    out = np.empty(n)
    for i in range(n):
        out[i] = buf[i % p]
        buf[i % p] = 0.996 * 0.5 * (buf[i % p] + buf[(i + 1) % p])
    return out * strength


def render(e, sr, f0=None, effort=None, voices=3, length_scale=1.0):
    """One door opening -> one bowed note (float32, peak-normalized later by caller)."""
    rng = np.random.default_rng(int(e.get("t_start", 0)) % 2**31)
    if f0 is None or effort is None:
        f0_abs, eff_abs = controls_absolute(e)
        f0 = f0_abs if f0 is None else f0
        effort = eff_abs if effort is None else effort

    dur = float(np.clip(e.get("duration", 3.0) * length_scale, 0.6, 20.0))
    n = int(dur * sr)

    x = np.zeros(n)
    for v in range(voices):                     # small section, slightly detuned
        cents = 0.0 if v == 0 else rng.normal(0, 7)
        delay = 0 if v == 0 else int(rng.uniform(0.005, 0.03) * sr)
        xv = _bowed(f0, n, sr, effort, rng, cents)
        x[delay:] += xv[: n - delay] / voices
    x = _body(x, sr)

    # envelope: harder pulls bite faster
    t = np.arange(n) / sr
    attack = 0.35 - 0.3 * effort
    release = min(0.6, 0.3 * dur)
    env = np.clip(t / attack, 0, 1) ** 1.5 * np.clip((dur - t) / release, 0, 1)
    x *= env / (np.max(np.abs(x * env)) + 1e-9)

    # loudness: pp (-30 dB) .. ff (0 dB)
    x *= 10 ** ((-30 + 30 * effort) / 20)

    # the shut: pizzicato snap at the same pitch, louder for harder slams
    slam = float(e.get("close_decel", 0.0))
    strength = float(np.clip(np.log1p(slam) / np.log1p(8.0), 0, 1.2))
    if strength > 0.02:
        snap = _pizz(f0, sr, 0.8 * strength, rng)
        out = np.zeros(n + len(snap))
        out[:n] = x
        out[n - int(0.05 * sr): n - int(0.05 * sr) + len(snap)] += snap
        x = out
    return x.astype(np.float32)
