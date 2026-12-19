#!/usr/bin/env python3
"""Upload an mp4 to a Telegram chat with your own bot, with the right shape.

  telegram-send-video.py FILE [CAPTION]

Needs env vars TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (put them in an EnvironmentFile for the systemd unit,
never in the repo). Passes width, height, duration and a 320 px thumbnail: without them some Telegram clients
guess the aspect ratio and the video looks squished. Bot API upload limit is 50 MB.
"""
import json, os, subprocess, sys, uuid, urllib.error, urllib.request
from pathlib import Path

MAX_MB = 49


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height:format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    st = j["streams"][0]
    return int(st["width"]), int(st["height"]), round(float(j["format"]["duration"]))


def thumbnail(path):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", "8", "-i", str(path), "-frames:v", "1",
                        "-vf", "scale=320:-2", "-q:v", "4", "-f", "mjpeg", "-"], capture_output=True)
    return r.stdout if r.returncode == 0 and r.stdout else None


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    path = Path(sys.argv[1])
    caption = sys.argv[2] if len(sys.argv) > 2 else path.name
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not tok or not chat:
        sys.exit("set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    if path.stat().st_size / 1e6 > MAX_MB:
        sys.exit(f"too big for the Bot API: {path}")
    w, h, dur = probe(path)
    b = uuid.uuid4().hex
    fields = {"chat_id": chat, "caption": caption, "supports_streaming": "true",
              "width": w, "height": h, "duration": dur}
    body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    thumb = thumbnail(path)
    if thumb:
        body += (f'--{b}\r\nContent-Disposition: form-data; name="thumbnail"; filename="thumb.jpg"\r\n'
                 f'Content-Type: image/jpeg\r\n\r\n').encode() + thumb + b"\r\n"
    body += (f'--{b}\r\nContent-Disposition: form-data; name="video"; filename="{path.name}"\r\n'
             f'Content-Type: video/mp4\r\n\r\n').encode() + path.read_bytes() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendVideo", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        out = json.load(e)
    if not out.get("ok"):
        sys.exit(f"sendVideo failed: {out.get('description')}")
    print("sent", path)


if __name__ == "__main__":
    main()
