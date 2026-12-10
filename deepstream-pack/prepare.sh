#!/usr/bin/env bash
# Converts the 11 demo clips to what cameras would send: H.264, keyframe every 2 s,
# main stream 1280x720 (about 2 Mbit/s) and substream 640x360 (about 700 kbit/s).
# At 25 fps into media/main and media/sub, and at 15 fps (cameras set to send less) into media/main_15fps and
# media/sub_15fps. FPS_LIST="25" makes only the 25 fps set. Skips files already made.
set -euo pipefail
cd "$(dirname "$0")"
for fps in ${FPS_LIST:-25 15}; do
  sfx=""; [ "$fps" = 25 ] || sfx="_${fps}fps"
  g=$((fps * 2))
  for s in main sub; do mkdir -p "media/$s$sfx"; done
  for f in data/clips/*.mp4; do
    n=$(basename "$f")
    [ -s "media/main$sfx/$n" ] || ffmpeg -loglevel error -y -i "$f" -an -vf "scale=1280:720,fps=$fps" -c:v libx264 -preset veryfast \
        -profile:v main -pix_fmt yuv420p -b:v 2M -g "$g" -bf 0 "media/main$sfx/$n"
    [ -s "media/sub$sfx/$n" ] || ffmpeg -loglevel error -y -i "$f" -an -vf "scale=640:360,fps=$fps" -c:v libx264 -preset veryfast \
        -profile:v main -pix_fmt yuv420p -b:v 700k -g "$g" -bf 0 "media/sub$sfx/$n"
  done
  echo "clips ready at $fps fps: $(ls "media/main$sfx" | wc -l) main, $(ls "media/sub$sfx" | wc -l) sub"
done
