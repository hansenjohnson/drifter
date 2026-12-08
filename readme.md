# README
Overview of raspberry pi drifter setup

## Summary
This documents the hardware and software used to develop an open-source, low-cost, drifting recorder for passive acoustic monitoring during vessel surveys.

## Project structure
| Folder | What's in it |
|---|---|
| `drifter/` | Runs on each buoy Pi: recording (`deploy.sh`, `recorder.py`), one-time setup and the systemd services (see `drifter/README.md`) |
| `base/` | Runs on the base station Pi: install script, GPS, offline maps, Wi-Fi fallback and its systemd services |
| `radio/` | The wfb-ng radio link, used on both ends: install, monitor mode, transmit/receive and link settings |
| `python/` | The `tdoa` package: live-streaming code shared by the buoys and base station, the base station web app, the laptop GUIs, and call detection / TDOA analysis (see `python/README.md`) |
| `r/` | R utilities for summarizing and analyzing results after a deployment |
| `docs/` | Hardware and software setup (`docs/setup.md`) and other documentation |
| `data/` | Bench test results; field data and maps are kept here too but not tracked |

`push.sh` installs the software on the drifters and `push-base.sh` on the base station; see `docs/setup.md`.

## Fixes / Modifications
- Use stored clock on GPS hat at startup
- Consider adding external GPS antenna
- Switch to headless / no desktop mode to reduce power consumption
- Diagnose dropout issue
- Add external status LED
- Test localization
- Improve real-time comms
  - Wifi connectivity
    - Use `dsnoops` for shared mic capture. This will allow separate, simultaneous processes for recording and streaming
    - Test 20 has a lot of info on streaming with TCP and RTP, but I wasn't able to overcome dropouts with either. Next steps might be using pulseaudio utils.
  - Real-time summaries
    - Noise levels
    - Spectrograms
    - Calls / detector

