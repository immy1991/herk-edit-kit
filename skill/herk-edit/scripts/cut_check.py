#!/usr/bin/env python3
"""cut_check.py: the jump-cut rules, checked two ways.

  plan    Lint the motion plan against the cut list, before the render:
            1. no move (zoom, pan, slide, scale) runs across a cut;
            2. a punch-in is at most --max-punch (1.06x) and starts on a cut frame;
            3. a cue due within --snap seconds of a cut sits on the cut itself.
          Prints the snapped time for every cue that misses.
  render  Look at the draft around every cut: a zoom or slide that is still running on
          both sides of a visible cut is a move eased across it. A cut covered by
          B-roll (no picture change at the cut) is skipped and listed.

Cuts come from the kit's EDL files (cut-silences, then cut-mistakes, in that order:
pass each with --edl) or from --cuts, in seconds on the edited timeline.

The motion plan (motion-plan.json) is written while building the composition:
  {"moves":     [{"id": "push-1", "start": 3.0, "end": 5.0, "ease": "power2.out",
                  "scale_from": 1.0, "scale_to": 1.04}],
   "punch_ins": [{"id": "p1", "t": 4.0, "scale": 1.06}],
   "cues":      [{"id": "cap-12", "t": 5.1}]}

Needs ffmpeg, ffprobe and numpy (render only). Run it with the checks venv:
  ~/.video-checks/venv/bin/python -I cut_check.py render draft.mp4 --edl a.silence-edl.json
Exit 0 = all rules hold, 1 = at least one FAIL, 2 = bad input or a missing tool.
"""
import argparse, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import frame_scan as fs  # noqa: E402  (same folder; -I leaves the script folder off sys.path)

DEFAULTS = {
    "max_punch": 1.06,   # largest punch-in scale
    "snap": 0.25,        # a cue this close to a cut snaps onto it, seconds
    "fps": 30.0,         # plan only: frame rate used for "on the cut frame" (half a frame each way)
    "window": 5,         # render: frames measured on each side of a cut
    "size": 640,         # render: long side of the analysis picture
    "cell": 64,          # render: cell size for the motion fit, analysis pixels
    "zoom_min": 0.004,   # render: scale change over the window that counts as a zoom (0.004 = 0.4%)
    "slide_min": 0.005,  # render: slide over the window that counts, as a share of the frame width
    "visible": 1.5,      # render: a cell must change this many times more at the cut than on any other frame
}


# ---------- cut list ----------

def cuts_from_edl(paths):
    """Apply the EDLs in order and return the cut times on the final edited timeline."""
    cuts = None
    for p in paths:
        with open(p) as fh:
            edl = json.load(fh)
        keep = edl.get("keep_ranges")
        if not isinstance(keep, list) or not keep:
            raise ValueError(f"{p}: no keep_ranges list")
        ranges = []
        for r in keep:
            a, b = float(r["start"]), float(r["end"])
            if b <= a:
                raise ValueError(f"{p}: keep range {a}-{b} is empty or reversed")
            if ranges and a < ranges[-1][1]:
                raise ValueError(f"{p}: keep ranges overlap or are out of order at {a}")
            ranges.append((a, b))
        # map earlier cuts (on this EDL's input timeline) through this EDL
        mapped, offset, bounds = [], 0.0, []
        for i, (a, b) in enumerate(ranges):
            if cuts:
                mapped += [offset + (c - a) for c in cuts if a < c < b]
            if i:
                bounds.append(offset)
            offset += b - a
        cuts = sorted(set(round(c, 6) for c in mapped + bounds))
    return cuts or []


def parse_cuts(text):
    try:
        return sorted(float(v) for v in text.split(",") if v.strip())
    except ValueError:
        raise ValueError(f"--cuts must be seconds separated by commas, got {text!r}")


# ---------- plan lint ----------

def lint_plan(plan, cuts, s):
    tol = 0.5 / s["fps"]
    rows = []

    def nearest(t):
        if not cuts:
            return None
        return min(cuts, key=lambda cut: abs(cut - t))
    for m in plan.get("moves", []):
        a, b = float(m["start"]), float(m["end"])
        across = [c for c in cuts if a < c - tol and b > c + tol]
        rows.append({"rule": "no move across a cut", "item": m.get("id", "?"),
                     "result": "FAIL" if across else "PASS",
                     "detail": (f"{a:.3f}-{b:.3f} s runs across the cut at " + ", ".join(f"{c:.3f}" for c in across)
                                + " s: end it before the cut or start it after") if across else f"{a:.3f}-{b:.3f} s"})
    for p in plan.get("punch_ins", []):
        t, sc = float(p["t"]), float(p.get("scale", 0))
        c = nearest(t)
        problems = []
        if sc > s["max_punch"] + 1e-9:
            problems.append(f"scale {sc} is over {s['max_punch']}")
        if c is None or abs(t - c) > tol:
            problems.append(f"starts at {t:.3f} s, not on a cut frame" + (f" (nearest cut {c:.3f} s)" if c is not None else " (no cuts)"))
        rows.append({"rule": "punch-in only on a cut, at most %.2fx" % s["max_punch"], "item": p.get("id", "?"),
                     "result": "FAIL" if problems else "PASS",
                     "detail": "; ".join(problems) if problems else f"{t:.3f} s, {sc}x"})
    for q in plan.get("cues", []):
        t = float(q["t"])
        c = nearest(t)
        miss = c is not None and tol < abs(t - c) <= s["snap"]
        rows.append({"rule": "cue near a cut snaps onto it", "item": q.get("id", "?"),
                     "result": "FAIL" if miss else "PASS",
                     "detail": f"{t:.3f} s is {abs(t - c):.3f} s from the cut at {c:.3f} s: snap to {c:.3f}" if miss
                     else f"{t:.3f} s", "snap_to": round(c, 3) if miss else None})
    return rows


# ---------- render check ----------

def fit_motion(a, b, cell):
    """Fit one zoom-and-slide to the cell motions between a and b.

    Returns (zoom, tx, ty, cells_used): zoom is the scale change (0.01 = 1% bigger),
    tx and ty the slide in analysis pixels. Cells that disagree (a moving face) are dropped."""
    dy, dx, peak, tex, cy, cx = fs.cell_shifts(a, b, cell)
    H, W = a.shape
    use = (peak >= 0.3) & (tex >= 5.0)
    X, Y = (cx - W / 2.0)[use], (cy - H / 2.0)[use]
    U, V = dx[use], dy[use]
    keep = fs.np.ones(len(U), dtype=bool)
    sol = (0.0, 0.0, 0.0)
    for _ in range(3):
        if keep.sum() < 6:
            return None
        n = keep.sum()
        A = fs.np.zeros((2 * n, 3))
        A[:n, 0], A[:n, 1] = X[keep], 1.0
        A[n:, 0], A[n:, 2] = Y[keep], 1.0
        rhs = fs.np.concatenate([U[keep], V[keep]])
        sol = fs.np.linalg.lstsq(A, rhs, rcond=None)[0]
        res = fs.np.hypot(U - (sol[0] * X + sol[1]), V - (sol[0] * Y + sol[2]))
        keep = res <= 1.5
    return float(sol[0]), float(sol[1]), float(sol[2]), int(keep.sum())


def check_render(path, cuts, s):
    info = fs.probe(path)
    fps, L = info["fps"], int(s["window"])
    rows = []
    for c in cuts:
        cf = int(round(c * fps))                 # first frame after the cut
        first = cf - L - 1
        if first < 0 or (cf + L) / fps > info["duration"]:
            rows.append({"cut": c, "result": "SKIP", "detail": "too close to the start or end to measure"})
            continue
        F = list(fs.frames(path, info, None, s["size"], start=first / fps, count=2 * L + 2))
        if len(F) < 2 * L + 2:
            rows.append({"cut": c, "result": "SKIP", "detail": "could not read the frames around it"})
            continue
        pre, post = F[:L + 1], F[L + 1:]      # pre[-1] is the last frame before the cut
        # A cut shows when some area changes at the cut far more than it does on any other
        # frame in the window. B-roll or a card over the cut leaves no such area.
        ys, xs = fs.grid(*F[0].shape, s["cell"])
        steps = [fs.cell_stats(F[i], F[i + 1], ys, xs)[0] for i in range(len(F) - 1)]
        others = fs.np.max([m for i, m in enumerate(steps) if i != L], axis=0)
        jump = float((steps[L] / (others + 1.0)).max())
        if jump < s["visible"]:
            rows.append({"cut": c, "result": "COVERED", "detail": f"no cut shows in the picture (score {jump:.1f}, "
                         f"needs {s['visible']}): B-roll or a card covers it, or the join is seamless"})
            continue
        before = fit_motion(pre[0], pre[-1], s["cell"])
        after = fit_motion(post[0], post[-1], s["cell"])
        if before is None or after is None:
            rows.append({"cut": c, "result": "SKIP", "detail": "too little texture to measure motion"})
            continue
        W = F[0].shape[1]
        zb, za = before[0], after[0]
        sb, sa = fs.np.hypot(before[1], before[2]) / W, fs.np.hypot(after[1], after[2]) / W
        cos = ((before[1] * after[1] + before[2] * after[2]) /
               max(fs.np.hypot(before[1], before[2]) * fs.np.hypot(after[1], after[2]), 1e-9))
        zoom_across = abs(zb) >= s["zoom_min"] and abs(za) >= s["zoom_min"] and zb * za > 0
        slide_across = sb >= s["slide_min"] and sa >= s["slide_min"] and cos >= 0.7
        detail = (f"before: zoom {zb * 100:+.2f}%, slide {sb * 100:.2f}% of width; "
                  f"after: zoom {za * 100:+.2f}%, slide {sa * 100:.2f}% (over {L} frames each side)")
        what = [w for w, on in (("a zoom", zoom_across), ("a slide", slide_across)) if on]
        rows.append({"cut": c, "result": "FAIL" if what else "PASS",
                     "detail": (" and ".join(what) + " runs across the cut. " if what else "") + detail})
    return info, rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "render"):
        p = sub.add_parser(name)
        if name == "plan":
            p.add_argument("plan", help="motion-plan.json")
        else:
            p.add_argument("video", help="the draft render")
        p.add_argument("--edl", action="append", help="kit EDL (keep_ranges), in the order applied; repeatable")
        p.add_argument("--cuts", help="cut times in seconds on the edited timeline, comma separated")
        keys = ("max_punch", "snap", "fps") if name == "plan" else ("window", "size", "cell", "zoom_min", "slide_min", "visible")
        for k in keys:
            p.add_argument("--" + k.replace("_", "-"), type=float, default=None)
        p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    s, given = dict(DEFAULTS), set()
    for k in DEFAULTS:
        v = getattr(args, k, None)
        if v is not None:
            s[k] = int(v) if k in ("window", "size", "cell") else v
            given.add(k)
    try:
        if not args.edl and not args.cuts:
            raise ValueError("give the cuts: --edl <kit EDL> (repeatable) or --cuts 4.0,8.0")
        cuts = cuts_from_edl(args.edl) if args.edl else parse_cuts(args.cuts)
        source = "EDL " + " then ".join(args.edl) if args.edl else "--cuts"
        if args.cmd == "plan":
            with open(args.plan) as fh:
                plan = json.load(fh)
            rows = lint_plan(plan, cuts, s)
            keys = ("max_punch", "snap", "fps")
        else:
            if fs.np is None:
                raise ValueError("numpy is missing: run with ~/.video-checks/venv/bin/python -I")
            fs.need_tools()
            _, rows = check_render(args.video, cuts, s)
            keys = ("window", "size", "cell", "zoom_min", "slide_min", "visible")
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2
    fails = sum(r["result"] == "FAIL" for r in rows)
    if args.json:
        print(json.dumps({"check": args.cmd, "cuts": cuts, "cuts_from": source, "rows": rows,
                          "settings": {k: s[k] for k in keys}, "settings_given": sorted(given)}, indent=2))
        return 1 if fails else 0
    print(f"cuts ({source}): " + (", ".join(f"{c:.3f}" for c in cuts) if cuts else "none") + " s")
    for r in rows:
        head = f"{r['rule']}: {r['item']}" if "rule" in r else f"cut {r['cut']:.3f} s"
        print(f"  {r['result']:7} {head} - {r['detail']}")
    print("settings: " + ", ".join(f"{k} {s[k]} ({'set' if k in given else 'default'})" for k in keys))
    print(f"FAIL {fails} of {len(rows)}" if fails else f"PASS {len(rows)} checked")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
