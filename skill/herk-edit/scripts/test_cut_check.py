"""Run: ~/.video-checks/venv/bin/python -I -B test_cut_check.py

Render tests need ffmpeg and numpy. Without them they are reported as SKIPPED, never as ok, and
the run exits 1: a skipped test proves nothing."""
import contextlib, io, json, os, subprocess, sys, tempfile, traceback
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cut_check as cc
import test_frame_scan as tfs

np = tfs.np
HAVE = tfs.HAVE
S = dict(cc.DEFAULTS, fps=25.0)


class Skip(Exception):
    """Raised by a test whose prerequisite (ffmpeg, numpy) is missing."""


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


def test_lint_refuses_a_plan_that_breaks_the_schema():
    # each of these used to lint as PASS: NaN compares false with everything, a reversed move
    # runs across no cut, and a missing scale defaulted to 0
    nan, inf = float("nan"), float("inf")
    bad = {"reversed move": {"moves": [{"id": "rev", "start": 5.0, "end": 3.0}]},
           "zero-length move": {"moves": [{"id": "flat", "start": 3.0, "end": 3.0}]},
           "NaN punch-in scale": {"punch_ins": [{"id": "pn", "t": 4.0, "scale": nan}]},
           "NaN cue time": {"cues": [{"id": "cn", "t": nan}]},
           "NaN move start": {"moves": [{"id": "mn", "start": nan, "end": 3.0}]},
           "infinite move end": {"moves": [{"id": "mi", "start": 0.0, "end": inf}]},
           "missing scale": {"punch_ins": [{"id": "ms", "t": 4.0}]},
           "zero scale": {"punch_ins": [{"id": "zs", "t": 4.0, "scale": 0}]},
           "negative cue time": {"cues": [{"id": "neg", "t": -1.0}]},
           "text for a number": {"cues": [{"id": "txt", "t": "4.0"}]},
           "move scale_to of 0": {"moves": [{"id": "st", "start": 0.5, "end": 3.5, "scale_to": 0}]},
           "cues not a list": {"cues": {"t": 4.0}},
           "plan not an object": []}
    for name, plan in bad.items():
        try:
            rows = cc.lint_plan(plan, [4.0, 8.0], S)
        except ValueError as e:
            assert "schema" in str(e), (name, str(e))
            continue
        raise AssertionError(f"{name}: accepted, rows {rows}")


def test_plan_with_nan_or_reversed_move_exits_2_and_names_the_item():
    nan = float("nan")
    cases = (("reversed", {"moves": [{"id": "rev-move", "start": 5.0, "end": 3.0}]}, "rev-move"),
             ("nan-scale", {"punch_ins": [{"id": "nan-scale", "t": 4.0, "scale": nan}]}, "nan-scale"),
             ("nan-cue", {"cues": [{"id": "nan-cue", "t": nan}]}, "nan-cue"))
    with tempfile.TemporaryDirectory() as d:
        for name, plan, item in cases:
            p = os.path.join(d, name + ".json")
            with open(p, "w") as fh:
                json.dump(plan, fh)              # writes NaN, which json.load reads back as nan
            code, out, err = _main(["plan", p, "--cuts", "4.0,8.0"])
            assert code == 2 and item in err and "PASS" not in out, (name, code, out, err)


def test_cut_list_must_be_finite_times():
    for text in ("nan", "4.0,inf", "-1"):
        try:
            cc.parse_cuts(text)
        except ValueError:
            continue
        raise AssertionError(f"accepted --cuts {text}")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "nan.json")
        with open(p, "w") as fh:
            fh.write('{"keep_ranges": [{"start": 0, "end": 4}, {"start": 6, "end": NaN}]}')
        try:
            cc.cuts_from_edl([p])
        except ValueError:
            return
        raise AssertionError("accepted an EDL with a NaN keep range")


def test_settings_must_be_finite_and_in_range():
    # --max-punch nan used to let a 2x punch-in on a cut exit 0
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "plan.json")
        with open(p, "w") as fh:
            json.dump({"punch_ins": [{"id": "huge", "t": 4.0, "scale": 2.0}]}, fh)
        code, out, err = _main(["plan", p, "--cuts", "4.0,8.0"])
        assert code == 1 and "FAIL" in out, (code, out, err)          # the control: 2x is over 1.06
        video = os.path.join(d, "never-read.mp4")                     # settings are refused before any video is read
        open(video, "w").close()
        cases = [("plan", p, "--max-punch", v) for v in ("nan", "inf", "0.5")]
        cases += [("plan", p, "--snap", v) for v in ("nan", "-inf", "-0.1")]
        cases += [("plan", p, "--fps", v) for v in ("nan", "inf", "0")]
        cases += [("render", video, "--window", v) for v in ("nan", "inf", "0", "2.5")]
        cases += [("render", video, "--size", v) for v in ("nan", "8")]
        cases += [("render", video, "--cell", v) for v in ("inf", "0", "1000")]
        cases += [("render", video, "--zoom-min", v) for v in ("nan", "inf", "0")]
        cases += [("render", video, "--slide-min", v) for v in ("nan", "-inf", "1.5")]
        cases += [("render", video, "--visible", v) for v in ("nan", "inf", "1")]
        for cmd, target, opt, v in cases:
            code, out, err = _main([cmd, target, "--cuts", "4.0,8.0", f"{opt}={v}"])   # = form: argparse reads "-inf" as a flag
            assert code == 2 and opt in err and "PASS" not in out, (cmd, opt, v, code, out, err)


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
        raise Skip("no ffmpeg/numpy")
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
        raise Skip("no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        pan = os.path.join(d, "pan.mp4")
        tfs.write(pan, tfs.panning(n=100, speed=1))   # continuous motion, no cut in the picture
        code, out, _ = _main(["render", pan, "--cuts", "2.0"])
        assert code == 0 and "COVERED" in out, out


def test_render_cut_outside_the_video_is_refused():
    # a cut at 100 s in a 4 s video used to be a silent SKIP with exit 0
    if not HAVE:
        raise Skip("no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "clip.mp4")
        _zoom_clip(clip, 1.0, 1.06, 50, 50)      # 100 frames at 25 fps = 4 s, punch-in on the cut at 2.0 s
        for cuts in ("100", "2.0,100", "4.0"):
            code, out, err = _main(["render", clip, "--cuts", cuts])
            assert code == 2 and "outside the video" in err and "PASS" not in out, (cuts, code, out, err)


def test_render_variable_frame_rate_is_refused_never_covered():
    # the auditor's repro: the zoom clip with a 1 s timestamp gap before the cut. Counting frames
    # from the average fps missed the visible cut at 3 s and reported COVERED with exit 0.
    if not HAVE:
        raise Skip("no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        cfr, vfr = os.path.join(d, "cfr.mp4"), os.path.join(d, "vfr.mp4")
        _zoom_clip(cfr, 1.0, 1.12, 25, 75)      # zoom across the cut at frame 50 (2.0 s)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", cfr, "-vf", "setpts=PTS+gte(N\\,30)*1/TB",
                        "-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8",
                        "-pix_fmt", "yuv420p", vfr], check=True)   # frames 30 on start 1 s later: the cut is at 3.0 s
        code, out, _ = _main(["render", cfr, "--cuts", "2.0"])
        assert code == 1 and "a zoom runs across the cut" in out, out    # the constant frame rate control
        code, out, err = _main(["render", vfr, "--cuts", "3.0"])
        assert code == 2 and "variable frame rate" in err and "-fps_mode cfr" in err, (code, out, err)
        assert "COVERED" not in out and "PASS" not in out, out


def test_render_cut_it_cannot_measure_is_not_measured_and_not_a_pass():
    if not HAVE:
        raise Skip("no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "clip.mp4")
        _zoom_clip(clip, 1.0, 1.06, 50, 50)
        for cuts in ("0.1,2.0", "2.0,3.9"):      # inside the video, but too near the start or the end
            code, out, _ = _main(["render", clip, "--cuts", cuts])
            assert code == 1, (cuts, code, out)
            assert "NOT MEASURED" in out and "not a pass" in out and "PASS 2 checked" not in out, (cuts, out)
            assert sum(l.strip().startswith("PASS ") for l in out.splitlines()) == 1, out   # the 2.0 s cut
            code, out, _ = _main(["render", clip, "--cuts", cuts, "--json"])
            res = json.loads(out)
            assert code == 1 and res["not_measured"] == 1 and res["fails"] == 0, (cuts, code, out)
            assert {r["result"] for r in res["rows"]} == {"PASS", "NOT MEASURED"}, res["rows"]


if __name__ == "__main__":
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    passed, skipped, failed = [], [], []
    for n in names:
        try:
            globals()[n]()
        except Skip as e:
            skipped.append(n)
            print("SKIPPED", n, "-", e)
        except (Exception, SystemExit):           # SystemExit too: argparse exits on a bad option
            failed.append(n)
            print("FAIL", n)
            traceback.print_exc()
        else:
            passed.append(n)
            print("ok", n)
    print(f"{len(passed)} passed, {len(skipped)} skipped, {len(failed)} failed, of {len(names)} tests")
    if skipped:
        print("not a full pass: skipped tests prove nothing; run with ~/.video-checks/venv/bin/python -I -B")
    sys.exit(1 if skipped or failed else 0)
