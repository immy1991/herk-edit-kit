"""Run: ~/.video-checks/venv/bin/python -I -B test_frame_scan.py   (media tests skip without ffmpeg or numpy)

Synthetic clips are drawn with numpy and encoded with ffmpeg, so each planted fault sits on a known frame."""
import contextlib, io, os, shutil, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import frame_scan as fs

np = fs.np
HAVE = bool(np is not None and shutil.which("ffmpeg") and shutil.which("ffprobe"))
W, H, FPS = 320, 180, 25


def texture(w, h, seed=1, smooth=3):
    rng = np.random.default_rng(seed)
    t = rng.integers(0, 256, (h // smooth + 2, w // smooth + 2)).astype(np.float64)
    t = np.kron(t, np.ones((smooth, smooth)))[:h, :w]
    return np.clip(t, 0, 255).astype(np.uint8)


def write(path, frames):
    p = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}",
                          "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8",
                          "-pix_fmt", "yuv420p", path], stdin=subprocess.PIPE)
    for f in frames:
        p.stdin.write(np.ascontiguousarray(f, dtype=np.uint8).tobytes())
    p.stdin.close()
    assert p.wait() == 0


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
    for bad in (["3-2"], ["a-b"], ["1.0"]):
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
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "g.mp4")
        write(clip, still_with_glitch())
        code, out, _ = _main(["glitch", clip])
        assert code == 1, out
        assert "frames 20-20" in out and "freezeframes=first=20:last=20:replace=19" in out, out


def test_glitch_three_frames_is_one_event():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "glitch3.mp4")
        write(clip, still_with_glitch(length=3))
        code, out, _ = _main(["glitch", clip])
        assert code == 1 and "frames 20-22" in out and out.count("  glitch ") == 1, out


def test_glitch_clean_and_allow_span():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        clean, g = os.path.join(d, "c.mp4"), os.path.join(d, "g.mp4")
        write(clean, still_with_glitch(at=999))
        write(g, still_with_glitch())
        assert _main(["glitch", clean])[0] == 0
        code, out, _ = _main(["glitch", g, "--allow", "0.7-0.9"])
        assert code == 0 and "allowed spans" in out, out


def test_motion_pop_in_a_pan_is_flagged():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "pop.mp4")
        write(clip, panning(pop_at=30))
        code, out, _ = _main(["motion", clip])
        assert code == 1 and "frames 30-30" in out, out


def test_motion_steady_pan_and_crossing_object_are_clean():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    with tempfile.TemporaryDirectory() as d:
        pan, cross = os.path.join(d, "pan.mp4"), os.path.join(d, "cross.mp4")
        write(pan, panning())
        write(cross, crossing_object())
        for clip in (pan, cross):
            code, out, _ = _main(["motion", clip])
            assert code == 0, out


def test_same_passes_touched_change_and_flags_the_rest():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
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


def test_bad_input_exits_2():
    if not HAVE:
        return print("skip: no ffmpeg/numpy")
    code, _, err = _main(["glitch", "/nonexistent/clip.mp4"])
    assert code == 2 and "error" in err, err


if __name__ == "__main__":
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    for n in names:
        globals()[n]()
        print("ok", n)
    print(f"{len(names)} tests passed")
