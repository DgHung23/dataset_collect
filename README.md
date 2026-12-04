# Fruit dataset collector

Web interface for recording multi-modal datasets (RGB + thermal + temperature/humidity)
for AI training. Runs on the lab server as one Docker container.

| Device | Connection | Driver |
|---|---|---|
| USB webcam (Jieli "USB Composite Device") | `/dev/video0` (V4L2, MJPG) | OpenCV |
| UNI-T UTi120 Mobile thermal camera, 120×90 | USB `5656:1201` (libusb) | vendored MIT driver [diegosainz/uni-t-thermal-uti120](https://github.com/diegosainz/uni-t-thermal-uti120) in `app/vendor/uti120` |
| EPCB TH10S-B-PE temp/humidity | RS485 → FTDI `/dev/ttyUSB0`, Modbus RTU 9600 8N1, addr 1, FC03 reg 0/1 (÷10) | `app/devices/env.py` |

## Capture modes

* **Manual snapshot**: one synchronized set per button press (or the <kbd>Space</kbd> key). "Chụp lại" deletes the last capture and takes it again.
* **Interval (time-lapse)**: one set every N seconds.
* **Burst / sequence**: K frames M ms apart, repeated every N seconds (N = 0 runs a single burst).
* **Stream**: continuous recording of every source at a target FPS, with a timestamp for every frame.
  RGB is stored as JPG frames or as segmented MJPG `.mkv`. Thermal is stored as compressed `.npz` chunks (°C + raw Y16), plus an optional color video.

Every mode supports: a scheduled start, a stop condition (manual / duration / count / end time), a daily active time window (e.g. 06:00–18:00),
a continuous `env.csv` log, choice of image formats, sync tolerance, and "require all sources".

## Dataset layout

```
data/datasets/<YYYYmmdd_HHMMSS_name>/
  session.json      config + state
  manifest.csv      one row per capture: files, per-source timestamps and skew, thermal stats, env values, missing sources
  env.csv           temperature / humidity log
  events.log        start/stop, device problems, resumes
  rgb/000001.jpg
  thermal/000001_temp.npy   (float32 °C, 90x120)
  thermal/000001_raw.npy    (uint16 raw Y16)
  thermal/000001_color.png
  stream/...        (stream mode) rgb_frames.csv, thermal_frames.csv, chunk_*.npz, seg_*.mkv
```

Each session can be downloaded as a ZIP from the web UI.

## Failover

| Problem | What happens |
|---|---|
| Device unplugged / USB error / timeout | Its worker thread reconnects with back-off (1 s up to 30 s). Other devices keep running. Captures continue without that source and record it in the `missing` column; with *require all sources*, the capture is skipped and retried. |
| Device silent but "connected" | The watchdog forces a reconnect after `stale_s`. |
| Driver thread hangs | The process exits on purpose and Docker restarts it. |
| Service crash / server reboot / redeploy | Docker `restart: unless-stopped` brings it back. Sessions that were running or scheduled are **resumed automatically**, and indices continue from `manifest.csv`. |
| Disk almost full | The session pauses and resumes by itself when space is back. A warning mail is sent. |
| Crash while writing | Files are written atomically (temp file + rename), so no half-written images are left behind. |

E-mail (Gmail SMTP with an app password) is sent when a device is down longer than the grace period or has recovered, when a session starts, finishes, fails, is resumed, or is missing a source, when the service starts, and when disk space is low.
Alerts are de-duplicated, and the same alert is repeated at most every *N* minutes.

## Deploy (server)

```bash
cd /data/arl-project/fruit_collect
git clone https://github.com/DgHung23/dataset_collect.git .   # first time only
cp .env.example .env && nano .env                             # SMTP_USER / SMTP_PASSWORD / MAIL_TO
./deploy.sh                                                   # git pull + docker compose up -d --build
```

Open `http://<server>:8500`. The container runs as root so that it can access `/dev/bus/usb` and `/dev/ttyUSB*` (the host user is not in `dialout`).
Recorded files are handed to `PUID:PGID`, so the normal user can still manage them. Nothing outside this folder is changed.

Useful commands: `docker compose logs -f`, `docker compose restart`, `docker compose down`.

## Development

```bash
pip install -r requirements.txt
SIMULATE=1 uvicorn app.main:app --reload --port 8500   # fake devices
python tests/smoke_sim.py                              # end-to-end test incl. kill/resume
```
