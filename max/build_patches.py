"""Write the Max patches for breathe.py's OSC output.

    python max/build_patches.py                                  # default model
    python max/build_patches.py --model crozzoli_bigensemblesmusic_18d.ts --latent 18

Produces, next to this file:
  bstring.maxpat   one bowed-string voice (gen~), used by poly~
  breathe.maxpat   the main patch: OSC in, strings, RAVE (nn~), mix out

Patches are generated rather than hand-edited so that the RAVE section always
has exactly as many latent channels as the model. Re-run after changing model.
"""

import argparse
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
APPVERSION = {"major": 9, "minor": 1, "revision": 5, "architecture": "x64", "modernui": 1}


class Patch:
    def __init__(self, namespace="box", rect=(60, 60, 1200, 800)):
        self.boxes, self.lines, self.n = [], [], 0
        self.namespace, self.rect = namespace, list(rect)

    def add(self, maxclass, x, y, w=None, h=22, text=None, ins=1, outs=1, outtypes=None, **extra):
        self.n += 1
        oid = f"obj-{self.n}"
        box = {"id": oid, "maxclass": maxclass, "patching_rect": [x, y, w or 120, h],
               "numinlets": ins, "numoutlets": outs}
        if outs:
            box["outlettype"] = outtypes or [""] * outs
        if text is not None:
            box["text"] = text
        box.update(extra)
        self.boxes.append({"box": box})
        return oid

    def obj(self, text, x, y, w=None, ins=1, outs=1, outtypes=None, **extra):
        return self.add("newobj", x, y, w or max(40, 7 * len(text) + 16), 22, text,
                        ins, outs, outtypes, **extra)

    def msg(self, text, x, y, w=None):
        return self.add("message", x, y, w or max(40, 7 * len(text) + 16), 22, text, 2, 1)

    def comment(self, text, x, y, w=300, h=None, size=12):
        lines = text.count("\n") + 1
        return self.add("comment", x, y, w, h or 18 * lines + 4, text, 1, 0, fontsize=size)

    def wire(self, a, b, outlet=0, inlet=0):
        self.lines.append({"patchline": {"source": [a, outlet], "destination": [b, inlet]}})

    def dict(self):
        return {"patcher": {
            "fileversion": 1, "appversion": APPVERSION, "classnamespace": self.namespace,
            "rect": self.rect, "bglocked": 0, "openinpresentation": 0, "default_fontsize": 12.0,
            "gridsize": [15.0, 15.0], "boxes": self.boxes, "lines": self.lines}}

    def save(self, name):
        path = os.path.join(HERE, name)
        with open(path, "w") as fh:
            json.dump(self.dict(), fh, indent=1)
        return path


def gen_box(p, code, x, y, n_in, n_out, w=200):
    """A gen~ object whose inner patcher is one codebox wired to in/out objects."""
    g = Patch("dsp.gen", (100, 100, 700, 500))
    cb = g.add("codebox", 20, 60, 600, 360, None, n_in, n_out, code=code,
               fontface=0, fontname="<Monospaced>", fontsize=12.0)
    for i in range(n_in):
        ii = g.obj(f"in {i + 1}", 20 + 60 * i, 20, outs=1)
        g.wire(ii, cb, 0, i)
    for i in range(n_out):
        oo = g.obj(f"out {i + 1}", 20 + 60 * i, 440, ins=1, outs=0)
        g.wire(cb, oo, i, 0)
    return p.add("newobj", x, y, w, 22, "gen~", n_in, n_out, ["signal"] * n_out,
                 patcher=g.dict()["patcher"])


# --------------------------------------------------------------------------
# one bowed-string voice
# --------------------------------------------------------------------------

STRING_CODE = r"""// One bowed note. Triggered by an impulse at in1. Params set by messages.
// Holding (held=1) stops the note's own clock: the bow keeps sustaining
// exactly where it is, until breathing resumes.
Param f0(220);
Param effort(0.5);
Param dur(3);
Param slam(0);
Param held(0);
History p(100);
History a1(0); History a2(0); History a3(0);
History vp(0);
History y1(0); History y2(0);
History es(0);
Delay d(48000);

trig = in1 > 0.5;
mv = 1 - held;
pp = trig ? 0 : p;
dd = max(dur, 0.3);
pn = min(pp + mv / (dd * samplerate), 100);
t = pn * dd;

// vibrato fades in after the bow settles
vpn = wrap(vp + 5.3 / samplerate, 0, 1);
vdepth = 0.0045 * clamp((t - 0.25) / 0.4, 0, 1);
f = f0 * (1 + vdepth * sin(twopi * vpn));

// three slightly detuned saws: a small section
n1 = wrap(a1 + f / samplerate, 0, 1);
n2 = wrap(a2 + f * 1.004 / samplerate, 0, 1);
n3 = wrap(a3 + f * 0.9965 / samplerate, 0, 1);
saw = (n1 + n2 + n3) * (2 / 3) - 1;
bow = noise() * (0.01 + 0.06 * effort * effort);
x = saw + bow;

// effort -> brightness: two-pole lowpass from ~2 to ~20 harmonics
fc = min(f0 * (2 + 18 * effort), samplerate * 0.45);
g = 1 - exp(-twopi * fc / samplerate);
o1 = y1 + g * (x - y1);
o2 = y2 + g * (o1 - y2);

// effort -> faster attack and louder (-30 dB .. 0 dB)
att = 0.35 - 0.3 * effort;
rel = min(0.6, 0.3 * dd);
env = (pn < 1) ? clamp(t / att, 0, 1) * clamp((dd - t) / rel, 0, 1) : 0;
level = pow(10, (-30 + 30 * effort) / 20);
esn = es + 0.003 * (env - es);

// slam -> pizzicato snap at the shut (Karplus-Strong at the same pitch)
L = clamp(samplerate / f0, 2, 47990);
burst = (pn >= 1 && pn < 1 + 1 / (f0 * dd)) ? noise() * slam : 0;
ks = burst + 0.996 * 0.5 * (d.read(L) + d.read(L + 1));
d.write(ks);

out1 = (o2 * esn + ks * 0.3) * level;
out2 = pn > 1 + 2.5 / dd;

p = pn; a1 = n1; a2 = n2; a3 = n3; vp = vpn; y1 = o1; y2 = o2; es = esn;
"""


def build_voice():
    p = Patch(rect=(100, 100, 640, 420))
    p.comment("One bowed-string voice for poly~ bstring.\n"
              "Receives: f0 effort dur slam (from /move). Freezes on 'r held'.", 20, 10, 560)
    i = p.obj("in 1", 20, 60)
    up = p.obj("unpack 0. 0. 0. 0.", 20, 90, outs=4)
    tb = p.obj("t b f", 20, 125, outs=2)
    pf0 = p.obj("prepend f0", 120, 160)
    pef = p.obj("prepend effort", 220, 160)
    pdu = p.obj("prepend dur", 340, 160)
    psl = p.obj("prepend slam", 450, 160)
    rh = p.obj("r held", 450, 60)
    ph = p.obj("prepend held", 450, 90)
    clk = p.obj("click~", 20, 200, outtypes=["signal"])
    busy = p.msg("1", 80, 200)
    g = gen_box(p, STRING_CODE, 20, 245, 1, 2, w=300)
    ed = p.obj("edge~", 240, 285, ins=1, outs=2, outtypes=["bang", "bang"])
    idle = p.msg("0", 240, 315)
    tp = p.obj("thispoly~", 80, 350, ins=1, outs=2)
    o = p.obj("out~ 1", 20, 350, ins=1, outs=0)

    p.wire(i, up)
    p.wire(up, tb, 0, 0)            # f0 last (right-to-left), so it triggers
    p.wire(up, pef, 1)
    p.wire(up, pdu, 2)
    p.wire(up, psl, 3)
    p.wire(tb, pf0, 1)
    p.wire(tb, clk, 0)
    p.wire(tb, busy, 0)
    for m in (pf0, pef, pdu, psl, ph):
        p.wire(m, g)
    p.wire(rh, ph)
    p.wire(clk, g)
    p.wire(busy, tp)
    p.wire(g, o, 0)
    p.wire(g, ed, 1)
    p.wire(ed, idle, 0)
    p.wire(idle, tp)
    return p.save("bstring.maxpat")


# --------------------------------------------------------------------------
# latent processor for RAVE
# --------------------------------------------------------------------------

def latent_code(n):
    lines = [
        "// RAVE latent space, one channel per dimension.",
        "// held=1 freezes every dimension where it is (the house holds your last breath).",
        "// Each /move pushes the first three dimensions toward that movement",
        "// (effort, swing, dwell); the push fades over ~fade seconds.",
        "Param held(0);",
        "Param push(1.5);",
        "Param fade(3);",
        "Param mv(0);",
        "Param b0(0); Param b1(0); Param b2(0);",
        "History lastmv(0);",
        "History gate(0);",
    ]
    lines += [f"History h{i}(0);" for i in range(n)]
    lines += [
        "newmv = mv != lastmv;",
        "gn = newmv ? 1 : (held ? gate : gate * exp(-1 / (max(fade, 0.1) * samplerate)));",
    ]
    bias = ["b0", "b1", "b2"]
    for i in range(n):
        b = f" + push * gn * {bias[i]}" if i < 3 else ""
        lines.append(f"v{i} = held ? h{i} : in{i + 1}{b};")
        lines.append(f"out{i + 1} = v{i};")
    lines.append("lastmv = mv; gate = gn;")
    lines.append(" ".join(f"h{i} = v{i};" for i in range(n)))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# main patch
# --------------------------------------------------------------------------

def build_main(model, n_lat, port):
    p = Patch(rect=(40, 60, 1320, 860))
    p.comment("BREATHE: the apartment, one step of time per breath", 20, 10, 700, size=18)
    p.comment(
        "1. Options > Audio Status: sample rate 44100 (the RAVE models are 44.1 kHz). Headphones.\n"
        "2. Click the speaker (ezdac~) to turn audio on.\n"
        f"3. Terminal:  python breathe.py fridge=live_events.csv --osc {port}\n"
        "   (no mic yet?  add --test to drive this patch with fake breathing)\n"
        "Breathe: each breath moves the day one step; movements play as strings.\n"
        "Hold your breath: the strings sustain where they are and RAVE's latent space freezes.",
        20, 40, 760)

    # ---- OSC in
    p.comment("from breathe.py", 20, 160, 200)
    udp = p.obj(f"udpreceive {port}", 20, 180)
    rt = p.obj("route /breath /held /move /clock", 20, 210, outs=5)
    rm = p.obj("route /noteon /noteoff /cc /program", 820, 125, outs=5)
    p.wire(udp, rm)

    # ---- ORCHESTRA / PIANO: MIDI to a General MIDI synth
    p.comment("ORCHESTRA / PIANO (the main sound)\n"
              "breathe.py --ensemble orchestra|piano picks the notes (music.py).\n"
              "They play on a General MIDI synth: on a Mac, 'AU DLS Synth 1'.\n"
              "Double-click noteout/ctlout/pgmout to pick another device\n"
              "(e.g. an IAC bus into Logic, or a better piano/strings plugin).",
              820, 15, 440)
    off = p.msg("$1 0 $2", 960, 155)
    nout = p.obj("noteout", 820, 190, ins=3, outs=0)
    cout = p.obj("ctlout", 960, 190, ins=3, outs=0)
    pout = p.obj("pgmout", 1080, 190, ins=2, outs=0)
    p.wire(rm, nout, 0)
    p.wire(rm, off, 1)
    p.wire(off, nout)
    p.wire(rm, cout, 2)
    p.wire(rm, pout, 3)
    # displays
    p.comment("breath", 20, 245, 60)
    br = p.add("flonum", 20, 265, 60, 22, None, 1, 2, ["", "bang"], format=6)
    brs = p.add("slider", 90, 245, 140, 40, None, 1, 1, size=1.0, floatoutput=1, orientation=1)
    p.comment("held", 250, 245, 60)
    hl = p.add("toggle", 250, 265, 22, 22, None, 1, 1, ["int"])
    p.comment("clock", 320, 245, 60)
    clk = p.msg("--:--", 320, 265, 70)
    ps = p.obj("prepend set", 320, 295)
    sh = p.obj("s held", 250, 295, ins=1, outs=0)
    p.wire(udp, rt)
    p.wire(rt, br, 0)
    p.wire(rt, brs, 0)
    p.wire(rt, hl, 1)
    p.wire(rt, sh, 1)
    p.wire(rt, ps, 3)
    p.wire(ps, clk)

    # ---- strings
    p.comment("SYNTH STRINGS (off by default; raise the level to blend)\npitch = swing, loudness/brightness = speed,\nlength = time open, pizz = slam",
              20, 340, 330)
    unp = p.obj("unpack 0. 0. 0. 0. 0. 0. 0 0", 20, 405, outs=8)
    pk = p.obj("pack 0. 0. 0. 0.", 20, 440, ins=4)
    pn = p.obj("prepend note", 20, 470)
    poly = p.obj("poly~ bstring 16", 20, 500, ins=1, outs=1, outtypes=["signal"])
    p.comment("strings level", 20, 535, 100)
    sg = p.add("flonum", 20, 555, 60, 22, None, 1, 2, ["", "bang"], format=6)
    sgl = p.obj("loadmess 0.", 90, 555)
    smul = p.obj("*~ 0.", 20, 590, ins=2, outtypes=["signal"])
    p.wire(rt, unp, 2)
    for k in range(4):
        p.wire(unp, pk, k, k)
    p.wire(pk, pn)
    p.wire(pn, poly)
    p.wire(poly, smul)
    p.wire(sgl, sg)
    p.wire(sg, smul, 0, 1)

    # ---- RAVE
    x0 = 470
    p.comment(f"RAVE ({model}, {n_lat} latent dims)\nyour breath (mic) + the strings go in; "
              "the house's latent space comes out.\nHold: the latent freezes. Each movement pushes dims 0-2.",
              x0, 340, 520)
    adc = p.obj("adc~ 1", x0, 405, ins=1, outs=1, outtypes=["signal"])
    p.comment("mic in", x0 + 70, 385, 60)
    mg = p.add("flonum", x0 + 70, 405, 60, 22, None, 1, 2, ["", "bang"], format=6)
    mgl = p.obj("loadmess 1.", x0 + 140, 405)
    mmul = p.obj("*~ 1.", x0, 440, ins=2, outtypes=["signal"])
    p.comment("strings into RAVE", x0 + 210, 385, 120)
    sr = p.add("flonum", x0 + 210, 405, 60, 22, None, 1, 2, ["", "bang"], format=6)
    srl = p.obj("loadmess 0.5", x0 + 280, 405)
    smul2 = p.obj("*~ 0.5", x0 + 210, 440, ins=2, outtypes=["signal"])
    mix_in = p.obj("+~", x0, 475, ins=2, outtypes=["signal"])
    enc = p.obj(f"nn~ {model} encode", x0, 510, w=420, ins=1, outs=n_lat,
                outtypes=["signal"] * n_lat)
    lat = gen_box(p, latent_code(n_lat), x0, 560, n_lat, n_lat, w=420)
    dec = p.obj(f"nn~ {model} decode", x0, 610, w=420, ins=n_lat, outs=1, outtypes=["signal"])
    p.comment("RAVE level", x0, 645, 100)
    rg = p.add("flonum", x0, 665, 60, 22, None, 1, 2, ["", "bang"], format=6)
    rgl = p.obj("loadmess 0.25", x0 + 70, 665)
    rmul = p.obj("*~ 0.25", x0, 700, ins=2, outtypes=["signal"])

    p.wire(adc, mmul)
    p.wire(mgl, mg)
    p.wire(mg, mmul, 0, 1)
    p.wire(mmul, mix_in, 0, 0)
    p.wire(poly, smul2)
    p.wire(srl, sr)
    p.wire(sr, smul2, 0, 1)
    p.wire(smul2, mix_in, 0, 1)
    p.wire(mix_in, enc)
    for k in range(n_lat):
        p.wire(enc, lat, k, k)
        p.wire(lat, dec, k, k)
    p.wire(dec, rmul)
    p.wire(rgl, rg)
    p.wire(rg, rmul, 0, 1)

    # movement -> latent push; held -> latent freeze
    rh = p.obj("r held", x0 + 440, 470)
    ph = p.obj("prepend held", x0 + 440, 500)
    p.wire(rh, ph)
    p.wire(ph, lat)
    # /move fields: 0 f0, 1 effort, 2 dur, 3 slam, 4 swing01, 5 dwell01, 6 object, 7 id
    # effort, swing, dwell -> b0 b1 b2 (scaled to -1..1); id -> mv (a new movement)
    eff = p.obj("expr $f1 * 2 - 1", x0 + 560, 440)
    sw = p.obj("expr $f1 * 2 - 1", x0 + 690, 440)
    dw = p.obj("expr $f1 * 2 - 1", x0 + 820, 440)
    pb0 = p.obj("prepend b0", x0 + 560, 470)
    pb1 = p.obj("prepend b1", x0 + 690, 470)
    pb2 = p.obj("prepend b2", x0 + 820, 470)
    pmv = p.obj("prepend mv", x0 + 950, 470)
    p.wire(unp, eff, 1)
    p.wire(unp, sw, 4)
    p.wire(unp, dw, 5)
    p.wire(unp, pmv, 7)
    p.wire(eff, pb0)
    p.wire(sw, pb1)
    p.wire(dw, pb2)
    for m in (pb0, pb1, pb2, pmv):
        p.wire(m, lat)
    p.comment("latent push", x0 + 560, 520, 90)
    pu = p.add("flonum", x0 + 650, 520, 60, 22, None, 1, 2, ["", "bang"], format=6)
    pul = p.obj("loadmess 1.5", x0 + 720, 520)
    ppu = p.obj("prepend push", x0 + 820, 520)
    p.wire(pul, pu)
    p.wire(pu, ppu)
    p.wire(ppu, lat)

    # ---- out
    p.comment("master", 20, 640, 60)
    mst = p.add("flonum", 20, 660, 60, 22, None, 1, 2, ["", "bang"], format=6)
    mstl = p.obj("loadmess 0.8", 90, 660)
    sum_ = p.obj("+~", 20, 740, ins=2, outtypes=["signal"])
    mmst = p.obj("*~ 0.8", 20, 770, ins=2, outtypes=["signal"])
    clip = p.obj("clip~ -1. 1.", 20, 800, ins=3, outtypes=["signal"])
    dac = p.add("ezdac~", 160, 790, 45, 45, None, 2, 0)
    p.wire(smul, sum_, 0, 0)
    p.wire(rmul, sum_, 0, 1)
    p.wire(sum_, mmst)
    p.wire(mstl, mst)
    p.wire(mst, mmst, 0, 1)
    p.wire(mmst, clip)
    p.wire(clip, dac, 0, 0)
    p.wire(clip, dac, 0, 1)
    return p.save("breathe.maxpat")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="mrp_strengjavera_b2048_r44100_z16.ts")
    ap.add_argument("--latent", type=int, default=8,
                    help="latent channels nn~ encode outputs for this model")
    ap.add_argument("--port", type=int, default=7400)
    args = ap.parse_args()
    print("wrote", build_voice())
    print("wrote", build_main(args.model, args.latent, args.port))


if __name__ == "__main__":
    main()
