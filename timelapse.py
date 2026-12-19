#!/usr/bin/env python3
"""Daily sunrise / sunset / all-day time-lapses from your cameras.

  timelapse.py capture        run forever: grab one frame per camera every INTERVAL seconds
  timelapse.py build          make any finished sunrise / sunset / all-day videos, then prune old files
  timelapse.py grab NAME SRC  test one grab (used by add-camera.sh); prints the saved file
  timelapse.py sun [DATE]     print today's (or DATE's) sunrise and sunset
  timelapse.py sunset-check [DATE ...] [--log]
                              dry run of the sunset "is it dark yet?" logic on saved frames (default: all
                              days with frames); --log also writes the result to sunset-log.csv
  timelapse.py backfill CAM DATE HH:MM HH:MM
                              replace low-res/missing frames with ones cut from Frigate recordings

Settings: config.toml (copy config.example.toml), cameras: cameras.conf (copy cameras.example.conf).
Frames:  <root>/frames/<cam>/<YYYY-MM-DD>/<HHMMSS>.jpg
Videos:  <root>/videos/<cam>/<YYYY-MM-DD>-{sunrise,sunset,allday}.mp4
Index:   <root>/videos/index.html
"""
import csv
import datetime as dt
import statistics
import hashlib
import html
import math
import os
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent


def _pick(name, example):
    p = HERE / name
    return p if p.exists() else HERE / example


CFG = tomllib.loads(_pick("config.toml", "config.example.toml").read_text())
CONF = _pick("cameras.conf", "cameras.example.conf")
ROOT = Path(os.path.expanduser(CFG.get("root", "~/timelapse-data")))   # put this on a big disk
FRAMES, VIDEOS = ROOT / "frames", ROOT / "videos"
TZ = ZoneInfo(CFG.get("timezone", "UTC"))
LAT, LON = float(CFG["latitude"]), float(CFG["longitude"])      # where the camera is (for sun times)
FRIGATE = CFG.get("frigate_url", "http://127.0.0.1:5000")       # Frigate API, only for frigate: sources

INTERVAL = 10           # seconds between frames (sunrise/sunset use every frame)
ALLDAY_STEP = 6         # all-day video uses every 6th frame = 1 per minute
SUN_BEFORE = SUN_AFTER = 45 * 60   # sunrise window: 45 min each side (sunset: see below)

# Sunset: starts before sunset, ends when the camera actually sees night (not at a fixed time).
# Many cameras have colour night vision + strong auto-exposure, so the whole picture never gets dark
# (mean brightness only drops ~140 -> ~115). What does change is the SKY strip at the top: it is blown out
# (~250) before sunset, fades, then sits flat at a night floor (95-120, city glow / clouds) about 50-55 min
# after sunset. "Dark" = sky no longer brighter than the houses (sky/body < DARK_RATIO) AND the sky has stopped
# fading (< FLAT_PER_MIN luma per minute), held for DARK_HOLD. On overcast nights the sky stays noisy, so
# sky darker than the houses after sunset + 50 min also counts. A grey (IR) picture also counts as dark.
# Defaults were calibrated on a few winter evenings; see README to tune.
SKY_BOX = (0.0, 0.06, 0.25, 0.75)  # top, bottom, left, right (fractions of the frame): sky above the houses
DARK_RATIO = 1.15                  # sky luma / median luma of the rest of the picture
FLAT_PER_MIN = 0.8                 # sky luma change per minute that counts as "stopped fading"
CLOUDY_RATIO = 1.0                 # overcast nights: city glow on low cloud keeps the sky noisy and never quite
CLOUDY_FROM = 50 * 60              #   "flat"; sky darker than the houses after sunset + 50 min also counts as dark
IR_SAT = 0.03                      # mean saturation below this = black-and-white night mode = dark
DARK_HOLD = 3 * 60                 # condition must hold this long (~18 frames)
DARK_SEARCH_FROM = 45 * 60         # never call it dark earlier than sunset + 45 min (nautical twilight ~ +50)
SUNSET_MAX_AFTER = 80 * 60         # safety end if dark is never detected (camera off, odd weather)
SUNSET_TAIL = 3 * 60               # keep this much night after "dark" so the video ends on night
SUNSET_START_DEFAULT = 25 * 60     # start 25 min before sunset until the log has history
SUNSET_TARGET_LEN = 80 * 60        # with history: start = predicted dark - this, clamped below
SUNSET_START_MIN, SUNSET_START_MAX = 15 * 60, 40 * 60   # start between 15 and 40 min before sunset
SUNLOG = ROOT / "sunset-log.csv"   # self-tuning history for the sunset start
FPS_SUN, FPS_DAY = 24, 30          # 540 frames -> ~22 s;  1440 frames -> ~48 s
WIDTH, HEIGHT = 1280, 720   # every frame is scaled (and padded if needed) to exactly this size
MIN_GRAB_WIDTH = 960    # when Frigate's detect stream lags, latest.jpg quietly serves its 320x180
                        # preview image instead; anything narrower than this counts as "not live" -> fallback
MAX_FILL = 5 * 60       # even timing: a missing slot repeats the previous frame for up to this long
FRIGATE_REC = Path(os.path.expanduser(CFG.get("frigate_recordings", "~/frigate/recordings")))   # used by `backfill`
KEEP_FRAMES_DAYS = 3    # raw JPGs (~0.5 GB per camera per day)
KEEP_SUN_DAYS = 365     # sunrise/sunset videos are small (a few MB)
KEEP_ALLDAY_DAYS = 90
# Frozen feed guard: if a camera's picture hasn't changed for FROZEN_AFTER, grab from its fallback source
# (3rd column in cameras.conf, e.g. the camera bridge's own RTSP, which skips Frigate); if that is frozen or
# dead too, restart the camera's bridge container (config: restart_container), at most once per 15 min and
# 3 times a day.
FROZEN_AFTER = 120
RESTART_CONTAINER = dict(CFG.get("restart_container", {}))   # camera name -> docker container; never Frigate
RESTART_GAP, RESTART_MAX_PER_DAY = 15 * 60, 3
MIN_FREE_GB = int(CFG.get("min_free_gb", 300))   # stop capturing if the disk gets this full


def log(*a):
    print(time.strftime("%F %T"), *a, flush=True)


def cameras():
    out = []
    for line in CONF.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            parts = line.split()
            out.append((parts[0], parts[1], parts[2] if len(parts) > 2 else None))   # name, source, fallback
    return out


# ---------- sun (NOAA formulas, no internet needed) ----------
def sun_times(day):
    """Return (sunrise, sunset) as aware datetimes in local time for a date."""
    n = day.timetuple().tm_yday
    res = []
    for rising in (True, False):
        lng_hour = LON / 15
        t = n + ((6 if rising else 18) - lng_hour) / 24
        M = 0.9856 * t - 3.289
        L = (M + 1.916 * math.sin(math.radians(M)) + 0.020 * math.sin(math.radians(2 * M)) + 282.634) % 360
        RA = math.degrees(math.atan(0.91764 * math.tan(math.radians(L)))) % 360
        RA = (RA + (math.floor(L / 90) * 90 - math.floor(RA / 90) * 90)) / 15
        sin_dec = 0.39782 * math.sin(math.radians(L))
        cos_dec = math.cos(math.asin(sin_dec))
        cos_h = (math.cos(math.radians(90.833)) - sin_dec * math.sin(math.radians(LAT))) / (
            cos_dec * math.cos(math.radians(LAT)))
        H = (360 - math.degrees(math.acos(cos_h))) if rising else math.degrees(math.acos(cos_h))
        T = H / 15 + RA - 0.06571 * t - 6.622
        ut = (T - lng_hour) % 24
        utc = dt.datetime.combine(day, dt.time(), dt.timezone.utc) + dt.timedelta(hours=ut)
        local = utc.astimezone(TZ)
        if local.date() != day:     # wrap-around fix
            local += dt.timedelta(days=(day - local.date()).days)
        res.append(local)
    return tuple(res)


# ---------- capture ----------
def fetch(src, timeout=8):
    """Return JPEG bytes from a source, or None."""
    try:
        if src.startswith("frigate:"):
            url = f"{FRIGATE}/api/{src.split(':', 1)[1]}/latest.jpg?quality=90"
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read()
        if src.startswith(("http://", "https://")):
            with urllib.request.urlopen(src, timeout=timeout) as r:
                return r.read()
        if src.startswith("rtsp"):
            p = subprocess.run(["nice", "-n", "15", "ffmpeg", "-hide_banner", "-loglevel", "error",
                                "-rtsp_transport", "tcp", "-i", src, "-frames:v", "1", "-q:v", "3",
                                "-f", "image2", "-c:v", "mjpeg", "-"], capture_output=True, timeout=20)
            return p.stdout or None
    except Exception as e:
        log("grab failed", src, e)
    return None


def save(name, data, now):
    d = FRAMES / name / now.strftime("%F")
    d.mkdir(parents=True, exist_ok=True)
    f = d / (now.strftime("%H%M%S") + ".jpg")
    tmp = f.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.rename(f)
    return f


def thumb(data):
    """Small grey thumbnail for "did the picture change?" (the burned-in clock changes every second)."""
    import io
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.draft("L", (320, 180))
    return np.asarray(im.convert("L").resize((160, 90)), dtype=np.int16)


def changed(a, b):
    if a is None or b is None or a.shape != b.shape:
        return True
    return int(abs(a - b).max()) > 12      # JPEG noise on a frozen picture stays well under this


def restart_bridge(name, restarts):
    box = RESTART_CONTAINER.get(name)
    if not box:
        return
    now = time.time()
    today = time.strftime("%F")
    hist = [t for t in restarts.get(name, []) if time.strftime("%F", time.localtime(t)) == today]
    if (hist and now - hist[-1] < RESTART_GAP) or len(hist) >= RESTART_MAX_PER_DAY:
        return
    hist.append(now)
    restarts[name] = hist
    p = subprocess.run(["docker", "restart", box], capture_output=True, text=True, timeout=120)
    log(f"FROZEN {name}: restarted {box} ({len(hist)}/{RESTART_MAX_PER_DAY} today)",
        "ok" if p.returncode == 0 else p.stderr.strip())


def jpeg_width(data):
    import io
    from PIL import Image
    try:
        return Image.open(io.BytesIO(data)).size[0]
    except Exception:
        return 0


def grab_ok(src):
    data = fetch(src)
    return data if data and data[:2] == b"\xff\xd8" else None


def capture():
    last, thumbs, last_change, using_fb, restarts, last_main = {}, {}, {}, {}, {}, {}
    ROOT.mkdir(parents=True, exist_ok=True)
    log("capture start", cameras())
    while True:
        start = time.time()
        if shutil.disk_usage(ROOT).free < MIN_FREE_GB * 1e9:
            log(f"disk below {MIN_FREE_GB} GB free, not capturing")
        else:
            now = dt.datetime.now(TZ)
            for name, src, fb in cameras():
                last_change.setdefault(name, start)
                data = grab_ok(src)
                lowres = bool(data) and jpeg_width(data) < MIN_GRAB_WIDTH
                if lowres and fb:
                    # Frigate handed back its tiny preview picture: use the full-size fallback right away
                    if not using_fb.get(name):
                        log(f"{name}: {src} gives low-res preview frames, using fallback {fb}")
                        using_fb[name] = True
                    fbd = grab_ok(fb)
                    if fbd and jpeg_width(fbd) >= MIN_GRAB_WIDTH:
                        data = fbd
                th = thumb(data) if data else None
                main_live = data is not None and not lowres and changed(thumbs.get(name + ":main"), th)
                if th is not None and not lowres:
                    thumbs[name + ":main"] = th
                last_main.setdefault(name, start)
                if lowres and data and jpeg_width(data) >= MIN_GRAB_WIDTH:
                    pass          # fallback frame is fine; don't count Frigate as frozen for restarts
                elif main_live:
                    last_main[name] = start
                    if using_fb.pop(name, None):
                        log(f"{name}: main source live again, back to {src}")
                else:
                    stuck = start - last_change[name]
                    if fb and start - last_main[name] >= FROZEN_AFTER:
                        if not using_fb.get(name):
                            log(f"{name}: {src} frozen {stuck:.0f} s, trying fallback {fb}")
                            using_fb[name] = True
                        data = grab_ok(fb)
                        th = thumb(data) if data else None
                    if stuck >= FROZEN_AFTER + (30 if fb else 0) and not (
                            data and changed(thumbs.get(name + ":saved"), th)):
                        restart_bridge(name, restarts)
                if not data:
                    continue
                h = hashlib.md5(data).digest()
                if last.get(name) == h or not changed(thumbs.get(name + ":saved"), th):
                    continue       # same picture as last time = camera/stream stuck; skip it
                last[name] = h
                thumbs[name + ":saved"] = th
                last_change[name] = start
                save(name, data, now)
        time.sleep(max(1, INTERVAL - (time.time() - start)))


# ---------- sunset: when does the camera see night? ----------
def frame_metrics(f):
    """(sky luma, median luma of the rest, mean saturation) for one frame, on a 320 px decode."""
    import numpy as np
    from PIL import Image
    im = Image.open(f)
    im.draft("RGB", (320, 180))
    a = np.asarray(im.convert("RGB"), dtype=np.float32)
    h, w = a.shape[:2]
    y = 0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]
    t, b, l, r = SKY_BOX
    sky = float(y[int(h * t):max(int(h * b), 1), int(w * l):int(w * r)].mean())
    body = float(np.median(y[int(h * 0.2):int(h * 0.85)]))     # skip sky and the time stamp strip
    mx, mn = a.max(2), a.min(2)
    sat = float(((mx - mn) / np.maximum(mx, 1)).mean())
    return sky, max(body, 1.0), sat


def find_dark(name, sset):
    """First time after sunset the camera shows night (held DARK_HOLD), or None. Also returns the sky value."""
    a = sset + dt.timedelta(seconds=DARK_SEARCH_FROM - 6 * 60)
    b = sset + dt.timedelta(seconds=SUNSET_MAX_AFTER)
    pts = []
    for f in frames_between(name, a, b):
        t = dt.datetime.combine(sset.date(), dt.datetime.strptime(f.stem, "%H%M%S").time(), TZ)
        try:
            pts.append((t, *frame_metrics(f)))
        except Exception:
            continue

    def sky_med(t0, t1):
        v = [p[1] for p in pts if t0 <= p[0] <= t1]
        return statistics.median(v) if v else None

    first = None
    for t, sky, body, sat in pts:
        if t < sset + dt.timedelta(seconds=DARK_SEARCH_FROM):
            continue
        now = sky_med(t - dt.timedelta(seconds=90), t)
        prev = sky_med(t - dt.timedelta(seconds=390), t - dt.timedelta(minutes=5))
        flat = prev is not None and abs(prev - now) / 5 < FLAT_PER_MIN
        ratio = now / body
        late = t >= sset + dt.timedelta(seconds=CLOUDY_FROM)
        dark = sat < IR_SAT or (ratio < DARK_RATIO and flat) or (late and ratio < CLOUDY_RATIO)
        if dark:
            first = first or (t, now)
            if (t - first[0]).total_seconds() >= DARK_HOLD:
                return first
        else:
            first = None
    return None


def read_sunlog():
    if not SUNLOG.exists():
        return []
    with SUNLOG.open() as fh:
        return list(csv.DictReader(fh))


LOG_FIELDS = ["date", "sunset", "start", "dark_at", "dark_offset_min", "end", "end_reason", "frames",
              "sky_at_dark", "dark_ratio", "flat_per_min"]


def write_sunlog_row(row):
    rows = [r for r in read_sunlog() if r["date"] != row["date"]] + [row]
    rows.sort(key=lambda r: r["date"])
    with SUNLOG.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_FIELDS)
        w.writeheader()
        w.writerows(rows)


def sunset_start(day, sset):
    """Start time: predicted dark (sunset + median of the last 7 measured offsets) minus the target length,
    clamped to 15..40 min before sunset. No history yet: 25 min before sunset."""
    offs = [float(r["dark_offset_min"]) for r in read_sunlog()
            if r["date"] < day.isoformat() and r["end_reason"] == "dark" and r["dark_offset_min"]][-7:]
    if not offs:
        before = SUNSET_START_DEFAULT
    else:
        before = SUNSET_TARGET_LEN - statistics.median(offs) * 60
        before = min(max(before, SUNSET_START_MIN), SUNSET_START_MAX)
    return sset - dt.timedelta(seconds=before)


def sunset_window(name, day, now):
    """(start, end, reason, dark) for a day's sunset video, or None if night isn't confirmed yet."""
    sset = sun_times(day)[1]
    start = sunset_start(day, sset)
    dark = find_dark(name, sset)
    if dark:
        return start, dark[0] + dt.timedelta(seconds=SUNSET_TAIL), "dark", dark
    safety = sset + dt.timedelta(seconds=SUNSET_MAX_AFTER)
    if now >= safety + dt.timedelta(minutes=5):
        return start, safety, "safety", None
    return None


def sunset_record(name, day, start, end, reason, dark, nframes):
    sset = sun_times(day)[1]
    write_sunlog_row({
        "date": day.isoformat(), "sunset": sset.strftime("%H:%M:%S"), "start": start.strftime("%H:%M:%S"),
        "dark_at": dark[0].strftime("%H:%M:%S") if dark else "",
        "dark_offset_min": f"{(dark[0] - sset).total_seconds() / 60:.1f}" if dark else "",
        "end": end.strftime("%H:%M:%S"), "end_reason": reason, "frames": nframes,
        "sky_at_dark": f"{dark[1]:.1f}" if dark else "", "dark_ratio": DARK_RATIO, "flat_per_min": FLAT_PER_MIN})


def sunset_check(args):
    write = "--log" in args
    days = [dt.date.fromisoformat(x) for x in args if x[:1].isdigit()]
    name = cameras()[0][0]
    if not days:
        days = sorted(dt.date.fromisoformat(d.name) for d in (FRAMES / name).glob("20*-*-*"))
    now = dt.datetime.now(TZ)
    for day in days:
        sset = sun_times(day)[1]
        w = sunset_window(name, day, now)
        if not w:
            print(day, name, "sunset", sset.strftime("%-I:%M %p"), "-> not dark yet / no frames after sunset")
            continue
        start, end, reason, dark = w
        n = len(frames_between(name, start, end))
        off = f"{(dark[0] - sset).total_seconds() / 60:+.0f} min" if dark else "-"
        print(f"{day} {name} sunset {sset:%-I:%M %p}: start {start:%-I:%M %p}, dark {dark[0]:%-I:%M %p} ({off}, "
              f"sky {dark[1]:.0f})" if dark else f"{day} {name} sunset {sset:%-I:%M %p}: start {start:%-I:%M %p}, "
              f"no dark seen", f"-> end {end:%-I:%M %p} [{reason}], {n} frames = {n / FPS_SUN:.0f} s video")
        if write and n >= 20:
            sunset_record(name, day, start, end, reason, dark, n)


# ---------- videos ----------
def frames_timed(name, a, b):
    out = []
    for day in {a.date(), b.date()}:
        d = FRAMES / name / day.isoformat()
        if not d.is_dir():
            continue
        for f in d.glob("*.jpg"):
            t = dt.datetime.combine(day, dt.datetime.strptime(f.stem, "%H%M%S").time(), TZ)
            if a <= t < b:
                out.append((t, f))
    return sorted(out)


def even_frames(name, a, b, step_s):
    """One frame per step_s slot from a to b, so the video runs at an even speed: a slot with no frame (camera
    stuck, frames skipped) repeats the previous one, for up to MAX_FILL; longer gaps (camera off) are cut."""
    timed = frames_timed(name, a, b)
    out, i, cur, cur_t = [], 0, None, None
    t = a
    while t < b:
        nxt = t + dt.timedelta(seconds=step_s)
        while i < len(timed) and timed[i][0] < nxt:
            cur_t, cur = timed[i]
            i += 1
        if cur is not None and (nxt - cur_t).total_seconds() <= MAX_FILL + step_s:
            out.append(cur)
        t = nxt
    return out


def frames_between(name, a, b):
    out = []
    for day in {a.date(), b.date()}:
        d = FRAMES / name / day.isoformat()
        if not d.is_dir():
            continue
        for f in d.glob("*.jpg"):
            t = dt.datetime.combine(day, dt.datetime.strptime(f.stem, "%H%M%S").time(), TZ)
            if a <= t < b:
                out.append((t, f))
    return [f for _, f in sorted(out)]


def encoder():
    # NVIDIA NVENC = almost no CPU. Falls back to x264 at low priority if there is no NVIDIA GPU.
    return ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", "24"], ["-c:v", "libx264", "-preset", "veryfast",
                                                                   "-crf", "24", "-threads", "2"]


def make_video(files, out, fps):
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part.mp4")
    for enc in encoder():
        cmd = ["nice", "-n", "19", "ionice", "-c3", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "-",
               "-vf", f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
               f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p", *enc, "-movflags", "+faststart", str(tmp)]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        try:
            for f in files:
                p.stdin.write(f.read_bytes())
            p.stdin.close()
        except BrokenPipeError:
            pass
        if p.wait() == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.rename(out)
            return True
        log("encoder failed, trying next:", enc[1])
    tmp.unlink(missing_ok=True)
    return False


def build():
    now = dt.datetime.now(TZ)
    today = now.date()
    for name, *_ in cameras():
        for back in range(KEEP_FRAMES_DAYS + 1):
            day = today - dt.timedelta(days=back)
            rise, sset = sun_times(day)
            jobs = [
                ("sunrise", rise - dt.timedelta(seconds=SUN_BEFORE), rise + dt.timedelta(seconds=SUN_AFTER),
                 INTERVAL, FPS_SUN),
                ("sunset", None, None, INTERVAL, FPS_SUN),     # window found from the frames, see sunset_window()
                ("allday", dt.datetime.combine(day, dt.time(), TZ),
                 dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), TZ), ALLDAY_STEP * INTERVAL, FPS_DAY),
            ]
            for kind, a, b, step, fps in jobs:
                out = VIDEOS / name / f"{day}-{kind}.mp4"
                if out.exists():
                    continue
                if kind == "sunset":
                    w = sunset_window(name, day, now)
                    if not w:            # night not confirmed yet: try again next hour
                        continue
                    a, b, reason, dark = w
                if now < b + dt.timedelta(minutes=5):
                    continue
                files = even_frames(name, a, b, step)
                if len(set(files)) < 20:      # camera was off / not set up yet that day
                    continue
                ok = make_video(files, out, fps)
                log("made" if ok else "FAILED", out, f"({len(files)} frames, {len(set(files))} unique)")
                if ok and kind == "sunset":
                    sunset_record(name, day, a, b, reason, dark, len(files))
                    log(f"sunset {day}: start {a:%H:%M}, end {b:%H:%M} ({reason})")
    prune()
    write_index()


def prune():
    today = dt.datetime.now(TZ).date()
    for cam in FRAMES.glob("*"):
        for d in cam.glob("*"):
            try:
                if (today - dt.date.fromisoformat(d.name)).days > KEEP_FRAMES_DAYS:
                    shutil.rmtree(d)
                    log("pruned frames", d)
            except ValueError:
                pass
    for f in VIDEOS.glob("*/*.mp4"):
        try:
            age = (today - dt.date.fromisoformat(f.name[:10])).days
        except ValueError:
            continue
        keep = KEEP_ALLDAY_DAYS if "allday" in f.name else KEEP_SUN_DAYS
        if age > keep:
            f.unlink()
            log("pruned video", f)


def write_index():
    VIDEOS.mkdir(parents=True, exist_ok=True)
    rows = []
    for cam in sorted(p for p in VIDEOS.iterdir() if p.is_dir()):
        vids = sorted(cam.glob("*.mp4"), reverse=True)
        vids = [v for v in vids if ".part" not in v.name]
        if not vids:
            continue
        rows.append(f"<h2>{html.escape(cam.name)}</h2><div class=g>")
        for v in vids[:30]:
            rel = f"{cam.name}/{v.name}"
            rows.append(f'<figure><video src="{html.escape(rel)}" controls preload=metadata></video>'
                        f"<figcaption>{html.escape(v.stem)}</figcaption></figure>")
        rows.append("</div>")
    (VIDEOS / "index.html").write_text(
        "<!doctype html><meta charset=utf-8><title>Time-lapses</title><style>body{font:15px sans-serif;"
        "background:#111;color:#ddd;margin:20px}.g{display:flex;flex-wrap:wrap;gap:12px}figure{margin:0}"
        "video{width:420px;background:#000}</style><h1>Time-lapses (newest first)</h1>"
        + "".join(rows or ["<p>No videos yet. The first sunset one appears about an hour after sunset.</p>"]))


def backfill(args):
    """backfill CAMERA DATE HH:MM HH:MM: replace low-res (or missing) frames in that window with full-size
    frames cut from Frigate's own recordings, where Frigate kept them. Changes only frames, never Frigate."""
    name, day, t0, t1 = args[0], dt.date.fromisoformat(args[1]), args[2], args[3]
    src = dict((n, s) for n, s, _ in cameras())[name]
    fcam = src.split(":", 1)[1]
    mk = lambda hm: dt.datetime.combine(day, dt.time.fromisoformat(hm), TZ)
    a, b = mk(t0), mk(t1)
    have = dict(frames_timed(name, a, b))
    anchor = min(have) if have else a           # keep the capture's own second offset (e.g. :04, :14 ...)
    segs = []
    for h in range(int((b - a).total_seconds() // 3600) + 3):
        hu = (a - dt.timedelta(hours=1) + dt.timedelta(hours=h)).astimezone(dt.timezone.utc)
        d = FRIGATE_REC / hu.strftime("%Y-%m-%d") / hu.strftime("%H") / fcam
        for f in d.glob("*.mp4") if d.is_dir() else []:
            mm, ss = f.stem.split(".")
            segs.append((hu.replace(minute=int(mm), second=int(ss), microsecond=0), f))
    segs.sort()
    fixed = 0
    t = anchor - dt.timedelta(seconds=((anchor - a).total_seconds() // INTERVAL) * INTERVAL)
    while t < b:
        f = FRAMES / name / day.isoformat() / (t.strftime("%H%M%S") + ".jpg")
        if not (f.exists() and jpeg_width(f.read_bytes()) >= MIN_GRAB_WIDTH):
            seg = [(st, p) for st, p in segs if st <= t.astimezone(dt.timezone.utc)]
            if seg:
                st, p = seg[-1]
                off = (t.astimezone(dt.timezone.utc) - st).total_seconds()
                if off < 30:
                    r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-hide_banner", "-loglevel", "error",
                                        "-ss", f"{off:.2f}", "-i", str(p), "-frames:v", "1", "-q:v", "3",
                                        "-f", "image2", "-c:v", "mjpeg", "-"], capture_output=True, timeout=30)
                    if r.stdout[:2] == b"\xff\xd8":
                        save(name, r.stdout, t)
                        fixed += 1
        t += dt.timedelta(seconds=INTERVAL)
    log(f"backfill {name} {day} {t0}-{t1}: {fixed} frames from Frigate recordings")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "capture":
        capture()
    elif cmd == "build":
        build()
    elif cmd == "grab":
        data = fetch(sys.argv[3])
        if not data or data[:2] != b"\xff\xd8":
            sys.exit("no picture from " + sys.argv[3])
        print(save(sys.argv[2], data, dt.datetime.now(TZ)))
    elif cmd == "sun":
        day = dt.date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else dt.date.today()
        r, s = sun_times(day)
        print(day, "sunrise", r.strftime("%-I:%M %p"), "sunset", s.strftime("%-I:%M %p"),
              "| sunset video starts", sunset_start(day, s).strftime("%-I:%M %p"),
              "| safety end", (s + dt.timedelta(seconds=SUNSET_MAX_AFTER)).strftime("%-I:%M %p"))
    elif cmd == "backfill":
        backfill(sys.argv[2:])
    elif cmd == "sunset-check":
        sunset_check(sys.argv[2:])
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
