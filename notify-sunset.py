#!/usr/bin/env python3
"""Hand today's sunset time-lapse to a notify command of your choice, once.

  notify-sunset.py              notify about today's video if it exists and wasn't sent yet (run by the timer)
  notify-sunset.py --dry-run    say what it would do, do nothing
  notify-sunset.py --file X     notify about this mp4 instead (always, not remembered)

Settings: the [notify] section of config.toml (camera, kind, caption, command).
The command gets {file} and {caption} filled in (shell-quoted). The env var TIMELAPSE_NOTIFY_CMD overrides it.
No command set = it just prints. A ready-made Telegram uploader is in examples/telegram-send-video.py.
Safe to run often: it remembers what it handed off in <root>/sent.json and waits until the video exists.
"""
import datetime as dt, json, os, shlex, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib
tl = importlib.import_module("timelapse")

N = tl.CFG.get("notify", {})
CAMERA = N.get("camera", "front_cam")
KIND = N.get("kind", "sunset")
CAPTION = N.get("caption", "Sunset time-lapse, {date}")
COMMAND = os.environ.get("TIMELAPSE_NOTIFY_CMD") or N.get("command", "")
STATE = tl.ROOT / "sent.json"


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    today = dt.date.today().isoformat()
    if "--file" in args:
        path, key = Path(args[args.index("--file") + 1]), None
    else:
        path, key = tl.VIDEOS / CAMERA / f"{today}-{KIND}.mp4", f"{CAMERA}/{today}-{KIND}"
    sent = json.loads(STATE.read_text()) if STATE.exists() else {}
    if key and key in sent:
        print("already sent", key); return
    if not path.exists():
        print("not ready yet:", path); return
    pretty = dt.date.fromisoformat(path.name[:10]).strftime("%a %b %-d") if path.name[:4].isdigit() else path.name
    caption = CAPTION.format(date=pretty, camera=CAMERA, kind=KIND)
    if not COMMAND:
        print(f"(no notify command set) new video: {path} - {caption}")
    else:
        cmd = COMMAND.replace("{file}", shlex.quote(str(path))).replace("{caption}", shlex.quote(caption))
        if dry:
            print("DRY RUN: would run:", cmd); return
        r = subprocess.run(cmd, shell=True)
        if r.returncode != 0:
            sys.exit(f"notify command failed ({r.returncode}); will retry next run")
        print("Sent", path)
    if key and not dry:
        sent[key] = dt.datetime.now().isoformat(timespec="seconds")
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(sent, indent=1))


if __name__ == "__main__":
    main()
