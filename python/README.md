# tdoa
Detection of North Atlantic right whale upcalls and other distinct sounds in drifter recordings, as the first stage of time-difference-of-arrival (TDOA) localization.

## Setup
Uses [uv](https://docs.astral.sh/uv/).
```
cd python
uv sync
uv run pytest
```

## GUI
```
uv sync --extra gui
uv run --extra gui tdoa-gui [DEPLOYMENT_FOLDER]
```
- **Files** (left): *Open folder…* scans a deployment; *Add files…* takes any mix of `.wav`/`.gps`/`.log` files (siblings are found by name). Select rows (or use *Select: files in spectrogram window / all of unit N*) and *Run detection*. Double-click a file to jump to its start.
- **Map**: every unit's GPS track over an OpenStreetMap basemap (cached; untick when offline). The thick segment is the spectrogram window, markers show positions at the cursor, and the pairwise ranges at the cursor are listed below.
- **Spectrograms**: one row per unit on a shared UTC axis, aligned by the clock model. Drag or click to move the cursor, scroll/drag to zoom and pan, ◀ ▶ or arrow keys to step. *Display offsets* shift a unit's audio by hand (display only). Detection boxes: cyan = upcall, pink = transient.
- **Listen**: pick a track (or click a spectrogram row; the selected row is marked ▶) and press *Play* or Space to play from the cursor to the end of the window; Space again stops and leaves the cursor there. *Speed* works like tape speed (2-4× lifts 50-250 Hz upcalls into a range laptop speakers reproduce well), *Limit to max freq* low-passes at the spectrogram's max frequency, and *Follow* keeps playing for up to 10 minutes while paging the view. A green playhead runs across all rows and the map follows it. Uses QtMultimedia, so on Linux it plays through PulseAudio/PipeWire.
- **Detections** (bottom): filter by kind and score; double-click to centre the spectrograms on a detection. File menu: load/export detections CSV.

## CLI usage
```
uv run tdoa-detect ~/Documents/2026-04-20 -o detections.csv --plots plots/
```
Options: `--units 1,3`, `--start 2026-04-20T16:30 --end 2026-04-20T17:30`, `--kinds upcall`, `--upcall-threshold 6`, `--transient-threshold 15`, `--clock mtime|gpsd|name`, `-j 8`.

`--plots` writes a whole-file spectrogram per recording with detection boxes, and a grid of zoomed snippets for each file containing upcalls (dashed line = refined onset). Use these to tune thresholds.

## Output columns
| column | meaning |
|---|---|
| `unit`, `file`, `kind` | source recording and detector (`upcall` or `transient`) |
| `onset`, `peak`, `start`, `end` | sample indices into the wav file (exact; independent of any clock model) |
| `t_onset`, `t_peak`, `t_start`, `t_end`, `utc_onset` | GPS time (POSIX seconds / ISO) from the clock model, see below |
| `f_low`, `f_high` | frequency extent (Hz): traced contour for upcalls, central 80% of energy for transients |
| `score` | upcall kernel score, or transient peak SNR (dB) |
| `snr_db` | level above the local noise floor |
| `clock_method`, `clock_uncertainty_s` | anchor used to time the file and its rough 1-sigma uncertainty |
| `lat`, `lon` | buoy position at the peak, interpolated from the GPS fixes |

## Modules
- `io.py`: readers for the `.wav` (tolerates the placeholder header arecord leaves when killed), `.log` and `.gps` files written by `src/deploy.sh`.
- `detect.py`
  - `detect_upcalls`: spectrogram correlation against a bank of upsweep kernels (Mellinger & Clark 2000) on audio decimated to 2205 Hz, then contour tracing with sweep and linearity checks to reject flat tones and broadband knocks.
  - `detect_transients`: band energy above a rolling noise floor, with hysteresis.
  - Both refine an `onset` at the full sample rate with a causal filter (synthetic knocks: ~0.1 ms error). Onsets of tonal calls are fuzzy (tens of ms) because calls fade in, so call TDOAs should come from cross-correlating the calls, not from differencing onsets.
- `timing.py`: maps sample index to GPS time per file. See its docstring.
- `pipeline.py`, `cli.py`, `plot.py`: batch processing, CSV output, review plots.

## Timing caveat
The audio carries no timing reference, so the GPS time of each file's first sample is inferred from metadata (file mtime at the end of recording, gpsd start time, or file name). Each is converted to GPS time using the PPS records in the `.gps` file, and the sample rate is corrected by chrony's measured oscillator error. On the 2026-04-20 data the two best anchors disagree by 200-480 ms, which is far from the ~1 ms needed for TDOA (1 ms is about 1.5 m of range difference). Sample indices in the output are exact, so detections remain valid when the timing is improved.

The Pi has no RTC, so each unit boots with a stale clock (on 2026-04-20, ~22 days slow) until the GPS sets it. Files recorded before then are named with the stale date (e.g. `001-UNIT1-2026-03-29_...`) and have no PPS records; `timing.carried_offsets()` re-times them using the clock error logged in the first PPS record of the unit's next file (`clock_method` ends in `+carried`).

A proposed fix is to record PPS into the second channel of the stereo HiFiBerry ADC (`arecord -c 2`) through a suitable attenuator, giving a sample-accurate GPS mark every second.
