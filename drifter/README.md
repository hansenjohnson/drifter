# Drifter software

This folder holds the software that runs on each drifter's Raspberry Pi. The drifter records hydrophone audio with precise GPS timing, and it can also stream the audio live to the base station over a long-range radio link. All of it runs as systemd services (in `systemd/`) that start at boot. Run `push.sh` from the laptop to install everything. Besides this folder it installs the radio scripts from `../radio/` and the live-streaming code from `../python/src/tdoa` (`common/` and `drifter/`); on the Pi they all end up together in `/home/admin/drifter/`.

## Big picture

```mermaid
flowchart LR
    subgraph HW["Hardware"]
        ADC["HiFiBerry ADC<br/>ch1 hydrophone, ch2 PPS"]
        GPS["GPS HAT<br/>NMEA + PPS"]
        RADIO["RTL8812AU radio adapter"]
    end

    subgraph TIME["Time"]
        GPSD["gpsd"]
        CHRONY["chrony<br/>system clock locked to PPS"]
    end

    subgraph REC["Recording · deploy.service"]
        DEPLOY["deploy.sh<br/>chooses storage, supervises"]
        RECORDER["recorder.py<br/>continuous capture"]
    end

    subgraph STREAM["Live streaming"]
        TX["stream_tx<br/>tdoa.drifter.tx · stream.service"]
        WFB["wfb_tx<br/>wfb-tx.service"]
    end

    STORE[("USB drive<br/>or SD card fallback")]
    BASE["Base station"]

    GPS --> GPSD --> CHRONY
    CHRONY -. "clock for timestamps" .-> RECORDER
    GPSD -. "per-file GPS logs" .-> RECORDER
    ADC --> RECORDER
    DEPLOY -- "starts / restarts" --> RECORDER
    RECORDER -- ".wav .tim .gps .log" --> STORE
    RECORDER -- "UDP tap :5700<br/>raw audio + timestamps" --> TX
    RECORDER -. "state file in /dev/shm" .-> TX
    GPSD -. "position, fix" .-> TX
    TX -- "UDP :5600<br/>audio + status packets" --> WFB
    WFB --> RADIO -- "one-way broadcast" --> BASE
    BASE -. "settings & restarts<br/>over Wi-Fi/ssh" .-> DEPLOY
```

## Components

### Time: gpsd and chrony
The GPS HAT supplies position and a pulse-per-second (PPS) signal. gpsd reads them, and chrony locks the Pi's clock to the PPS. The Pi has no real-time clock, so it boots with the wrong time and chrony corrects it once the GPS has a fix. Recording doesn't wait for that: early files are re-timed in post-processing. `provision.sh` sets up gpsd, chrony and the audio and GPS drivers once on each new Pi.

### Recording: `deploy.sh` and `recorder.py`
- **`deploy.sh`** (started by `deploy.service`) prepares each run. It:
  - mounts the external drive, or falls back to the SD card if it can't,
  - creates a new `dep_NN` folder,
  - sets the preamp gain,
  - starts the recorder.

  If the drive fails during a recording, it starts over and remounts. While on the SD card, it moves back to the drive when the drive returns. Per-drifter overrides of its settings are kept in `deploy.env`.
- **`recorder.py`** captures audio continuously and splits it into gapless 5-minute files. Each audio file comes with three companion files:
  - `.tim`: kernel timestamps for the audio, from which the exact GPS time of every sample is computed later,
  - `.gps`: the raw GPS log,
  - `.log`: settings and clock status.

  The recorder also copies every chunk of audio to a local UDP "tap" for live streaming. It never waits on that copy, so streaming can't hold up recording.

### Live streaming: `stream_tx`
`tdoa.drifter.tx` (started by `stream.service`) listens on the tap. It reduces the hydrophone channel to a lower sample rate and sends short packets, each stamped with the GPS time of its first sample. That timestamp lets the base station line up packets from several drifters for localization. Every few seconds it also sends a status packet: GPS fix, clock lock, recording state, disk space and Pi health. When a test-call schedule is set, it can mix synthetic whale calls into the stream (never into the recordings) to test the whole chain.

### Radio link: wfb-ng
`radio/wfb-tx.sh` (started by `wfb-tx.service`) puts the radio adapter into monitor mode and runs `wfb_tx`. `wfb_tx` takes stream_tx's packets and broadcasts them with forward error correction, so short dropouts don't lose audio. Each drifter uses its unit number as its radio port, so the base station can tell the drifters apart. The link is one-way: settings changes and restarts reach the drifter over ordinary Wi-Fi and ssh instead. `radio/wfb-radio.sh` and `radio/wfb-power.sh` adjust the channel, power and error correction.

### Status light
`tdoa.drifter.led` (started by `led.service`) flashes an RGB LED to show the drifter's state. It reads the recorder's state file and chrony itself, so it works without streaming, and judges the recording the same way the base station does.

| Light | Meaning |
|---|---|
| Green, 1 flash every ~5 s | Recording to the drive, clock locked to PPS |
| Blue, 1 flash every ~5 s | Recording to the drive, clock not locked to PPS |
| Yellow, 2 flashes every ~5 s | Recording to the SD card, or a problem with the drive |
| Red, about twice a second | Not recording (also for a few seconds at boot) |
| Dark or steady | No power, or the Pi or the service has hung |

Colours are only ever fully on or off, and flashes come at random intervals, to keep the light out of the recordings and out of TDOA. `python3 -m tdoa.drifter.led --status` prints what it should show and why; `--test` drives the LED by hand. See [docs/setup.md](../docs/setup.md) for wiring and testing.

### Setup and housekeeping
| File | Role |
|---|---|
| `provision.sh` | One-time system setup: drivers, packages, gpsd, chrony (and the radio, through `install-wfb.sh`) |
| `radio/install-wfb.sh`, `radio/wfb-setup.sh` | Install the radio driver and wfb-ng; put the adapter into monitor mode |
| `net-backup.sh` | Backs up the Wi-Fi profiles and restores them at boot if a power cut wiped them |
| `systemd/*.service` | systemd units for the pieces above |
| `../base/` | Base station setup (the receiving end); not run on the drifters |

## How data flows, in short
1. **Audio:** ADC → `recorder.py` → files on the drive, and a copy over the tap → `stream_tx` → `wfb_tx` → radio → base station.
2. **Time:** GPS → gpsd → chrony → the system clock, which stamps the audio. The PPS is also recorded on audio channel 2 as an independent time mark.
3. **Status:** recorder state, GPS, clock and Pi health → `stream_tx` status packets → base station.
4. **Control:** base station → Wi-Fi/ssh → `deploy.env` and service restarts on the drifter.

Recording always comes first. Streaming and status reporting are best-effort and can fail without affecting the recordings.
