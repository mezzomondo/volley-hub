#!/usr/bin/env bash
# Add clips made outside the hub: s3://$BUCKET/clip-import/ (manifest.json + files/<sha256>.mp4) -> catalogue.
. "$(dirname "$0")/common.sh"
mkdir -p "$DATA_DIR/clips/import"
aws s3 sync --only-show-errors --delete "s3://$BUCKET/clip-import/" "$DATA_DIR/clips/import/"
dc exec -T api volleyhub import-clips /data/clips/import/manifest.json
