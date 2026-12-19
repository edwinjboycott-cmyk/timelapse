# 🌅 timelapse

**Every day, automatically: a sunrise, a sunset and an all-day time-lapse from each of your cameras.**

A small Python service for a home server with cameras. It saves one frame every 10 seconds, works out
local sunrise and sunset itself (NOAA formula, no internet), and every hour builds any video whose window has
ended. The sunset video doesn't stop at a fixed time: it **watches the sky in the picture and ends when the
camera actually sees night**, so you never get a clip that cuts off in the middle of twilight.

```
2026-12-21 front_cam sunset 4:22 PM: start 3:57 PM, dark 5:14 PM (+52 min, sky 108) -> end 5:17 PM [dark], 480 frames = 20 s video
```

## Quick start
```bash
git clone https://github.com/edwinjboycott-cmyk/timelapse ~/timelapse
cd ~/timelapse
sudo apt install ffmpeg python3-numpy python3-pil      # Python 3.11+ (uses tomllib)

cp config.example.toml config.toml      # your lat/long, time zone, where videos go
cp cameras.example.conf cameras.conf    # or let add-camera.sh create it
./add-camera.sh front_cam rtsp://127.0.0.1:8554/front_cam     # tests one grab, then adds it
./timelapse.py sun                      # check the sun times look right

mkdir -p ~/.config/systemd/user && cp systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now timelapse-capture.service timelapse-build.timer
# optional: hand each sunset video to a command (Telegram, ntfy, email...)
systemctl --user enable --now timelapse-notify-sunset.timer
```
The units expect the repo at `~/timelapse`; edit the `%h/timelapse` paths if it lives elsewhere.
Open `<root>/videos/index.html` in a browser to see everything, newest first.

## How it works
- **Capture** (`timelapse-capture.service`, always on): one JPEG per camera every 10 s. Sources can be
  `frigate:<cam>` (grabs Frigate's already-decoded `latest.jpg`: near-zero CPU), any `rtsp://` stream, or any
  JPEG snapshot URL. Frames that didn't change (stream stuck) are skipped.
- **Build** (`timelapse-build.timer`, hourly at :07): makes any finished video on NVIDIA NVENC, falling back to
  x264 at lowest priority. Every frame is scaled/padded to exactly 1280x720 and the video uses one frame per time
  slot (gaps up to 5 min repeat the last frame), so the speed stays even. Then it prunes old files and rewrites
  `index.html`.
- **Windows**: sunrise = 45 min either side, 24 fps (~22 s). All-day = one frame per minute, 30 fps (~48 s).
- **Sunset ends at real night.** Cameras with colour night vision and strong auto-exposure barely get darker
  overall, so the picture's brightness is useless. The sky strip at the top is not: it is blown out before sunset,
  fades, then sits flat at a night floor. "Dark" = from sunset + 45 min, the sky is no longer brighter than the
  rest of the picture and has stopped fading, held for 3 minutes (overcast nights and black-and-white IR mode
  count too). Safety end at sunset + 80 min.
- **Self-tuning start**: each sunset video logs when night came (`sunset-log.csv`); the next start is predicted
  from the median of the last 7 days, kept 15-40 min before sunset.
- **Frozen / low-res guard**: if a camera's picture stops changing for 2 min, or Frigate starts quietly serving
  its tiny preview image, capture switches to the camera's fallback source (3rd column in `cameras.conf`) and
  back again when the main one recovers. Optionally it restarts a camera bridge container if both are stuck.
- **Backfill**: `./timelapse.py backfill CAM DATE HH:MM HH:MM` replaces bad frames with ones cut from Frigate's
  own recordings.

## Config
- `config.toml` (from `config.example.toml`): latitude/longitude/time zone, data folder (`root`), free-space
  floor, Frigate URL, optional container to restart per camera, and the `[notify]` section.
- `cameras.conf` (from `cameras.example.conf`): `<name> <source> [fallback]`, one per line.
- Tuning knobs for the dark detection (`SKY_BOX`, `DARK_RATIO`, `FLAT_PER_MIN`...) and retention (frames 3 days,
  sunrise/sunset videos 365 days, all-day 90 days) are at the top of `timelapse.py`. If your camera sees less
  sky, adjust `SKY_BOX`. Try changes safely with `./timelapse.py sunset-check` (builds nothing).
- **Notify**: `notify-sunset.py` runs your `[notify] command` (or `$TIMELAPSE_NOTIFY_CMD`) once per day with
  `{file}` and `{caption}` filled in. Nothing set = it just prints. `examples/telegram-send-video.py` uploads to
  your own Telegram bot with correct width/height/thumbnail (token and chat id from env vars, e.g. an
  `EnvironmentFile` at `~/.config/timelapse/notify.env`).

## Ideas welcome
Got a camera where the dark detection gets it wrong, or want sunrise detection that starts at first light?
**Open an issue** (a short description of the camera and the sky in view helps). PRs welcome.

MIT licensed.
