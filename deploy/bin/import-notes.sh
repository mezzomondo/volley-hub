#!/usr/bin/env bash
# Replace a team's imported coach notes: s3://$BUCKET/<key> (JSON from vh notes) -> staff_note.
# The JSON goes to the api container on stdin and is not kept on the server.
#   import-notes.sh <notes/... .json key>
. "$(dirname "$0")/common.sh"
aws s3 cp --only-show-errors "s3://$BUCKET/$1" - | dc exec -T api volleyhub import-notes -
