#!/usr/bin/env bash
# Replace a team's imported coach notes: s3://$BUCKET/<key> (JSON from vh notes) -> staff_note.
#   import-notes.sh <notes/... .json key>
. "$(dirname "$0")/common.sh"
key=$1
mkdir -p "$(dirname "$DATA_DIR/$key")"
aws s3 cp --only-show-errors "s3://$BUCKET/$key" "$DATA_DIR/$key"
dc exec -T api volleyhub import-notes "/data/$key"
rm -f "$DATA_DIR/$key"
