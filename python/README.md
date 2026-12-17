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
uv run --extra gui tdoa-gui [DEPLOYMENT_FOLDER] [--gpx PATH[=LABEL] ...]
```
- **Files** (left): *Open folder…* scans a deployment (all `dep_NN` folders underneath); *Add files…* takes any mix of `.wav`/`.gps`/`.log`/`.tim` files (siblings are found by name). Each row shows the deployment folder, channel count, the **Clock** used to time it (green = PPS edges in the audio, amber = `.tim` kernel timestamps, red = metadata only) and its **±** uncertainty; hover for the ADC rate, drift and the `.log` settings (code version, gains, chrony status). Select rows (or use *Select: files in spectrogram window / all of unit N*) and *Run detection*. Double-click a file to jump to its start.
- **PPS timing**: finding the PPS edges reads every sample, so a folder opens with the `.tim` clocks ("alsa-ts (PPS…)") and the PPS clocks are computed in the background (progress in the status bar); results are cached in `~/.cache/tdoa` (or `$TDOA_CACHE_DIR`), so reopening is instant.
- **Map**: every unit's GPS track over an OpenStreetMap basemap (cached; untick when offline). The thick segment is the spectrogram window, markers show positions at the cursor, and the pairwise ranges at the cursor are listed below.
- **Other GPS tracks**: *File → Add GPS track (GPX)…* or `--gpx garmin.gpx=base` draws another GPS's track (the base station's, the boat's) dashed in magenta, with a diamond at the cursor time and its range to each drifter in the list below the map; waypoints show as triangles. Opening a folder also adds any `.gpx` at its top level, labelled with the file name.
- **Spectrograms**: one row per unit (channel 1, the hydrophone) on a shared UTC axis, aligned by the clock model. Drag or click to move the cursor, scroll/drag to zoom and pan, ◀ ▶ or arrow keys to step. *Display offsets* shift a unit's audio by hand (display only). Detection boxes are coloured by sound class (cyan = upcall, pink = transient); the *Boxes* menu shows or hides each class (transients hidden by default). The status line lists the clock each unit uses in the window, and warns when some units only have metadata timing.
- **Listen**: pick a track (or click a spectrogram row; the selected row is marked ▶) and press *Play* or Space to play from the cursor to the end of the window; Space again stops and leaves the cursor there. *Speed* works like tape speed (2-4× lifts 50-250 Hz upcalls into a range laptop speakers reproduce well), *Limit to max freq* low-passes at the spectrogram's max frequency, and *Follow* keeps playing for up to 10 minutes while paging the view. A green playhead runs across all rows and the map follows it. Uses QtMultimedia, so on Linux it plays through PulseAudio/PipeWire.
- **Detections** (bottom): filter by kind, score and label (any / unlabelled / labelled); double-click to centre the spectrograms on a detection. File menu: load/export detections CSV (export keeps every column, including the extra ones in label queues).
- **Labelling**: load a detections CSV (e.g. a `label_queue_*.csv`), select a row and press a key: `1`–`9` for the sound classes (shown in the bar under the table), `0` noise, `?` unsure, Backspace clears. `N`/`P` move to the next/previous detection; with *Advance* ticked, labelling moves on by itself, and with *Play* ticked each detection plays from 1 s before to 1 s after. Type notes in the notes box (Enter saves them) and your name in *By* (remembered). Labels autosave to `<csv>.labels.csv` next to the CSV and are matched back to detections by unit, file, kind and onset (±50 ms), so they survive re-running the detector. Set *Labels* to *Unlabelled* to work through a queue.

## CLI usage
```
uv run tdoa-detect ~/Documents/2026-04-20 -o detections.csv --plots plots/
```
Options: `--units 1,3`, `--default-unit 0` (unit id for older file names without `UNIT<id>`, e.g. GSL 2025), `--start 2026-04-20T16:30 --end 2026-04-20T17:30`, `--kinds upcall` (any sound class with a detector), `--param upcall.threshold=6` / `--param transient.threshold_db=15` (any detector parameter, repeatable; `--upcall-threshold` and `--transient-threshold` still work), `--clock best|pps-audio|alsa-ts|mtime|gpsd|name`, `-j 8`.

`--plots` writes a whole-file spectrogram per recording with detection boxes, and a grid of zoomed snippets for each file containing upcalls (dashed line = refined onset). Use these to tune thresholds.

Label summary (precision per kind, what each kind was labelled as, and precision by score, by number of coincident units and by queue reason):
```
uv run tdoa-labels report ../data/drone2/label_queue_ccb2026.csv
```

## Events: matching across drifters and TDOA
`tdoa-events` groups detections heard on several drifters into events, then cross-correlates each multi-drifter event to get its TDOAs:
```
uv run tdoa-events detections.csv --recordings ~/Documents/2026-04-20 -o events/
uv run tdoa-events detections.csv -o events/      # matching and chance rates only, no audio needed
```
- **Matching:** two detections of the same class can be the same sound if their onsets differ by at most the drifters' distance / sound speed plus both clock uncertainties plus the class's onset slack (50 ms for impulses, 300 ms for tonal calls). Grouping is greedy, strongest first, at most one detection per unit, and every member must fit every other. Distances come from the detections' positions (`--max-spacing` when one is missing). The chance rate repeats the matching with each unit's times shifted by 60–90 s.
- **TDOA:** each drifter's audio is cut by GPS time around its own onset, in the class's window and band (`tdoa.analysis.classes`), and correlated with the class's method (`whiten` when a clean noise stretch is found before the event, else `cc`); the onset difference is added back. With three or more drifters the correlation peaks are chosen jointly (`xcorr.joint_tdoas`): the arrival times that best fit all pairs at once, which avoids most cycle slips (picking a fringe one cycle off) on narrowband calls; `--peaks independent` takes each pair's highest peak, and `independent_tdoa_s` always records it. Lags are limited to distance / sound speed plus both clock uncertainties plus 10 ms. `--window common` uses one window for all drifters instead.
- **Outputs:** `events.csv` (one row per event and unit), `event_tdoas.csv` (one row per event and pair: TDOA, peak, PSR, the onset difference, clocks, whether the window crosses a file boundary), `event_closures.csv` (one row per triplet: tdoa_ij + tdoa_jk − tdoa_ik). TDOAs include clock errors; closures don't, so they check the correlation even on mtime-timed (±50 ms) data.

### Aligning events by hand
`tdoa-align` shows one multi-drifter event at a time, for lining it up by hand: ground truth for the TDOA algorithms (closure can't show a cycle slip once peaks are chosen jointly).
```
uv run --extra gui tdoa-align events/ --recordings ~/Documents/2026-04-20 [--detections detections.csv]
uv run tdoa-align report events/       # score events/event_tdoas.csv against the hand alignments
```
- **Top:** every drifter's audio, band-passed to the class's band without phase shift, drawn relative to its arrival time (*Overlay traces* draws them on one line; zoom in to see the cycles line up).
- **Middle:** each drifter's correlation with the reference drifter: highest peaks (dots), each pair's own highest peak (red), the joint choice (green), the hand TDOA (yellow line).
- **Moving a drifter:** drag its trace (Shift-drag pans), drag its yellow line, click a peak, or use ←/→ (1 sample; Shift: one fringe; Ctrl: 1 ms). ↑/↓ select a drifter, `R` makes it the reference, Space plays it, `J`/`H`/`O` start again from the joint choice, the highest peaks or the detector onsets, `F` refits (and switches the correlations between ±25 ms and all lags).
- **Verdicts:** `A` aligned, `U` unsure, `X` different (not the same sound on every drifter, a matching error), Backspace clears; `N`/`P` move between events. They save at once to `events.alignments.csv` with each drifter's arrival time, matched to events by their detections, so they survive re-running `tdoa-events`.
- **Report:** per class, the share of pairs within 0.5 ms of the hand TDOA, cycle slips (2–15 ms off) and other errors, for the chosen TDOA and for the highest peak, plus how often events weren't the same sound, by number of drifters.

### Finding a sound on the other drifters
In the review GUI (`tdoa-gui`), Ctrl-drag a box around a sound on one drifter's spectrogram, or turn on **Select** and drag. The box's time span and band become a template that is looked for on every other drifter, within the lags the geometry allows. One sound can't reach two drifters further apart in time than it takes to travel between them, so the limit is the distance divided by the slowest plausible sound speed, plus both clocks' uncertainties, plus 10 ms for GPS position errors. When a position is unknown, the distance is taken as 2 km. Each match is drawn as a dashed box at its delay: green good, yellow fair, red poor. A faint band shows the stretch that was searched. Hover for the details, double-click a box to play that drifter around it, and press Esc to clear. The combo next to **Select** picks the filtering: `whiten` (default: band-pass and divide by each drifter's noise spectrum, so shared engine tones drop out), `band`, `envelope`, or `onset` for impulsive sounds (a knock, a struck pipe, a gunshot): no correlation, but the first arrival of the strongest impulse in the band on each drifter, within the lags the geometry allows, picked on causally band-passed audio where it first rises above 8× the noise and 10% of the peak. Its peak and chance are dB over the noise, and a second impulse in the search window (another strike) lowers the grade. On the 2026-12-17 pipe strikes, `onset` fixed every strike inside the array to 1–3 m, where `whiten` fixed about half and dropped drifters (`tdoa-find ... --method onset`, `tdoa-locate calibrate ... --method onset`). The noise spectrum comes from a gap-free stretch just before the audio being searched, stepping back past gaps such as those at mtime-timed file boundaries, up to 30 s. Failing that, it comes from the drifter's own search stretch. Every drifter is filtered the same way as the template: a drifter with no noise at all is reported as "no noise stretch", and a template that can't be whitened makes the whole search band-only, with a warning. **Sound speed** and its **±** tolerance default to 1500 ± 60 m/s, which covers near-freezing to warm, salty water. With an on-site measurement (a CTD cast, or a test call timed from a known position), set the measured value and a few m/s of tolerance to narrow the search. The GUI remembers both.

The same search from the command line, or as JSON:
```
uv run tdoa-find ~/Documents/2026-04-20 --unit 2 --start "2026-04-20 18:01:02.5" --length 1.2 --band 50-300 [--json]
uv run tdoa-find ... --sound-speed 1487 --sound-speed-tol 5     # measured on site
```
- **Delay:** arrival on that drifter minus arrival on the selected one, from the normalized cross-correlation of the template along the other drifter's audio. Its peak is the correlation coefficient (1 means identical up to scale). The PSR is the peak over the best peak outside the main lobe; near or below 1 means another lag fits as well.
- **Chance:** the template is also slid over lags too far away to be the same sound, in blocks as wide as the search. `chance` is the median of each block's highest peak; `beaten` is the share of blocks that reached the match's peak. *good* means peak ≥ 1.6 × chance, no block beat it, and PSR ≥ 1.2. *fair* means peak ≥ 1.25 × chance and no block beat it.
- **Three or more drifters:** the matched drifters are also correlated with each other, peaks are chosen jointly (as in `tdoa-events`), and each triplet's closure is shown.
- **On CCB 2026** (mtime-timed upcalls, 2026-12-10): a search usually takes 0.2–0.6 s, and up to about 4 s when it has to step back past gaps for a noise stretch. Against `tdoa-events`' TDOAs for the same events, *good* matches agree within 1 ms 75–100% of the time, depending on the day, and *fair* ones 61–100%. The rest are mostly one cycle apart (6–9 ms), so neither is known to be right without hand alignment. Delays from mtime-timed files include the clocks' ±50 ms errors.
- **For the base station:** `tdoa.analysis.search.find` reads audio through an `AudioSource` (`units`, `clip`, `position`). `SessionSource` serves the recordings on disk, and a live source over the hub's streams can plug in the same way. The settings (method, sound speed and tolerance, assumed spacing, lag override, joint choice) are one `search.Settings` object. `Settings.from_dict` validates JSON input, so the web UI can store an on-site sound speed and send it. `SearchResult.as_dict()` is the JSON the web UI would get, including the settings used.

## Locating a sound
After a search, the review GUI's map shows where the sound came from (`tdoa.analysis.locate`). The orange shading is the likelihood. Each pair of drifters has a hyperbola: in the other drifter's colour for pairs with the selected one, thin grey otherwise, and dashed when a match was only *fair*. The fix is a white dot inside its 95% ellipse; a second, dashed ellipse with a hollow dot is a mirror solution that fits as well. When the range is unknown, it's a bearing ray instead, with dashed lines at ±1σ. The range counts as unknown when the fix is on the edge of the search area, or its ellipse is longer than half its distance from the drifters (or half the array's size, for a source among them). Right-click the map and choose "Known source here" to see the residuals at a spot where a test sound was made. *poor* matches are left out.
```
uv run tdoa-find <recordings> --unit 1 --start "2026-12-18 15:02:03.40" --length 0.08 --band 100-3000 --locate
uv run tdoa-find ... --locate --source 43.67221,-70.24231   # residuals where the sound was made
uv run tdoa-locate calibrate <recordings> strikes.csv       # sound speed + clock offsets from many test sounds
```
- **What a fix needs:** 2 drifters give one hyperbola, which is a direction only. 3 give an exact fix with nothing left over to check it ("no redundancy"). The hyperbolas can cross twice, most often for a source outside the triangle. When the second crossing fits as well, both are shown and marked ambiguous. 4+ drifters give a chi-square check.
- **Error budget:** each delay's sigma combines both drifters' clock uncertainties, their GPS position errors (`--gps-sigma`, default 3 m) and the correlation pick (a quarter of 1/bandwidth). With PPS clocks the GPS error dominates: 3 m per drifter is about 2.8 ms on a delay. On a 300 m triangle that gives an ellipse of roughly 130 × 15 m for a source just outside it. With mtime clocks (±50 ms), only a bearing survives at that spacing. `--clock-sigma` overrides what the clocks claim, for example for simulated recordings, which are timed exactly despite their mtime clocks.
- **Sound speed:** the fix is also solved at the slowest and fastest plausible sound speed. The summary says how far it moves, often hundreds of metres outside the array.
- **Model:** 2-D, with source and hydrophones at the same depth (see the module doc). The ellipse is linearized, so it's optimistic far from the drifters.
- **Calibration:** `strikes.csv` has columns `unit,start,length,f_low,f_high,lat,lon`, one row per sound: the drifter to select it on, the start of a box around it, its band, and where it was made (rows with no lat/lon are skipped). `calibrate` searches each one, then fits the sound speed and a constant clock offset per drifter, relative to the first. One position can't tell a sound-speed error from clock offsets, so use `--speed-only` or strike from 2+ positions. Delays more than `--reject` (default 5) robust standard deviations out, such as wrong matches, are left out and listed; `--reject 0` keeps them all. Position errors that persist over a set of strikes (a GPS that lags while the boat moves) look like clock offsets to the fit: when the clocks are known to agree, prefer `--speed-only`.
- **For the base station:** `locate.locate(search_result, audio_source)` returns a `LocateResult`. Its `as_dict()` gives the fixes, ellipses, bearing and hyperbolas in lat/lon (`grid=True` adds the likelihood map).

### Test day: known-position sounds
A sharp broadband sound, such as a metal pole struck underwater, correlates with a single narrow peak and no cycle slips. To make the data most useful:
- Strike from 2–3 positions, at least one inside the drifters' triangle, one outside it, and one far away (several times the spacing). The far one tests the bearing.
- Do about 10 strikes per position, a few seconds apart.
- Log each position with a GPS. Record roughly when each set of strikes happened (to about a second), so the sounds are easy to find.
- Write down how deep the pole went.
- Measure the water temperature (and salinity if possible) for the sound speed.
- Check that all drifters have PPS or recorder.py timing: the clock column in `tdoa-gui` should show pps-audio or alsa-ts.

`scripts/fieldtest_strikes.py` finds the strikes afterwards: in each phone recording's time span (or `--window`), band-energy peaks heard on 3+ drifters, each drifter's first arrival picked on the raw samples, and the strike position from the dinghy's GPX track. It writes a strike list that `tdoa-locate calibrate` reads, plus per-drifter onsets, positions, distances, onset-based residuals, and (while a drifter rides in the dinghy) the apparent sound speed to each other drifter. See its docstring for the columns.
```
uv run python scripts/fieldtest_strikes.py ../data/fieldtest-2026-12-17 --gpx ../data/fieldtest-2026-12-17/garmin-gps-backup.gpx \
    --phone ../data/fieldtest-2026-12-17/phone-recordings --sound-speed 1481 --out strikes.csv
```
`scripts/fieldtest_score.py` then locates every strike two ways, through the search as the GUI does and from the strike list's onsets, and scores each fix against where it was made: distance, whether the truth is inside the 95% ellipse, and the bearing error when only a bearing is known; per strike (CSV), per strike set (printed) and on a map (`--plot`).
```
uv run python scripts/fieldtest_score.py ../data/fieldtest-2026-12-17 strikes.csv --sound-speed 1481 --out scores.csv --plot scores.png
```

## Simulation
`tdoa-sim` simulates drifter recordings of a sound from a known position, for developing cross-correlation and localization with an exactly known answer. It writes `unit<N>.wav` per drifter and `truth.json` (true and reported positions, every arrival, and the true TDOAs).
```
uv run tdoa-sim --layout triangle --spacing 500 --source 200,300,10 --kind upcall --snr 10 \
    --noise-dir ~/Documents/"Drifter field tests"/2026-04-20 --detections ../data/detections.csv --noise-level -60 \
    --surface --water-depth 30 --gps-sigma 3 --clock-offset 0,0.0002,-0.0001 --seed 1 --out sim/ --plot
```
- **Sources:** a test-call shape (`--kind`, from `tdoa.common.testcalls`: upcall, gunshot, fin, humpback, rw_downsweep, rw_moan, sperm_click, click_train, tone, chirp), or a real sound cut from a recording (`--clip PATH:START:END[:FLO:FHI]`).
- **Drifter-format output:** `--drifter-files --t0 1776705600` writes `unit<N>/dep_01/NNN-UNIT<N>-<time>.{wav,log,gps}` like the real drifters (split every `--file-s` seconds, mtimes and names from each unit's own clock, 1 Hz position fixes), so `tdoa-detect` and `tdoa-events` run on a simulated scene end to end.
- **Paths:** the direct path, optionally a surface reflection (`--surface`) and a bottom reflection (`--water-depth`), with spherical spreading and a set sound speed (`--sound-speed`; about 1450 m/s in cold water).
- **Errors:**
  - per-unit clock offsets and sample-rate errors (`--clock-offset`, `--clock-ppm`), so `truth.json` also gives the TDOAs a perfect estimator would measure (`tdoa_apparent`)
  - GPS position jitter (`--gps-sigma`)
- **Noise:**
  - white (`--white`), or random stretches of field recordings (`--noise-dir`, skipping stretches near upcalls in `--detections`)
  - field noise levels vary by about 50 dB between units and over time, so `--noise-level` scales each stretch to the same RMS in the call's band; `--exclude-units 1` leaves out unit 1, whose hydrophone was probably not working on 2026-04-20
  - `--snr` is the in-band SNR at the nearest drifter
- **From Python:** `tdoa.analysis.sim.simulate()` returns a `Scene` with the audio, the noise-free signal and the arrivals, for Monte Carlo runs over seeds.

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

## Live streaming
Real-time audio and status from the buoys to the boat, for up to several buoys at once, over the wfb-ng radio link (docs/setup.md step 13) or any UDP network.

```
recorder.py --tap 127.0.0.1:5700  ->  stream_tx (Pi)  ->  wfb_tx  ~radio~  wfb_rx  ->  tdoa-stream-rx (laptop, port 5600)
```
- `recorder.py` copies every captured chunk to a local UDP tap (`STREAM_TAP` in `deploy.sh`, on by default; it never blocks or affects recording).
- `stream_tx` (`tdoa.drifter.tx`, runs on the Pi as `stream.service`) decimates channel 1 to 8820 Hz (flat to ~3.8 kHz), and sends 40 ms packets (~141 kbps per buoy) stamped with the GPS time of their first sample and their position in the recorded file, plus a status packet every 5 s (GPS fix, chrony/PPS lock, core voltage and throttling flags, temperature, free disk, recorder file and overruns).
- On the Pi: with the radio installed, `stream.service` runs from boot and sends to wfb_tx (`STREAM_DEST=127.0.0.1:5600` in `/home/admin/drifter/stream.env`). Without it, put the laptop's address there (e.g. `192.168.1.121:5600`) and `sudo systemctl start stream`.
- On the laptop, with the radio: `radio/wfb-rx.sh` (one wfb_rx per buoy, radio ports 1-4) forwards to port 5600.
- Dropouts: the link defaults to wfb-ng error correction that rides through ~2 s losses (FEC blocks of 100 packets, ~4 s of audio, sent as 200 with the recovery packets spread over ~2 s, plus MCS 0 / STBC / LDPC; `radio/wfb-radio.sh --profile`, docs/setup.md step 13). The cost is latency: the buoy holds new audio while it paces out a block's recovery packets (up to ~2 s once per block, median ~0.15 s), and audio after a dropout arrives up to ~4 s late while the block is repaired, so the receiver waits up to 6 s for a missing packet before zero-filling it (`--latency`).
- **Field test GUI**: `uv run --extra gui tdoa-fieldtest [--host drifter3]` (several buoys at once: `--host drifter2,drifter3`, a wfb_rx per buoy on the one adapter, a column of readouts, a spectrogram and a colour in each plot per buoy, a row per buoy per second in `metrics.csv`, test calls and settings to all buoys or one; all buoys share the laptop's channel) runs wfb_rx itself and shows a scrolling spectrogram (dropouts in black; shown and played 3 s behind live by default so it scrolls smoothly despite the robust link's ~2 s bursts, "Smoothing"), signal strength, SNR, on-air and residual loss, error correction, latency, the buoy's core voltage / power flags / temperature, GPS and PPS lock and its link settings, and distance to the buoy over time and signal strength against it (from the laptop's GPS if gpsd has a fix, else a reference: `--ref LAT,LON`, typed in, or "Buoy is here" at the start); with controls for test calls, transmit power, the link profile and the channel (2.4 or 5 GHz: retunes the buoy over ssh, then the laptop's adapter, asking for the password if sudo needs one; a red warning if the two ends differ; signal vs distance is drawn per band), a channel survey ("Survey channels…": hops the laptop's adapter over the wfb channels, ~20 s with the link down, and shows the airtime of the Wi-Fi frames heard on each, the networks and their strength, and our own wfb frames apart; also `sudo python3 src/tdoa/receive/survey.py` in a terminal), listening, and Record (per-second `metrics.csv`, audio, `status.jsonl`).
- `uv run tdoa-linkreport DIR/metrics.csv [--png link.png] [--unit 3]` tabulates a field test recording's audio loss, coverage, latency and signal by distance band (a table per buoy).
- On the laptop: `uv run tdoa-stream-rx` shows a live table of all units; `--out DIR` saves each unit's audio (wav + per-packet timing CSV), `stats.csv` and `status.jsonl`; `--play UNIT` listens through `pw-play` (or `aplay` without PipeWire).
- `tdoa-stream-tx --source test --unit 9 --dest 127.0.0.1:5600` sends a synthetic signal from any machine, for testing without a recorder.
- **Test calls**: `tdoa-testcall` schedules synthetic calls that stream_tx mixes into the outgoing audio only (never the recordings), at exact GPS times, so every buoy plays them at the same instant. Packets carrying one are flagged, and `tdoa-stream-rx` shows them in its `test` column. Kinds (rough stand-ins in the right bands): `upcall` (right whale, 100->200 Hz, 1 s), `gunshot` (right whale, ~20 ms broadband), `fin` (23->17 Hz, 1 s), `humpback` (~350 Hz harmonic tone with vibrato, 1.5 s), `tone`, `chirp`; `--duration`, `--freq`/`--f0`/`--f1`, `--level` (peak dBFS, default -20), `--at`, `--every`, `--count` change them. `--source LAT,LON` adds each buoy's travel time (distance / 1500 m/s) from a pretend source, for testing TDOA. The schedule is a file on each buoy (`/home/admin/drifter/testcall.json`), so it keeps running after a reboot and out of ssh range; `--hosts` sets it on several buoys from the laptop with one shared start time:
  ```
  uv run tdoa-testcall tone --freq 600 --duration 0.3 --every 1 --hosts drifter3   # a beep a second: hear dropouts
  uv run tdoa-testcall upcall --every 60 --level -50 --hosts drifter2,drifter3       # a faint upcall a minute
  uv run tdoa-testcall --clear --hosts drifter2,drifter3
  ```
  Checked over the radio on drifter3: received calls match the scheduled waveform at the packets' GPS times (correlation 1.000, offset 0 µs).
- For the future GUI, `tdoa.receive.rx.Receiver` hands out contiguous `Block`s (samples, GPS time of the first sample, rate, a valid flag for zero-filled gaps) per unit, plus the latest status, from a background thread.

Measured on drifter2 and drifter3, 2026-11-03, over the house Wi-Fi: 0% packet loss, ~30 ms from capture to the laptop, streamed samples identical to the recording (filtered the same way), and real-time timestamps within -6 to +14 µs of the offline `pps-audio` clock. On the Pi 3B+ the sender uses ~9% of one core, and the recorder 2% (1.3% without the tap).

The buoy side (`tdoa.common`, `tdoa.drifter`) only uses the standard library and numpy; see Package layout below.

## Package layout
The `tdoa` package is split by where the code runs:

| subpackage | runs on | contents |
|---|---|---|
| `common/` | everywhere, including the buoys | `protocol.py` (wire formats), `clock.py` (real-time capture clock), `dsp.py` (streaming decimator), `status.py` (buoy status), `testcalls.py` (synthetic test calls and `tdoa-testcall`) |
| `drifter/` | the buoys | `tx.py` (stream_tx) |
| `receive/` | base station and laptop | `rx.py` (reassembly, recording and playback of the streams), `wfbstats.py` (wfb_rx link statistics), `metrics.py` (per-second link metrics), `survey.py` (channel survey), `linkreport.py` (`tdoa-linkreport`) |
| `base/` | base station | the web app (`tdoa-base`) |
| `gui/` | laptop | the review GUI (`tdoa-gui`) and the field test GUI (`tdoa-fieldtest`) |
| `analysis/` | laptop | offline processing of recordings (below) |

`common/` and `drifter/` only use the standard library and numpy, because `push.sh` copies them to the Pis (`/home/admin/drifter/py`), which have no scipy; `tests/test_stream.py` checks this.

### Analysis modules (`tdoa.analysis`)
- `io.py`: readers for the `.wav` (tolerates the placeholder header arecord leaves when killed), `.log`, `.gps` and `.tim` files written by `drifter/deploy.sh` and `drifter/recorder.py`.
  - Older drifters (e.g. GSL 2025) named files `NNN-YYYY-MM-DD_HHMMSS` without the unit; these get a default unit id.
  - The time in a file name is in the log's `LOCAL_TIMEZONE`: UTC on current drifters, but EDT on older ones. `scan()` converts it to UTC, and fails on a time zone it doesn't recognize rather than guessing.
- `detect.py`
  - `detect_upcalls`: spectrogram correlation against a bank of upsweep kernels (Mellinger & Clark 2000) on audio decimated to 2205 Hz, then contour tracing with sweep and linearity checks to reject flat tones and broadband knocks.
  - `detect_transients`: band energy above a rolling noise floor, with hysteresis.
  - Both refine an `onset` at the full sample rate with a causal filter (synthetic knocks: ~0.1 ms error). Onsets of tonal calls are fuzzy (tens of ms) because calls fade in, so call TDOAs should come from cross-correlating the calls, not from differencing onsets.
- `timing.py`: maps sample index to GPS time per file (see Timing below); `ppsdetect.py` finds PPS edges recorded on channel 2.
- `cache.py`: on-disk cache for slow per-file results (PPS clocks), keyed by path, size and mtime.
- `gpx.py`: GPX tracks and waypoints from another GPS (a watch, a handheld, a phone app), for the map and for positions at a given time.
- `session.py`: a set of loaded recordings with their clocks and GPS tracks, for interactive viewing (the review GUI).
- `classes.py`: the sound-class registry. Each class has a name, colour, frequency band, TDOA window and xcorr method, and optionally a detector with its parameters. The pipeline, CLI, plots and GUI are all built from it, so adding a class (or a detector for a label-only class such as `gunshot`) is one entry. The label vocabulary is the classes plus `noise` and `unsure`.
- `labels.py`: manual labels stored next to a detections CSV (`<csv>.labels.csv`), and `tdoa-labels report`.
- `pipeline.py`, `cli.py`, `plot.py`: batch processing, CSV output, review plots.
- `xcorr.py`: TDOA between pairs of drifters by generalized cross-correlation (`cc`, `phat`, `scot`, `envelope`, and `whiten`/`ml`, which are prewhitened by each drifter's noise spectrum from a noise-only stretch before the call; `whiten` is the recommended default, as it notches out steady tones such as boat engine lines), limited to physically possible lags, with quality metrics (normalized peak, peak-to-sidelobe ratio) and a closure check for triplets. `scripts/xcorr_benchmark.py` compares the methods on simulated scenes, per sound class (`--classes`) and window (`--window aligned|common|fixed`).
- `sim.py`: simulated recordings with known geometry, echoes, clock errors and real or white noise (`tdoa-sim`, see Simulation).
- `extract.py`: a unit's audio between two GPS times, stitched across files, with the gaps, clock jumps at file boundaries and clock uncertainty reported; and noise-only stretches clear of detections, for prewhitening. `Session.read_window` (the GUI) uses it.
- `associate.py`, `events.py`: matching detections across drifters into events, the chance rate, and per-class TDOA and closure per event (`tdoa-events`, see Events).
- `search.py`: find a selected sound (unit, time span, band) on the other drifters by normalized cross-correlation, with a chance level from unrelated lags (`tdoa-find`, and box selection in the review GUI; see Finding a sound).
- `locate.py`: locate a sound from its delays and the drifters' positions: grid likelihood, least-squares fix with an error ellipse, bearing when too far, and calibration from sounds at known positions (`tdoa-find --locate`, `tdoa-locate calibrate`, the map in the review GUI; see Locating a sound).
- `alignments.py`: hand alignments of events (made in `tdoa-align`, `gui/align.py`) and the report scoring TDOA runs against them.

## Timing
Each file's samples are mapped to GPS time by a linear clock (`tdoa.analysis.timing.FileClock`: time of sample 0 plus the true sample rate). `--clock best` (the default, also in the GUI) uses the most accurate source available for each file:

| method | needs | accuracy |
|---|---|---|
| `pps-audio` | GPS PPS wired into ADC input 2 (`CHANNELS=2`, see docs/setup.md) | 0.6–0.9 µs RMS between edges on drifter2/3 (2026-11-03, held-out edges) |
| `alsa-ts` | `.tim` sidecar from `drifter/recorder.py`, plus PPS records in the `.gps` file | 4–20 µs against the PPS edges on drifter2/3; timestamp jitter 2–10 µs |
| `mtime`, `gpsd`, `name` | metadata only (recordings made with the old arecord loop) | 50 ms – 1 s; on 2026-04-20 the anchors disagreed by 200–480 ms |

`pps-audio` interpolates between the once-a-second edges rather than fitting one line, because the ADC oscillator drifts within a file: on drifter3, recording from 63 s after power-up, a single line was off by up to 30 µs over 4 minutes. The startup transient at the beginning of each session (and any mislabelled edge) is rejected. A channel 2 with nothing wired to it is not taken for PPS: on drifters 1 and 4 (2026-12-17) it picked up a 1 Hz disturbance 0.1–0.35 s after the second (probably the GPS module's NMEA burst) in about half the seconds, which fitted to clocks up to 0.34 s off. A PPS clock must keep 60% of the expected edges with under 20 µs jitter (a wired PPS gives ~1 µs). The `.tim` timestamps run a constant 0.978 ms behind the audio (ADC filter + DMA, the same on both units to 1 µs); `alsa-ts` removes it so units timed by either method agree.

To see how a whole field test was timed, `scripts/fieldtest_timeline.py` lists every file's span, clock method and uncertainty per unit and deployment folder, gaps and overlaps between files, file names whose time is off, the spans of GPX tracks and phone recordings, and when 3+ drifters were on a good clock; `--out timeline.png` also plots it, with each drifter's distance from the first GPX track:
```
uv run python scripts/fieldtest_timeline.py ../data/fieldtest-2026-12-17 --gpx ../data/fieldtest-2026-12-17/garmin-gps-backup.gpx \
    --gpx-label "base (Garmin)" --phone ../data/fieldtest-2026-12-17/phone-recordings --out timeline.png
```

Older recordings only have the metadata anchors, which are far from the ~1 ms needed for TDOA (1 ms is about 1.5 m of range difference). Sample indices in the output are exact, so detections remain valid whatever clock is used.

The Pi has no RTC, so each unit boots with a stale clock (on 2026-04-20, ~22 days slow) until the GPS sets it. Files recorded before then are named with the stale date (e.g. `001-UNIT1-2026-03-29_...`) and have no PPS records; `timing.carried_offsets()` re-times them using the clock error logged in the first PPS record of the unit's next file (`clock_method` ends in `+carried`).
