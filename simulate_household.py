"""A week in a four-person apartment: fridge door, sink (faucet lever), kettle.

    python simulate_household.py --start 2026-11-30 --days 7 --out household/
    python segment.py "household/fridge_*.csv.gz" --profile door   --out week_fridge.csv
    python segment.py "household/sink_*.csv.gz"   --profile faucet --out week_sink.csv
    python segment.py "household/kettle_*.csv.gz" --profile kettle --out week_kettle.csv

Writes real-looking IMU logs (hourly .csv.gz per object, same format as
logger.py), so everything downstream runs exactly as on recorded data, plus a
ground-truth CSV of who did what when. Times are LOCAL clock time.

The household (weekdays; weekends are later and much more variable):

  early   wakes ~7:30            fridge + sink
  mid1    wakes 8-9              sink -> kettle -> fridge (fills the kettle, tea/coffee, milk)
  mid2    wakes 8-9              sink -> kettle -> fridge
  late    wakes ~11              fridge only

  lunch       1-2 people home (sometimes 0), fridge + a rinse at the sink
  groceries   some afternoons: a burst of fridge openings with long stocking dwells
  sink        goes off semi-frequently all day (water, hands, a quick rinse)
  dinner      anywhere from nobody to all four; cooking = lots of fridge + sink,
              then dishes = long sink runs, then leftovers into the fridge
  tea         the kettle, occasionally, at night
  snacks      late-night fridge visits; fridge activity usually ends by 00:30,
              at the latest ~01:30

Each person also has their own way with the fridge door (how hard, how far,
how long they stand there), so habit is in the gestures as well as the timing.
"""

import argparse
import csv
import os
from datetime import datetime, timedelta

import numpy as np

import simulate_routine as sr

RNG = np.random.default_rng(42)
sr.RNG = RNG                     # the gesture helpers draw from this generator too

#            door: pull speed dps, swing deg, dwell s          slam g
STYLE = {
    "early": dict(vel=(70, 8),   ext=(62, 5),  dwell=(3.0, 1.0),  slam=0.3),   # gentle, consistent
    "mid1":  dict(vel=(240, 25), ext=(95, 7),  dwell=(2.0, 0.8),  slam=1.9),   # hard, consistent
    "mid2":  dict(vel=(130, 18), ext=(80, 9),  dwell=(9.0, 6.0),  slam=0.7),   # browser
    "late":  dict(vel=(150, 65), ext=(75, 20), dwell=(5.0, 4.0),  slam=1.0),   # erratic
    "guest": dict(vel=(120, 30), ext=(85, 10), dwell=(4.0, 2.0),  slam=1.0),
}
PEOPLE = ["early", "mid1", "mid2", "late"]
FIRST_UP = 7.5      # the earliest anything happens, hours: the house sleeps from ~1:30 until then


def pos(x, lo):
    return max(float(x), lo)


class Week:
    def __init__(self, fs):
        self.fs = fs
        self.blocks = {"fridge": [], "sink": [], "kettle": []}
        self.truth = []

    def add(self, obj, t, A, G, who, what):
        h = (t - datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()) / 3600
        if 2.0 <= h < FIRST_UP:
            return
        row = dict(t_start=t, object=obj, person=who, activity=what)
        self.blocks[obj].append([t, A, G, row])
        self.truth.append(row)

    # ---- primitive gestures --------------------------------------------
    def fridge(self, t, who, what, dwell=None):
        s = STYLE[who]
        dw = pos(RNG.normal(*s["dwell"]), 0.4) if dwell is None else dwell
        A, G = sr.door_block(self.fs, pos(RNG.normal(*s["vel"]), 30),
                             pos(RNG.normal(*s["ext"]), 25), dw,
                             pos(RNG.normal(s["slam"], 0.25 * s["slam"]), 0.05))
        self.add("fridge", t, A, G, who, what)

    def sink(self, t, who, what, run_s, hot=False):
        yaw = abs(RNG.normal(0, 15)) if hot or RNG.random() < 0.15 else 0.0
        A, G = sr.tilt_block(self.fs, pos(RNG.normal(40, 8), 15), pos(RNG.normal(.5, .15), .2),
                             run_s, pos(RNG.normal(.4, .1), .2), yaw_deg=yaw)
        self.add("sink", t, A, G, who, what)

    def kettle_ritual(self, t, who, what, fill_s):
        """Lift kettle -> fill at the sink -> set back -> boil -> pour."""
        A, G = sr.tilt_block(self.fs, RNG.normal(30, 5), 0.5, pos(RNG.normal(1.5, .4), .5), 0.5)
        self.add("kettle", t, A, G, who, f"{what}: lift")
        t_f = t + pos(RNG.normal(3, 1), 1)
        self.sink(t_f, who, f"{what}: fill kettle", fill_s)
        t_b = t_f + fill_s + pos(RNG.normal(4, 1), 1.5)
        A, G = sr.tilt_block(self.fs, RNG.normal(28, 5), .5, pos(RNG.normal(1.2, .3), .4), .5,
                             impact=pos(RNG.normal(0.6, 0.25), 0.1))
        self.add("kettle", t_b, A, G, who, f"{what}: set on base")
        t_p = t_b + 25 + fill_s * 12 + pos(RNG.normal(20, 15), 2)          # boil time ∝ water
        A, G = sr.tilt_block(self.fs, RNG.normal(75, 9), pos(RNG.normal(1.1, .3), .4),
                             pos(RNG.normal(6, 2), 1.5), pos(RNG.normal(1.0, .3), .3),
                             impact=pos(RNG.normal(0.4, 0.2), 0.05))
        self.add("kettle", t_p, A, G, who, f"{what}: pour")
        return t_p + 8

    # ---- routines -------------------------------------------------------
    def morning(self, day0, who, wake_h):
        t = day0 + wake_h * 3600
        for k in range(RNG.integers(1, 3)):                    # face, teeth, a glass of water
            self.sink(t + RNG.uniform(30, 900), who, "morning: wash/water", pos(RNG.normal(8, 4), 2))
        if who == "early":
            self.sink(t + RNG.uniform(60, 300), who, "morning: wash/water", pos(RNG.normal(8, 4), 2))
            t2 = t + RNG.uniform(600, 1500)
            for k in range(RNG.choice([1, 2, 2, 3])):
                self.fridge(t2 + k * RNG.uniform(20, 90), who, "breakfast")
            if RNG.random() < 0.9:
                self.sink(t2 + RNG.uniform(400, 900), who, "breakfast: rinse", pos(RNG.normal(10, 4), 2))
        elif who in ("mid1", "mid2"):
            t2 = t + RNG.uniform(300, 1200)
            end = self.kettle_ritual(t2, who, "morning tea/coffee", pos(RNG.normal(6, 2), 2))
            for k in range(RNG.choice([1, 2, 2, 3])):
                self.fridge(end + RNG.uniform(5, 60) + k * RNG.uniform(20, 120), who, "breakfast: milk/food")
            if RNG.random() < 0.85:
                self.sink(end + RNG.uniform(300, 900), who, "breakfast: rinse", pos(RNG.normal(10, 4), 2))
        else:  # late: fridge only
            t2 = t + RNG.uniform(300, 1200)
            for k in range(RNG.choice([1, 2, 2])):
                self.fridge(t2 + k * RNG.uniform(30, 200), who, "late breakfast")

    def day(self, day0, weekend):
        home = [p for p in PEOPLE if not (weekend and RNG.random() < 0.15)]   # away for the day
        # mornings
        wakes = {}
        for who in home:
            if weekend:
                wake = {"early": 8.8, "mid1": 10.0, "mid2": 10.5, "late": 12.3}[who] + RNG.normal(0, 1.3)
            else:
                wake = {"early": 7.5, "mid1": 8.3, "mid2": 8.8, "late": 11.0}[who] + RNG.normal(0, 0.25)
            wake = max(wake, FIRST_UP + 0.01)       # nobody is up before 7:30
            self.morning(day0, who, wake)
            wakes[who] = wake
        # weekend brunch together, sometimes
        if weekend and len(home) >= 3 and RNG.random() < 0.6:
            t = day0 + RNG.uniform(11.0, 12.5) * 3600
            for k in range(RNG.integers(5, 10)):
                self.fridge(t + k * RNG.uniform(30, 180), RNG.choice(home), "brunch")
            for k in range(RNG.integers(5, 9)):
                self.sink(t + RNG.uniform(0, 3600), RNG.choice(home), "brunch", pos(RNG.normal(15, 8), 3))
        # lunch
        n_lunch = RNG.choice([0, 1, 1, 2, 2], p=[0.1, 0.3, 0.2, 0.25, 0.15]) if not weekend \
            else RNG.integers(0, len(home) + 1)
        for who in RNG.choice(home, size=min(n_lunch, len(home)), replace=False):
            t = day0 + RNG.uniform(12.0, 14.0) * 3600
            for k in range(RNG.integers(2, 4)):
                self.fridge(t + k * RNG.uniform(20, 240), who, "lunch")
            self.sink(t + RNG.uniform(-300, 300), who, "lunch: hands", pos(RNG.normal(6, 3), 2))
            self.sink(t + RNG.uniform(600, 1800), who, "lunch: rinse", pos(RNG.normal(10, 5), 2))
        # groceries
        if RNG.random() < (0.55 if weekend else 0.3):
            who = RNG.choice(home) if home else "guest"
            t = day0 + RNG.uniform(14.0, 19.0) * 3600
            for k in range(RNG.integers(4, 9)):
                self.fridge(t + k * RNG.uniform(15, 60), who, "groceries: stocking",
                            dwell=pos(RNG.normal(15, 6), 4))
        # the sink, all day
        for who in home:                                       # water, hands, a quick rinse
            for _ in range(RNG.poisson(6 if weekend else 5)):
                h = RNG.uniform(wakes[who] + 0.5, 23.5)
                self.sink(day0 + h * 3600, who, "water/hands", pos(RNG.lognormal(1.6, 0.6), 1.5))
            for _ in range(RNG.poisson(2.0 if weekend else 1.2)):  # a drink, a snack
                h = RNG.uniform(max(wakes[who] + 1, 10.0), 22.0)
                self.fridge(day0 + h * 3600, who, "drink/snack")
        # afternoon tea, sometimes
        if home and RNG.random() < (0.5 if weekend else 0.3):
            self.kettle_ritual(day0 + RNG.uniform(14.5, 17.5) * 3600, RNG.choice(home),
                               "afternoon tea", pos(RNG.normal(5, 1.5), 1.5))
        # dinner: nobody .. everybody
        p = [0.2, 0.15, 0.2, 0.2, 0.25] if weekend else [0.1, 0.2, 0.3, 0.25, 0.15]
        n_din = min(RNG.choice(5, p=p), len(home))
        if n_din:
            cooks = list(RNG.choice(home, size=n_din, replace=False))
            t = day0 + RNG.normal(19.0 if not weekend else 19.5, 0.6) * 3600
            for k in range(RNG.poisson(3 + 2 * n_din)):                       # cooking
                self.fridge(t + RNG.uniform(0, 2400), RNG.choice(cooks), "dinner: cooking")
            for k in range(RNG.poisson(4 + 2 * n_din)):
                self.sink(t + RNG.uniform(0, 2400), RNG.choice(cooks), "dinner: cooking",
                          pos(RNG.normal(12, 6), 2))
            t_d = t + RNG.uniform(60, 100) * 60                                 # dishes
            for k in range(RNG.integers(3, 5 + n_din)):
                self.sink(t_d + k * RNG.uniform(60, 400), RNG.choice(cooks), "dishes",
                          pos(RNG.normal(60, 30), 15), hot=True)
            for k in range(RNG.integers(1, 3)):
                self.fridge(t_d + RNG.uniform(0, 900), RNG.choice(cooks), "leftovers away")
        # tea at night, sometimes
        if home and RNG.random() < 0.35:
            who = RNG.choice(home)
            self.kettle_ritual(day0 + RNG.uniform(21.0, 23.5) * 3600, who, "night tea",
                               pos(RNG.normal(4, 1.5), 1.5))
        # evening: drinks, tomorrow's lunch, a yogurt -- the fridge keeps going after dinner
        for _ in range(RNG.poisson(3.5 if weekend else 2.5)):
            self.fridge(day0 + RNG.uniform(20.5, 23.5) * 3600, RNG.choice(home) if home else "guest",
                        "evening")
        # late-night snacks: usually done by 00:30, at the latest ~01:30
        night_owls = [p for p in home if RNG.random() < {"early": .15, "mid1": .3,
                                                          "mid2": .35, "late": .6}[p] + (.2 if weekend else 0)]
        for who in night_owls:
            h = (23.3 if weekend else 23.0) + RNG.normal(0, 0.6 if weekend else 0.45)
            h = float(np.clip(h, 22.0, 25.5 if weekend else 24.9))
            for k in range(RNG.choice([1, 1, 2])):
                self.fridge(day0 + h * 3600 + k * RNG.uniform(20, 120), who, "late-night snack")
        # weekends: someone comes home late and raids the fridge
        if weekend and home and RNG.random() < 0.5:
            h = float(np.clip(RNG.normal(24.8, 0.4), 24.0, 25.5))
            who = RNG.choice(home)
            for k in range(RNG.integers(1, 4)):
                self.fridge(day0 + h * 3600 + k * RNG.uniform(20, 90), who, "home late, snack")
            self.sink(day0 + h * 3600 + RNG.uniform(100, 300), who, "home late, water", pos(RNG.normal(5, 2), 1.5))

    # ---- writing --------------------------------------------------------
    def settle(self):
        """One door/lever/kettle can't do two things at once: push overlaps apart."""
        for obj, bl in self.blocks.items():
            bl.sort(key=lambda b: b[0])
            end = -np.inf
            for b in bl:
                b[0] = max(b[0], end + 3.0)
                b[3]["t_start"] = b[0]               # ground truth follows
                end = b[0] + len(b[1]) / self.fs

    def write(self, out):
        os.makedirs(out, exist_ok=True)
        for obj, bl in self.blocks.items():
            hours = len({int(b[0] // 3600) for b in bl})
            print(f"[household] writing {obj}: {len(bl)} gestures in {hours} hourly files", flush=True)
            sr.write_obj(obj, [tuple(b[:3]) for b in bl], self.fs, out, drift=0.6 if obj == "fridge" else 0.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-11-30", help="first day (local), YYYY-MM-DD")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--fs", type=float, default=50.0)
    ap.add_argument("--out", default="household")
    ap.add_argument("--truth", default="household_truth.csv")
    args = ap.parse_args()

    w = Week(args.fs)
    d0 = datetime.strptime(args.start, "%Y-%m-%d")
    for d in range(args.days):
        day = d0 + timedelta(days=d)
        weekend = day.weekday() >= 5
        w.day(day.timestamp(), weekend)            # local midnight
        print(f"[household] {day:%a %Y-%m-%d}{' (weekend)' if weekend else ''}")
    w.settle()
    w.write(args.out)
    with open(args.truth, "w", newline="") as fh:
        wr = csv.DictWriter(fh, fieldnames=["t_start", "time", "object", "person", "activity"])
        wr.writeheader()
        for r in sorted(w.truth, key=lambda r: r["t_start"]):
            r["time"] = datetime.fromtimestamp(r["t_start"]).strftime("%a %H:%M:%S")
            wr.writerow(r)
    print(f"[household] wrote {args.out}/ and {args.truth} ({len(w.truth)} gestures)")


if __name__ == "__main__":
    main()
