# Drifter Setup
Simple instructions for hardware and software setup of drifter

## Electronics parts list

- Raspberry Pi 3B+ with 64 GB micro SD card
- HiFiBerry ADC XLR (https://www.hifiberry.com/shop/boards/studio-adc/)
- Adafruit Ultimate GPS hat with clock battery (https://www.adafruit.com/product/2324)
- GPIO stacking header pins (https://www.adafruit.com/product/2223)
- HIT-96-MIN hydrophone with 30' cable, XLR connector, preamp and flying leads (https://www.hightechincusa.com/products/hydrophones/hti96min.html)
- SPOT Trace satellite tracker (https://www.findmespot.com/en-us/products-services/spot-trace)
- USB hard drive (https://www.sandisk.com/products/usb-flash-drives/sandisk-ultra-fit-usb-3-1)
- USB power bank (https://www.bestbuy.com/product/anker-power-bank-20000mah-20w-1-port-black/JJ8586VX3Q)
- USB A to micro USB cable
- 9v battery

## Electronics setup

1. Place extended "stacky-type" GPIO header on Pi
2. Plug in GPS hat (with standoffs) and solder GPIO pins
3. Install clock battery (CR1220 in the GPS hat). This keeps the GPS almanac so it gets a fix in seconds rather than up to an hour; it does not set the Pi's clock, which boots with a stale time until the GPS sets it.
4. Plug in audio board with standoffs
5. Build spar buoy and electronics enclosure (instructions pending)
6. Run hydrophone cable and connect to audio board (input 1 / left channel)
7. Optional but recommended for localization: wire PPS into audio input 2 (see below)

### PPS into the audio (input 2)
Recording the GPS pulse-per-second alongside the hydrophone gives a GPS time mark every second inside the audio itself, accurate to a fraction of a sample (~20 µs) and immune to software latency. Both inputs share the ADC's filters, so the PPS edge times the hydrophone samples directly.

- First confirm the audio board's second input is free and can take an unbalanced line-level signal (check the HiFiBerry documentation for the exact board in use).
- Tap the PPS signal from the GPS hat (the net wired to GPIO4; 3.3 V, ~100 ms pulse once per second) and feed it to input 2 through a resistive divider: 10 kΩ in series, 100 Ω to ground (≈33 mV peak). Ground to the input's signal ground.
- Set `CHANNELS="2"` and `PPS_GAIN="0"` in `deploy.sh`. Adjust the divider or `PPS_GAIN` so the pulse edge is clearly visible in channel 2 without clipping; anywhere from about -50 to -30 dBFS works, and lower levels mean less crosstalk.
- Note that `ADC_GAIN` and `PPS_GAIN` are mixer steps, not dB: the PCM1863 preamp gain is -12 dB + 0.5 dB × value (range 0–104, i.e. -12 to +40 dB). So `ADC_GAIN="48"` is +12 dB, `PPS_GAIN="0"` is -12 dB (the minimum), and 24 is 0 dB. Check with `amixer -D sysdefault cget name='ADC Capture Volume'` (`dBscale-min=-12.00dB,step=0.50dB`).
- Bench test for crosstalk: record with the hydrophone gain at its deployment setting and look for a 1 Hz click in channel 1. If present, lower the PPS level or add a small capacitor across the 100 Ω resistor to soften the edge.

## Float parts list

- 5' of 1" schedule 80 PVC pipe
- 2 x 45 degree 1" schedule 80 PVC pipe connectors
- 1 x 1" schedule 80 PVC pipe cap
- 1 x 4" to 2" schedule 40 PVC reducer
- 1 x 2" to 1" schedule 40 PVC bushing
- 1 x 2" to 3/4 NPT threaded schedule 40 PVC bushing
- 1 x 3/4 NPT cable gland with strain relief
- 1 x 3/4 NPT cable gland
- 1 x 1170 Pelican Case 
- 2 x mounting brackets
- 2 x lobster trap weights
- 1 x 7x16" lobster trap foam float
- 2 x 63mm hose clamps
- 1 x 51mm hose clamp
- 6 x 12 sheet of 3/16" thick HDPE plastic board (for mounting electronics)
- 8 x 1/4" #8 stainless screws and washers
- 4 x 2.5" 10-32 stainless bolts, lock nuts and fender washers
- 2' of 1/16" stainless wire
- 2' of velcro straps
- 3M 4000 UV caulking
- PVC primer and heavy-duty glue
- high-vis paint and reflective tape

## Float setup

Instructions coming soon!

## Tools

- soldering iron
- hand drill
- drill bits
- hole saw
- hack saw
- adjustable wrench
- rasp/file

## Software setup

1. Download Raspberry Pi disk image and install onto microSD card 
    - Use Raspberry Pi OS Lite (64-bit) (A port of Debian Trixie with no desktop environment)
    - Set username to `admin` and password to `Research1!` 
    - Set pi name to correspond to drifter number (`drifter2`). The unit ID in the data file names comes from this name with the leading `drifter` dropped (`drifter2` → `UNIT2`, `drifter-north` → `UNITnorth`); to override it, set `UNIT_ID` in `deploy.sh`
    - Set time zone to UTC
    - Allow SSH (wtih password) and add wifi network info

2. Install the microSD in the pie and connect to power to boot. Format external hard drive to exfat.

3. SSH into the pie by typing "ssh admin@drifter2.local" and typing the password

**Steps 4–11 are automated.** From the laptop, install your SSH key once (`ssh-copy-id admin@drifter2.local`), then run `./push.sh --provision drifter2`. This runs [src/provision.sh](src/provision.sh) on the Pi (boot config, serial console, packages, gpsd and chrony configs), reboots if the drivers changed, and installs the recording software and service. Run `sudo /home/admin/drifter/provision.sh` on the Pi after the reboot to see the hardware checks. It is safe to re-run at any time. The steps below document what it does, for reference or manual setup.

4. Configure device drivers by updating `/boot/firmware/config.txt`

Open the file with `sudo nano /boot/firmware/config.txt`

- Deactivate native sound cards:
    - Comment out line `dtparam=audio=on`
    - Change this line `dtoverlay=vc4-kms-v3d` to `dtoverlay=vc4-kms-v3d,noaudio`
    - More instructions here: https://www.hifiberry.com/docs/software/configuring-linux-3-18-x/

- Add new devices (add the following at the bottom)
  - More instructions here: https://austinsnerdythings.com/2021/04/19/microsecond-accurate-ntp-with-a-raspberry-pi-and-pps-gps/
  - Note that GPIO pin used here is 4 (not 18 as is said in the online tutorial)

```
# Activate HifiBerry Hat
dtoverlay=hifiberry-adc

# Activate PPS input
dtoverlay=pps-gpio,gpiopin=4
init_uart_baud=9600
enable_uart=1
```
 
 - Reboot 

The full config file is here:
```
# For more options and information see
# http://rptl.io/configtxt
# Some settings may impact device functionality. See link above for details

# Uncomment some or all of these to enable the optional hardware interfaces
#dtparam=i2c_arm=on
#dtparam=i2s=on
#dtparam=spi=on

# Enable audio (loads snd_bcm2835)
# dtparam=audio=on

# Additional overlays and parameters are documented
# /boot/firmware/overlays/README

# Automatically load overlays for detected cameras
camera_auto_detect=1

# Automatically load overlays for detected DSI displays
display_auto_detect=1

# Automatically load initramfs files, if found
auto_initramfs=1

# Enable DRM VC4 V3D driver
dtoverlay=vc4-kms-v3d,noaudio
max_framebuffers=2

# Don't have the firmware create an initial video= setting in cmdline.txt.
# Use the kernel's default instead.
disable_fw_kms_setup=1

# Run in 64-bit mode
arm_64bit=1

# Disable compensation for displays with overscan
disable_overscan=1

# Run as fast as firmware / board allows
arm_boost=1

[cm4]
# Enable host mode on the 2711 built-in XHCI USB controller.
# This line should be removed if the legacy DWC2 controller is required
# (e.g. for USB device mode) or if USB support is not required.
otg_mode=1

[cm5]
dtoverlay=dwc2,dr_mode=host

[all]

# Activate HifiBerry Hat
dtoverlay=hifiberry-adc

# Activate PPS input
dtoverlay=pps-gpio,gpiopin=4
init_uart_baud=9600
enable_uart=1
```

5. Test new sound card setup by reconnecting and entering the following: `arecord -l`. It should list the following:
```
hj@rpi3:~ $ arecord -l
**** List of CAPTURE Hardware Devices ****
card 0: sndrpihifiberry [snd_rpi_hifiberry_adc], device 0: HiFiBerry ADC HiFi pcm1863-aif-0 [HiFiBerry ADC HiFi pcm1863-aif-0]
  Subdevices: 1/1
  Subdevice #0: subdevice #0
```

6. Configure GPS hat


Do this programmatically as follows:
```
sudo raspi-config nonint do_serial_cons 1
sudo reboot
```

Or do this using the GUI by following the instructions here: https://learn.adafruit.com/adafruit-ultimate-gps-hat-for-raspberry-pi/pi-setup
  Enter this line to configure the input device: `stty -F /dev/serial0 raw 9600 cs8 clocal -cstopb`
  Print serial traffic with: `cat /dev/serial0`

7. Download required software packages

```
sudo apt-get update
sudo apt-get install gpsd gpsd-clients pps-tools chrony exfat-fuse exfatprogs python3-alsaaudio
```

`recorder.py` needs python3-alsaaudio 0.10 or later (for timestamps). Check with:
```
python3 -c "import alsaaudio; print(alsaaudio.PCM.htimestamp)"
```

8. Set up GPSD config

Open this file with `sudo nano /etc/default/gpsd`

Update to match:
```
# Devices gpsd should collect to at boot time.
# They need to be read/writeable, either by user gpsd or the group dialout.
DEVICES="/dev/ttyS0 /dev/pps0"

# Start the gpsd daemon automatically at boot time
START_DAEMON="true"

# Other options you want to pass to gpsd
GPSD_OPTIONS="-n"

# Automatically hot add/remove USB GPS devices via gpsdctl
USBAUTO="true"
```

Test with this with `cgps` or `gpsmon /dev/serial0`

If this doesn't work, might need to stop gpsd and then start it again
```
sudo systemctl stop gpsd
sudo systemctl stop gpsd.socket
sudo gpsd /dev/serial0
cgps
```

9. Set up CHRONY config

Open this file with `sudo nano /etc/chrony/chrony.conf`

Update to match:
```
# Welcome to the chrony configuration file. See chrony.conf(5) for more
# information about usable directives.

# Include configuration files found in /etc/chrony/conf.d.
confdir /etc/chrony/conf.d

# Use Debian vendor zone.
pool 2.debian.pool.ntp.org iburst

# Use time sources from DHCP.
sourcedir /run/chrony-dhcp

# Use NTP sources found in /etc/chrony/sources.d.
sourcedir /etc/chrony/sources.d

# This directive specify the location of the file containing ID/key pairs for
# NTP authentication.
keyfile /etc/chrony/chrony.keys

# This directive specify the file into which chronyd will store the rate
# information.
driftfile /var/lib/chrony/chrony.drift

# Save NTS keys and cookies.
ntsdumpdir /var/lib/chrony

# Uncomment the following line to turn logging on.
#log tracking measurements statistics

# Log files location.
logdir /var/log/chrony

# Stop bad estimates upsetting machine clock.
maxupdateskew 100.0

# This directive enables kernel synchronisation (every 11 minutes) of the
# real-time clock. Note that it can't be used along with the 'rtcfile' directive.
rtcsync

# Step the system clock instead of slewing it if the adjustment is larger than
# one second, but only in the first three clock updates.
makestep 1 3

# Get TAI-UTC offset and leap seconds from the system tz database.
# This directive must be commented out when using time sources serving
# leap-smeared time.
leapsectz right/UTC

# Add NMEA and PPS sources from GPS hat
refclock SHM 0 refid NMEA offset 0.29 delay 0.2 noselect
refclock PPS /dev/pps0 refid PPS lock NMEA prefer
```

NMEA sentences arrive ~0.29 s after the second they describe (measured from the gpsd `TOFF` records in the .gps files), so NMEA is only used to number the PPS pulses (`noselect`) and PPS alone disciplines the clock. With the old `offset 0.200`, NMEA and PPS disagreed by ~90 ms and chrony rejected both (`#x`), so the clock never synchronised.

A synchronised Pi shows `#*` next to PPS (NMEA shows `#?` or `#-`), and `chronyc tracking` reports `Leap status : Normal` with a system time offset of a few microseconds. Allow a few minutes after the first GPS fix.

Test that chrony is using pps signal as a time source
`chronyc sources`
```
hj@rpi3:~ $ chronyc sources
MS Name/IP address         Stratum Poll Reach LastRx Last sample               
===============================================================================
#x NMEA                          0   4   377     9   +179ms[ +179ms] +/- 3149us
#* PPS                           0   4   377    11    +58ns[  +74ns] +/-  147ns
^- 23.168.24.210                 2   6   377    12  +3450us[+3450us] +/-   42ms
^- sushi.ruselabs.com            2   6   377    12  +1601us[+1601us] +/-   48ms
^- 23.155.40.38                  1   6   377    15  -1566us[-1566us] +/-   28ms
^- 104-167-215-195.ipv4.ber>     2   6   377    14  +4389us[+4389us] +/-   50ms
^- 155.248.196.28                2   6   377    11   +558us[ +558us] +/-   65ms
```

10. Upload recording software

Make a drifter folder (on pi)
`mkdir /home/admin/drifter/`

Send deploy script to rpi (on laptop)
`rsync -rtv ~/Projects/drifter/src/deploy.sh ~/Projects/drifter/src/recorder.py admin@drifter2.local:/home/admin/drifter/`

Make executable (on pi)
`sudo chmod +x deploy.sh recorder.py`

Test as follows
`sudo bash deploy.sh`

11. Configure recording to start on boot

Create service file
`sudo nano /etc/systemd/system/deploy.service`

Add the following:
```
[Unit]
Description=Drifter Deployment Startup Script
After=gpsd.service chrony.service

[Service]
ExecStart=/home/admin/drifter/deploy.sh
WorkingDirectory=/home/admin/drifter/
Restart=always
# wait between restarts, so a failing start doesn't create a new dep_NN folder every few seconds
RestartSec=30
User=admin

[Install]
WantedBy=multi-user.target
```

Enable this script as follows (run this after every modification):
`sudo systemctl enable deploy.service`

Test
- Start recording using this job: `sudo systemctl start deploy.service`
- Reboot the Pi and confirm recording starts automatically

Power cuts: the buoys are switched off by pulling power, and a cut just after a file is rewritten can leave it empty. This once wiped drifter3's Wi-Fi profile, so it booted fine but never joined the network (to get in without Wi-Fi: a USB Ethernet cable to the laptop, `ping -6 -c2 ff02::1%IFACE` to find the Pi's `fe80::` address, then `ssh -6 admin@fe80::...%IFACE`). `push.sh` installs [src/net-backup.sh](src/net-backup.sh) and `net-backup.service`: each push backs up the network profiles to `/var/lib/drifter-net-backup` (root only), and each boot restores any that were wiped, before NetworkManager starts. After adding a Wi-Fi network by hand, run `sudo /home/admin/drifter/net-backup.sh` (or push) to back it up; `--status` shows what is backed up.

12. Live streaming (optional)

`push.sh` installs `stream.service`, which sends live audio and status (see `python/README.md`, "Live streaming"). It is not enabled by default. To stream to a laptop on the same network:
```
echo "STREAM_DEST=<laptop IP>:5600" > /home/admin/drifter/stream.env
sudo systemctl start stream     # 'enable' to stream from boot; 'stop' to stop
```
and on the laptop run `uv run tdoa-stream-rx` in `python/`.

13. wfb-ng radio link (optional; Alfa AWUS036ACH / RTL8812AU)

The buoys broadcast their live stream to the boat with [wfb-ng](https://github.com/svpcom/wfb-ng): no association, forward error correction, one radio port per buoy (its unit number). `src/install-wfb.sh` installs the patched RTL8812AU driver wfb-ng needs (via DKMS, so kernel updates rebuild it), turns off the driver's USB 3 mode switch (the adapter drops off the bus when it tries it) and blocks the in-tree `rtw88_8812au` driver, builds wfb-ng, and writes the radio settings to `/etc/default/drifter-wfb` (channel 165 = 5825 MHz, power index 20 of 63; keep the power within FCC limits in the field).

- Keys (once, on the laptop): `wfb_keygen` writes `drone.key` and `gs.key`; keep both in `~/.config/drifter/wfb/` (not in the repo). Run it without arguments: with an argument it derives the keys from that text as a password.
- Buoy: plug in the adapter, then `./push.sh --provision --wfb drifter3` (about 12 minutes on a Pi 3B+). push.sh copies `drone.key` to `/etc/drifter-wfb/` and, on units with the radio installed, enables `wfb-tx.service` and `stream.service`, so the buoy transmits from boot.
- Laptop: `sudo src/install-wfb.sh --boat` (also puts the adapter into monitor mode whenever it is plugged in, and lets `wfb_rx` run without root). Then `src/wfb-rx.sh` (radio ports 1-4) and, in another terminal, `cd python && uv run tdoa-stream-rx`.
- Link settings: `src/wfb-radio.sh` shows them (`--hosts drifter2,drifter3` for the buoys) and changes them at once and from the next boot (`src/wfb-power.sh 30 ...` is shorthand for `--power 30`):
  - `--channel N`: 2.4 GHz `1`-`11`, or 5 GHz `36`-`48` / `149`-`165` (no radar-detection channels; default 165). Both ends must match: change the buoys first (`--hosts`, over ssh; the radio link is one-way), then the laptop with `sudo src/wfb-radio.sh --channel N`. The field test GUI's Channel control does both, and its "Survey channels…" shows how busy each channel is at the laptop (or `sudo python3 python/src/tdoa/stream/survey.py`): the airtime of the Wi-Fi frames it decodes there (a lower bound: Bluetooth and other non-Wi-Fi signals aren't seen), with the buoys' own frames apart. On 2.4 GHz keep clear of the channel of the Wi-Fi or hotspot you ssh over. The same power index need not give the same output power on both bands, so compare RSSI rather than settings.
  - `--power N`: the driver's raw power index 1-63 (63 = max, roughly 0.5 dB per step, not calibrated in dBm, so compare RSSI at the receiver), or `default` for the driver's own calibrated per-channel power. `sudo src/wfb-radio.sh --power N` sets the laptop's, though only the buoys' power matters (the laptop only receives).
  - `--profile robust|balanced|fast`: how much the link trades latency for riding through dropouts (a wave crest or the buoy rolling blocking the path). wfb-ng sends each block of k packets as n, so up to n-k can be lost and rebuilt, and the cost is latency. `robust` (the default): blocks of 100 sent as 200 (~4 s of audio in stream_tx's 40 ms packets), MCS 0 (the most robust modulation), STBC (both antennas) and LDPC (stronger radio coding), recovery packets 20 ms apart. wfb_tx sends a block's recovery packets right after its data, so they must be spread over about half the block, or a dropout that hits them plus a little data loses the block. Measured on drifter3: robust lost no audio in dropouts up to 2 s (0-0.9 s at 2.5-3 s), where `fast` lost all of them; latency is ~0.15 s median but up to ~2 s once per block (wfb_tx holds new audio while it paces out recovery packets), up to ~4 s while repairing. `balanced`: 50/100 (~1 s dropouts). `fast`: 8/12 (~0.1 s), MCS 1, wfb-ng's low-latency defaults. Or `--fec K/N` (N < 256), `--mcs`, `--stbc`, `--ldpc`, `--fec-delay`.
  - The boat side waits for repairs: `wfb_rx` up to `WFB_RX_BLOCK_TIMEOUT_MS` (6000 in `/etc/default/drifter-wfb`) and `tdoa-stream-rx` up to 6 s (`--latency`).
- Bench test, 2026-11-04, drifter3 to the laptop across a room at power index 20: 0% loss after FEC (about 1% of radio frames lost and recovered), RSSI -33 dBm, SNR 29 dB.

14. 900 MHz radio link (optional, to evaluate against wfb-ng; RFD900x modems, SiK firmware)

A pair of RFD900x modems carries a second, slower copy of a buoy's stream on 902-928 MHz, alongside wfb-ng, so the two links can be compared second by second over the same water. The modems are a transparent serial pipe: a bridge on each end (`python/src/tdoa/stream/rfd.py`) frames stream_tx's UDP packets for it. On the buoy, stream_tx sends the 900 MHz bridge its own stream: 4410 Hz (audio up to ~2 kHz), 5-bit ADPCM (IMA ADPCM with one more bit; each packet decodable on its own, no delay, so timestamps are exact as with PCM; `python/src/tdoa/stream/adpcm.py`) in 160 ms packets of three radio frames: ~3.6 kB/s on the serial line with headers, against ~11 kB/s uncompressed. That fits the 64 kbit/s air rate (measured limit ~5.0 kB/s), the slowest that carries audio and the longest range. Measured over the link (2026-11-17, below), the coding noise sits 40 dB below an upcall, 38 dB below a faint one, 24 dB below a 1 kHz tone or a 100-2000 Hz chirp, 22 dB below a 2 kHz tone and only 11 dB below a 20 ms gunshot (the step size can't follow a sudden onset); 4-bit ADPCM (`adpcm`, 80 ms packets of one frame, ~3.3 kB/s) is 5-7 dB worse. The recordings on the buoy are untouched; this only affects the live copy. Each modem reports its link (signal and noise at both ends, receive errors, how full its buffer is) once a second, and the bridge reads that.

- Hardware: each modem connects over its USB FTDI cable (the buoy's to a Pi USB port; the Pi's serial port is the GPS's). It draws ~1 A at +30 dBm. On the buoy, power it from the 5 V supply on header pin 4 (Vcc) and GND rather than through the cable, so a transmit burst can't brown out the Pi: see the power jumper in the RFD900x datasheet (pins 4-6). The pin numbers above are the RFD900x's: the modem bench-tested here is an RFD900UX2 (`ATI`), whose hardware manual lists +5 V on pin 19, so check your model's manual before wiring. Data lines are 3.3 V, which the FTDI cable matches. Antennas: 30 dBm at most with the supplied 3 dBi antennas (FCC 15.247), and keep the 900 MHz antenna as far from the Wi-Fi adapter's as the buoy allows.
- Modem settings (once per modem, before first use; factory serial speed is 57600): `cd python && uv run tdoa-rfd set --preset drifter --local --baud 57600 --device /dev/ttyUSB0` on the laptop for each modem in turn (or both at once over the radio, without `--local`, once they link). The preset sets serial 230400 baud (S1=230), air rate 64 kbit/s (S2=64; SiK 3.57 on the RFD900UX2 accepts only 12, 64, 125 and 224; uncompressed audio needs 224), MAVLink mode so the modems report their link (S6=2), RTS/CTS flow control (S13=1) and RSSI in dBm (S27=1). `tdoa-rfd show [--remote]` prints the version (`ATI`: a `-US` modem is region-locked), all settings (`ATI5`) and a signal report (`ATI7`). Transmit power is S4 (`--txpower`, dBm). NETID (S3), air rate and frequencies must match on both.
- Buoy: plug in the modem, then `./push.sh --rfd drifter3`. It runs `install-rfd.sh` (a udev rule naming the modem `/dev/rfd900`, keeping ModemManager and gpsd's USB hotplug off it; gpsd's hotplug is turned off altogether, since the GPS is on the serial port), adds `STREAM_ARGS=--dest 127.0.0.1:5610@4410,adpcm5,160ms` to `stream.env` (push.sh moves the older uncompressed `@4410` and 4-bit `@4410,adpcm,80ms` to this), and enables `rfd.service` (the bridge, from UDP 5610 to the modem; its numbers go into the status packets). To change the modem's settings on the buoy itself: `sudo systemctl stop rfd`, then `PYTHONPATH=/home/admin/drifter/py python3 -m tdoa.stream.rfd show`.
- Laptop: `sudo src/install-rfd.sh --boat` (same udev rule; adds you to `dialout`: log in again), then `cd python && uv run --extra gui tdoa-fieldtest --rfd /dev/rfd900` (section "Live streaming" in python/README.md). That runs Wi-Fi and 900 MHz together: a spectrogram each, side by side, a panel comparing them over the last minute, and a checkbox beside "Start link" to turn either off (`--no-wfb` for 900 MHz alone). Record saves both. Without the GUI: `uv run tdoa-rfd bridge --forward 127.0.0.1:5610` and `uv run tdoa-stream-rx --port 5610`.
- If the bridge reports no RADIO_STATUS (no signal readings in the GUI), the modems aren't in MAVLink mode (S6) or the firmware doesn't report: `--framing raw` on both bridges (`RFD_ARGS=--framing raw` in `/home/admin/drifter/rfd.env` on the buoy) still carries the stream, with only the bridge's own counters.
- Bench-tested with one modem on the laptop (2026-11-08, RFD900UX2-US, SiK 3.57): AT commands, the preset, the bridge at 230400 baud with RTS/CTS, RADIO_STATUS (it arrives even with no peer, showing 152 for no signal) and the field test GUI's settings controls. With no peer the modem took about 10 kB/s, close to the ~10 kB/s of the 4410 Hz stream, so watch this on a real link.
- Bench-tested as a pair (2026-11-09, drifter3 with Wi-Fi streaming off, air rate 224, 20 dBm, modems close together at -49 dBm): the stream carried 4410 Hz audio with 0.2% packet loss and 200-385 ms latency, and the GUI showed the link and read both modems' settings. SiK 3.57 writes RADIO_STATUS into the bytes going to the host, usually in the middle of a data frame; the bridge's parser removes it and recovers the frame (`MavParser._unsplice`). Buoy adapters may be CH9102 (`1a86:55d4`, `/dev/ttyACM0`) rather than FTDI; `install-rfd.sh` accepts both.
- Load limit (2026-11-09, same setup): at 4410 Hz the modem's buffer filled and it discarded bytes whenever test calls were playing: 0.1% packet loss with no calls, 10% with a 0.5 s tone every second, 39% with a continuous 1 s upcall, 55% with the same upcall at -40 dBFS. The cause is `0xFD`/`0xFE` bytes in the audio, the values that start MAVLink frames: with fixed-size test packets at the 4410 Hz data rate (2026-11-09), random bytes with none or 0.8% of them lost at most 0.2%, 10% of them lost 74-84%, an upcall at -40 dBFS (8.2%) lost 89%, and the same upcall with every byte XORed with 0x55 (0.17%) lost 0.2%. Those packets got through at only 7.4-9 kB/s, against 10.7 kB/s for the rest. The bridge now XORs each fragment with a mask that leaves none of those bytes (`mask_fragment`; both ends must run the same version): the same patterns then lost at most 0.2%, and real 4410 Hz audio with the continuous upcall, the quiet upcall or a continuous tone lost at most 0.04% with the buffer about 88% free. At 2205 Hz loss was at most 0.2% in all three (no calls, tone, upcall). The bridge now slows down when the modem reports a low buffer and drops whole datagrams (`Pacer`, `--no-pace` to turn it off; put it in `RFD_ARGS` in `rfd.env` on the buoy): at 4410 Hz with the upcall that gave 22% loss with almost no corrupted frames, instead of 39%.
- Air rate 125 without compression (2026-11-17, drifter3 to the laptop, -49 dBm, 30 dBm, test tone every second): 23% packet loss and 1.4 s median latency. The link itself was clean (no missing frames); the buoy's bridge dropped ~350 datagrams a minute because the modem only took ~8.4-10.5 kB/s against the stream's ~11 kB/s. The buoy's modem was at 82 C at 30 dBm.
- ADPCM at air rate 64 (2026-11-17, same setup, buoy 20 dBm, laptop 30 dBm, test tone every second, Wi-Fi streaming on): over 5 minutes, 0 of 3730 packets lost, none late, latency 214 ms median (192-244 ms p10-p90, 495 ms max), the buoy's queue empty and its modem buffer 93-96% free (the bridge never had to slow down). The test tone came through at 600.0 Hz at its level, 69 dB above the background. The buoy's modem cooled to 69 C at 20 dBm. stream_tx uses ~19% of one Pi 3 core with ADPCM (~9% before).
- Capacity at air rate 64 (2026-11-17, same setup, test datagrams into the buoy's bridge for 30 s per rate): up to 5.0 kB/s on the serial line everything arrived (one-frame datagrams: 0% lost; two-frame: 0-0.4%), 20-80 ms above the lightest load. At 5.5 kB/s the modem's buffer filled (~30% free), the bridge slowed and latency rose to ~1 s; at 6 and 7 kB/s 10-27% was lost, ~5.4 kB/s at most getting through. So 8-bit audio (mu-law, ~5.7 kB/s at 4410 Hz) needs air rate 125.
- 5-bit ADPCM, 160 ms packets at air rate 64 (2026-11-17, same setup, 8 min): stream_tx also sent the same 4410 Hz audio uncompressed to the laptop over the LAN, and the 900 MHz audio was compared with it sample by sample, with test calls of each kind in turn. Signal to coding noise, over the air (4-bit ADPCM on the same audio, offline, in brackets): upcall at -20 dBFS 40.0 dB (33.7), upcall at -50 dBFS 38.0 (33.0), 1 kHz tone 24.2 (17.6), 2 kHz tone 21.6 (15.3), 100-2000 Hz chirp 23.8 (17.7), gunshot 11.3 (5.8). Without test calls the decoded audio was bit-identical to coding the reference offline. 10 of 2930 packets lost (0.34%, about one a minute, each a three-frame packet the laptop's bridge got incomplete), latency 285 ms median (591 ms max), the buoy's modem buffer 86-98% free. stream_tx uses ~25% of one Pi 3 core.
- Not yet tested: range over water (the audio settings are in `STREAM_ARGS` on the buoy). RTS/CTS flow control through a CH9102 hasn't been exercised either, since the stream never filled the modem's buffer.
