"""Clips made outside the hub (the coach's own ffmpeg scripts) added to the clip catalogue.

The manifest comes from scripts/clip-manifest.py (edited by hand if needed); `vh clips` uploads it with the files
and the server runs `volleyhub import-clips <manifest>`. The same file imported again updates its entry."""

import json
import shutil
from pathlib import Path

from . import config, db


def _match_id(team: str | None, date: str | None) -> int | None:
    if not team or not date:
        return None
    row = db.fetch_one("""
        select m.id from match m join team t on t.id in (m.home_team_id, m.visiting_team_id)
        where m.played_on = %s and t.name ilike %s order by m.id limit 1""", (date, team))
    return row and row["id"]


def import_manifest(path: Path) -> str:
    path = Path(path)
    m = json.loads(path.read_text())
    if m.get("version") != 1:
        raise ValueError("unknown manifest version")
    config.CLIP_DIR.mkdir(parents=True, exist_ok=True)
    added, linked, skipped = 0, 0, 0
    with db.conn() as c:
        for e in m["clips"]:
            if e.get("skip"):
                skipped += 1
                continue
            src = path.parent / "files" / f"{e['sha256']}.mp4"
            name = f"file-{e['sha256'][:24]}.mp4"
            if not (config.CLIP_DIR / name).exists():
                shutil.copyfile(src, config.CLIP_DIR / name)
            mid = _match_id(e.get("team"), e.get("date"))
            linked += mid is not None
            spec = {"version": 1, "source": "file", "file": e["file"], "team": e.get("team"), "date": e.get("date")}
            c.execute("""
                insert into clip (params_hash, title, description, tags, spec, status, storage_key, duration_s,
                                  created_by, source, match_ids, staff_only)
                values (%(h)s, %(title)s, %(desc)s, %(tags)s, %(spec)s, 'ready', %(key)s, %(dur)s, %(by)s, 'file',
                        %(mids)s, %(staff)s)
                on conflict (params_hash) do update set title = excluded.title, description = excluded.description,
                    tags = excluded.tags, spec = excluded.spec, duration_s = excluded.duration_s,
                    match_ids = excluded.match_ids, staff_only = excluded.staff_only""",
                {"h": f"file:{e['sha256']}", "title": e["title"], "desc": e.get("description"),
                 "tags": sorted({t.strip().lower() for t in e.get("tags", []) if t.strip()}), "spec": json.dumps(spec),
                 "key": name, "dur": e.get("duration_s"), "by": e.get("created_by"),
                 "mids": [mid] if mid else [], "staff": bool(e.get("staff_only"))})
            added += 1
    return f"{added} clips imported ({linked} linked to a match on the hub, the rest staff only), {skipped} skipped"
