# System architecture

The drifter system records underwater sound on several free-floating buoys (drifters), with every sample timed to GPS accuracy, so whale calls can be located from the differences in their arrival times (TDOA). While deployed, each drifter also streams its audio and health live to a base station on the boat over a long-range radio link. After a deployment, the recordings are brought back and analysed on a laptop.

There are three places code runs:

- **Drifters:** a Raspberry Pi in each buoy records audio and streams it.
- **Base station:** a Raspberry Pi on the boat receives every drifter and serves a web app for monitoring and control.
- **Laptop:** desktop GUIs for field tests and for reviewing recordings, plus offline detection and localization.

## Big picture

```mermaid
flowchart LR
    subgraph DRIFTER["Drifter (one per buoy)"]
        direction LR
        ADC["Hydrophone + ADC<br/>ch1 audio, ch2 PPS"]
        GPS["GPS<br/>gpsd + chrony"]
        RECORDER["Recording<br/>deploy.sh → recorder.py"]
        STORE[("USB drive<br/>or SD card")]
        TX["stream_tx<br/>tdoa.drifter.tx"]
        WFBTX["wfb_tx<br/>radio"]
        ADC --> RECORDER
        GPS -. "clock, GPS logs" .-> RECORDER
        RECORDER -- ".wav .tim .gps .log" --> STORE
        RECORDER -- "UDP tap<br/>audio + timestamps" --> TX
        GPS -. "position, lock" .-> TX
        TX -- "audio + status<br/>packets" --> WFBTX
    end

    subgraph BASE["Base station (on the boat)"]
        direction LR
        WFBRX["wfb_rx<br/>one per drifter"]
        WEB["tdoa-base web app<br/>receive, record, monitor"]
        BSTORE[("stream recordings<br/>+ metrics.csv")]
        WFBRX --> WEB --> BSTORE
    end

    subgraph LAPTOP["Laptop"]
        direction LR
        FIELD["Field test GUI<br/>tdoa-fieldtest"]
        ANALYSIS["Analysis<br/>tdoa-detect, review GUI, R"]
    end

    WFBTX -- "one-way radio<br/>(wfb-ng, FEC)" --> WFBRX
    WFBTX -. "radio" .-> FIELD
    WEB -. "settings, restarts<br/>(Wi-Fi + ssh)" .-> RECORDER
    BROWSER["Phone / laptop<br/>browser"] -- "http://drifterbase.local" --> WEB
    STORE == "after recovery" ==> ANALYSIS
```

Solid arrows carry data, dotted arrows carry control or supporting information, and the thick arrow is the recordings carried back by hand.

## Components

### Drifter
Code lives in `drifter/`, `radio/` and `python/src/tdoa/{common,drifter}`. Everything runs as systemd services that start at boot.

- **Time (gpsd, chrony):** the GPS HAT supplies position and a pulse-per-second (PPS) signal, and chrony locks the Pi's clock to the PPS. The PPS is also wired into the ADC's second input, so the audio itself carries an independent GPS time mark every second.
- **Recording (`deploy.sh`, `recorder.py`):** `deploy.sh` mounts the external drive, or falls back to the SD card, and supervises the recorder. `recorder.py` captures audio continuously into gapless 5-minute files. Each file has three companions: `.tim` (kernel capture timestamps), `.gps` (raw GPS log) and `.log` (settings and clock state). Recording starts at boot without waiting for a GPS fix; early files are re-timed in post-processing.
- **Live streaming (`stream_tx`):** reads a copy of the audio from the recorder over a local UDP "tap". It reduces the audio to a lower sample rate and sends short packets, each stamped with the GPS time of its first sample. Every few seconds it also sends a status packet: GPS, clock lock, storage and Pi health. It can mix scheduled synthetic test calls into the stream, never into the recordings.
- **Radio (`wfb_tx`, wfb-ng):** broadcasts the packets with forward error correction, so dropouts of a couple of seconds lose no audio. Each drifter transmits on its own radio port (its unit number).

### Base station
Code lives in `base/`, `radio/` and `python/src/tdoa/{base,receive,common}`.

- **Radio (`wfb_rx`):** one receiver per drifter. Each one repairs dropouts and passes the packets on locally.
- **Web app (`tdoa-base`):** receives every drifter and records its audio, timing and status. It also writes `metrics.csv`, one row per drifter per second (link quality, audio, health and distance). It serves pages to any browser on the boat:
  - a home page: a mini-map, a button for real-time listening, and the status of the base station and every drifter,
  - one drifter's details, live audio, settings and restarts,
  - a map of the base station, the drifters and the sounds located so far. Clicking a sound shows its 95% ellipse, the hyperbola of each pair of drifters and where the drifters were, and links back to its box on the listening page,
  - real-time listening: live scrolling spectrograms of every drifter on one time axis, and the sound of any one of them. The last hour of both is kept in memory: scroll back, click a call to replay it, and return to live with one button. A simulated feed, switched on under System configuration, stands in for drifters that aren't there (clearly marked, never recorded),
  - detected sounds, on the same page: a box drawn around a call on one drifter is listed, searched for on the others and located (the review GUI's search and location, on the last hour's audio). The box can be changed and localized again while its audio is in memory. The list is shared by every browser and kept in `sounds.json`,
  - the base station's Wi-Fi settings.
- **Control:** the radio is one-way, so settings changes go to the drifters over ordinary Wi-Fi and ssh. These cover recorder gain, radio channel, power and error correction, test calls, and restarts.
- **Support:**
  - its own GPS HAT for position and time,
  - offline street and nautical-chart maps,
  - a Wi-Fi hotspot it starts when no known network is in range.

### Laptop
Code lives in `python/src/tdoa/{gui,analysis,receive}` and `r/`.

- **Field test GUI (`tdoa-fieldtest`):** for range and link testing. It receives the drifters directly with the laptop's own radio adapter. It shows live spectrograms, link quality and distance, and can change link settings and schedule test calls. `tdoa-linkreport` summarizes its `metrics.csv` (or the base station's) by distance.
- **Analysis:**
  - `tdoa-detect` finds whale calls in the recovered recordings and times each one to GPS from the PPS channel or the `.tim` timestamps.
  - `tdoa-sim` simulates recordings of a sound from a known position, with real field noise, for developing TDOA localization against a known answer.
  - `tdoa-events` matches detections across drifters into events and estimates each event's TDOAs and closures.
  - `tdoa-align` (GUI) lines up events by hand, as ground truth for the TDOA algorithms; `tdoa-align report` scores a run against it.
  - The review GUI (`tdoa-gui`) shows aligned spectrograms from several drifters next to their positions. A box drawn around a sound on one drifter is searched for on the others (`tdoa-find` from the command line). The search reads audio through an interface that the base station's live streams can also provide.
  - The located sound is drawn on the map: hyperbolas, likelihood shading, and the fix with its error ellipse, or a bearing when the source is too far away (`tdoa.analysis.locate`; `tdoa-find --locate`). `tdoa-locate calibrate` fits the sound speed and clock offsets to test sounds made at known positions.
  - The R scripts summarize deployments.

### Shared code
`tdoa.common` holds what every part needs to agree on:
- the packet formats,
- the real-time sample clock,
- the decimation filter,
- status reporting,
- test calls.

It uses only the Python standard library and numpy, so it runs on the drifters as well as the base station and laptop.

## Data flows

1. **Audio.**
   - Recorded copy: ADC → `recorder.py` → files on the drifter's drive → carried back after recovery → analysis on the laptop.
   - Live copy: tap → `stream_tx` → radio → base station (recorded there as well) or the field test GUI.
2. **Time.** GPS → gpsd → chrony → system clock, which timestamps the audio as it is captured. The PPS edge recorded on audio channel 2 is a second, independent time mark. With timing from either source, recordings from different drifters line up on a common GPS time axis.
3. **Status.** Recorder state, GPS, clock lock and Pi health → status packets every few seconds → base station overview, field test GUI and `metrics.csv`.
4. **Control.** Base station web app or laptop → Wi-Fi + ssh → the drifter's settings file (`deploy.env`), radio settings, test-call schedule and service restarts.
5. **Software.** `push.sh` installs the software on the drifters and `push-base.sh` on the base station, each stamped with the git commit it came from.

## Design principles

- **Recording comes first.** The tap never blocks the recorder, streaming runs at a lower priority, and a failure in streaming or status reporting never affects the recordings.
- **Never wait for the GPS.** Everything is recorded from boot, each packet says how trustworthy its time is, and early files are re-timed later.
- **Keep going when something fails.**
  - A failed drive falls back to the SD card, and recording returns to the drive when it comes back.
  - Radio dropouts are repaired by error correction.
  - Lost Wi-Fi profiles are restored at boot.
  - The base station starts its own hotspot when it can't find a known network.
- **Work offline.** Maps, the web app and all control work on the water with no internet.

More detail: [setup.md](setup.md) (hardware and installation), [drifter/README.md](../drifter/README.md) (drifter components) and [python/README.md](../python/README.md) (streaming, detection and timing).
