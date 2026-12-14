# Frame checks: glitches, pops, moves across cuts, and fixes that change too much

Two scripts read every frame of a render and print findings. Neither writes or re-encodes a
video. A finding is a place to look, not a verdict: decide each by eye and write the decision in
`VERIFY.md`.

| Script | Subcommand | Catches |
|---|---|---|
| `scripts/frame_scan.py` | `glitch` | A still area that jumps to another picture for 1 to 3 frames and snaps back (A-B-A): a card that flashes the wrong card, a screen recording that drops a stale frame |
| | `motion` | FLICKER: one frame that matches neither neighbour while the neighbours match each other. REVERSAL: an area on a steady path (still or moving) that leaves it for one frame and comes straight back |
| | `same` | After a fix: a different frame count or frame timing from the last take, or any frame outside the touched spans below 35 dB PSNR |
| `scripts/cut_check.py` | `plan` | The jump-cut rules broken in `motion-plan.json`, before the render |
| | `render` | A zoom or slide still running on both sides of a visible cut in the draft |

## Setup (once)

Both need ffmpeg, ffprobe and numpy. numpy lives in a venv of its own, so nothing is installed
into a system Python:

```
python3.12 -m venv ~/.video-checks/venv
~/.video-checks/venv/bin/pip install numpy==2.5.5
```

Run every command below with `~/.video-checks/venv/bin/python -I`. Shown here as `$PY`.

## The jump-cut rules (step 7)

Cuts come from step 3 and 4: the cut-silences EDL, then the cut-mistakes EDL, applied in that order.

1. **No move runs across a cut.** A zoom, push, pan or slide ends before a cut or starts after it.
   Easing across a cut makes the jump show twice: once in the face and once in the frame.
2. **A punch-in is at most 1.06x and starts on a cut frame.** It hides the jump; anywhere else it
   is a new jump.
3. **A cue due within 0.25 s of a cut sits on the cut.** Text or a card landing a few frames off
   the cut reads as a stutter. Move it onto the cut.

While building, write every timed move, punch-in and cue into `motion-plan.json` in the project:

```json
{"moves":     [{"id": "push-hook", "start": 0.5, "end": 3.5, "ease": "power2.out", "scale_from": 1.0, "scale_to": 1.03}],
 "punch_ins": [{"id": "p1", "t": 4.0, "scale": 1.06}],
 "cues":      [{"id": "cap-12", "t": 4.0}]}
```

Then, before the render:

```
$PY <skill>/scripts/cut_check.py plan motion-plan.json --edl <stem>.silence-edl.json --edl <stem>.mistakes-edl.json --fps 30
```

A move that ends exactly on a cut passes. "On a cut frame" means within half a frame. Each FAIL for
a cue prints the time to snap it to.

## On the draft (step 10)

```
$PY <skill>/scripts/frame_scan.py glitch renders/<name>-draft.mp4
$PY <skill>/scripts/frame_scan.py motion renders/<name>-draft.mp4
$PY <skill>/scripts/cut_check.py render renders/<name>-draft.mp4 --edl <stem>.silence-edl.json --edl <stem>.mistakes-edl.json
```

- A planned flash or a deliberate one-frame effect: skip it with `--allow 12.0-12.1` and list it.
- Only part of the frame matters (a screen recording in a split layout): `--region x,y,w,h` in
  source pixels.
- `glitch` prints an ffmpeg command that holds the last clean frame over each glitch
  (`freezeframes`). It replaces the whole frame for 1 to 3 frames, so a face freezes for that
  long. Look at the result, render it under a new name, then run `same` on it.
- `render` marks a cut COVERED when no part of the picture changes at the cut more than it does on
  the frames around it: B-roll or a card is over it, or the join is seamless. A move under a
  covered cut is not checked, because no jump shows.
- A cut `render` cannot measure (too near the start or end, unreadable frames, too little
  texture) is NOT MEASURED and the run exits 1: check that cut by eye. A cut outside the video,
  or a plan with a number that is not a real number, a move that ends before it starts or a
  scale of 0, is refused with exit 2.
- Times come from each frame's own timestamp, so a variable-frame-rate file (most screen
  recordings) reports real times and real frame numbers. A file whose frames cannot be counted
  one to one is refused with exit 2. `cut_check.py render` needs a constant frame rate and refuses
  a variable one with exit 2: make it constant first (`ffmpeg -i in.mp4 -fps_mode cfr -r 30 out.mp4`).

## After a fix (step 11)

```
$PY <skill>/scripts/frame_scan.py same renders/<name>-v2.mp4 renders/<name>-v1.mp4 --touched 12.0-14.5
```

`--touched` takes the spans the fix was meant to change (repeatable). A frame counts as touched only when its time on screen overlaps the span, so end the span where the last changed frame ends: a fix through the frame shown 4.00-4.04 s needs `--touched 2.0-4.04`, not `2.0-4.0`. Exit 1 means the length
or frame timing changed, or something outside those spans changed: a new bug, found before the operator sees it.

## Defaults and where they come from

Every default was set on 2026-12-14 against real footage: three AI-avatar talking-head takes
(1920x1080 at 25 fps) and two kit renders built from them (one 16:9, one 9:16). Each planted
defect was caught, and these clean videos had 0 findings: two of the takes, the 16:9 render
(7,928 frames), the 9:16 render (7,826 frames) and, as a held-out video never used for tuning,
the third take. They are measured on that footage only: say "default" when reporting them, and log
a better value in `learnings.md` when other footage shows one. The PSNR floor (35 dB) and the
0.25 s snap distance come from a third-party video-editing pack and have not been tested against
anything else.

| Setting | Default | Meaning |
|---|---|---|
| `--size` | 256 (`frame_scan`), 640 (`cut_check render`) | Long side of the analysis picture |
| `--cell` | 32 / 64 | Cell size in analysis pixels; each cell is judged on its own |
| `--jump-mad`, `--jump-share` | 10, 0.15 | Change a cell needs to count as a glitch (mean grey levels; share of pixels changed by more than 25) |
| `--back-mad`, `--still-mad`, `--still-frames` | 2.5, 2.0, 2 | How close the picture after a glitch is to the one before, and how still the area is on each side |
| `--pop-mad`, `--pop-share`, `--pop-ratio` | 10, 0.15, 0.5 | FLICKER size, and how close the two neighbours must be |
| `--steady-mad` | 6 | FLICKER only counts when the cells around it are steady just before and after |
| `--rev-px`, `--rev-cos`, `--min-cells` | 1.5, -0.7, 2 | REVERSAL: smallest jump each way (analysis px), how opposite, cells that jump together |
| `--steady-peak`, `--steady-px` | 0.5, 1.0 | REVERSAL: confidence and agreement of the path before and after |
| `--min-db` | 35 | PSNR floor for untouched frames (`same`) |
| `--zoom-min`, `--slide-min`, `--window` | 0.004, 0.005, 5 | `render`: a 0.4% zoom or a slide of 0.5% of the width over 5 frames on each side counts as a move |
| `--visible` | 1.5 | `render`: how much more some area must change at the cut than on any frame near it |

## What these checks cannot see

- **Anything smaller than about one cell:** an eighth of the long side, about 240 px on 1920x1080.
  For a small element (a logo, a counter), scan with `--region` around it, or lower `--cell`.
- **Fast natural motion is skipped on purpose.** Rain, steam, a hand or a foot crossing the frame
  are not flagged; this was tuned on AI B-roll where all four first showed up as false flags. A real
  pop inside fast motion can be missed for the same reason.
- **Two frames swapped in fast motion** shows as a jump that does not come straight back, which
  REVERSAL does not count. Frame strips at the cuts are still needed.
- **PSNR is an average.** A change covering less than about 0.1% of the frame (a single small word)
  can stay above 35 dB. After a fix near small text, look at those frames as well.
- **Covered cuts are not checked**, and a zoom under 0.4% over 5 frames is not counted.
- None of it judges taste: whether a move, card or cut is good is still a look at the frames.

Ideas observed in a third-party video-editing pack and rewritten; no code copied.
