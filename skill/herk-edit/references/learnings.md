# herk-edit learnings

Patterns from real runs, written only on the operator's confirmed yes. SKILL.md stays untouched until a later
conformance pass promotes an entry. A note about one brand's look goes into that brand's `DESIGN.md`, not here.

## Entry format
- **Date:** YYYY-MM-DD
- **Run:** project slug, brand
- **Pattern:** what happened, in the operator's words where possible
- **Proposed change:** the rule it would become, and where
- **Status:** PENDING / PROMOTED / DROPPED

## Entries
(none yet)

## Changelog
v2.1.1 — 2026-12-14 — fixes from a three-round cold code review: frames are timed by their own timestamps, and
`cut_check.py render` refuses variable-frame-rate input, printing the ffmpeg line that fixes it; `same --touched` counts a frame by
its time on screen; every numeric option has a range (nan, inf or out of range exits 2); media inputs must be local
files and ffmpeg reads them with `-protocol_whitelist file,pipe`; NOT MEASURED cuts and skipped tests fail the run.
v2.1.0 — 2026-12-14 — frame checks: `scripts/frame_scan.py` (glitch, motion, same) and `scripts/cut_check.py`
(plan, render) with tests and `references/frame-checks.md`; jump-cut rules in step 7, every-frame scan in step 10, the
"nothing else changed" check in step 11. Ideas observed in a third-party video-editing pack and rewritten; no code copied.
v2.0.0 — 2026-10-28 — shareable edition: brand profile is a setting (`--brand`, `HERK_BRANDS`, Step 0 builds a
profile from `brands/_template/`), kit location from `HERK_KIT`, setup guide, operator-neutral wording, clearance
recorded wherever the operator keeps it; ships in the kit fork at `skill/herk-edit/`.
