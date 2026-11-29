# Pi sensors over HTTP

The Raspberry Pi Zero 2 W serves live VL53L0X distance, MPU motion, and INMP441 microphone level on a plain HTML page. On the same network, open `http://glasses.local:8080/` or use the Pi's IP address.

## Wiring on `glasses`

| Sensor | Signal | Physical header pin | GPIO |
| --- | --- | --- | --- |
| VL53L0X | SDA | 24 | GPIO8 |
| VL53L0X | SCL | 23 | GPIO11 |
| MPU | SDA | 3 | GPIO2 |
| MPU | SCL | 5 | GPIO3 |
| INMP441 | SD | 38 | GPIO20 (PCM data in) |
| INMP441 | WS | 35 | GPIO19 (PCM frame sync) |
| INMP441 | SCK | 12 | GPIO18 (PCM clock) |
| INMP441 | VDD | 1 or 17 | 3.3 V |
| INMP441 | GND and L/R | 39 or another GND pin | Ground |

The MPU uses `/dev/i2c-1`, which is already enabled on the Pi. The server tries addresses `0x68` and `0x69` and supports the MPU6050 and MPU6500. The sensor on `glasses` is an MPU6500 at `0x68`. Connect power according to your breakout board's pin labels and connect its ground to the Pi's ground.

The Pi is already configured for these pins with the following line in `/boot/firmware/config.txt`. The VL53L0X uses address `0x29` on `/dev/i2c-3`.

```ini
dtoverlay=i2c-gpio,bus=3,i2c_gpio_sda=8,i2c_gpio_scl=11
```

The microphone uses `arecord` from `alsa-utils` and the Pi's existing `googlevoicehat-soundcard` overlay. Grounding L/R selects the left channel. Select **Play live audio** to listen to the left channel in the browser and **Stop audio** to disconnect. The level meter updates during playback. The server streams mono MP3 while a listener is connected and keeps no recording.

## Run on the Pi

Install `ffmpeg` for MP4 recordings with sound. Without it, recordings are saved as silent MKV files.

```sh
sudo apt install --no-install-recommends ffmpeg
```

The server starts at boot through `rp4-server.service`. To install the service on a fresh Pi, run the following.

```sh
sudo cp rp4-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rp4-server
```

After you change the code, run `sudo systemctl restart rp4-server`. Read the server's log with `sudo journalctl -u rp4-server -f`.

To run the server in the foreground, stop the service first.

Use the existing sensor environment on `glasses`.

```sh
cd ~/RP4
~/vl53env/bin/python -m pip install -r requirements.txt
~/vl53env/bin/python server.py
```

On a fresh copy, create a Python virtual environment and install `requirements.txt`.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py
```

## Read the JSON API

```sh
curl http://glasses.local:8080/api/distance
curl http://glasses.local:8080/api/mpu
curl http://glasses.local:8080/api/mic
```

A valid reading returns `{"status":"ok","distance_mm":42}`. Out-of-range samples return `{"status":"out_of_range","distance_mm":null}`. A sensor error returns HTTP 503 with `{"status":"unavailable","distance_mm":null}`.

The MPU endpoint returns the sensor `model`, `acceleration_m_s2` and `gyroscope_rad_s` as X, Y, Z arrays, and `temperature_c`. It returns HTTP 503 with `{"status":"unavailable"}` when the MPU cannot be read. Each endpoint reads its own sensor independently.

The microphone endpoint returns `{"status":"ok","level_dbfs":-32.4}`. The level is relative to the digital full scale. An unavailable capture or a flat signal returns HTTP 503 with `level_dbfs` set to `null`.

The live MP3 is available at `/api/mic/audio` to devices that can reach the dashboard.

## Boost the live audio

The live audio passes through a 100 Hz high-pass filter, a gain stage and a soft limiter before MP3 encoding. The filter removes DC offset and rumble so the gain does not amplify them. The limiter rounds off peaks instead of hard clipping.

- **Automatic boost** is the default. It aims speech at about −20 dBFS, adds up to +30 dB and falls quickly when a sound gets loud. It adjusts only on sounds at least 8 dB above the room's background level, so silence does not turn into loud hiss.
- **Manual boost** applies a fixed gain from 0 to +36 dB. Clear **Automatic boost** on the page to use the slider.

The setting is saved in `gain.json` and kept across restarts. The boost affects only the live audio. `level_dbfs` still reports the unboosted input level, and `gain_db` reports the current boost while audio is playing.

```sh
curl http://glasses.local:8080/api/mic/gain
curl -X POST -H 'Content-Type: application/json' -d '{"mode":"manual","gain_db":18}' http://glasses.local:8080/api/mic/gain
curl -X POST -H 'Content-Type: application/json' -d '{"mode":"auto"}' http://glasses.local:8080/api/mic/gain
```

## Record video

Connect a Raspberry Pi camera module to the camera connector. Select **Record video** on the page to start and **Stop recording** to finish. The server saves an MP4 in `~/RP4/recordings/`, and the **Recordings** list offers it for download. Select **Delete** twice to remove a recording.

Recording uses `rpicam-vid` at 1920 × 1080 and 30 frames per second with the hardware H.264 encoder at 8 Mbit/s, about 60 MB per minute. The camera on `glasses` is an OV5647 (camera module v1), which needs the 22-pin Pi Zero camera cable.

Each video includes sound from the INMP441. The recording takes the same boosted, filtered audio as **Play live audio**, so the **Live audio boost** setting also applies to videos, and you can listen live while recording. The server notes when the first video frame and the first audio sample arrive and lines the audio up with the video when it saves.

When you stop, `mkvmerge` applies the camera's frame timestamps, and `ffmpeg` encodes the audio as 128 kbit/s AAC and packages it with the video as MP4 without re-encoding the video. Saving takes about a third of the recording's length. A recording stops automatically after one hour, and recording does not start with less than 500 MB free. If the server stops in the middle of a recording, it saves the footage on the next start. If the microphone is unavailable, the video records without sound and the page says so.

```sh
curl -X POST http://glasses.local:8080/api/camera/start
curl http://glasses.local:8080/api/camera
curl -X POST http://glasses.local:8080/api/camera/stop
curl http://glasses.local:8080/api/camera/recordings
curl -O http://glasses.local:8080/recordings/video-20261129-150000.mp4
```

The status endpoint returns `idle`, `starting`, `recording`, `processing` or `error`. When no camera is connected, starting a recording returns HTTP 503 with the message from `rpicam-vid`.
