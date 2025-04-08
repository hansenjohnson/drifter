# README
Overview of raspberry pi drifter setup

## To Do

- Add github tracking
- Fix bug with log file overwriting
- Write to external
- Address noise issues
  - Secure floatation on buoy
  - Add dampening to cable (maybe weight and flotation?)

## Hardware

- Raspberry Pi 3
- HiFiBerry DAC2 ADC Pro
- Aquarian Audio H2dM hydrophone (9m w/ 3.5mm connector)

## Hardware setup

1. Install DAC2 ADC Pro on Raspberry Pi
    - Mount nylon standoffs
    - Mount board on 40-pin GPIO connector
    - Connect jumpers on DAC2 ADC Pro board (to supply phantom power to 3.5mm port to power hydrophone)
2. Connect hydrophone

## Software setup

1. Download Raspberry Pi 5 disk image and install onto microSD card 
    - Follow instructions here (https://www.tomshardware.com/reviews/raspberry-pi-headless-setup-how-to,6028.html) for a headless installation, which allows connecting to the pie via ssh without needing to connect any peripherals (keyboard, mouse, monitor, etc)

2. Install the microSD in the pie and connect to power to boot

3. SSH into the pie by typing "ssh hjohnson@raspberrypi.local" and typing the password ("Zooplankt0n!")

4. Update the config.txt file to activate audio device drivers (config.txt file is located at: `/boot/firmware/config.txt`). Following along with instructions here (https://www.hifiberry.com/docs/software/configuring-linux-3-18-x/)
- Deactivate native sound cards:
    - Comment out line `dtparam=audio=on`
    - Change this line `dtoverlay=vc4-kms-v3d` to `dtoverlay=vc4-kms-v3d,noaudio`
- Add the line `dtoverlay=hifiberry-dacplusadcpro`
- Power cycle to reboot pie
- Modified config file is saved in `rpi/docs/config.txt`

5. Test new sound card setup by reconnecting and entering the following: `aplay -l`. It should list the following:
```
hjohnson@raspberrypi:~ $ aplay -l
**** List of PLAYBACK Hardware Devices ****
card 0: sndrpihifiberry [snd_rpi_hifiberry_dacplusadcpro], device 0: HiFiBerry DAC+ADC Pro HiFi multicodec-0 [HiFiBerry DAC+ADC Pro HiFi multicodec-0]
  Subdevices: 1/1
  Subdevice #0: subdevice #0

```

6. Increase volume (preamp gain). Following here: https://aizerocaliber.com/2021/02/creating-a-smart-hydrophone-processing-system-software/

```
amixer -D sysdefault cset name='ADC Capture Volume' 96,96
```
Output:
```
numid=21,iface=MIXER,name='ADC Capture Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=104,step=0
  : values=96,96
  | dBscale-min=-12.00dB,step=0.50dB,mute=0
```


