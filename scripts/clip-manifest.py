"""List the clips made outside the hub so `vh clips` can add them to the catalogue.

    python3 -I scripts/clip-manifest.py ~/Documents/Onyx/2026-27 > clips.json

Looks for *.mp4 in <team folder>/partite/<YYYY-MM-DD>_<opponent>/clip/ (subfolders too) and
<team folder>/analisi/clip/. Team folder "Onyx_NVL" is the hub team "Onyx NVL". Title, tags and team/date come from
the path; edit the JSON before publishing (better titles, description, tags, "skip": true, "staff_only": true).
Files in folders called _to_delete, and check_* files, start with "skip": true."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

MATCH_DIR = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})_(?P<opp>.+)$")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def duration(path: Path) -> float | None:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                              str(path)], capture_output=True, text=True, timeout=30).stdout.strip()
        return round(float(out), 1)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def entry(root: Path, f: Path, by: str) -> dict:
    rel = f.relative_to(root)
    team_dir = rel.parts[0]
    team = team_dir.replace("_", " ")
    date = opp = None
    tags = []
    if rel.parts[1] == "partite" and (m := MATCH_DIR.match(rel.parts[2])):
        date, opp = m["date"], m["opp"].replace("_", " ")
        tags.append(opp.lower())
    else:
        tags.append("stagione")
    if "contenuti" in rel.parts:
        tags.append("contenuti")
    title = re.sub(r"\s+", " ", f.stem.replace("_", " ")).strip()
    title = f"{title} ({team}{f' v {opp}, {date}' if opp else ''})"
    e = {"file": rel.as_posix(), "title": title, "description": None, "tags": tags, "team": team, "date": date,
         "created_by": by, "duration_s": duration(f), "sha256": sha256(f)}
    if "_to_delete" in rel.parts or f.stem.lower().startswith("check"):
        e["skip"] = True
    return e


def main() -> None:
    root = Path(sys.argv[1]).expanduser()
    by = sys.argv[2] if len(sys.argv) > 2 else "Miki Fossati"
    files = sorted(p for p in root.glob("*/**/clip/**/*.mp4") if p.is_file())
    clips = [entry(root, f, by) for f in files]
    json.dump({"version": 1, "root": str(root), "clips": clips}, sys.stdout, ensure_ascii=False, indent=1)
    print(f"{len(clips)} clips, {sum(1 for c in clips if c.get('skip'))} marked skip", file=sys.stderr)


if __name__ == "__main__":
    main()
