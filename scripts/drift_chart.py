"""Chart a drift_track.py run: frequency change after key-on, one panel per direction, the first over against the next.

  python scripts/drift_chart.py RUN.csv [ON_S] [NAME1,NAME2] [TITLE]   (writes RUN.svg next to it and prints a summary table)

NAME1,NAME2 label each panel's first and second over (default "1st over,2nd over, after the rest").

Only the carrier part of each over is used (its first ON_S seconds, default 180); the CW ID after it is keyed and left out.
Plain SVG, no plotting package: hover a point for its value; light and dark follow the viewer's setting.
"""
import csv
import sys

import numpy as np

path = sys.argv[1]
on_s = float(sys.argv[2]) if len(sys.argv) > 2 else 180.0
names = sys.argv[3].split(",") if len(sys.argv) > 3 else ["1st over", "2nd over, after the rest"]
heading = sys.argv[4] if len(sys.argv) > 4 else "Frequency change after key-on"

rows = list(csv.DictReader(open(path)))
overs, cur = [], None
for r in rows:
    link = r["link"]
    if not link:
        cur = None
        continue
    if cur is None or cur["link"] != link:
        cur = {"link": link, "t": [], "f": []}
        overs.append(cur)
    if r["offset_hz"]:
        cur["t"].append(float(r["t_s"]))
        cur["f"].append(float(r["offset_hz"]))

series = []
for o in overs:
    t, f = np.array(o["t"]), np.array(o["f"])
    if len(t) < 8:
        continue
    t = t - t[0]
    keep = t <= on_s
    t, f = t[keep], f[keep]
    med = np.array([np.median(f[max(0, i - 2):i + 3]) for i in range(len(f))])   # drop single-reading spur picks
    good = np.abs(f - med) < 60
    t, f = t[good], f[good]
    nth = sum(1 for s in series if s["link"] == o["link"]) + 1
    series.append({"link": o["link"], "nth": nth, "t": t, "f": f, "d": f - np.median(f[:4])})


def rate(s, a, b):
    m = (s["t"] >= a) & (s["t"] <= b)
    return np.polyfit(s["t"][m], s["f"][m], 1)[0] if m.sum() > 3 else float("nan")


def at(s, x):
    m = np.abs(s["t"] - x) <= 2.5
    return float(np.median(s["f"][m])) if m.any() else float("nan")


print(f"{'over':18s} {'at key-on':>10s} {'after 60 s':>10s} {'at end':>9s} {'total':>8s}   Hz/s: {'0-10 s':>7s} "
      f"{'60-70 s':>8s} {'end':>6s}")
for s in series:
    end = s["t"][-1]
    print(f"{s['link']} #{s['nth']:<11d} {s['f'][0]:+10.0f} {at(s, 60):+10.0f} {s['f'][-1]:+9.0f} {s['f'][-1] - s['f'][0]:+8.0f}"
          f"         {rate(s, 0, 10):+7.1f} {rate(s, 60, 70):+8.1f} {rate(s, end - 10, end):+6.1f}")

# --- SVG
W, H = 980, 494
PL, PR, PT, PB, GAP = 64, 24, 116, 56, 48
pw = (W - PL - PR - GAP) / 2
ph = H - PT - PB
xmax = max(float(s["t"][-1]) for s in series)
dmin = min(float(s["d"].min()) for s in series)
dmax = max(float(s["d"].max()) for s in series)
step = next(v for v in (100, 200, 250, 500, 1000, 2000) if (dmax - dmin) / v <= 7)
ylo, yhi = np.floor(dmin / step) * step, np.ceil(dmax / step) * step
xstep = 30 if xmax > 90 else 5 if xmax < 30 else 10


def X(panel, t):
    return PL + panel * (pw + GAP) + t / xmax * pw


def Y(d):
    return PT + (yhi - d) / (yhi - ylo) * ph


links = sorted({s["link"] for s in series}, key=lambda k: k != "B->A")
title = {"B->A": "B sends, A receives", "A->B": "A sends, B receives"}
name = {1: names[0], 2: names[1]}
out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" font-family="system-ui, sans-serif">', """<style>
  svg { --bg:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --grid:#e4e3df; --s1:#2a78d6; --s2:#eb6834; }
  @media (prefers-color-scheme: dark) { svg { --bg:#1a1a19; --ink:#f0efec; --ink2:#c3c2b7; --grid:#33322f; --s1:#3987e5; --s2:#d95926; } }
  .t { fill: var(--ink); } .m { fill: var(--ink2); font-size: 12px; } .g { stroke: var(--grid); stroke-width: 1; }
  .hit { fill: transparent; } .hit:hover { fill: var(--ink); fill-opacity: .25; }
</style>""", f'<rect width="{W}" height="{H}" fill="var(--bg)"/>',
       f'<text class="t" x="{PL}" y="28" font-size="17" font-weight="600">{heading}</text>',
       f'<text class="m" x="{PL}" y="48">Hz from the first reading; carrier only, 4 readings a second. '
       f'Absolute offsets are in the table printed by drift_chart.py.</text>']
lx = PL
for nth, var in ((1, "--s1"), (2, "--s2")):
    out.append(f'<line x1="{lx}" y1="66" x2="{lx + 22}" y2="66" stroke="var({var})" stroke-width="2"/>'
               f'<text class="m" x="{lx + 28}" y="70">{name[nth]}</text>')
    lx += 200
for p, link in enumerate(links):
    out.append(f'<text class="t" x="{X(p, 0)}" y="{PT - 8}" font-size="13" font-weight="600">{title.get(link, link)}</text>')
    v = ylo
    while v <= yhi + 1e-9:
        out.append(f'<line class="g" x1="{X(p, 0)}" x2="{X(p, xmax)}" y1="{Y(v):.1f}" y2="{Y(v):.1f}"/>')
        out.append(f'<text class="m" x="{X(p, 0) - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:+.0f}</text>')
        v += step
    t = 0.0
    while t <= xmax + 1e-9:
        out.append(f'<text class="m" x="{X(p, t):.1f}" y="{PT + ph + 18}" text-anchor="middle">{t:.0f}</text>')
        t += xstep
    out.append(f'<text class="m" x="{X(p, xmax / 2):.1f}" y="{PT + ph + 40}" text-anchor="middle">seconds since key-on</text>')
    for s in (s for s in series if s["link"] == link):
        var = "--s1" if s["nth"] == 1 else "--s2"
        pts = " ".join(f"{X(p, t):.1f},{Y(d):.1f}" for t, d in zip(s["t"], s["d"]))
        out.append(f'<polyline points="{pts}" fill="none" stroke="var({var})" stroke-width="2" stroke-linejoin="round"/>')
        for i in range(0, len(s["t"]), 8):
            t, d, f = s["t"][i], s["d"][i], s["f"][i]
            out.append(f'<circle class="hit" cx="{X(p, t):.1f}" cy="{Y(d):.1f}" r="6"><title>{name[s["nth"]]}, {t:.0f} s: '
                       f'{d:+.0f} Hz since key-on ({f:+.0f} Hz from where it should be)</title></circle>')
        out.append(f'<text class="m" x="{X(p, s["t"][-1]) - 4:.1f}" y="{Y(s["d"][-1]) + (16 if s["nth"] == 1 else -8):.1f}" '
                   f'text-anchor="end">{s["d"][-1]:+.0f} Hz</text>')
out.append("</svg>")
svg = path.rsplit(".", 1)[0] + ".svg"
open(svg, "w", encoding="utf-8").write("\n".join(out))
print("->", svg)
