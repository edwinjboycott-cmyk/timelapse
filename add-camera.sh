#!/bin/bash
# Add a camera to the time-lapses.  Usage:  ./add-camera.sh <name> <source> [fallback]
#   source = frigate:<frigate cam name>   (best, if the camera is in Frigate)
#          | rtsp://host:port/<stream>    | http://...jpg
# Tests one grab, adds the line to cameras.conf, restarts capture.
set -e
cd "$(dirname "$0")"
name="$1"; src="$2"; fb="$3"
frigate=$(python3 -c "import tomllib,pathlib as p;f=p.Path('config.toml');f=f if f.exists() else p.Path('config.example.toml');print(tomllib.loads(f.read_text()).get('frigate_url','http://127.0.0.1:5000'))")
[ -n "$name" ] && [ -n "$src" ] || { sed -n 2,5p "$0"; echo; echo "Frigate cameras:"; curl -s "$frigate/api/config" | python3 -c "import json,sys;print(' '.join('frigate:'+c for c in json.load(sys.stdin)['cameras']))" || echo "(Frigate not reachable at $frigate)"; exit 1; }
[ -f cameras.conf ] || grep '^#' cameras.example.conf > cameras.conf
grep -qE "^$name[[:space:]]" cameras.conf && { echo "$name is already in cameras.conf"; exit 1; }
f=$(./timelapse.py grab "$name" "$src") || { echo "Could not get a picture from $src. Not added."; exit 1; }
echo "Test picture OK: $f"
printf '%-13s %s %s\n' "$name" "$src" "$fb" >> cameras.conf
systemctl --user restart timelapse-capture || echo "(capture service not installed yet; see README)"
echo "Added $name. Its first sunrise/sunset video appears about an hour after the next sunrise/sunset."
