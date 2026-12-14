"""Run: ~/.video-checks/venv/bin/python -I -B test_cut_check.py   (render tests skip without ffmpeg or numpy)"""
import contextlib, io, json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cut_check as cc
import test_frame_scan as tfs

np = tfs.np
HAVE = tfs.HAVE
S = dict(cc.DEFAULTS, fps=25.0)


def _main(args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cc.main(args)
    return code, out.getvalue(), err.getvalue()


def _edl(d, name, ranges):
    p = os.path.join(d, name)
    with open(p, "w") as fh:
        json.dump({"keep_ranges": [{"start": a, "end": b} for a, b in ranges]}, fh)
    return p


def test_cuts_from_one_edl():
    with tempfile.TemporaryDirectory() as d:
        p = _edl(d, "s.json", [(0, 4), (6, 10), (12.5, 16)])
        assert cc.cuts_from_edl([p]) == [4.0, 8.0]


def test_cuts_from_silence_then_mistakes_edl():
    # silence EDL leaves cuts at 4 and 8 on its output; the mistakes EDL then keeps 0-5 and 7-12,
    # so the cut at 4 stays at 4, the cut at 8 moves to 6, and a new cut appears at 5.
    with tempfile.TemporaryDirectory() as d:
        a = _edl(d, "s.json", [(0, 4), (6, 10), (12.5, 16)])
        b = _edl(d, "m.json", [(0, 5), (7, 12)])
        assert cc.cuts_from_edl([a, b]) == [4.0, 5.0, 6.0]


def test_edl_errors():
    with tempfile.TemporaryDirectory() as d:
        for ranges in ([(4, 2)], [(0, 5), (3, 6)]):
            p = _edl(d, "bad.json", ranges)
            try:
                cc.cuts_from_edl([p])
            except ValueError:
                continue
            raise AssertionError(f"accepted {ranges}")


def test_lint_rules():
    plan = {"moves": [{"id": "ok", "start": 0.5, "end": 3.5}, {"id": "across", "start": 3.0, "end": 5.0},
                      {"id": "ends-on-cut", "start": 2.0, "end": 4.0}],
            "punch_ins": [{"id": "on", "t": 4.0, "scale": 1.06}, {"id": "off", "t": 4.1, "scale": 1.06},
                          {"id": "big", "t": 8.0, "scale": 1.08}, {"id": "half-frame", "t": 4.019, "scale": 1.05}],
            "cues": [{"id": "on", "t": 8.0}, {"id": "near", "t": 4.2}, {"id": "far", "t": 4.3}]}
    rows = {(r["rule"][:5], r["item"]): r for r in cc.lint_plan(plan, [4.0, 8.0], S)}
    got = {k: r["result"] for k, r in rows.items()}
    assert got == {("no mo", "ok"): "PASS", ("no mo", "across"): "FAIL", ("no mo", "ends-on-cut"): "PASS",
                   ("punch", "on"): "PASS", ("punch", "off"): "FAIL", ("punch", "big"): "FAIL",
                   ("punch", "half-frame"): "PASS",
                   ("cue n", "on"): "PASS", ("cue n", "near"): "FAIL", ("cue n", "far"): "PASS"}, got
    assert rows[("cue n", "near")]["snap_to"] == 4.0


def test_plan_needs_cuts():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "plan.json")
        open(p, "w").write("{}")
        code, _, err = _main(["plan", p])
        assert code == 2 and "--edl" in err, err


def _zoom_clip(path, zoom_from, zoom_to, z0, z1, cut=50, n=100):
    """A textured background, a 'subject' block that jumps at the cut, and a zoom from frame z0 to z1."""
    W, H = tfs.W, tfs.H
    bg = tfs.texture(W, H, 7)
    subj = tfs.texture(60, 80, 8)
    frames = []
    for i in range(n):
        f = bg.copy()
        x = 120 if i < cut else 150            # the jump that makes the cut visible
        f[50:130, x:x + 60] = subj
        z = zoom_from if i < z0 else zoom_to if i >= z1 else zoom_from + (zoom_to - zoom_from) * (i - z0) / (z1 - z0)
        yy, xx = np.mgrid[0:H, 0:W]
        sy = np.clip(((yy - H / 2) / z + H / 2).round().astype(int), 0, H - 1)
        sx = np.clip(((xx - W / 2) / z + W / 2).round().astype(int), 0, W - 1)
        frames.append(f[sy, sx])
    tfs.write(path, frames)


def test_render_zoom_across_cut_fails_and_punch_on_cut_passes():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        bad, good = os.path.join(d, "bad.mp4"), os.path.join(d, "good.mp4")
        _zoom_clip(bad, 1.0, 1.12, 25, 75)      # zoom runs from frame 25 to 75, cut at frame 50 (2.0 s)
        _zoom_clip(good, 1.0, 1.06, 50, 50)     # instant punch-in on the cut frame
        code, out, _ = _main(["render", bad, "--cuts", "2.0"])
        assert code == 1 and "a zoom runs across the cut" in out, out
        code, out, _ = _main(["render", good, "--cuts", "2.0"])
        assert code == 0 and "PASS" in out, out


def test_render_covered_cut_is_skipped():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        pan = os.path.join(d, "pan.mp4")
        tfs.write(pan, tfs.panning(n=100, speed=1))   # continuous motion, no cut in the picture
        code, out, _ = _main(["render", pan, "--cuts", "2.0"])
        assert code == 0 and "COVERED" in out, out


if __name__ == "__main__":
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    for n in names:
        globals()[n]()
        print("ok", n)
    print(f"{len(names)} tests passed")
