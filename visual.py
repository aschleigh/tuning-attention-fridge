"""The visual side: a popup wall of doors that your breath opens.

    python breathe.py fridge=week_fridge.csv ... --visual     # opens the window itself
    python visual.py                                          # the window alone, in demo mode

The window starts as a wall of shut doors. Each breath moves the day's clock;
every movement it steps over opens a door -- a busy hour opens many at once,
the sleeping hours none at all. A door opens in a few hard cuts,
quicker if the movement was quick, with one of your photos behind it. It stays
open for a while (longer if the real door was held open), then swings shut on
its own, gathering speed and sometimes bumping once off the frame. Next time
it opens there is a different photo behind it. Holding your breath stops
everything where it is: open doors stay open, a closing door hangs mid-swing.

Doors are hinged on the left and open out toward you.

Photos: put them in visual/images/ (jpg/png). They are shown upright exactly as
your phone shows them (the EXIF orientation is honoured), cropped to fill a
door, never rotated. Without any, placeholders are drawn.

Keys: f fullscreen, c clock, q/Esc quit. Demo mode: SPACE is a breath
(or a = auto-breathe on/off).

breathe.py talks to the window over UDP (localhost), one JSON object per packet:
  {"type": "breath", "level": 0..1, "held": bool}   continuous, for brightness
  {"type": "step",   "clock": "HH:MM"}               one breath: a door opens
  {"type": "move",   "kind", "angle", "speed", "hang", "slam", "size", "id"}   another door
  {"type": "end"}
"""

import argparse
import glob
import json
import math
import os
import random
import socket
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
IMAGES = os.path.join(HERE, "visual", "images")
DEFAULT_PORT = 7410
COLS = 10          # doors across; rows follow the window's shape
GAP = 4            # dark gap between doors, px


# --------------------------------------------------------------------------
# breathe.py side: no pygame here, it only sends packets to the window
# --------------------------------------------------------------------------

class VisualOut:
    def __init__(self, port=DEFAULT_PORT, launch=True):
        self.addr = ("127.0.0.1", port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.k = 0
        self.held = None
        self.proc = None
        if launch:
            # a window left open by an earlier run holds the port: ask it to close
            self.send({"type": "quit"})
            import time
            time.sleep(0.6)
            self.proc = subprocess.Popen([sys.executable, os.path.abspath(__file__),
                                          "--port", str(port), "--live"])
            print(f"[visual] window opened (udp {port})")

    def send(self, obj):
        try:
            self.sock.sendto(json.dumps(obj).encode(), self.addr)
        except OSError:
            pass

    def breath(self, level, held):
        self.k += 1
        if self.k % 3 == 0 or held != self.held:
            self.held = held
            self.send({"type": "breath", "level": round(float(min(level, 1.5)), 3), "held": bool(held)})

    def step(self, clock):
        self.send({"type": "step", "clock": clock})

    def move(self, e, n):
        self.send(gesture(e, n))

    def close(self, kill=False):
        self.send({"type": "end"})
        if kill and self.proc:
            self.proc.terminate()


def gesture(e, n=0):
    """A movement as the tiles need it."""
    if "extent_deg" in e:                                   # a door
        angle = float(e["extent_deg"])
        speed = np.log(max(e.get("peak_open_dps", 60), 10) / 20) / np.log(300 / 20)
        hang = e.get("dwell_s", max(e.get("duration", 3) - 2, 0.5))
        slam = np.log1p(e.get("close_decel", 0.0)) / np.log1p(8.0)
        kind = "door"
    else:                                                   # faucet lever, kettle
        angle = float(e.get("peak_tilt_deg", 30))
        speed = np.log(max(e.get("peak_rate_dps", 40), 5) / 10) / np.log(200 / 10)
        hang = e.get("plateau_s", e.get("duration", 3))
        slam = np.log1p(4 * e.get("settle_impact", 0.0)) / np.log1p(8.0)
        kind = "tilt"
    return {"type": "move", "kind": kind, "object": e.get("object", ""),
            "angle": round(float(np.clip(angle, 5, 120)), 1),
            "speed": round(float(np.clip(speed, 0, 1)), 3),
            "hang": round(float(hang), 2), "slam": round(float(np.clip(slam, 0, 1)), 3),
            "size": round(float(np.clip(angle / 110, 0, 1)), 3), "id": int(n)}


# --------------------------------------------------------------------------
# the window
# --------------------------------------------------------------------------

DOOR_ASPECT = 0.75     # width / height: tall doors, like the (portrait) photos


def load_photo(pg, path, max_side=1400):
    """Load a photo upright, exactly as the phone shows it (honours the EXIF
    orientation tag), downsized for speed. Never rotated beyond that."""
    from PIL import Image, ImageOps
    im = Image.open(path)
    im.draft("RGB", (max_side, max_side))                  # fast JPEG decode at reduced size
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((max_side, max_side))
    return pg.image.frombuffer(im.tobytes(), im.size, "RGB").convert()


class Door:
    def __init__(self, r, c, rect):
        self.r, self.c, self.rect = r, c, rect
        self.angle = 0.0          # 0 = shut
        self.keys = []            # [(time, angle)]: hard cuts at those times, nothing in between
        self.photo = None         # what's behind it this time
        self.last = None

    @property
    def shut(self):
        return self.angle == 0 and not self.keys


class Window:
    def __init__(self, port, demo):
        import pygame
        self.pg = pygame
        pygame.init()
        pygame.display.set_caption("Portrait of a Refrigerator")
        self.screen = pygame.display.set_mode((1200, 800), pygame.RESIZABLE)
        self.font = pygame.font.SysFont("menlo", 14)
        self.demo = demo
        self.auto = demo
        self.sock = None
        if port:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                self.sock.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(f"[visual] port {port} is busy: another picture window is still "
                                 f"open. Close it (q) and run again.")
            self.sock.setblocking(False)
        self.sources = self.load_sources()
        self.doors = []
        self.t = 0.0              # the window's clock: stops while you hold your breath
        self.held = False
        self.level = self.target = 0.5
        self.clock = ""
        self.show_clock = True
        self.quit = False
        self.demo_t = 0.0
        self.demo_min = 7 * 60
        self.fit()

    # ---- pictures
    def load_sources(self):
        out = []
        paths = [p for p in sorted(glob.glob(os.path.join(IMAGES, "*")))
                 if p.lower().endswith((".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp"))]
        for k, p in enumerate(paths, 1):
            print(f"\r[visual] loading pictures {k}/{len(paths)}", end="", flush=True)
            try:
                out.append(load_photo(self.pg, p))
            except Exception as err:
                print(f"\n[visual] skipping {p}: {err}")
        if paths:
            print()
        while len(out) < 3:
            out.append(self.placeholder(len(out)))
        return out

    def placeholder(self, i):
        pg = self.pg
        W, H = 900, 1200
        pals = [((43, 29, 20), (201, 138, 75)), ((15, 29, 43), (63, 127, 166)), ((22, 38, 22), (95, 143, 78))]
        a, b = (np.array(x, float) for x in pals[i % len(pals)])
        u = (np.arange(W)[:, None] / W * 0.4 + np.arange(H)[None, :] / H * 0.6)[..., None]
        surf = pg.surfarray.make_surface((a + (b - a) * u).clip(0, 255).astype(np.uint8))
        txt = pg.font.SysFont("georgia", 110).render(f"picture {i + 1}", True, (240, 230, 210))
        surf.blit(txt, txt.get_rect(center=(W // 2, H // 2)))
        return surf

    def fit(self):
        """Lay out the wall of doors."""
        pg = self.pg
        W, H = self.screen.get_size()
        self.thumbs, self.faces = {}, {}
        rows = max(1, round(H / (W / COLS / DOOR_ASPECT)))
        self.rows = rows
        old = {(d.r, d.c): d for d in self.doors}
        self.doors = []
        for r in range(rows):
            for c in range(COLS):
                x0, x1 = round(c * W / COLS), round((c + 1) * W / COLS)
                y0, y1 = round(r * H / rows), round((r + 1) * H / rows)
                d = Door(r, c, pg.Rect(x0, y0, x1 - x0, y1 - y0).inflate(-GAP, -GAP))
                if (r, c) in old:                          # keep state across a resize
                    o = old[(r, c)]
                    d.angle, d.keys, d.photo, d.last = o.angle, o.keys, o.photo, o.last
                self.doors.append(d)

    def pic(self, i, size):
        """Photo i, cover-fitted (cropped, never rotated) to one door."""
        key = (i, size)
        if key not in self.thumbs:
            pg, src = self.pg, self.sources[i]
            w, h = size
            k = max(w / src.get_width(), h / src.get_height())
            sc = pg.transform.smoothscale(src, (math.ceil(src.get_width() * k), math.ceil(src.get_height() * k)))
            self.thumbs[key] = sc.subsurface(pg.Rect((sc.get_width() - w) // 2, (sc.get_height() - h) // 2, w, h)).copy()
        return self.thumbs[key]

    def face(self, size):
        """A painted door: two recessed panels, a handle on the opening side."""
        if size in self.faces:
            return self.faces[size]
        pg = self.pg
        w, h = size
        s = pg.Surface(size)
        top, bot = np.array([226, 220, 206.]), np.array([196, 189, 174.])
        for y in range(h):                                 # light from above
            s.fill((top + (bot - top) * y / max(h - 1, 1)).astype(int), pg.Rect(0, y, w, 1))
        m = max(3, w // 9)
        gap = max(3, h // 40)
        ph = (h - 2 * m - gap) // 2
        for y0, hh in ((m, int(ph * 0.8)), (m + int(ph * 0.8) + gap, h - 2 * m - gap - int(ph * 0.8))):
            R = pg.Rect(m, y0, w - 2 * m, hh)
            pg.draw.rect(s, (182, 175, 160), R)            # recess
            pg.draw.line(s, (150, 143, 128), R.topleft, R.topright, 2)      # its shadowed top edge
            pg.draw.line(s, (150, 143, 128), R.topleft, R.bottomleft, 2)
            pg.draw.line(s, (238, 233, 222), R.bottomleft, R.bottomright, 2)
            pg.draw.line(s, (238, 233, 222), R.topright, R.bottomright, 2)
        hx, hy = w - max(4, m // 2) - 3, h // 2
        pg.draw.rect(s, (90, 86, 80), pg.Rect(hx, hy - h // 14, 4, h // 7), border_radius=2)   # handle
        pg.draw.rect(s, (120, 114, 104), s.get_rect(), 1)
        self.faces[size] = s
        return s

    # ---- the rules
    def open_one(self, m):
        """A movement opens one shut door onto another photo."""
        shut = [d for d in self.doors if d.shut]
        if not shut:
            return
        d = random.choice(shut)
        choices = [i for i in range(len(self.sources)) if i != d.last] or [0]
        d.photo = d.last = random.choice(choices)
        top = float(np.clip(m["angle"], 45, 95)) * random.uniform(0.8, 0.95)
        top = min(top, 82.0)
        t = self.t
        # opening: a few hard cuts, quicker for a quick movement
        dt = 0.2 - 0.14 * m["speed"]
        keys = [(t + dt * (k + 1), top * f) for k, f in enumerate((0.3, 0.65, 1.0))]
        # stays open a while -- longer if the real door was held open -- then
        # swings shut on its own, gathering speed, sometimes bumping once
        stay = math.exp(random.gauss(0, 0.45)) * (2.5 + 2.0 * math.sqrt(max(m["hang"], 0)))
        t1 = keys[-1][0] + float(np.clip(stay, 1.5, 25))
        slow = random.uniform(0.8, 1.4) * (1.0 - 0.5 * m["slam"])
        for f, gap_s in ((0.8, 0.22), (0.5, 0.16), (0.2, 0.11), (0.0, 0.08)):
            t1 += gap_s * slow
            keys.append((t1, top * f))
        if random.random() < 0.4 and m["slam"] < 0.6:      # bounces off the frame once
            keys += [(t1 + 0.07, 7.0), (t1 + 0.16, 0.0)]
        d.keys = keys

    def advance(self):
        for d in self.doors:
            while d.keys and d.keys[0][0] <= self.t:
                d.angle = d.keys.pop(0)[1]

    # ---- drawing
    def draw(self):
        pg = self.pg
        scr = self.screen
        scr.fill((12, 11, 10))
        opened = []
        for d in self.doors:                               # shut doors first ...
            R = d.rect
            if d.angle == 0:
                scr.blit(self.face(R.size), R)
            else:
                scr.blit(self.pic(d.photo, R.size), R)     # the photo behind it
                opened.append(d)
        for d in opened:                                   # ... open doors on top
            self.draw_door(d)
        dim = int(np.clip(70 - 70 * self.level, 0, 70))   # breath: the wall brightens with it
        if dim:
            veil = pg.Surface(scr.get_size())
            veil.set_alpha(dim)
            scr.blit(veil, (0, 0))
        if self.show_clock and self.clock:
            txt = self.font.render(self.clock, True, (255, 255, 255))
            txt.set_alpha(110)
            scr.blit(txt, (scr.get_width() - txt.get_width() - 24, scr.get_height() - 30))
        if self.demo:
            hint = self.font.render("demo   space = breathe   a = auto-breathe " + ("on" if self.auto else "off")
                                    + "   f fullscreen   c clock   q quit", True, (255, 255, 255))
            hint.set_alpha(90)
            scr.blit(hint, (24, scr.get_height() - 30))
        pg.display.flip()

    STRIPS = 24
    SWELL = 0.22       # how much taller the free edge looks as it swings toward you

    def draw_door(self, d):
        """The door hinged on its left edge, swung out toward you by d.angle."""
        pg = self.pg
        R = d.rect
        a = math.radians(min(d.angle, 89.0))
        k, grow = math.cos(a), self.SWELL * math.sin(a)
        face = self.face(R.size)
        shade = int(150 * math.sin(a))                     # turned away from the light
        # its shadow on the photo, along the hinge
        sh = pg.Surface((max(int(R.w * 0.25 * math.sin(a)), 1), R.h))
        sh.set_alpha(int(90 * math.sin(a)))
        self.screen.blit(sh, R.topleft)
        for i in range(self.STRIPS):
            x0, x1 = R.w * i // self.STRIPS, R.w * (i + 1) // self.STRIPS
            d0, d1 = round(x0 * k), round(x1 * k)
            if d1 <= d0 or x1 <= x0:
                continue
            h = round(R.h * (1 + grow * (x0 + x1) / 2 / R.w))
            strip = pg.transform.scale(face.subsurface(pg.Rect(x0, 0, x1 - x0, R.h)), (d1 - d0, h))
            strip.fill((255 - shade,) * 3, special_flags=pg.BLEND_MULT)
            self.screen.blit(strip, (R.x + d0, R.centery - h // 2))
        x = R.x + round(R.w * k)
        h = round(R.h * (1 + grow))
        pg.draw.line(self.screen, (40, 38, 34), (x, R.centery - h // 2), (x, R.centery + h // 2), 2)

    # ---- inputs
    def handle(self, msg):
        k = msg.get("type")
        if k == "breath":
            self.held, self.target = msg["held"], msg["level"]
        elif k == "step":                                  # a breath moves the clock ...
            self.clock = msg.get("clock", self.clock)
        elif k == "move":                                  # ... and every movement it steps over opens a door
            self.open_one(msg)
        elif k == "quit":
            self.quit = True
        elif k == "end":
            self.target, self.held = 0.25, False

    def demo_breath(self):
        self.demo_min = (self.demo_min + 6) % 1440
        self.handle({"type": "step", "clock": f"{self.demo_min // 60:02d}:{self.demo_min % 60:02d}"})
        for _ in range(random.choice([0, 0, 0, 1, 1, 2, 4])):  # movements crossed in this breath
            self.handle({"type": "move", "angle": random.uniform(40, 110), "speed": random.random(),
                         "hang": random.choice([0.5, 2, 4, 12, 30]),
                         "slam": random.choice([0.1, 0.2, 0.3, 0.8]), "size": random.random()})

    def run(self):
        pg = self.pg
        clock = pg.time.Clock()
        fullscreen = False
        while True:
            dt = clock.tick(30) / 1000
            for ev in pg.event.get():
                if ev.type == pg.QUIT or (ev.type == pg.KEYDOWN and ev.key in (pg.K_q, pg.K_ESCAPE)):
                    return
                if ev.type == pg.KEYDOWN:
                    if ev.key == pg.K_f:
                        fullscreen = not fullscreen
                        self.screen = pg.display.set_mode((0, 0) if fullscreen else (1200, 800),
                                                          pg.FULLSCREEN if fullscreen else pg.RESIZABLE)
                        self.fit()
                    elif ev.key == pg.K_c:
                        self.show_clock = not self.show_clock
                    elif self.demo and ev.key == pg.K_SPACE:
                        self.demo_breath()
                    elif self.demo and ev.key == pg.K_a:
                        self.auto = not self.auto
                if ev.type == pg.VIDEORESIZE and not fullscreen:
                    self.screen = pg.display.set_mode((ev.w, ev.h), pg.RESIZABLE)
                    self.fit()
            if self.sock:
                while True:
                    try:
                        data = self.sock.recv(65536)
                    except (BlockingIOError, OSError):
                        break
                    try:
                        self.handle(json.loads(data))
                    except ValueError:
                        pass
            if self.quit:
                return
            if self.demo and self.auto:
                self.demo_t += dt
                if self.demo_t > 4.0:
                    self.demo_t = 0
                    self.demo_breath()
                self.target = 0.6 + 0.35 * math.sin(pg.time.get_ticks() / 1000 * 2 * math.pi / 4.0)
            if not self.held:                              # holding your breath stops time
                self.t += dt
                self.level += min(dt / 0.5, 1) * (self.target - self.level)
            self.advance()
            self.draw()


def main():
    ap = argparse.ArgumentParser(description="the tile window (demo mode unless --live)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--live", action="store_true", help="driven by breathe.py; no demo breathing")
    ap.add_argument("--snapshot", help=argparse.SUPPRESS)       # testing: save a frame and exit
    args = ap.parse_args()
    # the demo doesn't listen, so it never fights a live window for the port
    w = Window(args.port if args.live else 0, demo=not args.live)
    if args.snapshot:
        w.auto = False
        for _ in range(int(os.environ.get("SNAP_BREATHS", "20"))):
            w.demo_breath()
            for _ in range(int(float(os.environ.get("SNAP_GAP", "1.5")) * 30)):
                w.t += 1 / 30
                w.advance()
        w.draw()
        w.pg.image.save(w.screen, args.snapshot)
        return
    try:
        w.run()
    except KeyboardInterrupt:
        pass
    w.pg.quit()


if __name__ == "__main__":
    main()
