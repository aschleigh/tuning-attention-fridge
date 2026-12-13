"""Breathe through a day of the apartment, one step of time per breath.

    python breathe.py live_events.csv                       # live, mic in
    python breathe.py fridge=ev_fridge.csv kettle=ev_kettle.csv --step 1
    python breathe.py day_events.csv --test                 # offline, fake breath

Each breath moves the day's clock forward one step (default 1 minute). Most
breaths land on minutes where nothing happened, and the clock just ticks on.
When a breath steps over a minute in which something moved -- the fridge
opened, the kettle poured -- that movement sounds, at its own natural length.
You cannot skip the empty hours; you can only breathe through them.

Hold your breath and whatever is sounding freezes on that instant until you
breathe again. The clock does not move while you hold.

Headphones are best. Through speakers the mic also hears the music; the
default detector (--detector hiss) copes by listening for breath's hiss
between the notes and measuring it against the room's current background.

Each movement is a bowed-string note (strings.py):
  how far it opened -> pitch,   how fast -> loudness/brightness,
  how long it stayed open -> length,   how hard it shut -> pizzicato snap.
"""

import argparse
import csv
import os
import queue
import sys
import time
from datetime import datetime, timedelta

import numpy as np

import strings

SR = 48000
BLOCK = 512


# --------------------------------------------------------------------------
# breath sensing
# --------------------------------------------------------------------------

class Breath:
    """Mic block -> breath level (0 = held, 1 = normal breathing), held flag,
    and breath onsets. One onset = one step of the clock.

    A mic often hears inhale and exhale as two separate bursts; each is an
    onset. That is consistent, so it just halves the effective step.
    """

    ON, OFF, QUIET = 0.35, 0.18, 0.12

    # release is short on purpose: on a log scale the envelope needs ~4.6
    # time-constants to fall to the floor, and that is lag before a freeze.
    def __init__(self, floor=1e-4, normal=1e-2, hold_s=0.8, attack=0.05, release=0.1,
                 min_gap=0.35):
        self.floor, self.normal = floor, normal
        self.hold_s, self.min_gap = hold_s, min_gap
        dt = BLOCK / SR
        self.a_up = 1 - np.exp(-dt / attack)
        self.a_dn = 1 - np.exp(-dt / release)
        self.env = self.level = self.quiet_for = 0.0
        self.in_breath = False
        self.t = 0.0
        self.last_onset = -1e9
        self.onset_times = []
        # the background: the quietest the room has been over the last few
        # seconds (between breaths). With music leaking from the speakers this
        # rises with the music, so breath is measured against it, not against
        # the silence at calibration.
        self.bg_hist = np.full(max(int(self.BG_S * SR / BLOCK), 1), floor)
        self.bg_i = 0
        self.bg = floor

    BG_S = 2.5
    adaptive = True

    @staticmethod
    def rms(x):
        d = np.diff(x, prepend=x[:1])       # gentle highpass: breath is hiss
        return float(np.sqrt(np.mean(d * d) + 1e-12))

    # Breath is hiss: energy spread evenly over the high frequencies. Music is
    # mostly peaks at its notes and their harmonics. So instead of loudness,
    # measure the noise floor BETWEEN the peaks: a low percentile of the
    # spectrum over 1.5-10 kHz. A chord barely moves it; a breath lifts all of it.
    _win = np.hanning(BLOCK)
    _band = slice(int(1500 * BLOCK / SR), int(10000 * BLOCK / SR))

    @staticmethod
    def breathiness(x):
        mag = np.abs(np.fft.rfft(x * Breath._win))[Breath._band]
        return float(np.percentile(mag, 25) / BLOCK + 1e-9)

    measure = breathiness        # what counts as "how much breath" in one block

    def update(self, x):
        """Returns True on a breath onset."""
        self.t += BLOCK / SR
        r = self.measure(x)
        self.env += (self.a_up if r > self.env else self.a_dn) * (r - self.env)
        lo, hi = np.log(self.floor * 1.5), np.log(self.normal)
        if self.adaptive:
            self.bg_hist[self.bg_i] = self.env
            self.bg_i = (self.bg_i + 1) % len(self.bg_hist)
            self.bg = max(float(self.bg_hist.min()), self.floor)
            # breath has to rise above whatever is already there; the span a
            # normal breath covers shrinks as the background rises, but never
            # below ~2.5x (8 dB), so one breath louder than the music still counts
            lo = np.log(self.bg * 1.5)
            hi = max(np.log(self.normal + self.bg), lo + np.log(2.5))
        self.level = float(np.clip((np.log(self.env + 1e-12) - lo) / (hi - lo), 0, 1.5))
        self.quiet_for = self.quiet_for + BLOCK / SR if self.level < self.QUIET else 0.0

        onset = False
        if not self.in_breath and self.level > self.ON:
            self.in_breath = True
            if self.t - self.last_onset >= self.min_gap:   # debounce flutter
                onset = True
                self.last_onset = self.t
                self.onset_times = [o for o in self.onset_times if self.t - o < 30] + [self.t]
        elif self.in_breath and self.level < self.OFF:
            self.in_breath = False
        return onset

    @property
    def held(self):
        return self.quiet_for >= self.hold_s

    @property
    def per_min(self):
        o = self.onset_times
        return 60.0 * (len(o) - 1) / (o[-1] - o[0]) if len(o) > 1 else 0.0


# --------------------------------------------------------------------------
# sound: one freezable voice per movement
# --------------------------------------------------------------------------

class Voice:
    """Plays a buffer once, as overlapping grains. Moving: the grains tile the
    buffer exactly (clean playback). Frozen: the read position stops and the
    grains scatter slightly around it, so the instant hangs at its own pitch."""

    GRAIN, HOP, JITTER = int(0.08 * SR), int(0.02 * SR), int(0.03 * SR)
    WIN = np.hanning(GRAIN).astype(np.float32)

    def __init__(self, buf, rng):
        self.src = buf.astype(np.float32)
        self.n = len(buf)
        self.pos = 0.0
        self.speed = 1.0
        self.next_grain = 0
        self.grains = []             # [read_start, out_offset]
        self.rng = rng

    @property
    def done(self):
        return self.pos >= self.n and not self.grains

    def process(self, held):
        self.speed += 0.2 * ((0.0 if held else 1.0) - self.speed)
        out = np.zeros(BLOCK, dtype=np.float32)
        while self.next_grain < BLOCK and self.pos < self.n:
            jit = int(self.rng.integers(-self.JITTER, self.JITTER + 1)) if self.speed < 0.5 else 0
            p = int(self.pos + self.speed * self.next_grain)
            self.grains.append([p - self.GRAIN // 2 + jit, self.next_grain])
            self.next_grain += self.HOP
        self.next_grain = max(self.next_grain - BLOCK, 0)
        self.pos += self.speed * BLOCK

        keep = []
        for g in self.grains:
            start, off = g
            g0, g1 = max(0, -off), min(self.GRAIN, BLOCK - off)
            if g1 > g0:
                idx = start + np.arange(g0, g1)
                ok = (idx >= 0) & (idx < self.n)
                seg = np.zeros(g1 - g0, dtype=np.float32)
                seg[ok] = self.src[idx[ok]]
                out[off + g0: off + g1] += seg * self.WIN[g0:g1]
            g[1] = off - BLOCK
            if g[1] + self.GRAIN > 0:
                keep.append(g)
        self.grains = keep
        return out * 0.5             # Hann at 75% overlap sums to 2


# --------------------------------------------------------------------------
# the day
# --------------------------------------------------------------------------

def read_movements(specs):
    """specs like ['fridge=ev.csv', 'kettle.csv'] -> list of movement dicts."""
    out = []
    for spec in specs:
        name, _, path = spec.rpartition("=")
        name = name or os.path.splitext(os.path.basename(path))[0]
        with open(path) as fh:
            for r in csv.DictReader(fh):
                e = {k: (float(v) if v not in ("True", "False", "") else v == "True")
                     for k, v in r.items()}
                lt = datetime.fromtimestamp(e["t_start"])       # local clock time
                e["object"] = name
                e["date"] = (lt - timedelta(seconds=DAY_START)).date().isoformat()   # 1am belongs to the night before
                e["sec"] = lt.hour * 3600 + lt.minute * 60 + lt.second + lt.microsecond / 1e6
                out.append(e)
    return sorted(out, key=lambda e: e["t_start"])


DAY_START = 2 * 3600  # a day runs 2am -> 2am: from everyone asleep to the last straggler
WEEK_BASE = None      # set when running several days: midnight of the first, for weekday names


def hhmm(sec):
    day = WEEK_BASE and (WEEK_BASE + timedelta(seconds=int(sec))).strftime("%a ")
    sec = int(sec) % 86400
    return f"{day or ''}{sec // 3600:02d}:{sec % 3600 // 60:02d}"


def describe(e):
    o = e["object"].lower()
    if "peak_tilt_deg" in e and ("sink" in o or "faucet" in o or "tap" in o):
        turned = ", temperature adjusted" if e.get("yaw_deg", 0) > 5 else ""
        return (f"{e['object']} ran {e.get('plateau_s', e.get('duration', 0)):.1f} s, "
                f"lever up {e['peak_tilt_deg']:.0f}°{turned}")
    if "peak_tilt_deg" in e and "kettle" in o:
        return (f"{e['object']} tipped {e['peak_tilt_deg']:.0f}°, "
                f"held {e.get('plateau_s', e.get('duration', 0)):.1f} s")
    what = {"fridge": "opened", "door": "opened"}.get(e["object"], "moved")
    bits = [f"{e['object']} {what}"]
    if "extent_deg" in e:
        bits.append(f"{e['extent_deg']:.0f}°")
    if "peak_open_dps" in e:
        bits.append(f"at {e['peak_open_dps']:.0f}°/s")
    if "duration" in e:
        bits.append(f"for {e['duration']:.1f} s")
    if e.get("close_decel", 0) > 0.3:
        bits.append(f"shut {e['close_decel']:.1f} g")
    return " ".join(bits)


class Day:
    """The clock. Each breath advances it one step and returns what it crossed."""

    def __init__(self, movements, step_s, start_s, end_s=86400, minutes=None):
        self.moves = movements
        self.step = step_s           # the length of the latest step
        self.nominal = step_s
        # --minutes: keep the whole run on schedule whatever pace you breathe at.
        # Every breath still moves the clock; how far depends on how many breaths
        # are likely left in the time remaining. Held time doesn't count.
        self.target = minutes * 60 if minutes else None
        self.gap = None              # smoothed seconds between breaths
        self.clock = start_s
        self.end = end_s
        self.i = 0
        while self.i < len(self.moves) and self.moves[self.i]["sec"] < start_s:
            self.i += 1

    @property
    def over(self):
        return self.clock >= self.end

    def pace(self, active_s, since_last):
        """Step length for this breath. active_s: seconds breathed so far (holds
        excluded); since_last: seconds since the previous breath."""
        if not self.target:
            return self.nominal
        if since_last is not None:
            g = min(since_last, 8.0)
            self.gap = g if self.gap is None else self.gap + 0.3 * (g - self.gap)
        gap = self.gap or 60.0 / 24
        left_s = max(self.target - active_s, gap)       # behind schedule: catch up, but gently
        breaths_left = max(left_s / gap, 1.0)
        step = (self.end - self.clock) / breaths_left
        return float(np.clip(step, self.nominal / 3, self.nominal * 3))

    def breathe(self, step=None):
        self.step = step or self.nominal
        lo, hi = self.clock, min(self.clock + self.step, self.end)
        hit = []
        while self.i < len(self.moves) and self.moves[self.i]["sec"] < hi:
            hit.append(self.moves[self.i])
            self.i += 1
        self.clock = hi
        return lo, hit


class Engine:
    def __init__(self, day, rng, osc=None, visual=None):
        self.day = day
        self.visual = visual         # VisualOut: the tile window (visual.py)
        self.voices = []
        self.pending = []            # [blocks until entry, movement]
        self.rng = rng
        self.osc = osc               # OscOut: Max makes the sound instead of Python
        self.objects = sorted({e["object"] for e in day.moves})
        self.n_moves = 0
        self.log = queue.Queue()     # lines for the display, filled from audio thread
        if osc:
            return
        # render every note now: synthesizing inside the audio callback glitches
        todo = [e for e in day.moves[day.i:]]
        for k, e in enumerate(todo, 1):
            e["buf"] = strings.render(e, SR)
            sys.stdout.write(f"\r[breathe] rendering notes {k}/{len(todo)}")
            sys.stdout.flush()
        print()

    SPREAD_S = 2.5   # movements sharing one breath are spaced across this long

    def step(self):
        since = None if self.last_breath is None else self.active - self.last_breath
        lo, hit = self.day.breathe(self.day.pace(self.active, since))
        self.last_breath = self.active
        for e in hit:
            # keep their real order and relative spacing inside the step
            frac = (e["sec"] - lo) / self.day.step
            self.pending.append([int(frac * self.SPREAD_S * SR / BLOCK), e])
        self.log.put((lo, hit))
        if self.visual:
            self.visual.step(hhmm(self.day.clock))     # each breath knocks the tiles one notch
        if self.osc:
            self.osc.send("/clock", hhmm(self.day.clock))
            self.osc.on_step(lo, empty=not hit)

    recorder = None

    def start(self, e):
        self.n_moves += 1
        if self.recorder:
            self.recorder.mark("movement", f"{hhmm(e['sec'])} {describe(e)}")
        if self.visual:
            self.visual.move(e, self.n_moves)
        if self.osc:
            self.osc.move(e, self.objects.index(e["object"]), self.n_moves)
        else:
            self.voices.append(Voice(e["buf"], self.rng))

    active = 0.0                 # seconds of breathing so far (holds excluded)
    last_breath = None

    def process(self, onset, held):
        if not held:
            self.active += BLOCK / SR
        if onset and not self.day.over:
            self.step()
        if not held:                 # scheduled entries wait while you hold
            still = []
            for p in self.pending:
                if p[0] <= 0:
                    self.start(p[1])
                else:
                    p[0] -= 1
                    still.append(p)
            self.pending = still
        if self.osc:
            return np.zeros(BLOCK, dtype=np.float32)
        out = np.zeros(BLOCK, dtype=np.float32)
        for v in self.voices:
            out += v.process(held)
        self.voices = [v for v in self.voices if not v.done]
        return np.tanh(out * 1.5) * 0.8          # soft limit when notes pile up


class OscOut:
    """Conductor -> Max. Messages (all to one UDP port):

      /breath  f        breath level, ~0 held .. 1 normal (about 45 per second)
      /held    i        1 while the breath is held (sent on change)
      /clock   s        the day's clock after each breath, "HH:MM"
      /move    f0 effort dur slam extent01 dwell01 object id
               one movement starting, for the gen~ strings and RAVE: pitch Hz,
               effort 0..1, note seconds, slam 0..1.2, swing and dwell 0..1,
               object index, running count

    and MIDI for the orchestra/piano (music.py decides the notes; Max passes
    them to a General MIDI synth). Channels and programs are 1-based here:
      /noteon  pitch velocity channel
      /noteoff pitch channel
      /cc      value controller channel
      /program program channel

    Note lengths count down only while you breathe: holding your breath keeps
    every note sounding (and puts the sustain pedal down) until you breathe again.
    """

    EXPR_TAU = 2.5       # per smoothing stage; two stages, so ~5 s to follow your breathing
    SECTION_FADE = 3.0   # seconds for an orchestral section to fade in or out

    def __init__(self, host, port, ensemble="orchestra"):
        import music
        from pythonosc.udp_client import SimpleUDPClient
        self.c = SimpleUDPClient(host, port)
        self.music = music
        self.comp = music.Composer(ensemble)
        self.held = None
        self.k = 0
        self.sounding = []           # [pitch, channel, blocks left]
        self.scheduled = []          # [blocks until start, pitch, velocity, channel, secs]
        self.section_notes = {}      # channel -> notes held for that section
        self.targets = {}            # channel -> 0..1 how present that section should be
        self.gains = {ch: 0.0 for ch in music.SECTION_CHANNELS}
        self.expr = self.expr1 = 0.0
        self.setup()

    def send(self, addr, *vals):
        self.c.send_message(addr, list(vals) if len(vals) != 1 else vals[0])

    # ---- MIDI helpers (channels 0-based in, 1-based out)
    def note_on(self, pitch, vel, ch, secs=None):
        self.send("/noteon", int(pitch), int(vel), int(ch) + 1)
        if secs is not None:
            self.sounding.append([int(pitch), int(ch), int(secs * SR / BLOCK)])

    def note_off(self, pitch, ch):
        self.send("/noteoff", int(pitch), int(ch) + 1)

    def cc(self, value, ctl, ch):
        self.send("/cc", int(value), int(ctl), int(ch) + 1)

    def setup(self):
        """Programs, reverb, volume. Resent every breath, in case Max opened late."""
        for ch, prog in self.comp.programs.items():
            self.send("/program", prog + 1, ch + 1)
            self.cc(80, 91, ch)      # reverb send
            self.cc(100, 7, ch)      # channel volume

    def close(self):
        for ch in self.comp.programs:
            self.cc(0, 64, ch)
            self.cc(0, 123, ch)      # all notes off

    # ---- events from the engine
    def play(self, notes):
        for n in notes:
            pitch, vel, ch, secs = n[:4]
            delay = n[4] if len(n) > 4 else 0.0
            if delay > 0:            # arpeggios: notes enter one by one
                self.scheduled.append([int(delay * SR / BLOCK), pitch, vel, ch, secs])
            else:
                self.note_on(pitch, vel, ch, secs)

    def on_step(self, clock_sec, empty):
        self.setup()
        v = self.comp.voicings(clock_sec)
        if v:                        # new chord: re-voice every section (silent ones too)
            _, voicings = v
            for ch, notes in self.section_notes.items():
                for n in notes:
                    self.note_off(n, ch)
            self.section_notes = voicings
            for ch, notes in voicings.items():
                for n in notes:
                    self.note_on(n, 70, ch)
        self.targets = self.comp.section_targets(clock_sec)
        self.play(self.comp.tick(clock_sec))

    def on_move(self, e, obj):
        self.play(self.comp.movement(e, obj))
        # a movement makes the apartment livelier right away, not next breath
        self.targets = self.comp.section_targets(e["sec"])

    def breath(self, level, held):
        self.k += 1
        if self.k % 2 == 0:
            self.send("/breath", float(level))
        if held != self.held:
            self.held = held
            self.send("/held", int(held))
            for ch in self.comp.programs:     # pedal down while held: everything rings
                if ch not in self.music.SECTION_CHANNELS:
                    self.cc(127 if held else 0, 64, ch)
        if not held:
            later = []
            for s in self.scheduled:  # delayed entries wait while you hold, too
                s[0] -= 1
                if s[0] <= 0:
                    self.note_on(*s[1:])
                else:
                    later.append(s)
            self.scheduled = later
            still = []
            for s in self.sounding:
                s[2] -= 1
                if s[2] <= 0:
                    self.note_off(s[0], s[1])
                else:
                    still.append(s)
            self.sounding = still
            # The pad follows how much you have been breathing over the last few
            # seconds, not each breath: tracking every inhale/exhale made it pump.
            # Steady breathing keeps it alive; stopping lets it sink slowly.
            # Frozen at its level while held.
            # two chained smoothers: removes the per-breath ripple far better than one
            a = BLOCK / SR / self.EXPR_TAU
            self.expr1 += a * (min(level, 1.0) - self.expr1)
            self.expr += a * (self.expr1 - self.expr)
            # sections fade toward how present the day's activity says they
            # should be, over a few seconds (in breathing time; frozen while held)
            fade = BLOCK / SR / self.SECTION_FADE
            for ch in self.gains:
                self.gains[ch] += fade * (self.targets.get(ch, 0.0) - self.gains[ch])
            if self.k % 4 == 0:
                self.send_levels()

    def send_levels(self, scale=1.0):
        base = float(np.clip(45 + 120 * self.expr, 0, 110)) * scale
        for ch, g in self.gains.items():
            self.cc(int(base * g), 11, ch)

    def move(self, e, obj, n):
        self.on_move(e, obj)
        f0, effort = strings.controls_absolute(e)
        slam = float(np.clip(np.log1p(e.get("close_decel", 0.0)) / np.log1p(8.0), 0, 1.2))
        self.send("/move", float(f0), float(effort), float(np.clip(e.get("duration", 3.0), 0.6, 20)),
                  slam, float(np.clip(e.get("extent_deg", 60) / 110, 0, 1)),
                  float(np.tanh(e.get("dwell_s", 1.0) / 8.0)), int(obj), int(n))


def print_log(engine, show_empty=True):
    while not engine.log.empty():
        lo, hit = engine.log.get()
        if hit:
            for e in hit:
                sys.stdout.write(f"\r{hhmm(e['sec'])}  ●  {describe(e)}\033[K\n")
        elif show_empty:
            sys.stdout.write(f"\r{hhmm(lo)}  ·\033[K\n")


# --------------------------------------------------------------------------
# running
# --------------------------------------------------------------------------

def calibrate(sd, device):
    def record(secs):
        return sd.rec(int(secs * SR), samplerate=SR, channels=1, device=device,
                      dtype="float32", blocking=True)[:, 0]

    def level(x):
        blocks = x[: len(x) // BLOCK * BLOCK].reshape(-1, BLOCK)
        return np.array([Breath.measure(b) for b in blocks])

    print(f"\n[breathe] calibration with mic: {sd.query_devices(device, 'input')['name']}. "
          f"Sit close to it.")
    input("  1/2  Press Enter, then HOLD your breath for 4 seconds...")
    floor = float(np.percentile(level(record(4)), 50))
    input("  2/2  Press Enter, then BREATHE normally (through the mouth helps) for 6 seconds...")
    normal = float(np.percentile(level(record(6)), 80))
    if normal < floor * 2:
        print(f"  ! breathing ({normal:.2e}) is barely louder than holding ({floor:.2e}).")
        print("    Move closer to the mic, or breathe through your mouth, and run again.")
    print(f"[breathe] floor {floor:.2e}   normal {normal:.2e}   ratio {normal / floor:.1f}x")
    print(f"[breathe] to skip this next time: --floor {floor:.2e} --normal {normal:.2e}\n")
    return floor, normal


class Recorder:
    """--record: the breath (exactly what the detector hears) and the generated
    sound, as separate WAVs that start at the same instant, plus a list of
    when every breath and movement happened (seconds into the WAVs).

    The generated sound comes from Python itself (no --osc), or, with Max, from
    a loopback device such as BlackHole that the Mac's output is routed into
    (--record-from "BlackHole")."""

    def __init__(self, outdir, capture=None):
        import sounddevice as sd
        self.dir = os.path.join(outdir, datetime.now().strftime("take_%Y%m%d_%H%M%S"))
        os.makedirs(self.dir, exist_ok=True)
        self.breath, self.gen, self.events = [], [], []
        self.blocks = 0
        self.capture = None
        self.cap_sr = SR
        if capture is not None:
            dev = int(capture) if str(capture).isdigit() else capture
            info = sd.query_devices(dev, "input")
            ch = min(2, info["max_input_channels"])
            self.cap_sr = int(info["default_samplerate"])     # whatever Max/the Mac runs it at
            self.capture = sd.InputStream(samplerate=self.cap_sr, blocksize=BLOCK, channels=ch, device=dev,
                                          dtype="float32", callback=self._cap)
            print(f"[record] generated sound from: {sd.query_devices(dev, 'input')['name']}")

    def _cap(self, indata, frames, t, status):
        self.gen.append(indata.copy())

    @property
    def t(self):
        return self.blocks * BLOCK / SR

    def mic(self, block):
        self.breath.append(block.copy())
        self.blocks += 1

    def mark(self, kind, detail=""):
        self.events.append((round(self.t, 3), kind, detail))

    def start(self):
        if self.capture:
            self.capture.start()

    def save(self):
        import soundfile as sf
        if self.capture:
            self.capture.stop()
            self.capture.close()
        sf.write(os.path.join(self.dir, "breath.wav"), np.concatenate(self.breath or [np.zeros(1)]), SR)
        gen = np.concatenate(self.gen) if self.gen else np.zeros((1, 2))
        if gen.ndim == 2 and gen.shape[1] == 1:
            gen = np.repeat(gen, 2, axis=1)
        sf.write(os.path.join(self.dir, "generated.wav"), gen, self.cap_sr)
        with open(os.path.join(self.dir, "events.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["seconds", "what", "detail"])
            w.writerows(self.events)
        peak = float(np.max(np.abs(gen)))
        print(f"[record] saved {self.dir}/  breath.wav, generated.wav ({len(gen) / self.cap_sr:.0f} s, "
              f"peak {peak:.2f}), events.csv")
        if peak < 1e-4:
            print("[record] ! generated.wav is silent: is the Mac's output (and Max's) going to "
                  "the device you record from?")


def live(args, engine):
    import sounddevice as sd
    floor, normal = (args.floor, args.normal) if args.floor else calibrate(sd, args.input)
    breath = Breath(floor, normal, hold_s=args.hold)
    state = {"held": False}
    rec = engine.recorder = Recorder(args.record, args.record_from) if args.record else None

    def step(mono):
        onset = breath.update(mono)
        if rec:
            rec.mic(mono)
            if onset:
                rec.mark("breath", hhmm(engine.day.clock))
            if breath.held != state["held"]:
                rec.mark("hold" if breath.held else "release")
        out = engine.process(onset, breath.held)
        if rec and not engine.osc:
            rec.gen.append(np.repeat(out[:, None], 2, axis=1))
        if engine.osc:
            engine.osc.breath(breath.level, breath.held)
        if engine.visual:
            engine.visual.breath(breath.level, breath.held)
        state["held"] = breath.held
        return out

    def cb(indata, outdata, frames, t, status):
        outdata[:] = step(indata[:, 0])[:, None]

    def cb_in(indata, frames, t, status):          # OSC mode: Max makes the sound
        step(indata[:, 0])

    print("[breathe] breathe to move through the day; hold to freeze. Ctrl-C to stop.\n")
    if engine.osc:
        stream = sd.InputStream(samplerate=SR, blocksize=BLOCK, channels=1,
                                device=args.input, dtype="float32", callback=cb_in)
        print(f"[breathe] sending OSC to {args.osc_host}:{args.osc}; open max/breathe.maxpat\n")
    else:
        stream = sd.Stream(samplerate=SR, blocksize=BLOCK, channels=(1, 2),
                           device=(args.input, args.output), dtype="float32", callback=cb)
    if rec:
        rec.start()
        print(f"[record] recording to {rec.dir}/")
    with stream:
        try:
            while not (engine.day.over and not engine.voices and not engine.pending
                       and not (engine.osc and (engine.osc.sounding or engine.osc.scheduled))):
                time.sleep(0.05)
                print_log(engine, show_empty=not args.quiet)
                bar = "#" * int(min(breath.level, 1.0) * 20)
                tag = "FROZEN" if state["held"] else f"{breath.per_min:4.1f}/min"
                sys.stdout.write(f"\r   {hhmm(engine.day.clock)}  {tag:>9}  |{bar:<20}|\033[K")
                sys.stdout.flush()
            print("\n[breathe] the day is over.")
            if engine.visual:
                engine.visual.close()
            if engine.osc:
                fade_out(engine.osc)
            if rec:
                time.sleep(3)                      # let the last notes ring out
        except KeyboardInterrupt:
            print(f"\n[breathe] stopped at {hhmm(engine.day.clock)}")
            if engine.visual:
                engine.visual.close(kill=True)
            if engine.osc:
                engine.osc.close()
        finally:
            if rec:
                rec.save()


def fade_out(osc, secs=4.0):
    """Let the orchestra die away, then silence everything."""
    for k in range(40):
        osc.send_levels(scale=1 - k / 40)
        time.sleep(secs / 40)
    osc.close()


def test(args, engine):
    """Fake breathing -> WAV, printing the clock as it goes."""
    import soundfile as sf
    rng = np.random.default_rng(1)
    floor, normal = 1e-4, 1e-2          # fake mic amplitudes: held, breathing
    breath = Breath(Breath.measure(floor * rng.standard_normal(BLOCK)),     # in the detector's units
                    Breath.measure(0.7 * normal * rng.standard_normal(BLOCK)), hold_s=args.hold)
    plan = [(60, 12), (6, 0), (60, 20), (40, 8)]    # (seconds, breaths/min; 0 = held)
    plan = [(s * args.test_scale, b) for s, b in plan]
    out, onsets, frozen_blocks = [], 0, 0
    for secs, bpm in plan:
        for b in range(int(secs * SR / BLOCK)):
            tt = b * BLOCK / SR
            ph = (tt * bpm / 60.0) % 1.0 if bpm else 1.0
            bump = np.sin(np.pi * ph / 0.6) ** 2 if ph < 0.6 else 0.0
            mic = rng.standard_normal(BLOCK).astype(np.float32) * (floor + (normal - floor) * 0.7 * bump)
            onset = breath.update(mic)
            onsets += onset
            frozen_blocks += breath.held and bool(engine.voices)
            if engine.visual:
                engine.visual.breath(breath.level, breath.held)
            if engine.osc:           # drive Max in real time with the fake breath
                engine.osc.breath(breath.level, breath.held)
            if engine.osc or engine.visual:
                time.sleep(BLOCK / SR)
            out.append(engine.process(onset, breath.held))
            print_log(engine, show_empty=not args.quiet)
    y = np.concatenate(out)
    sf.write(args.test_out, y, SR)
    print(f"\n[test] {sum(s for s, _ in plan)} s of fake breathing, {onsets} breaths "
          f"-> clock now {hhmm(engine.day.clock)}; "
          f"{frozen_blocks * BLOCK / SR:.1f} s spent frozen with a note sounding")
    if engine.osc:
        fade_out(engine.osc)
        print("[test] sent to Max (the WAV is silent in --osc mode)")
        return
    print(f"[test] wrote {args.test_out} ({len(y) / SR:.1f} s), peak {np.max(np.abs(y)):.2f}")


def parse_hhmm(s):
    h, _, m = s.partition(":")
    return int(h) * 3600 + int(m or 0) * 60


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("events", nargs="+",
                    help="events CSV(s) from segment.py, optionally name=path")
    ap.add_argument("--date", help="which day: YYYY-MM-DD, a range FIRST..LAST, or 'all' "
                                   "(default: first day in the data)")
    ap.add_argument("--week", action="store_true", help="every day in the data, same as --date all")
    ap.add_argument("--length", type=float, default=5.0,
                    help="minutes the whole run should take to breathe through, "
                         "however many days it covers")
    ap.add_argument("--rate", type=float, default=24.0,
                    help="breath onsets/min assumed for --length; the mic usually hears in and "
                         "out as two, so 12 breaths/min is ~24")
    ap.add_argument("--minutes", type=float, default=None,
                    help="keep the whole run to about this long, whatever pace you breathe at "
                         "(holds don't count). Every breath still moves the clock.")
    ap.add_argument("--step", type=float, default=None,
                    help="minutes of the day per breath (overrides --length)")
    ap.add_argument("--start", help="HH:MM to start at (default: the hour of the first movement)")
    ap.add_argument("--end", help="HH:MM to end at (default: the hour after the last movement)")
    ap.add_argument("--hold", type=float, default=0.8, help="quiet this long = held, s")
    ap.add_argument("--quiet", action="store_true", help="don't print empty minutes")
    ap.add_argument("--input", default=None,
                    help="mic: device number or part of its name, e.g. DJI (see --list)")
    ap.add_argument("--output", default=None, help="output device: number or part of its name")
    ap.add_argument("--list", action="store_true", help="list audio devices and exit")
    ap.add_argument("--detector", default="hiss", choices=["hiss", "loudness"],
                    help="hiss (default): ignores tonal music leaking into the mic and follows the "
                         "room's background; loudness: the old detector, best with headphones")
    ap.add_argument("--floor", type=float, help="skip calibration: held level")
    ap.add_argument("--normal", type=float, help="skip calibration: breathing level")
    ap.add_argument("--osc", type=int, default=None, metavar="PORT",
                    help="send to Max on this port (e.g. 7400) instead of making sound here")
    ap.add_argument("--osc-host", default="127.0.0.1")
    ap.add_argument("--ensemble", default="orchestra", choices=["orchestra", "piano"],
                    help="with --osc: what the day's music is played on (see music.py)")
    ap.add_argument("--visual", type=int, nargs="?", const=7410, default=None, metavar="PORT",
                    help="also open the tile window, which your breaths flip (see visual.py)")
    ap.add_argument("--record", metavar="DIR",
                    help="save breath.wav + generated.wav + events.csv into a new take folder in DIR")
    ap.add_argument("--record-from", metavar="DEVICE",
                    help="with --record and --osc: the loopback input carrying Max/the Mac's sound, "
                         "e.g. BlackHole")
    ap.add_argument("--test", action="store_true", help="offline run with fake breath")
    ap.add_argument("--test-out", default="sounds/breathe_test.wav")
    ap.add_argument("--test-scale", type=float, default=1.0, help="shorten/lengthen the fake run")
    args = ap.parse_args()

    for k in ("input", "output"):                     # "DJI" or "6" both work
        v = getattr(args, k)
        if v is not None and str(v).isdigit():
            setattr(args, k, int(v))
    if args.list:
        import sounddevice as sd
        print(sd.query_devices())
        return

    if args.detector == "loudness":
        Breath.measure = staticmethod(Breath.rms)
        Breath.adaptive = False
    moves = read_movements(args.events)
    dates = sorted({e["date"] for e in moves})
    want = "all" if args.week else (args.date or dates[0])
    if want == "all":
        chosen = dates
    elif ".." in want:
        lo, hi = want.split("..")
        chosen = [d for d in dates if lo <= d <= hi]
    else:
        chosen = [want]
    moves = [e for e in moves if e["date"] in chosen]
    if not moves:
        raise SystemExit(f"no movements on {want}; days in the data: {', '.join(dates)}")
    # one continuous clock: seconds since midnight of the first day
    base = datetime.fromisoformat(chosen[0])
    for e in moves:
        e["sec"] = (datetime.fromtimestamp(e["t_start"]) - base).total_seconds()
    multi = len(chosen) > 1
    if multi:
        global WEEK_BASE
        WEEK_BASE = base
    # 2am on the first day -> 2am after the last: asleep to asleep
    last_day = 86400 * (len(chosen) - 1)
    start = parse_hhmm(args.start) if args.start else DAY_START
    end = last_day + (parse_hhmm(args.end) if args.end else 86400 + DAY_START)
    if end <= start:                     # e.g. --end 01:30: the next morning
        end += 86400
    # step: explicit, or whatever fits the whole run into --length minutes of breathing
    step_s = args.step * 60 if args.step else (end - start) / (args.length * args.rate)
    breaths = (end - start) / step_s
    objs = sorted({e["object"] for e in moves})
    span = f"{chosen[0]} .. {chosen[-1]}" if multi else chosen[0]
    print(f"[breathe] {span}: {len(moves)} movements ({', '.join(objs)}), "
          f"{hhmm(start)} - {hhmm(end)} (next day)")
    if not args.minutes:
      print(f"[breathe] {step_s / 3600:.1f} h of the day per breath: {breaths:.0f} breaths, "
          f"~{breaths / args.rate:.0f} min at {args.rate:g} breaths/min")

    osc = OscOut(args.osc_host, args.osc, args.ensemble) if args.osc else None
    visual = None
    if args.visual:
        from visual import VisualOut
        visual = VisualOut(args.visual)
    if args.minutes:
        step_s = (end - start) / (args.minutes * args.rate)
        print(f"[breathe] paced to ~{args.minutes:g} min: each breath moves the clock further "
              f"if you breathe slowly, less if you breathe fast")
    engine = Engine(Day(moves, step_s, start, end, args.minutes), np.random.default_rng(0), osc, visual)
    (test if args.test else live)(args, engine)


if __name__ == "__main__":
    main()
