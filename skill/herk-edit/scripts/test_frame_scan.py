"""Run: ~/.video-checks/venv/bin/python -I -B test_frame_scan.py

Media tests need ffmpeg, ffprobe and numpy. Without them they are reported SKIPPED and the run
exits 1: a skipped media test is not a pass.

Synthetic clips are drawn with numpy and encoded with ffmpeg, so each planted fault sits on a known frame."""
import contextlib, io, json, os, shlex, shutil, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import frame_scan as fs

np = fs.np
HAVE = bool(np is not None and shutil.which("ffmpeg") and shutil.which("ffprobe"))
W, H, FPS = 320, 180, 25


class Skipped(Exception):
    """A test that could not run. The runner reports it as SKIPPED and fails the run."""


def need_media():
    if not HAVE:
        raise Skipped("needs ffmpeg and ffprobe on PATH and numpy")


def texture(w, h, seed=1, smooth=3):
    rng = np.random.default_rng(seed)
    t = rng.integers(0, 256, (h // smooth + 2, w // smooth + 2)).astype(np.float64)
    t = np.kron(t, np.ones((smooth, smooth)))[:h, :w]
    return np.clip(t, 0, 255).astype(np.uint8)


def write(path, frames, fps=FPS):
    p = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}",
                          "-r", str(fps), "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8",
                          "-pix_fmt", "yuv420p", path], stdin=subprocess.PIPE)
    for f in frames:
        p.stdin.write(np.ascontiguousarray(f, dtype=np.uint8).tobytes())
    p.stdin.close()
    assert p.wait() == 0


def add_gap(src, dst, after=30, gap=1.0):
    """Re-time src so frames from `after` on start `gap` seconds later: a timestamp gap, as in
    variable frame rate footage. Passthrough keeps one frame per frame (no fill-in copies)."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-i", src, "-vf",
                    f"setpts='PTS+if(gte(N,{after}),{gap}/TB,0)'", "-fps_mode", "passthrough",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8", "-pix_fmt", "yuv420p", dst], check=True)


def ffprobe_decoded(path):
    """Frames ffprobe decodes, counted independently of frame_scan."""
    out = subprocess.check_output(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", "v:0",
                                   "-count_frames", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", path],
                                  text=True)
    return int(out.strip().split(",")[0])


def ffprobe_pts(path):
    """Each decoded frame's pts_time, as ffprobe reports it."""
    out = subprocess.check_output(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", "v:0",
                                   "-show_entries", "frame=pts_time", "-of", "json", path], text=True)
    return [float(f["pts_time"]) for f in json.loads(out)["frames"]]


def still_with_glitch(n=60, at=20, length=1):
    base, other = texture(W, H, 1), texture(W, H, 2)
    out = []
    for i in range(n):
        f = base.copy()
        if at <= i < at + length:
            f[40:140, 100:260] = other[40:140, 100:260]
        out.append(f)
    return out


def panning(n=60, pop_at=None, speed=1):
    big = texture(W + 200, H, 3)
    out = []
    for i in range(n):
        x = i * speed + (16 if i == pop_at else 0)
        out.append(big[:, x:x + W])
    return out


def crossing_object(n=60):
    base = texture(W, H, 4)
    out = []
    for i in range(n):
        f = base.copy()
        x = 10 + i * 40                     # a small square crossing fast, one cell per frame
        if x < W - 20:
            f[80:100, x:x + 20] = 255
        out.append(f)
    return out


def _main(args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fs.main(args)
    return code, out.getvalue(), err.getvalue()


def test_parse_spans_and_errors():
    assert fs.parse_spans(["1.0-2.5", "4-5,7-7.5"]) == [(1.0, 2.5), (4.0, 5.0), (7.0, 7.5)]
    for bad in (["3-2"], ["a-b"], ["1.0"], ["2-2"], ["1.2.3-4"], ["0-" + "9" * 400]):   # last one is inf
        try:
            fs.parse_spans(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


def test_parse_psnr_handles_inf_and_numbers():
    text = ("n:1 mse_avg:0.00 mse_y:0.00 psnr_avg:inf psnr_y:inf\n"
            "n:2 mse_avg:12.5 mse_y:10.0 psnr_avg:37.16 psnr_y:38.1\n")
    got = fs.parse_psnr(text)
    assert got[0] == float("inf") and abs(got[1] - 37.16) < 1e-9, got


def test_region_outside_frame_is_rejected():
    try:
        fs.parse_region("300,100,100,100", 320, 180)
    except ValueError as e:
        assert "outside" in str(e)
        return
    raise AssertionError("accepted a region outside the frame")


def test_glitch_one_frame_found_with_hold_command():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "g.mp4")
        write(clip, still_with_glitch())
        code, out, _ = _main(["glitch", clip])
        assert code == 1, out
        assert "frames 20-20" in out and "freezeframes=first=20:last=20:replace=19" in out, out


def test_glitch_three_frames_is_one_event():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "glitch3.mp4")
        write(clip, still_with_glitch(length=3))
        code, out, _ = _main(["glitch", clip])
        assert code == 1 and "frames 20-22" in out and out.count("  glitch ") == 1, out


def test_glitch_clean_and_allow_span():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        clean, g = os.path.join(d, "c.mp4"), os.path.join(d, "g.mp4")
        write(clean, still_with_glitch(at=999))
        write(g, still_with_glitch())
        assert _main(["glitch", clean])[0] == 0
        code, out, _ = _main(["glitch", g, "--allow", "0.7-0.9"])
        assert code == 0 and "allowed spans" in out, out


def test_motion_pop_in_a_pan_is_flagged():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "pop.mp4")
        write(clip, panning(pop_at=30))
        code, out, _ = _main(["motion", clip])
        assert code == 1 and "frames 30-30" in out, out


def test_motion_steady_pan_and_crossing_object_are_clean():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        pan, cross = os.path.join(d, "pan.mp4"), os.path.join(d, "cross.mp4")
        write(pan, panning())
        write(cross, crossing_object())
        for clip in (pan, cross):
            code, out, _ = _main(["motion", clip])
            assert code == 0, out


def test_same_passes_touched_change_and_flags_the_rest():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        old, ok, bad, short = (os.path.join(d, n) for n in ("old.mp4", "ok.mp4", "bad.mp4", "short.mp4"))
        base = [texture(W, H, 5)] * 50
        write(old, base)
        fixed = [f.copy() for f in base]
        for f in fixed[10:20]:
            f[20:60, 20:120] = 255           # the fix, inside 0.4-0.8 s
        write(ok, fixed)
        stray = [f.copy() for f in fixed]
        for f in stray[35:38]:
            f[100:160, 150:300] = 0          # changed by accident, 1.4-1.52 s
        write(bad, stray)
        write(short, fixed[:49])
        assert _main(["same", ok, old, "--touched", "0.4-0.8"])[0] == 0
        code, out, _ = _main(["same", bad, old, "--touched", "0.4-0.8"])
        assert code == 1 and "changed 1.40-1.52 s" in out, out
        code, out, _ = _main(["same", short, old, "--touched", "0.4-0.8"])
        assert code == 1 and "DIFFERENT" in out, out


def test_same_flags_changed_frame_rate_and_length():
    # Audit repro: the same picture, 50 frames at 25 fps vs 50 frames at 50 fps, used to exit 0.
    need_media()
    with tempfile.TemporaryDirectory() as d:
        c25, c50, c49 = (os.path.join(d, n) for n in ("c25.mp4", "c50.mp4", "c49.mp4"))
        pic = [texture(W, H, 6)] * 50
        write(c25, pic)
        write(c50, pic, fps=50)
        write(c49, pic[:49])
        for new, old in ((c25, c50), (c50, c25)):
            code, out, _ = _main(["same", new, old])
            assert code == 1 and "timing: DIFFERENT" in out and "not compared" in out, out
        code, out, _ = _main(["same", c25, c50, "--json"])
        res = json.loads(out)
        assert code == 1 and res["count_ok"] and res["timing_ok"] is False and res["compared"] == 0, res
        for new, old in ((c25, c49), (c49, c25)):
            code, out, _ = _main(["same", new, old])
            assert code == 1 and "DIFFERENT: the fix changed the length" in out and "not compared" in out, out
        # an identical pair still passes, with every frame compared to its partner exactly once
        code, out, _ = _main(["same", c25, c25, "--json"])
        res = json.loads(out)
        assert code == 0 and res["timing_ok"] and res["compared"] == 50 == res["new_frames"], res


def test_same_refuses_incomplete_comparison():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "c.mp4")
        write(clip, [texture(W, H, 6)] * 20)
        real = fs.parse_psnr
        fs.parse_psnr = lambda text: {i: v for i, v in real(text).items() if i != 7}   # one pair missing
        try:
            code, _, err = _main(["same", clip, clip])
        finally:
            fs.parse_psnr = real
        assert code == 2 and "compared 19 frame pairs, expected exactly 20" in err, err


def test_vfr_gap_counts_real_frames_and_reports_real_times():
    # Audit repro: a 1 s timestamp gap after frame 30 made ffmpeg hand out 85 frames for 60 real ones.
    need_media()
    with tempfile.TemporaryDirectory() as d:
        cfr, vfr, fixed = (os.path.join(d, n) for n in ("cfr.mp4", "vfr.mp4", "fixed.mp4"))
        write(cfr, still_with_glitch(at=40))          # the glitch is on frame 40, after the gap
        add_gap(cfr, vfr)
        decoded, pts = ffprobe_decoded(vfr), ffprobe_pts(vfr)
        assert decoded == 60 == len(pts) and abs(pts[40] - (40 / FPS + 1.0)) < 1e-6, (decoded, pts[38:42])
        info = fs.probe(vfr)
        assert sum(1 for _ in fs.frames(vfr, info, None, 64)) == decoded
        times = fs.frame_times(vfr, info)
        assert len(times) == decoded + 1 and all(abs(a - b) < 1e-6 for a, b in zip(times, pts)), times[28:34]
        code, out, _ = _main(["glitch", vfr, "--json"])
        rep = json.loads(out)["videos"][0]
        ev = rep["events"]
        assert code == 1 and rep["frames"] == decoded and len(ev) == 1, rep
        assert (ev[0]["first_frame"], ev[0]["last_frame"], ev[0]["hold_frame"]) == (40, 40, 39), ev
        assert ev[0]["start"] == round(pts[40], 3) and ev[0]["end"] == round(pts[41], 3), ev
        # the printed repair freezes the right frame and keeps one output frame per source frame
        code, out, _ = _main(["glitch", vfr])
        cmd = shlex.split(next(l for l in out.splitlines() if l.strip().startswith("ffmpeg ")))
        cmd = [cmd[0], "-v", "error", *cmd[1:-1], fixed]           # last word is <new-name>.mp4
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        assert ffprobe_decoded(fixed) == decoded
        code, out, _ = _main(["glitch", fixed])
        assert code == 0, out
        # motion: a pop after the gap is reported on its real frame and at its real time
        pan_c, pan_v = os.path.join(d, "pan_c.mp4"), os.path.join(d, "pan_v.mp4")
        write(pan_c, panning(pop_at=37))   # 37: a spot the detector sees on this texture
        add_gap(pan_c, pan_v)
        pts = ffprobe_pts(pan_v)
        code, out, _ = _main(["motion", pan_v, "--json"])
        ev = json.loads(out)["videos"][0]["events"]
        assert code == 1 and ev and all(e["first_frame"] == 37 for e in ev), ev
        assert all(e["start"] == round(pts[37], 3) and e["end"] == round(pts[38], 3) for e in ev), ev


def test_timing_that_cannot_be_mapped_is_refused():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        rep = os.path.join(d, "rep.mkv")
        # frame 10 gets frame 9's timestamp (Matroska accepts it), so frames cannot be placed in time
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=1",
                        "-vf", "setpts='if(eq(N,10),9,N)'", "-fps_mode", "passthrough", "-c:v", "ffv1", rep],
                       check=True)
        for args in (["glitch", rep], ["motion", rep], ["same", rep, rep]):
            code, _, err = _main(args)
            assert code == 2 and "cannot be matched to times" in err, (args, err)
        # ffmpeg and ffprobe disagreeing on the frame count is refused, not guessed around
        clip = os.path.join(d, "c.mp4")
        write(clip, [texture(W, H, 6)] * 20)
        real = fs.frame_times
        for change, words in ((lambda t: t[1:], "decoded more frames than the 19"),
                              (lambda t: [-0.04] + t, "decoded 20 frames but ffprobe timed 21")):
            fs.frame_times = lambda path, info, change=change: change(real(path, info))
            try:
                code, _, err = _main(["glitch", clip])
            finally:
                fs.frame_times = real
            assert code == 2 and words in err, err


def test_in_spans_overlap_must_be_more_than_zero():
    held = (1.16, 2.20)                               # a frame on screen for over a second
    assert not fs.in_spans(*held, [(0.7, 0.9)])       # audit repro: well before it
    assert not fs.in_spans(*held, [(1.0, 1.16)])      # span ends where the frame starts
    assert not fs.in_spans(*held, [(2.2, 2.5)])       # span starts where the frame ends
    assert fs.in_spans(*held, [(2.0, 2.1)]) and fs.in_spans(*held, [(1.0, 1.17)]) and fs.in_spans(*held, [(0, 9)])


def test_same_touched_uses_the_time_a_frame_is_on_screen():
    # Audit repro: a changed frame on screen 1.16-2.20 s was exempted by --touched 0.7-0.9.
    need_media()
    with tempfile.TemporaryDirectory() as d:
        c_old, c_new, old, new = (os.path.join(d, n) for n in ("c_old.mp4", "c_new.mp4", "old.mp4", "new.mp4"))
        base = [texture(W, H, 9)] * 50
        changed = [f.copy() for f in base]
        changed[29][40:140, 60:260] = 0               # the only change, on frame 29
        write(c_old, base)
        write(c_new, changed)
        add_gap(c_old, old)                           # frame 29 is now held from 1.16 s to 2.20 s
        add_gap(c_new, new)
        pts = ffprobe_pts(new)
        assert abs(pts[29] - 1.16) < 1e-6 and abs(pts[30] - 2.2) < 1e-6, pts[28:31]
        line = "changed 1.16-2.20 s (frames 29-29"
        for touched in (None, "0.7-0.9", "1.0-1.16", "2.2-2.5"):    # before it, ending at it, starting after it
            code, out, _ = _main(["same", new, old] + (["--touched", touched] if touched else []))
            assert code == 1 and line in out and out.count("  changed ") == 1, (touched, out)
        code, out, _ = _main(["same", new, old, "--touched", "2.0-2.1"])   # inside its time on screen
        assert code == 0 and "skipped 1 inside --touched" in out, out


def _parse_error(args):
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        try:
            code = fs.main(args)
        except SystemExit as e:              # argparse refuses with exit 2
            code = e.code
    return code, err.getvalue()


def test_settings_refuse_nan_inf_and_out_of_range():
    for k, v in fs.DEFAULTS.items():                  # every default sits inside its own range
        assert fs.setting(k)(str(v)) == v, k
    assert fs.setting("still_frames")("2.0") == 2 and fs.setting("rev_cos")("-1") == -1.0
    cases = [("glitch", "jump-mad", ("nan", "inf", "0", "300")), ("glitch", "jump-share", ("nan", "0", "1.5")),
             ("glitch", "still-frames", ("nan", "inf", "0", "2.5")), ("glitch", "size", ("-inf", "4")),
             ("motion", "pop-share", ("nan", "inf", "1.5")), ("motion", "steady-mad", ("nan", "-1")),
             ("motion", "rev-cos", ("nan", "-1.5")), ("motion", "min-cells", ("inf", "0")),
             ("same", "min-db", ("nan", "inf", "-inf", "0", "-5"))]
    for cmd, opt, values in cases:
        for v in values:
            args = [cmd, f"--{opt}={v}", "a.mp4"] + (["b.mp4"] if cmd == "same" else [])
            code, err = _parse_error(args)
            assert code == 2 and f"argument --{opt}: must be" in err, (args, code, err)
    for bad in ("nan,0,10,10", "0,0,inf,10", "1,2,3"):
        try:
            fs.parse_region(bad, 320, 180)
        except ValueError:
            continue
        raise AssertionError(f"accepted region {bad}")


def test_urls_and_non_files_never_reach_ffmpeg():
    need_media()
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "c.mp4")
        write(clip, [texture(W, H, 6)] * 10)
        url = "https://example.invalid/clip.mp4"

        def ran(*a, **k):
            raise AssertionError(f"ffmpeg or ffprobe ran: {a[:1]}")
        real_run, real_popen = fs.run, fs.subprocess.Popen
        fs.run = fs.subprocess.Popen = ran
        try:
            for args, words in ((["glitch", url], "looks like a URL"), (["motion", clip, url], "looks like a URL"),
                                (["same", clip, url], "looks like a URL"), (["same", url, clip], "looks like a URL"),
                                (["glitch", "concat:" + clip], "looks like a URL"), (["glitch", d], "not a regular file"),
                                (["motion", os.path.join(d, "missing.mp4")], "no such local file")):
                code, _, err = _main(args)
                assert code == 2 and words in err, (args, code, err)
        finally:
            fs.run, fs.subprocess.Popen = real_run, real_popen
        # a local playlist that points at the network: ffprobe may only open local files
        playlist = os.path.join(d, "list.m3u8")
        with open(playlist, "w") as f:
            f.write("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\nhttp://127.0.0.1:1/x.ts\n#EXT-X-ENDLIST\n")
        code, _, err = _main(["glitch", playlist])
        assert code == 2 and "not on whitelist" in err, err
        assert _main(["glitch", clip])[0] == 0            # a plain local file still works


def test_bad_input_exits_2():
    need_media()
    code, _, err = _main(["glitch", "/nonexistent/clip.mp4"])
    assert code == 2 and "error" in err, err


COPIES = ("herk-edit", "storytelling-reel-editor", "product-demo")


def test_sibling_copies_are_identical():
    """frame_scan.py and this test ship as byte-identical copies in three skills. Where the skills sit side by side
    (every install location), each copy present must match this one; a fix made to one copy only fails here.
    With no siblings present (the public kit), there is nothing to compare."""
    here = os.path.dirname(os.path.abspath(__file__))
    skills = os.path.dirname(os.path.dirname(here))
    for name in ("frame_scan.py", "test_frame_scan.py"):
        mine = open(os.path.join(here, name), "rb").read()
        for skill in COPIES:
            other = os.path.join(skills, skill, "scripts", name)
            if os.path.abspath(other) != os.path.join(here, name) and os.path.isfile(other):
                assert open(other, "rb").read() == mine, f"{other} differs from {os.path.join(here, name)}: copy the fix to all three skills"


if __name__ == "__main__":
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    passed, skipped = 0, []
    for n in names:
        try:
            globals()[n]()               # a failing test raises and stops the run with exit 1, as before
        except Skipped as e:
            skipped.append(n)
            print(f"SKIPPED {n}: {e}")
            continue
        passed += 1
        print("ok", n)
    print(f"{passed} passed, {len(skipped)} skipped" + (": a skipped test is not a pass" if skipped else ""))
    sys.exit(1 if skipped else 0)
