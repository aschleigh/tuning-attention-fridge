"""Breathe the apartment. Your breath moves through a recorded day; hold it and
the house freezes on that moment until you breathe again.

    python breathe.py sounds/day_strings.wav            # live: mic in, sound out
    python breathe.py sounds/day_strings.wav --test     # offline check, no mic

USE HEADPHONES. Through speakers the mic hears the playback and takes it for
breath.

How it works
------------
Breath is sensed as the loudness of air noise at the mic. A short calibration
learns two levels: the room while you hold your breath, and your normal
breathing. Between them, breath maps 0..1.

Playback is granular: short overlapping grains are read from a playhead in the
source file. The playhead advances at a speed set by your breath (deeper =
faster through the day). When you hold your breath the playhead stops, but the
grains keep sounding around that instant -- the moment hangs, at its own
pitch, until you breathe again.
"""

import argparse
import sys
import time

import numpy as np

SR = 48000
BLOCK = 512


class Breath:
    """Mic block -> smoothed breath level 0..1 and a held/not-held state."""

    # release is short on purpose: on a log scale the envelope needs ~4.6
    # time-constants to fall from breathing to the floor, and every one of
    # those is playhead drift after you stop breathing.
    def __init__(self, floor=1e-4, normal=1e-2, hold_s=0.8, attack=0.05, release=0.1):
        self.floor, self.normal = floor, normal
        self.env = 0.0
        self.level = 0.0
        self.quiet_for = 0.0
        self.hold_s = hold_s
        dt = BLOCK / SR
        self.a_up = 1 - np.exp(-dt / attack)
        self.a_dn = 1 - np.exp(-dt / release)

    @staticmethod
    def rms(x):
        # first difference = gentle highpass: breath is hiss, room hum is low
        d = np.diff(x, prepend=x[:1])
        return float(np.sqrt(np.mean(d * d) + 1e-12))

    def update(self, x):
        r = self.rms(x)
        a = self.a_up if r > self.env else self.a_dn
        self.env += a * (r - self.env)
        # log scale between the calibrated floor and normal breathing
        lo, hi = np.log(self.floor * 1.5), np.log(self.normal)
        self.level = float(np.clip((np.log(self.env + 1e-12) - lo) / (hi - lo), 0, 1.5))
        self.quiet_for = self.quiet_for + BLOCK / SR if self.level < 0.12 else 0.0
        return self.level

    @property
    def held(self):
        return self.quiet_for >= self.hold_s


class BreathClock:
    """Breath RATE -> playhead speed. Each breath advances the day one step.

    Every breath onset adds exactly `per_breath` seconds of source to a target.
    The playhead glides toward the target over ~70% of your recent breath
    period, so slow breathing is a slow continuous glide, fast breathing a fast
    one, and N breaths always move the day N steps regardless of depth.
    Holding the breath cancels whatever glide is left: the freeze is immediate.

    Mic breath noise often shows inhale and exhale as two bumps; each counts as
    a step. That is consistent, so rate still maps cleanly.
    """

    ON, OFF = 0.35, 0.18

    def __init__(self, per_breath=1.5, max_speed=8.0):
        self.per_breath = per_breath
        self.max_speed = max_speed
        self.period = 4.0            # recent seconds between breath onsets
        self.target = 0.0            # source seconds owed by breaths so far
        self.played = 0.0            # source seconds actually moved
        self.in_breath = False
        self.onsets = []             # times of breath onsets, for the bpm readout
        self.t = 0.0

    def update(self, level, held):
        dt = BLOCK / SR
        self.t += dt
        if not self.in_breath and level > self.ON:
            self.in_breath = True
            if self.onsets:
                gap = self.t - self.onsets[-1]
                if gap < 20:         # not the first breath after a long hold
                    self.period = float(np.clip(0.6 * self.period + 0.4 * gap, 0.8, 15.0))
            self.onsets = [o for o in self.onsets if self.t - o < 30] + [self.t]
            self.target += self.per_breath
        elif self.in_breath and level < self.OFF:
            self.in_breath = False
        if held:
            self.target = self.played    # drop the rest of the glide
            return 0.0
        remaining = self.target - self.played
        speed = min(max(remaining, 0.0) / (0.7 * self.period) * 1.5, self.max_speed)
        self.played += speed * dt
        return speed

    @property
    def bpm(self):
        o = self.onsets
        if len(o) < 2:
            return 0.0
        return 60.0 * (len(o) - 1) / (o[-1] - o[0])


class Grains:
    """Granular reader with a breath-driven playhead."""

    def __init__(self, src, grain_s=0.12, hop_s=0.03, jitter_s=0.04):
        self.src = src.astype(np.float32)
        self.n = len(src)
        self.glen = int(grain_s * SR)
        self.hop = int(hop_s * SR)
        self.jit = int(jitter_s * SR)
        self.win = np.hanning(self.glen).astype(np.float32)
        self.pos = 0.0               # playhead, samples into the source
        self.speed = 0.0             # smoothed, source-seconds per real second
        self.next_grain = 0
        self.active = []             # [read_start, out_offset]
        self.rng = np.random.default_rng(0)
        self.gain = 0.0

    def process(self, target, level, held):
        # target speed comes from the BreathClock; 0 when held (frozen)
        self.speed += 0.15 * (target - self.speed)
        self.pos = (self.pos + self.speed * BLOCK) % self.n

        # frozen moments hang slightly quieter and denser; moving ones breathe
        target_gain = 0.8 if held else 0.55 + 0.45 * min(level, 1.0)
        self.gain += 0.05 * (target_gain - self.gain)

        out = np.zeros(BLOCK, dtype=np.float32)
        while self.next_grain < BLOCK:
            start = int(self.pos) + int(self.rng.integers(-self.jit, self.jit + 1))
            self.active.append([start % self.n, self.next_grain])
            self.next_grain += self.hop
        self.next_grain -= BLOCK

        keep = []
        for g in self.active:
            start, off = g
            # samples of this grain that land in this block
            g0 = max(0, -off)
            g1 = min(self.glen, BLOCK - off)
            if g1 > g0:
                idx = (start + np.arange(g0, g1)) % self.n
                out[off + g0: off + g1] += self.src[idx] * self.win[g0:g1]
            g[1] = off - BLOCK
            if g[1] + self.glen > 0:
                keep.append(g)
        self.active = keep
        # overlap of glen/hop grains, normalise roughly
        out *= self.gain * (self.hop / self.glen) * 2.0
        return out


def load(path):
    import soundfile as sf
    x, sr = sf.read(path, dtype="float32", always_2d=False)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr != SR:
        k = int(round(len(x) * SR / sr))
        x = np.interp(np.linspace(0, len(x) - 1, k), np.arange(len(x)), x).astype(np.float32)
    return x / (np.max(np.abs(x)) + 1e-9) * 0.9


def start_pos(src, start):
    """Playhead start in samples. Default: just before the first sound, since a
    rendered day begins with the silent night."""
    if start is not None:
        return float(start * SR)
    loud = np.flatnonzero(np.abs(src) > 0.02 * np.max(np.abs(src)))
    return float(max(loud[0] - SR, 0)) if loud.size else 0.0


def calibrate(sd, device):
    def record(secs):
        return sd.rec(int(secs * SR), samplerate=SR, channels=1, device=device,
                      dtype="float32", blocking=True)[:, 0]

    def level(x):
        blocks = x[: len(x) // BLOCK * BLOCK].reshape(-1, BLOCK)
        return np.array([Breath.rms(b) for b in blocks])

    print("\n[breathe] calibration. Put the mic about an arm's length away or closer.")
    input("  1/2  Press Enter, then HOLD your breath for 4 seconds...")
    floor = float(np.percentile(level(record(4)), 50))
    input("  2/2  Press Enter, then BREATHE normally (through the mouth helps) for 6 seconds...")
    normal = float(np.percentile(level(record(6)), 80))
    if normal < floor * 2:
        print(f"  ! breathing ({normal:.2e}) is barely louder than holding ({floor:.2e}).")
        print("    Move closer to the mic, or breathe through your mouth, and run again.")
    print(f"[breathe] floor {floor:.2e}   normal {normal:.2e}   ratio {normal / floor:.1f}x\n")
    return floor, normal


def live(args, src):
    import sounddevice as sd
    floor, normal = (args.floor, args.normal) if args.floor else calibrate(sd, args.input)
    breath = Breath(floor, normal, hold_s=args.hold)
    clock = BreathClock(args.per_breath, args.max_speed)
    grains = Grains(src)
    grains.pos = start_pos(src, args.start)
    state = {"level": 0.0, "held": False}

    def cb(indata, outdata, frames, t, status):
        lvl = breath.update(indata[:, 0])
        out = grains.process(clock.update(lvl, breath.held), lvl, breath.held)
        outdata[:, 0] = out
        if outdata.shape[1] > 1:
            outdata[:, 1] = out
        state["level"], state["held"] = lvl, breath.held

    print("[breathe] running. Breathe to move through the day; hold to freeze. Ctrl-C to stop.")
    with sd.Stream(samplerate=SR, blocksize=BLOCK, channels=(1, 2),
                   device=(args.input, args.output), dtype="float32", callback=cb):
        try:
            while True:
                time.sleep(0.1)
                pct = grains.pos / len(src) * 100
                bar = "#" * int(min(state["level"], 1.0) * 30)
                tag = "  FROZEN " if state["held"] else f"  x{grains.speed:4.2f} "
                sys.stdout.write(f"\r  {pct:5.1f}% through the day {tag} "
                                 f"{clock.bpm:4.1f} breaths/min |{bar:<30}|")
                sys.stdout.flush()
        except KeyboardInterrupt:
            print("\n[breathe] stopped")


def test(args, src):
    """Fake breathing at different rates and depths -> WAV + a progress table."""
    import soundfile as sf
    rng = np.random.default_rng(1)
    floor, normal = 1e-4, 1e-2
    breath = Breath(floor, normal, hold_s=args.hold)
    clock = BreathClock(args.per_breath, args.max_speed)
    grains = Grains(src)
    grains.pos = start_pos(src, args.start)
    # (seconds, depth 0..1, breaths per minute). One "breath" here is one
    # airflow bump; a real inhale+exhale at the mic is often two.
    plan = [(15, 0.7, 12), (15, 0.7, 24), (15, 0.7, 6), (4, 0.0, 0),
            (15, 1.0, 12), (15, 0.4, 12)]
    out, log = [], []
    for secs, depth, bpm in plan:
        for b in range(int(secs * SR / BLOCK)):
            tt = b * BLOCK / SR
            ph = (tt * bpm / 60.0) % 1.0
            # breath = a bump of airflow for 60% of the cycle, then a pause
            bump = np.sin(np.pi * ph / 0.6) ** 2 if ph < 0.6 else 0.0
            amp = floor + (normal - floor) * depth * bump
            mic = rng.standard_normal(BLOCK).astype(np.float32) * amp
            lvl = breath.update(mic)
            spd = clock.update(lvl, breath.held)
            out.append(grains.process(spd, lvl, breath.held))
            log.append((grains.pos / SR, breath.held))
    y = np.concatenate(out)
    sf.write(args.test_out, y, SR)
    t = 0.0
    print(f"  {'real time':>11}  {'breathing':<22} {'day advanced':>13}   per breath")
    for secs, depth, bpm in plan:
        i0 = min(int(t * SR / BLOCK), len(log) - 1)
        i1 = min(int((t + secs) * SR / BLOCK) - 1, len(log) - 1)
        adv = log[i1][0] - log[i0][0]
        what = "HELD" if bpm == 0 else f"{bpm:2d}/min, depth {depth:.1f}"
        per = f"{adv / (secs * bpm / 60):.2f} s" if bpm else "-"
        print(f"  {t:4.0f}-{t+secs:<4.0f}s  {what:<22} {adv:10.1f} s   {per}")
        t += secs
    print(f"[test] wrote {args.test_out} ({len(y)/SR:.1f} s), peak {np.max(np.abs(y)):.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", help="WAV of the day to breathe through")
    ap.add_argument("--input", type=int, default=None, help="mic device index (see --list)")
    ap.add_argument("--output", type=int, default=None, help="output device index")
    ap.add_argument("--list", action="store_true", help="list audio devices and exit")
    ap.add_argument("--hold", type=float, default=0.8, help="quiet this long = held, s")
    ap.add_argument("--per-breath", type=float, default=1.5,
                    help="seconds of the source each breath moves through")
    ap.add_argument("--max-speed", type=float, default=8.0,
                    help="cap on playhead speed (x real time)")
    ap.add_argument("--start", type=float, default=None,
                    help="start this many seconds into the source (default: first sound)")
    ap.add_argument("--floor", type=float, help="skip calibration: held level")
    ap.add_argument("--normal", type=float, help="skip calibration: breathing level")
    ap.add_argument("--test", action="store_true", help="offline run with fake breath")
    ap.add_argument("--test-out", default="sounds/breathe_test.wav")
    args = ap.parse_args()

    if args.list:
        import sounddevice as sd
        print(sd.query_devices())
        return
    src = load(args.source)
    print(f"[breathe] source {args.source}: {len(src)/SR:.0f} s")
    (test if args.test else live)(args, src)


if __name__ == "__main__":
    main()
