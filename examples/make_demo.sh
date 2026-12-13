#!/usr/bin/env bash
# Builds a small vertical demo clip: flat background, two lines of burned-in
# captions sitting too low, and a quiet sine tone for audio.
#
#   ./examples/make_demo.sh examples/demo.mp4
#   python3 captioncheck.py examples/demo.mp4
set -euo pipefail

out="${1:-demo.mp4}"
W=1080
H=1920

filter=""
for y in 1180 1264; do
  for x in $(seq 120 90 750); do
    filter="${filter}drawbox=x=${x}:y=${y}:w=70:h=34:color=white:t=fill,"
  done
done
filter="${filter%,}"

ffmpeg -y -v error \
  -f lavfi -i "color=c=0x14181f:s=${W}x${H}:d=6:r=30" \
  -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=6" \
  -filter_complex "[0:v]${filter}[v];[1:a]volume=+2dB[a]" \
  -map "[v]" -map "[a]" \
  -c:v libx264 -preset veryfast -pix_fmt yuv420p -c:a aac -b:a 160k -t 6 "$out"

echo "wrote $out"
