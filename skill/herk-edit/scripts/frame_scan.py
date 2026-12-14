#!/usr/bin/env python3
"""frame_scan.py: every-frame checks on a rendered or captured video.

  glitch  A still area jumps to another picture for 1 to 3 frames, then snaps back
          to the picture it had before (A-B-A). For each hit it prints an ffmpeg
          command that freezes the frame just before the bad stretch.
  motion  One-frame pops (FLICKER: a frame that matches neither neighbour while the
          neighbours match each other) and back-and-forth jumps (REVERSAL: an area on a
          steady path, still or moving, leaves it one way for a frame and comes straight
          back). Rain, steam and other random motion have no steady path and are skipped.
  same    After a fix: the new take has the same frame count as the last take, and
          every frame outside the spans the fix touched is within --min-db PSNR of it.

Works on any layout: the frame is split into cells, and each cell is judged on its
own, so a talking face, a screen recording and a card are all handled the same way.
Limit the scan to one part of the frame with --region and skip planned flashes with
--allow. It reads video and prints findings; it never writes or re-encodes a file.

Needs ffmpeg and ffprobe on PATH and numpy. Run it with the checks venv:
  ~/.video-checks/venv/bin/python -I frame_scan.py glitch draft.mp4
Exit 0 = nothing found, 1 = findings to look at, 2 = bad input or a missing tool.
"""
import argparse, collections, json, math, re, shutil, subprocess, sys

try:
    import numpy as np
except ImportError:  # reported in main() with the fix
    np = None

DEFAULTS = {
    # analysis picture
    "size": 256,          # long side of the analysis picture, pixels
    "cell": 32,           # cell size in analysis pixels
    # glitch (A-B-A in a still area)
    "jump_mad": 10.0,     # mean grey-level change a cell needs to count as a jump (0-255)
    "jump_share": 0.15,   # share of the cell's pixels that must change by more than 25 levels
    "back_mad": 2.5,      # how close the picture after the glitch must be to the one before
    "still_mad": 2.0,     # most change allowed between frames for an area to count as still
    "still_frames": 2,    # frames of stillness needed on each side
    "max_frames": 3,      # longest glitch looked for, frames
    # motion
    "pop_mad": 10.0,      # FLICKER: change to and from the popped frame
    "pop_share": 0.15,
    "pop_ratio": 0.5,     # FLICKER: neighbours must differ by at most this share of the pop
    "steady_mad": 6.0,    # FLICKER: most change allowed around the cell just before and just after
    "rev_px": 1.5,        # REVERSAL: smallest move each way, analysis pixels
    "rev_cos": -0.7,      # REVERSAL: how opposite the two moves must be (-1 = exactly back)
    "rev_peak": 0.25,     # REVERSAL: phase-correlation confidence needed for both moves
    "steady_peak": 0.5,   # REVERSAL: confidence needed for the steady path before and after
    "steady_px": 1.0,     # REVERSAL: the path before and after may differ by at most this, analysis px
    "min_cells": 2,       # REVERSAL: cells that must jump together
    "texture": 5.0,       # REVERSAL: cells flatter than this (grey-level std) are skipped
    # same
    "min_db": 35.0,       # PSNR floor for frames the fix did not touch
}
PIX_CHANGE = 25  # grey levels; a pixel that moved more than this counts as changed


# ---------- tools and input ----------

def run(cmd, binary=False):
    return subprocess.run(cmd, text=not binary, capture_output=True)


def need_tools():
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if missing:
        raise SystemExit(f"error: {', '.join(missing)} not found on PATH")


def probe(path):
    r = run(["ffprobe", "-select_streams", "v:0", "-v", "error", "-of", "json", "-show_entries",
             "stream=width,height,avg_frame_rate,r_frame_rate:format=duration", path])
    if r.returncode != 0:
        raise ValueError(f"{path}: ffprobe could not read it ({r.stderr.strip()[:200]})")
    data = json.loads(r.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise ValueError(f"{path}: no video stream")
    s = streams[0]

    def rate(v):
        try:
            a, b = v.split("/")
            return float(a) / float(b) if float(b) else 0.0
        except (AttributeError, ValueError):
            return 0.0
    fps = rate(s.get("avg_frame_rate")) or rate(s.get("r_frame_rate"))
    if not fps:
        raise ValueError(f"{path}: frame rate unknown")
    return {"width": int(s["width"]), "height": int(s["height"]), "fps": fps,
            "duration": float((data.get("format") or {}).get("duration") or 0)}


def parse_region(text, width, height):
    if not text:
        return None
    try:
        x, y, w, h = (int(round(float(v))) for v in text.split(","))
    except ValueError:
        raise ValueError(f"--region must be x,y,w,h in source pixels, got {text!r}")
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height:
        raise ValueError(f"--region {text} falls outside the {width}x{height} frame")
    return x, y, w, h


def parse_spans(items):
    spans = []
    for item in items or []:
        for part in item.split(","):
            m = re.fullmatch(r"\s*([0-9.]+)\s*-\s*([0-9.]+)\s*", part)
            if not m or float(m.group(1)) > float(m.group(2)):
                raise ValueError(f"span must look like 12.0-12.5 (seconds), got {part!r}")
            spans.append((float(m.group(1)), float(m.group(2))))
    return spans


def in_spans(t0, t1, spans):
    return any(t0 <= b and t1 >= a for a, b in spans)


def analysis_size(w, h, long_side):
    if w >= h:
        return long_side, max(8, int(round(long_side * h / w)))
    return max(8, int(round(long_side * w / h))), long_side


def frames(path, info, region, long_side, start=None, count=None):
    """Yield grey uint8 frames at analysis size, one per decoded frame.

    start (seconds) seeks before decoding; count stops after that many frames."""
    src_w, src_h = (region[2], region[3]) if region else (info["width"], info["height"])
    W, H = analysis_size(src_w, src_h, long_side)
    vf = []
    if region:
        vf.append("crop={2}:{3}:{0}:{1}".format(*region))
    vf.append(f"scale={W}:{H}:flags=area,format=gray")
    seek = ["-ss", f"{start:.6f}"] if start else []
    limit = ["-frames:v", str(int(count))] if count else []
    cmd = ["ffmpeg", "-v", "error", "-nostdin", *seek, "-i", path, "-map", "0:v:0", "-vf", ",".join(vf),
           *limit, "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    size = W * H
    ended = False
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                ended = True
                break
            yield np.frombuffer(buf, dtype=np.uint8).reshape(H, W)
    finally:
        if not ended:            # the caller stopped early: stop ffmpeg quietly
            proc.kill()
        proc.stdout.close()
        err = proc.stderr.read().decode(errors="replace")
        proc.wait()
        if ended and proc.returncode != 0:
            raise ValueError(f"{path}: ffmpeg failed: {err.strip()[:200]}")


# ---------- per-cell measures ----------

def grid(h, w, cell):
    rows, cols = max(1, round(h / cell)), max(1, round(w / cell))
    ys = np.linspace(0, h, rows + 1).astype(int)
    xs = np.linspace(0, w, cols + 1).astype(int)
    return ys, xs


def cell_stats(a, b, ys, xs):
    """Mean absolute difference and share of changed pixels, per cell (rows x cols)."""
    d = np.abs(a.astype(np.int16) - b.astype(np.int16))
    area = np.outer(np.diff(ys), np.diff(xs)).astype(np.float64)
    s = np.add.reduceat(np.add.reduceat(d.astype(np.float64), ys[:-1], axis=0), xs[:-1], axis=1)
    c = np.add.reduceat(np.add.reduceat((d > PIX_CHANGE).astype(np.float64), ys[:-1], axis=0), xs[:-1], axis=1)
    return s / area, c / area


def cell_shifts(a, b, cell):
    """Phase correlation per square cell: how far each cell's content moved from a to b.

    Returns arrays (dy, dx, peak, texture, cy, cx) of shape (rows, cols); cy, cx are the
    cell centres in analysis pixels. A positive dx means the content moved right."""
    H, W = a.shape
    ny, nx = H // cell, W // cell
    if ny == 0 or nx == 0:
        raise ValueError("picture is smaller than one cell; lower --cell or raise --size")
    oy, ox = (H - ny * cell) // 2, (W - nx * cell) // 2

    def tiles(img):
        t = img[oy:oy + ny * cell, ox:ox + nx * cell].astype(np.float64)
        return t.reshape(ny, cell, nx, cell).transpose(0, 2, 1, 3)
    A, B = tiles(a), tiles(b)
    texture = A.std(axis=(2, 3))
    A = A - A.mean(axis=(2, 3), keepdims=True)
    B = B - B.mean(axis=(2, 3), keepdims=True)
    win = np.outer(np.hanning(cell), np.hanning(cell))
    R = np.fft.fft2(B * win) * np.conj(np.fft.fft2(A * win))
    R /= np.abs(R) + 1e-9
    r = np.real(np.fft.ifft2(R)).reshape(ny, nx, cell * cell)
    idx = r.argmax(axis=-1)
    peak = r.max(axis=-1)
    py, px = np.unravel_index(idx, (cell, cell))
    r = r.reshape(ny, nx, cell, cell)
    jj, ii = np.meshgrid(np.arange(nx), np.arange(ny))

    def sub(axis_pos, other, along_y):
        # parabolic fit through the peak and its two neighbours, wrapping at the edges
        lo, hi = (axis_pos - 1) % cell, (axis_pos + 1) % cell
        if along_y:
            l, c0, h = r[ii, jj, lo, other], r[ii, jj, axis_pos, other], r[ii, jj, hi, other]
        else:
            l, c0, h = r[ii, jj, other, lo], r[ii, jj, other, axis_pos], r[ii, jj, other, hi]
        den = l - 2 * c0 + h
        off = np.where(np.abs(den) > 1e-9, 0.5 * (l - h) / np.where(den == 0, 1, den), 0.0)
        return np.clip(off, -0.5, 0.5)
    dy = py + sub(py, px, True)
    dx = px + sub(px, py, False)
    dy = np.where(dy > cell / 2, dy - cell, dy)
    dx = np.where(dx > cell / 2, dx - cell, dx)
    cy = oy + (np.arange(ny) + 0.5) * cell
    cx = ox + (np.arange(nx) + 0.5) * cell
    cyg, cxg = np.meshgrid(cy, cx, indexing="ij")
    return dy, dx, peak, texture, cyg, cxg


# ---------- scans ----------

def bbox(mask, ys, xs, scale, offset):
    rr, cc = np.nonzero(mask)
    x0, x1 = xs[cc.min()], xs[cc.max() + 1]
    y0, y1 = ys[rr.min()], ys[rr.max() + 1]
    ox, oy = offset
    return [int(round(ox + x0 * scale)), int(round(oy + y0 * scale)),
            int(round((x1 - x0) * scale)), int(round((y1 - y0) * scale))]


def scan_glitch(path, s, region=None, allow=()):
    info = probe(path)
    keep = s["max_frames"] + 2 * s["still_frames"] + 3
    buf = collections.deque(maxlen=keep)   # (index, frame)
    steps = {}                              # index -> mad of (index-1 -> index), per cell
    events, n, ys = [], -1, None
    S, K = s["still_frames"], s["max_frames"]
    for n, f in enumerate(frames(path, info, region, s["size"])):
        if ys is None:
            ys, xs = grid(*f.shape, s["cell"])
            scale = (region[2] if region else info["width"]) / f.shape[1]
            offset = (region[0], region[1]) if region else (0, 0)
        if buf:
            steps[n] = cell_stats(buf[-1][1], f, ys, xs)[0]
        steps.pop(n - keep - 2, None)
        buf.append((n, f))
        F = dict(buf)
        for k in range(1, K + 1):
            t = n - S - k
            if t - 1 - S < 0:
                continue
            a = F[t - 1]
            mask = np.ones((len(ys) - 1, len(xs) - 1), dtype=bool)
            peak = np.zeros_like(mask, dtype=np.float64)
            for j in range(k):
                mad, share = cell_stats(a, F[t + j], ys, xs)
                mask &= (mad >= s["jump_mad"]) & (share >= s["jump_share"])
                peak = np.maximum(peak, mad)
            if not mask.any():
                continue
            back = cell_stats(a, F[t + k], ys, xs)[0]
            mask &= (back <= s["back_mad"]) & (back <= 0.2 * peak)
            # still on both sides: the S steps into frame t-1, and the S steps after frame t+k
            before = [steps.get(t - 1 - i) for i in range(S)]
            after = [steps.get(t + k + 1 + i) for i in range(S)]
            if any(st is None for st in before + after):
                continue
            for st in before + after:
                mask &= st <= s["still_mad"]
            if mask.any():
                t0, t1 = t / info["fps"], (t + k) / info["fps"]
                if in_spans(t0, t1, allow):
                    continue
                events.append({"kind": "GLITCH", "first_frame": t, "last_frame": t + k - 1, "frames": k,
                               "start": round(t0, 3), "end": round(t1, 3), "cells": int(mask.sum()),
                               "max_mad": round(float(peak[mask].max()), 1),
                               "box": bbox(mask, ys, xs, scale, offset), "hold_frame": t - 1})
    return info, n + 1, merge(events)


def merge(events):
    out = []
    for e in sorted(events, key=lambda e: (e["first_frame"], e["last_frame"])):
        if out and e["kind"] == out[-1]["kind"] and e["first_frame"] <= out[-1]["last_frame"] + 1:
            last = out[-1]
            last["last_frame"] = max(last["last_frame"], e["last_frame"])
            last["end"] = max(last["end"], e["end"])
            last["cells"] = max(last["cells"], e["cells"])
            for key in ("max_mad", "max_px"):
                if key in e:
                    last[key] = max(last.get(key, 0), e[key])
            last["frames"] = last["last_frame"] - last["first_frame"] + 1
            continue
        out.append(dict(e))
    return out


def neighbourhood_max(a):
    """Largest value in each cell's 3x3 neighbourhood (the cell included)."""
    p = np.pad(a, 1, mode="edge")
    h, w = a.shape
    return np.max([p[dy:dy + h, dx:dx + w] for dy in range(3) for dx in range(3)], axis=0)


def scan_motion(path, s, region=None, allow=()):
    info = probe(path)
    win = collections.deque(maxlen=5)      # the last five frames
    steps = collections.deque(maxlen=4)    # cell_stats for the steps between them
    shifts = collections.deque(maxlen=4)   # cell_shifts for the same steps
    events, n, ys = [], -1, None
    for n, f in enumerate(frames(path, info, region, s["size"])):
        if ys is None:
            ys, xs = grid(*f.shape, s["cell"])
            scale = (region[2] if region else info["width"]) / f.shape[1]
            offset = (region[0], region[1]) if region else (0, 0)
        if win:
            steps.append(cell_stats(win[-1], f, ys, xs))
            shifts.append(cell_shifts(win[-1], f, s["cell"]))
        win.append(f)
        if len(steps) < 4:
            continue
        t = n - 2                              # the frame judged: steps are (t-2>t-1), (t-1>t), (t>t+1), (t+1>t+2)
        t0, t1 = t / info["fps"], (t + 1) / info["fps"]
        if in_spans(t0, t1, allow):
            continue
        # FLICKER: frame t matches neither neighbour, the neighbours match each other, and the
        # area around it is steady just before and just after (an object crossing the cell is not).
        (mb, _), (m1, c1), (m2, c2), (ma, _) = steps
        mn = cell_stats(win[1], win[3], ys, xs)[0]
        pop = np.minimum(m1, m2)
        around = np.maximum(neighbourhood_max(mb), neighbourhood_max(ma))
        mask = ((m1 >= s["pop_mad"]) & (m2 >= s["pop_mad"]) & (c1 >= s["pop_share"]) &
                (c2 >= s["pop_share"]) & (mn <= s["pop_ratio"] * pop) & (around <= s["steady_mad"]))
        if mask.any():
            events.append({"kind": "FLICKER", "first_frame": t, "last_frame": t, "frames": 1,
                           "start": round(t0, 3), "end": round(t1, 3), "cells": int(mask.sum()),
                           "max_mad": round(float(pop[mask].max()), 1),
                           "box": bbox(mask, ys, xs, scale, offset)})
        # REVERSAL: on a steady, confident path before and after (v0 close to v3), frame t leaves
        # the path one way and comes straight back, in at least min_cells cells.
        (y0, x0, p0, _, cy, cx), (y1, x1, p1, tex, _, _), (y2, x2, p2, _, _, _), (y3, x3, p3, _, _, _) = shifts
        steady = (p0 >= s["steady_peak"]) & (p3 >= s["steady_peak"]) & (np.hypot(y0 - y3, x0 - x3) <= s["steady_px"])
        ey1, ex1, ey2, ex2 = y1 - y0, x1 - x0, y2 - y0, x2 - x0
        e1, e2 = np.hypot(ey1, ex1), np.hypot(ey2, ex2)
        cos = (ey1 * ey2 + ex1 * ex2) / np.maximum(e1 * e2, 1e-9)
        rmask = (steady & (e1 >= s["rev_px"]) & (e2 >= s["rev_px"]) & (cos <= s["rev_cos"]) &
                 (p1 >= s["rev_peak"]) & (p2 >= s["rev_peak"]) & (tex >= s["texture"]))
        if rmask.sum() >= s["min_cells"]:
            rr, cc = np.nonzero(rmask)
            half = s["cell"] / 2
            bx0, bx1 = cx[rr, cc].min() - half, cx[rr, cc].max() + half
            by0, by1 = cy[rr, cc].min() - half, cy[rr, cc].max() + half
            ox, oy = offset
            events.append({"kind": "REVERSAL", "first_frame": t, "last_frame": t, "frames": 1,
                           "start": round(t0, 3), "end": round(t1, 3), "cells": int(rmask.sum()),
                           "max_px": round(float(np.maximum(e1, e2)[rmask].max() * scale), 1),
                           "box": [int(round(ox + bx0 * scale)), int(round(oy + by0 * scale)),
                                   int(round((bx1 - bx0) * scale)), int(round((by1 - by0) * scale))]})
    return info, n + 1, merge(events)


def count_frames(path):
    r = run(["ffprobe", "-count_packets", "-select_streams", "v:0", "-v", "error", "-of", "csv=p=0",
             "-show_entries", "stream=nb_read_packets", path])
    try:
        return int(r.stdout.strip().split(",")[0])
    except ValueError:
        raise ValueError(f"{path}: could not count frames ({r.stderr.strip()[:200]})")


def parse_psnr(text):
    """ffmpeg psnr stats lines -> {frame_number (0-based): psnr_avg (inf allowed)}."""
    out = {}
    for line in text.splitlines():
        m = re.search(r"\bn:(\d+)\b.*\bpsnr_avg:(inf|[0-9.]+)", line)
        if m:
            out[int(m.group(1)) - 1] = math.inf if m.group(2) == "inf" else float(m.group(2))
    return out


def scan_same(new, old, s, touched=()):
    a, b = probe(new), probe(old)
    if (a["width"], a["height"]) != (b["width"], b["height"]):
        raise ValueError(f"sizes differ: {a['width']}x{a['height']} vs {b['width']}x{b['height']}")
    n_new, n_old = count_frames(new), count_frames(old)
    r = run(["ffmpeg", "-v", "error", "-nostdin", "-i", new, "-i", old, "-lavfi",
             "[0:v:0][1:v:0]psnr=stats_file=-", "-f", "null", "-"])
    if r.returncode != 0:
        raise ValueError(f"ffmpeg psnr failed: {r.stderr.strip()[:200]}")
    scores = parse_psnr(r.stdout)
    fps, half = a["fps"], 0.5 / a["fps"]
    bad, skipped = [], 0
    for i, db in sorted(scores.items()):
        t = i / fps
        if in_spans(t - half, t + half, touched):
            skipped += 1
            continue
        if db < s["min_db"]:
            bad.append((i, round(t, 3), db))
    spans = []
    for i, t, db in bad:
        if spans and i == spans[-1]["last_frame"] + 1:
            spans[-1].update(last_frame=i, end=round((i + 1) / fps, 3), min_db=min(spans[-1]["min_db"], db))
        else:
            spans.append({"kind": "CHANGED", "first_frame": i, "last_frame": i, "start": t,
                          "end": round((i + 1) / fps, 3), "min_db": db})
    for sp in spans:
        sp["min_db"] = round(sp["min_db"], 2)
        sp["frames"] = sp["last_frame"] - sp["first_frame"] + 1
    return {"new_frames": n_new, "old_frames": n_old, "compared": len(scores), "skipped_touched": skipped,
            "fps": fps, "events": spans}


# ---------- report ----------

def settings_line(s, given, names):
    parts = [f"{k} {s[k]} ({'set' if k in given else 'default'})" for k in names]
    return "settings: " + ", ".join(parts)


def hold_command(path, events):
    """One ffmpeg command that holds the last clean frame over every glitch."""
    chain, label = [], "[0:v]"
    for i, e in enumerate(events):
        out = f"[g{i}]"
        chain.append(f"{label}[1:v]freezeframes=first={e['first_frame']}:last={e['last_frame']}:"
                     f"replace={e['hold_frame']}{out}")
        label = out
    graph = ";".join(chain)
    q = lambda v: "'" + v.replace("'", "'\\''") + "'"
    return (f"ffmpeg -i {q(path)} -i {q(path)} -filter_complex {q(graph)} -map {q(label)} -map '0:a?' "
            f"-c:a copy <new-name>.mp4")


GLITCH_KEYS = ["size", "cell", "jump_mad", "jump_share", "back_mad", "still_mad", "still_frames", "max_frames"]
MOTION_KEYS = ["size", "cell", "pop_mad", "pop_share", "pop_ratio", "steady_mad", "rev_px", "rev_cos",
               "rev_peak", "steady_peak", "steady_px", "min_cells", "texture"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, keys in (("glitch", GLITCH_KEYS), ("motion", MOTION_KEYS)):
        p = sub.add_parser(name, help=f"{name} scan on one or more videos")
        p.add_argument("videos", nargs="+")
        p.add_argument("--region", help="x,y,w,h in source pixels: scan only this part of the frame")
        p.add_argument("--allow", action="append", help="seconds to skip, e.g. 12.0-12.5 (planned flash); repeatable")
        for k in keys:
            p.add_argument("--" + k.replace("_", "-"), type=float, default=None)
        p.add_argument("--json", action="store_true")
    p = sub.add_parser("same", help="nothing-else-changed check between a new take and the last take")
    p.add_argument("new")
    p.add_argument("old")
    p.add_argument("--touched", action="append", help="seconds the fix was meant to change, e.g. 2.0-4.5; repeatable")
    p.add_argument("--min-db", type=float, default=None)
    p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if np is None:
        print("error: numpy is missing. Make the checks venv once:\n"
              "  python3.12 -m venv ~/.video-checks/venv && ~/.video-checks/venv/bin/pip install numpy\n"
              "then run this script with ~/.video-checks/venv/bin/python -I", file=sys.stderr)
        return 2
    try:
        need_tools()
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2

    s = dict(DEFAULTS)
    given = set()
    for k in DEFAULTS:
        v = getattr(args, k, None)
        if v is not None:
            s[k] = int(v) if k in ("size", "cell", "still_frames", "max_frames", "min_cells") else v
            given.add(k)
    report, found = [], 0
    try:
        if args.cmd == "same":
            touched = parse_spans(args.touched)
            res = scan_same(args.new, args.old, s, touched)
            count_ok = res["new_frames"] == res["old_frames"]
            found = len(res["events"]) + (0 if count_ok else 1)
            if args.json:
                print(json.dumps({"new": args.new, "old": args.old, "count_ok": count_ok, **res,
                                  "settings": {"min_db": s["min_db"]}, "touched": touched}, indent=2))
            else:
                print(f"{args.new} vs {args.old}")
                print(f"  frames: new {res['new_frames']}, last take {res['old_frames']} "
                      f"({'same' if count_ok else 'DIFFERENT: the fix changed the length'})")
                print(f"  compared {res['compared']} frames, skipped {res['skipped_touched']} inside --touched")
                for e in res["events"]:
                    print(f"  changed {e['start']:.2f}-{e['end']:.2f} s (frames {e['first_frame']}-{e['last_frame']}, "
                          f"lowest {e['min_db']} dB): outside the touched spans")
                print(settings_line(s, given, ["min_db"]))
                print(f"FLAG {found} finding(s): look at each one" if found else
                      "OK: same length, nothing outside the touched spans changed")
            return 1 if found else 0
        allow = parse_spans(args.allow)
        keys = GLITCH_KEYS if args.cmd == "glitch" else MOTION_KEYS
        for path in args.videos:
            info0 = probe(path)
            region = parse_region(args.region, info0["width"], info0["height"])
            fn = scan_glitch if args.cmd == "glitch" else scan_motion
            info, count, events = fn(path, s, region, allow)
            found += len(events)
            report.append({"video": path, "frames": count, "fps": round(info["fps"], 3),
                           "region": list(region) if region else None, "events": events})
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"check": args.cmd, "videos": report, "allow": allow,
                          "settings": {k: s[k] for k in keys},
                          "settings_given": sorted(given & set(keys))}, indent=2))
        return 1 if found else 0
    for r in report:
        where = f", region {r['region']}" if r["region"] else ""
        print(f"{r['video']}: {r['frames']} frames at {r['fps']} fps{where}")
        for e in r["events"]:
            extra = f"max change {e['max_mad']}" if "max_mad" in e else f"max move {e['max_px']} px"
            print(f"  {e['kind'].lower():8} {e['start']:.3f}-{e['end']:.3f} s, frames {e['first_frame']}-"
                  f"{e['last_frame']}, {e['cells']} cell(s), box x,y,w,h {e['box']}, {extra}")
        if args.cmd == "glitch" and r["events"]:
            print("  fix (holds the last clean frame over each glitch; check it, then render under a new name):")
            print("    " + hold_command(r["video"], r["events"]))
    if allow:
        print("allowed spans (skipped): " + ", ".join(f"{a}-{b} s" for a, b in allow))
    print(settings_line(s, given, keys))
    print(f"FLAG {found} event(s): look at each one" if found else "OK: 0 events")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
