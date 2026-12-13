"""Movements -> music. Used by breathe.py when it conducts Max over OSC.

The day has a slow chord progression (one chord per stretch of hours), so
nothing can clash. Two things happen:

1. Every movement -- any object, treated alike -- plays a melodic note:
     how BIG (door swing / tilt angle)  -> register within the chord
     how FAST                           -> dynamics
     how LONG                           -> note length
     a hard slam / hard set-down        -> a low accent

2. The orchestra grows with how alive the apartment is. Activity = movements
   in the last 90 minutes of the day, plus a bonus for each *different* object
   touched. As it rises, sections fade in on top of each other:

     richness 0   low strings              (always there, breathed)
              1   + upper strings
              2   + horns
              3   + clarinets
              4   + choir, and a harp arpeggio on every breath

   So night is a thin drone and the busy hours bloom into full orchestra.
   Your breath sets the level of the sustained sections; holding freezes all.

Ensembles (General MIDI programs, so any GM synth works; macOS has one built in):
  orchestra   as above, movements on piano
  piano       no sections; every breath softly plays chord tones, more of them
              (1..5) the livelier the day; movements are the melody
"""

import numpy as np

# D major, the day as a progression. (hour it starts, name, pitch classes; root first)
D, E, Fs, G, A, B, Cs = 2, 4, 6, 7, 9, 11, 1
PROGRESSION = [
    (0,  "Dmaj9 (night)",        [D, Fs, A, Cs, E]),
    (5,  "Bm9 (before dawn)",    [B, D, Fs, A, Cs]),
    (7,  "Gmaj9 (morning)",      [G, B, D, Fs, A]),
    (10, "Asus2 (late morning)", [A, B, E, Cs]),
    (12, "Dmaj9/F# (midday)",    [Fs, A, Cs, E, D]),
    (15, "Em9 (afternoon)",      [E, G, B, D, Fs]),
    (17, "Gmaj7#11 (evening)",   [G, B, D, Fs, Cs]),
    (20, "A6sus (late)",         [A, D, E, Fs, B]),
    (22, "Dmaj9 (night)",        [D, Fs, A, Cs, E]),
]

# MIDI channels (0-based here; Max adds 1). Channel 9 (drums in GM) is avoided.
CH_MELODY, CH_ACCENT, CH_TIMP, CH_HARP = 0, 1, 2, 3
# the orchestral sections, in the order they join: (channel, GM program, low, high, notes)
SECTIONS = [
    (4,  48, 36, 59, 3),   # String Ensemble 1, low: root, root, fifth-ish
    (5,  49, 60, 79, 3),   # String Ensemble 2, upper strings
    (6,  60, 53, 67, 3),   # French Horn
    (7,  71, 67, 84, 2),   # Clarinet
    (8,  52, 60, 74, 3),   # Choir Aahs
]
SECTION_CHANNELS = [s[0] for s in SECTIONS]
MAX_RICHNESS = len(SECTIONS) - 1

ENSEMBLES = {
    "orchestra": {CH_MELODY: 0, CH_ACCENT: 45, CH_TIMP: 47, CH_HARP: 46,
                  **{ch: prog for ch, prog, *_ in SECTIONS}},
    "piano":     {CH_MELODY: 0, CH_ACCENT: 0, CH_TIMP: 0, CH_HARP: 0},
}

WINDOW_S = 90 * 60          # activity looks back this far in the day
PER_LEVEL = 4.0             # activity points per richness level


def chord_at(sec):
    hour = (sec % 86400) / 3600.0         # several days: the progression repeats daily
    cur = PROGRESSION[0]
    for c in PROGRESSION:
        if hour >= c[0]:
            cur = c
    return cur


def chord_notes(pcs, lo, hi):
    """Every MIDI note in [lo, hi] whose pitch class is in the chord."""
    return [n for n in range(lo, hi + 1) if n % 12 in pcs]


def velocity(rate, lo, hi, v_lo=28, v_hi=92):
    u = np.clip(np.log(max(rate, 1e-3) / lo) / np.log(hi / lo), 0, 1)
    return int(v_lo + (v_hi - v_lo) * u)


def features(e):
    """Any object's movement as (size 0..1, speed 0..1-ish, seconds, impact g).
    Doors report swing; tilting things (kettle, faucet) report tilt."""
    if "extent_deg" in e:
        size = np.clip((e["extent_deg"] - 10) / 105, 0, 1)
        speed = e.get("peak_open_dps", 60.0)
        lo, hi = 20.0, 300.0
        impact = e.get("close_decel", 0.0)
    else:
        size = np.clip((e.get("peak_tilt_deg", 30.0) - 5) / 85, 0, 1)
        speed = e.get("peak_rate_dps", 40.0)
        lo, hi = 10.0, 200.0
        impact = e.get("settle_impact", 0.0) * 4      # tilt impacts are much smaller
    length = e.get("duration", 3.0)
    return float(size), velocity(speed, lo, hi), float(length), float(impact)


class Composer:
    """Turns breaths and movements into note events, in real (breathing)
    seconds. breathe.py schedules them and defers note-offs while held."""

    def __init__(self, ensemble="orchestra"):
        self.ens = ensemble
        self.programs = ENSEMBLES[ensemble]
        self.chord = None
        self.recent = []            # (day sec, object) of movements so far
        self.tick_i = 0
        self.rng = np.random.default_rng(7)

    # ---- how alive is the apartment right now
    def richness(self, clock_sec):
        win = [(s, o) for s, o in self.recent if clock_sec - WINDOW_S <= s <= clock_sec]
        objects = {o for _, o in win}
        activity = len(win) + 2.0 * max(len(objects) - 1, 0)
        return float(np.clip(activity / PER_LEVEL, 0, MAX_RICHNESS))

    def section_targets(self, clock_sec):
        """0..1 level for each section: section k fades in as richness passes k."""
        if self.ens != "orchestra":
            return {}
        r = self.richness(clock_sec)
        return {ch: float(np.clip(r - k + 1, 0, 1)) if k else 1.0
                for k, (ch, *_) in enumerate(SECTIONS)}

    # each note: (pitch, velocity, channel, seconds[, delay seconds])

    def movement(self, e, obj_index=0):
        self.recent.append((e["sec"], e.get("object", "")))
        _, _, pcs = chord_at(e["sec"])
        size, vel, length, impact = features(e)
        pool = chord_notes(pcs, 55, 88)                  # G3 .. E6
        pitch = pool[int(size * (len(pool) - 1))]
        notes = [(pitch, vel, CH_MELODY, float(np.clip(length * 0.8, 1.2, 9.0)))]
        if impact > 1.2:                                 # a real slam / hard set-down
            low = chord_notes(pcs[:1], 31, 43)[-1]
            if self.ens == "orchestra" and impact > 2.0:
                notes.append((low, min(int(45 + 15 * impact), 100), CH_TIMP, 2.5))
            else:
                notes.append((low, min(int(35 + 20 * impact), 90), CH_ACCENT, 1.5))
        return notes

    def tick(self, clock_sec):
        """Every breath. Piano: 1..5 soft chord tones, more when the day is
        busier. Orchestra at full richness: a rising harp arpeggio."""
        _, _, pcs = chord_at(clock_sec)
        r = self.richness(clock_sec)
        if self.ens == "piano":
            pool = chord_notes(pcs, 38, 74)
            k = 1 + int(round(r))
            start = self.tick_i % max(len(pool) - k, 1)
            self.tick_i += 1
            picks = pool[start: start + 3 * k: 3][:k]
            return [(n, int(22 + 6 * r + 6 * self.rng.random()), CH_MELODY, 3.0, 0.12 * i)
                    for i, n in enumerate(picks)]
        if r >= MAX_RICHNESS - 0.5:
            arp = chord_notes(pcs, 62, 86)[::2][:6]
            return [(n, 40, CH_HARP, 2.0, 0.15 * i) for i, n in enumerate(arp)]
        return []

    def voicings(self, clock_sec):
        """{channel: notes} for every section at this time's chord, or None if
        the chord has not changed."""
        if self.ens != "orchestra":
            return None
        c = chord_at(clock_sec)
        if c is self.chord:
            return None
        self.chord = c
        pcs = c[2]
        out = {}
        for ch, _, lo, hi, count in SECTIONS:
            if ch == SECTIONS[0][0]:                     # low strings: root in two octaves + fifth/third
                root = chord_notes(pcs[:1], lo, hi)
                rest = chord_notes(pcs[1:3], lo + 7, hi)
                out[ch] = root[:2] + rest[:1]
            else:
                pool = chord_notes(pcs, lo, hi)
                step = max(len(pool) // count, 1)
                out[ch] = pool[::step][:count]
        return c[1], out
