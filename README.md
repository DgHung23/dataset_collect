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
  timestamp.csv     one row per capture: unified time + path of the rgb / thermal / env data
  manifest.csv      one row per capture: all files, per-source timestamps and skew, thermal stats, env values
  env.csv           continuous temperature / humidity log
  events.log        start/stop, device problems, resumes
  session.json      config + state
  README.txt        time conventions and file description of this session
  rgb/<YYYY-mm-dd>/<stem>.jpg
  thermal/<YYYY-mm-dd>/<stem>_temp.npy   (float32 °C, 90x120)   + _raw.npy (uint16 Y16), _color.png, optional .tif/.csv
  env/<YYYY-mm-dd>/<stem>.json           temperature_c, humidity_pct, sensor time
  stream/...        (stream mode) rgb_frames.csv, thermal_frames.csv, chunk_*.npz, seg_*.mkv
```

`stem = <index>_<YYYY-mm-dd_HH-MM-SS.mmm>` is the **unified capture time**: the moment the RGB image and the
temperature/humidity reading are taken. If the thermal camera is in a shutter calibration at that moment (image frozen
for ~3 s), the thermal frame is taken as soon as the calibration is over (policy `wait`), but it keeps the capture's
stem and time. `timestamp.csv` records how far each source really was from the unified time:

```
index,timestamp,unix_ts,rgb,thermal,env,rgb_offset_s,thermal_offset_s,env_offset_s,missing,note
12,2026-12-05T08:00:00.013+07:00,1796432400.013,rgb/2026-12-05/000012_2026-12-05_08-00-00.013.jpg,thermal/2026-12-05/000012_2026-12-05_08-00-00.013_temp.npy,env/2026-12-05/000012_2026-12-05_08-00-00.013.json,0.021,3.412,-0.870,,waited for calibration (3.4s)
```

In stream mode, `timestamp.csv` has one row per RGB frame, with `file#n` references: frame *n* of a video segment
or `.npz` chunk, and `env.csv#n` for data row *n* of `env.csv`. Sessions recorded before `timestamp.csv` existed
get it (and the env files) rebuilt from `manifest.csv` when the service starts.

## Google Drive upload

Everything under `data/datasets` is uploaded to **My Drive/fruit_collect** (`DRIVE_REMOTE=gdrive:fruit_collect`)
by [rclone](https://rclone.org) inside the container, **only while the network is up**. The server records offline (no
internet at night), and as soon as `www.googleapis.com` is reachable again it uploads everything recorded meanwhile, then
runs a round every *N* minutes. Uploads are copy-only: nothing on Drive is ever deleted, and local deletions are not mirrored.
A local ledger (`data/sync_state.sqlite`) remembers what is already on Drive. Growing CSV/log files are uploaded again
when they change, and video segments wait until they are finished.
Status, pending files, the last error and Drive quota are shown in the top bar chip **☁ Drive** and in ⚙ System settings.
An e-mail is sent when uploads keep failing while the network is up, or when the Google authorization expires.

One-time authorization (Google does not accept an app password for Drive; it needs OAuth):

1. On any PC with a browser, run `rclone authorize "drive"` and log in with the Google account that should hold the data.
2. Paste everything it prints into ⚙ → *Google Drive* → *Kết nối / đổi tài khoản Google*.
   The token is stored only on the server in `data/rclone/rclone.conf` (chmod 600, git-ignored, never uploaded).

3. Recommended: use your own OAuth client instead of rclone's shared one, which Google often throttles
   (`403 Quota exceeded ... Requests per minute`): Google Cloud Console → new project → enable *Google Drive API* →
   OAuth consent screen (External, **publish to production**, otherwise tokens expire after 7 days) → Credentials →
   *OAuth client ID* of type *Desktop app*. Then run `rclone authorize "drive" "CLIENT_ID" "CLIENT_SECRET"` and paste the
   token together with the client id / secret in the web UI.

When Google throttles requests, the state shows *rate limited*, and uploads retry after 5–30 minutes. This is not
counted as an error. Growing files of a running session (`manifest.csv`, `timestamp.csv`, `env.csv`, `events.log`) are
uploaded from a snapshot copy, at most every `live_every_min` minutes.

**Kiểm tra đồng bộ với Drive** (⚙ → Google Drive) lists everything on Drive and compares it with the server:
*synced / local files*, in total and per session. Files that were uploaded once but are no longer on Drive are
queued to be uploaded again.

## Mail types

⚙ → *Loại email thông báo* switches each kind of mail on or off: device down/recovered, session start/end, session
problems (failed, paused, missing source, resumed after a restart), thermal alarm, low disk, service started, and Google
Drive upload problems. Drive mails are **off** by default, because being offline at night and Google rate limits are
normal and the data is uploaded later anyway.
Mails that cannot be sent while offline are kept and delivered when the network is back (for up to 24 h).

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
