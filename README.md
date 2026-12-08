# README
Overview of raspberry pi drifter setup

## Summary
This documents the hardware and software used to develop an open-source, low-cost, drifting recorder for passive acoustic monitoring during vessel surveys.

## System overview
Up to four drifters record underwater sound and stream it live to a base station on the boat. Anyone on the boat can then check on the drifters from a phone or laptop.

![Up to four drifters around a boat broadcast to the base station on board; a phone or laptop on the boat connects to the base station over Wi-Fi](docs/img/system-overview.svg)

- **Drifter to base station:** each drifter records to its own drive and also broadcasts its live audio and status to the base station. The broadcast uses [wfb-ng](https://github.com/svpcom/wfb-ng): it is one-way, needs no pairing, and corrects errors so short dropouts lose no audio. The base station receives 1–4 drifters, each on its own radio port (its unit number).
- **User to base station:** a phone or laptop joins the boat's Wi-Fi, or the base station's own `drifterbase` hotspot when no known network is in range, and opens `http://drifterbase.local`. There it can see every drifter's status, listen live, follow the drifters on a map, and change their settings.

For the full picture, see [docs/architecture.md](docs/architecture.md).

## Project structure
| Folder | What's in it |
|---|---|
| `drifter/` | Runs on each buoy Pi: recording (`deploy.sh`, `recorder.py`), one-time setup and the systemd services (see `drifter/README.md`) |
| `base/` | Runs on the base station Pi: install script, GPS, offline maps, Wi-Fi fallback and its systemd services |
| `radio/` | The wfb-ng radio link, used on both ends: install, monitor mode, transmit/receive and link settings |
| `python/` | The `tdoa` package: live-streaming code shared by the buoys and base station, the base station web app, the laptop GUIs, and call detection / TDOA analysis (see `python/README.md`) |
| `r/` | R utilities for summarizing and analyzing results after a deployment |
| `docs/` | System architecture (`docs/architecture.md`), hardware and software setup (`docs/setup.md`) |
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

