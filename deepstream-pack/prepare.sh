#!/usr/bin/env bash
# Converts the 11 demo clips to what cameras would send: 25 fps H.264, keyframe every 2 s,
# main stream 1280x720 (about 2 Mbit/s) and substream 640x360 (about 700 kbit/s). Skips files already made.
set -euo pipefail
cd "$(dirname "$0")"
for s in main sub; do mkdir -p "media/$s"; done
for f in data/clips/*.mp4; do
  n=$(basename "$f")
  [ -s "media/main/$n" ] || ffmpeg -loglevel error -y -i "$f" -an -vf "scale=1280:720,fps=25" -c:v libx264 -preset veryfast \
      -profile:v main -pix_fmt yuv420p -b:v 2M -g 50 -bf 0 "media/main/$n"
  [ -s "media/sub/$n" ] || ffmpeg -loglevel error -y -i "$f" -an -vf "scale=640:360,fps=25" -c:v libx264 -preset veryfast \
      -profile:v main -pix_fmt yuv420p -b:v 700k -g 50 -bf 0 "media/sub/$n"
done
echo "clips ready: $(ls media/main | wc -l) main, $(ls media/sub | wc -l) sub"
