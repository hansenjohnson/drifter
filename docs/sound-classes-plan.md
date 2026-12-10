# Plan: sound classes, labelling, cross-drifter matching and per-class TDOA

Status: items 1–8 done 2026-12-09. See "What changed from this plan" at the end for where the implementation differs, and for the field results. Covers steps 1 and 2 of the roadmap below. The step 3 work on gunshots and the later tonal and click detectors build on it.

## Why

Detection and localization are built around right whale upcalls today. We also want gunshots, right whale tonal calls, sperm whale clicks and other sounds that can be cross-correlated. Most of the TDOA machinery is already generic (`tdoa.analysis.xcorr`, `tdoa.analysis.sim`). What isn't:

- **The kinds are hard-wired.** "upcall" and "transient" are fixed in `analysis/pipeline.py` (`Config`, `process`), `analysis/plot.py` (`COLORS`), `gui/app.py` (detection kinds, the kind filter, the upcall counts in the file list) and `gui/specview.py` (`KIND_PENS`, the Upcalls/Transients check boxes).
- **No labels.** The GUI can't record whether a detection is right, and its CSV export drops any extra columns. The label queues in `data/drone2/` currently have to be filled in a spreadsheet.
- **No step from per-drifter detections to events.** On the CCB 2026 data, 61% of upcall detections coincide with one on another drifter within 1.5 s, against 2.6% by chance. That's a strong signal, but nothing in the code groups detections into multi-drifter events or computes their TDOAs.
- **One window for every sound.** The TDOA benchmark showed that gunshots suffer from being correlated in a window far longer than the sound.

## Roadmap

1. **Sound-class registry, and labelling in the GUI** (this plan)
2. **Cross-drifter matching, audio extraction by GPS time, per-class TDOA, per-class benchmark** (this plan)
3. Gunshots end to end: classify transients, then match, TDOA, localize (later)
4. A generalized tonal-contour detector, then sperm whale clicks with click-train matching (later)

## Step 1a: sound-class registry

New module `python/src/tdoa/analysis/classes.py`, one place describing every sound class:

```python
@dataclass(frozen=True)
class SoundClass:
    name: str                      # "upcall", "transient", later "gunshot", "rw_tonal", "sperm_click", ...
    label: str                     # for the GUI: "Upcall"
    color: str                     # plots and GUI boxes
    band: tuple[float, float]      # Hz, for TDOA and SNR
    detector: Callable | None      # x, fs, params -> list[Detection]; None = label-only class
    params: Any                    # default params dataclass (UpcallParams, TransientParams, ...)
    tdoa_pre_s: float              # correlation window: this much before the earliest onset ...
    tdoa_post_s: float             # ... to this much after the latest onset (covers the sound)
    tdoa_method: str = "whiten"    # xcorr method; falls back to "cc" when there is no noise stretch
    train: bool = False            # repeats at short intervals (clicks): matching needs the pattern (step 4)
```

- The initial registry holds `upcall` (window 0.3 s before, 1.5 s after) and `transient` (0.05 s before, 0.15 s after).
- Classes without a detector are used only as label names: `gunshot`, `rw_tonal`, `humpback`, `fin`, `sperm_click`, `vessel`, `other_bio`. Step 3 onward gives them detectors.
- Every hard-wired place listed above reads from the registry:
  - `Config` gets `kinds` plus a `params: dict[str, Any]`.
  - `tdoa-detect --kinds` accepts any registered name with a detector, and gains `--param kind.field=value` for threshold overrides. `--upcall-threshold` and `--transient-threshold` stay as aliases.
  - Plot colours, the GUI's kind check boxes and filter, and its run dialog are built from the registry.
- **Tests:** the registry is consistent (unique names, valid bands, defaults instantiate). Pipeline and CLI output for upcall and transient is unchanged: compare against a small fixture. The GUI builds its controls from the registry (an existing `test_player`-style smoke test).

## Step 1b: labelling in the review GUI

- **Label model:** a detection gets
  - `label`: a class name from the registry, or `noise`, `unsure` or empty;
  - `label_notes`: free text;
  - `labeller`: from a GUI setting;
  - `labelled_at`: UTC.
  "Correct" means `label == kind`. A wrong class is a relabel, e.g. a transient labelled `gunshot`, which yields training data for step 3.
- **Storage: a separate label file,** not the detections CSV, so re-running the detector never loses labels.
  - Detections are matched by `(unit, file, kind, onset sample)`, falling back to the nearest onset within 50 ms of the same unit, file and kind if detector changes shift onsets slightly.
  - The default location is next to the loaded detections CSV (e.g. `label_queue_ccb2026.labels.csv`). It's never written into the recordings folder (the external drive stays read-only).
- **GUI:**
  - A Label column in the detection table.
  - Keyboard labelling: number keys pick classes in registry order, `0` = noise, `?` = unsure, `N` and `P` move to the next or previous detection and centre and play it. A notes field.
  - "Labels → Save" plus autosave after every change.
  - A count of labelled and unlabelled detections, and a filter for unlabelled only.
  - The queue's `queue_reason` and `units_coincident` columns shown when present.
- **Export:** `write_csv` keeps extra columns (`extrasaction` plus the union of keys), so exporting no longer drops labels or queue columns.
- **Report:** `tdoa-labels report <labels.csv> <detections.csv>` prints, per class and dataset:
  - precision (the share labelled correct)
  - the confusion table (kind against label)
  - precision against score and against `units_coincident`.

  This answers whether coincidence can stand in for labels.
- **Tests:** labels survive a re-run that shifts onsets by under 50 ms; the export round trip keeps extra columns; the report's counts on a fixture.

## Step 2a: audio extraction by GPS time (roadmap step A)

New module `python/src/tdoa/analysis/extract.py`:

- `UnitAudio(recordings, clocks)` per unit, built from `io.scan` and `timing.file_clock`, so clocks are computed once and cached as now.
- `segment(unit, t0, t1) -> (x, info)`: the audio between GPS times t0 and t1. It stitches across file boundaries, which recorder.py files are gapless at. It zero-fills real gaps and reports them in `info`, along with the clock method and uncertainty used, and whether the window crosses a file boundary. The 04-12 vessel experiment lost many windows at file boundaries.
- `noise(unit, t_onset, length_s, guard_s=0.5)`: the noise-only stretch before an event for `whiten`. It skips stretches that overlap other detections of any kind.
- **Tests:** synthetic gapless files from `sim` written in drifter format (wav, plus a `.log` with UTC and a fake mtime). A window straddling two files equals the concatenation; a gap is zero-filled and reported; the times agree with the clocks.

## Step 2b: cross-drifter matching

New module `python/src/tdoa/analysis/associate.py`:

- **Input:** detection rows from one or more units (any `tdoa-detect` CSV), drifter positions (from the rows' lat/lon, interpolated from each unit's `.gps` track when missing), and the sound speed.
- **Rule:** detections of the same class on units i and j can be the same sound if
  |t_i − t_j| ≤ d_ij / c + u_i + u_j + slack
  where u is each detection's clock uncertainty, d_ij is the distance between the drifters, and the slack covers onset jitter (class-specific: 0.05 s for impulses, 0.3 s for tonal calls). Without positions, a `--max-spacing` value stands in for d_ij.
- **Grouping:** greedy, strongest score first. Seed an event, then add the best-matching detection from each other unit that fits all current members, at most one per unit. With three or more units, reject a member whose onsets break the triangle consistency by more than the tolerance; this is the same closure test as `xcorr.closure`, applied to onsets.
- **Output:** an events table with event id, class, number of units, and per unit the detection reference, onset, position and score. Detections heard on one unit only stay single-unit events, so nothing is lost.
- **Chance estimate:** rerun the matching with each unit's detections shifted by ±60 s and ±90 s. The report shows the coincidence rate against chance, per class and day, as in the CCB analysis.
- **Train classes:** matching by timing pattern is left as a stub interface for step 4. The rule above refuses `train` classes with a clear error instead of producing ambiguous events.
- **Tests:**
  - Simulated detection sets with known sources: all-unit events are recovered, and missing units are tolerated.
  - Two sources 0.3 s apart aren't merged when the geometry rules it out.
  - Random independent detections produce matches at the expected chance rate.

## Step 2c: per-class TDOA for events

New CLI `tdoa-events`: detections CSV → `events.csv` (matching) plus `event_tdoas.csv` (one row per event and pair of units).

- For each multi-unit event, the window is [earliest onset − `tdoa_pre_s` − max lag, latest onset + `tdoa_post_s` + max lag], cut with `extract.segment`. The noise stretch comes from `extract.noise`.
- Run `xcorr.all_pairs` with the class's band and method. The lag limit comes from the positions plus the clocks' uncertainty, the same as `max_lag_s` with `margin_s = u_i + u_j + 0.01`.
- **Output per pair:** TDOA, peak, peak-to-sidelobe ratio, the onset-difference TDOA (as an independent check), the clock methods and uncertainties, and per-triplet closure.
  - The closure is the field-data quality check that doesn't depend on clock errors, since offsets cancel. That lets it be used on the ±50 ms CCB data right away.
- **Tests:** end to end on simulated scenes, detect, match and TDOA:
  - an upcall and a gunshot from known positions with clock offsets;
  - estimated TDOAs match the truth's "apparent" TDOAs to within tolerance;
  - closure ≈ 0.

## Step 2d: per-class simulator shapes and benchmark

- **New shapes in `tdoa.common.testcalls`,** so the drifter's test-call scheduler can play them too (numpy only):
  - `rw_downsweep`
  - `rw_moan` (flat or gently modulated tonal with harmonics)
  - `sperm_click` (a broadband ~10 ms pulse with 3–4 decaying sub-pulses a few ms apart)
  - `click_train` (sperm clicks at a set interval with slight jitter)
- **The benchmark uses each class's TDOA window** around the onset, instead of a fixed padding around the whole call. Gunshots are then correlated in a 0.2 s window instead of 1.6 s. The benchmark also gains `--classes`.
- **Expected outcome:** a per-class table of median error, outlier rate and how well the quality metrics separate outliers, for each echo setting. It shows which sounds are worth localizing before field data exists.

## Field checks on existing data (no new recordings needed)

On `CCB 2026` (from `/media/devin/Drone2`, read-only; outputs to `data/drone2/`):

1. Matching: the coincidence rate against chance, per class and day, for upcalls and transients.
2. `tdoa-events` on multi-unit events: the distribution of closure for upcalls and transients. Most closures should be within a few ms; large closures flag mismatched or ambiguous events.
3. Once some queue labels exist: precision by class and by `units_coincident`.

## Order of work and size

| # | Piece | Depends on | Size |
|---|---|---|---|
| 1 | Registry and de-hard-coding the pipeline, CLI and plots | — | small |
| 2 | GUI built from the registry, plus labelling (storage, keys, autosave, export fix) | 1 | medium |
| 3 | `tdoa-labels report` | 2 | small |
| 4 | `extract.py` (audio by GPS time) | — | small–medium |
| 5 | `associate.py` plus the chance report | 1 | medium |
| 6 | `tdoa-events` (per-class TDOA, closure) | 4, 5 | small–medium |
| 7 | New simulator shapes and the per-class benchmark | 1 | small |
| 8 | Field checks on CCB 2026 | 5, 6 | small |

Items 1–3 should land before labelling the queues, so the labelling captures classes from the start. Items 4–8 can run alongside the labelling.

## Decisions

- **Label vocabulary:** `upcall`, `gunshot`, `rw_tonal`, `humpback`, `fin`, `sperm_click`, `vessel`, `other_bio`, `noise`, `unsure`. Accepted as a starting point; can be split later (e.g. right whale screams versus moans).
- **Where labels live:** next to the detections CSV (`<csv>.labels.csv`). Decided.
- **GSL 2025 unit id:** unknown, so it stays `0` (`--default-unit` can change it once known).

## Out of scope here

- The gunshot classifier (step 3)
- Tonal and click detectors and click-train matching (step 4)
- The position solver (roadmap step C)
- Live detection on the base station

## What changed from this plan (2026-12-09)

- **No triangle test on onsets (2b).** Onset differences always close exactly ((t_i − t_j) + (t_j − t_k) − (t_i − t_k) = 0), so that test can't reject anything. Instead every member of an event must satisfy the pairwise rule against every other member. Closure is checked on the cross-correlation TDOAs (2c), where it does mean something.
- **Onset-aligned windows (2c, 2d).** One window covering all drifters has to span the largest TDOA (0.33 s at 500 m), which drowns short sounds: a 15 ms sperm click sat in a 0.38 s window (peak 0.08, 10% outliers at 10 dB). Each drifter's audio is now cut around its own onset (`tdoa_pre_s` before, `tdoa_post_s` after), the correlation searches only the residual lag (within 2 × the class's `match_slack_s`, a new registry field) and the onset difference is added back; `|TDOA| <= max lag` still applies to the total. The click then gets 0% outliers (peak 0.35) and gunshots go from 47% to 23%; tonal calls are unchanged. `--window common` keeps the plan's version.
- **Sample-grid snapping.** Windows start exactly on a unit's sample (`extract.segment(..., snap_to_samples=True)`); without it, placing samples to the nearest grid point added up to ±11 µs per drifter.
- **The sample rate of a segment** is the wav header's, not the clock's rounded rate: unit 4 on 2026-04-12 runs > 11 ppm fast, which rounded to 44101 Hz.
- **Simulated drifter files.** `Scene.save_drifter` / `tdoa-sim --drifter-files` write wav/log/gps like the drifters, so the tests run `tdoa-detect` → `tdoa-events` end to end against the truth.
- **New shapes** are in `tdoa.common.testcalls` as planned. The click train uses a fixed jitter table so it stays deterministic in continuous time.

### Field results, CCB 2026

Upcalls (`data/drone2/ccb2026_events/`):
- 72–84% of upcall detections match another unit, against 0–14% by chance (2026-03-29 had one unit only). 86 multi-unit events: 31 on 2 units, 39 on 3, 16 on 4.
- Closures: 35% of 103 triplets close within 1 ms (median 0.16 ms among them), so the correlation does find the same sound on every unit. But the rest cluster at ±5–11 ms, one cycle of the 100–190 Hz fundamental, plus a long tail: cycle slips. The correlation of a narrowband call has fringes 1/f apart, and the best and second peaks are typically 7–9 ms apart with a median peak-to-sidelobe ratio of 1.13. **Next:** choose each event's peaks jointly so the triplets close (keep the top few peaks per pair, pick the combination with the smallest closures), and/or use a coarse envelope estimate to pick the fringe.


Transients (`data/drone2/ccb2026_events_transient/`, 58k detections, ~20 min):
- Matching barely beats chance: 21–38% matched against 21–31% by chance. Most transients are local (knocks, waves on each drifter), so coincidence alone pairs unrelated sounds.
- Closures agree: of 1,915 triplets only 11% close within 1 ms (median 17.7 ms). The few with a strong correlation do better (min peak ≥ 0.4: 74 triplets, 41% within 1 ms, median 1.65 ms), so the shared broadband sounds are there but rare. Transients need classifying (step 3, gunshots) before matching them is useful; the correlation peak is a usable first filter.

### Per-class benchmark (simulated, white noise, onset-aligned windows; `data/xcorr_benchmark_classes/`)

20 scenes × 3 pairs per cell, three drifters 500 m apart; outlier = |error| > 5 ms. cc and whiten are alike in white noise.

| class (shape) | 20 dB | 10 dB | 0 dB | with echoes |
|---|---|---|---|---|
| sperm_click | 1 µs, 0% | 1 µs, 0% | 18% outliers | 4–7 µs, 0% at ≥ 10 dB |
| click_train (first click) | 1 µs, 0% | 1 µs, 0% | 1 µs, 0% | 4–5 µs, 0% |
| gunshot | 3 µs, 0% | 18% outliers | ~80% | 7–8% outliers at 20 dB, 32–37% at 10 dB |
| upcall | 16 µs, 0% | 3–5% | 57% | surface echo: 25% at 10 dB; bottom echo: ~1 ms bias |
| rw_downsweep | 15 µs, 0% | 5–7% | 75–85% | as upcall |
| rw_moan | 13 µs, 3% | 30–35% | > 90% | 12% at 20 dB with echoes |

- Clicks are the easiest sound to time; gunshots need ≥ 20 dB; flat tonal calls (moans) are ambiguous even at 10 dB, like the cycle slips seen on real upcalls.
- The normalized peak separates good from bad estimates (bad ≈ 0.06–0.1) except with echoes at high SNR, where a strong echo is a confident wrong answer.

### Joint peak selection (2026-12-10)

`xcorr.joint_tdoas` picks every pair's peak together: candidates from the top 5 peaks of each pair with a reference drifter (each drifter tried as the reference), scored by the summed correlation of all pairs at the implied lags, then each pair snaps to the nearest real peak. Default in `tdoa-events` (`--peaks independent` for the old behaviour). Field-noise benchmark (2026-04-20 noise, whiten, 30 scenes; `data/xcorr_benchmark_joint{3,4}/`), outlier rates independent → joint:

| case | 3 drifters | 4 drifters |
|---|---|---|
| upcall, surface echo, 5 dB | 21 → 19% | 29 → 13% |
| upcall, surface echo, 10 dB | 5.6 → 4.4% | 14 → 10% |
| upcall, direct, 10 dB | 0 → 0% | 2.8 → 0% |
| rw_moan, direct, 5 dB | 20 → 14% | 18 → 14% |
| rw_moan, surface echo, 5 dB | 21 → 13% | 23 → 14% |

It never hurt by more than one pair (upcall, surface, 20 dB, 4 drifters: 0.6 → 1.7%), and helps more with more drifters. Caveat: once peaks are chosen jointly, closures are near zero by construction, so on field data closure no longer shows whether the right fringe was picked (a whole drifter off by one cycle still closes). Field validation needs hand-aligned events. The CCB upcall rerun is pending: the Drone2 drive was unmounted.

### Hand alignment (2026-12-10)

`tdoa-align` (see the README) records hand-aligned arrival times per event in `events.alignments.csv`; `tdoa-align report` scores any `tdoa-events` run against them (within 0.5 ms / cycle slip / other, for the joint choice and the highest peak). Next: align a batch of CCB upcall events (≥ 3 units) and compare joint and independent selection on real data.

Found while testing it: with a surface echo in the simulator, the upcall detector's onsets were 0.6–0.9 s late on some drifters (Lloyd's mirror cancels the low start of the sweep), so the 0.3 s upcall matching slack split a 4-drifter event in two. Worth checking on the field data (the aligner shows the onsets with `O`); a larger upcall slack or matching on the whole detection box may be needed.

