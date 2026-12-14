"""Functions shared by REST and MCP. Every function takes the calling user and
only returns what that user may see."""

import hashlib
import json
import re
from decimal import Decimal

from psycopg import sql as pgsql

from . import auth, config, db
from .metrics import efficiency_sql
from .auth import User

SKILLS = ("Serve", "Reception", "Set", "Attack", "Block", "Dig", "Freeball")
MAX_ROWS = 500


class Forbidden(Exception):
    pass


class NotFound(Exception):
    pass


def _visible_matches_clause(user: User, alias: str = "m") -> tuple[str, dict]:
    if user.sees_all_teams:
        return "true", {}
    return (f"({alias}.home_team_id = any(%(user_teams)s) or {alias}.visiting_team_id = any(%(user_teams)s))",
            {"user_teams": list(user.team_ids)})


def _plain(rows: list[dict]) -> list[dict]:
    """JSON-friendly values."""
    out = []
    for r in rows:
        out.append({k: (float(v) if isinstance(v, Decimal) else v.isoformat() if hasattr(v, "isoformat") else v)
                    for k, v in r.items()})
    return out


def video_url(match_id: int, start: float, end: float) -> str:
    """Signed link to the match video file; the #t fragment makes players start (and stop) at the touch."""
    return f"{auth.signed_url(f'/media/videos/{match_id}')}#t={start:.0f},{end:.0f}"


# ------------------------------------------------------------------ catalogue

def list_teams(user: User) -> list[dict]:
    return db.fetch_all("select id, name, is_ours, gender, league from team order by is_ours desc, name")


def list_matches(user: User, team: str | None = None) -> list[dict]:
    vis, params = _visible_matches_clause(user)
    where = [vis]
    if team:
        where.append("(h.name ilike %(team)s or v.name ilike %(team)s)")
        params["team"] = f"%{team}%"
    rows = db.fetch_all(f"""
        select m.id, m.played_on, m.competition, h.name as home, v.name as visiting,
               m.home_sets, m.visiting_sets, m.set_scores,
               exists (select 1 from video where match_id = m.id) as has_video,
               (select string_agg(r ->> 'note', '; ') from video vv, jsonb_array_elements(vv.no_clips) r
                 where vv.match_id = m.id) as no_clips,
               (select string_agg(vv.set_lines_off, '; ') from video vv where vv.match_id = m.id) as set_lines_off
        from match m join team h on h.id = m.home_team_id join team v on v.id = m.visiting_team_id
        where {' and '.join(where)}
        order by m.played_on""", params)
    return _plain(rows)


def list_players(user: User, team: str | None = None) -> list[dict]:
    """Squad players of our teams (and, with team=opponent name, players seen against us)."""
    vis, params = _visible_matches_clause(user)
    params["team"] = f"%{team}%" if team else "%"
    rows = db.fetch_all(f"""
        select p.id, p.full_name, t.name as team,
               (select role from squad_member s where s.person_id = p.id and s.team_id = t.id
                order by season_id desc limit 1) as role,
               array_agg(distinct mp.shirt_number) as shirt_numbers,
               count(distinct mp.match_id) as matches
        from match_player mp
        join person p on p.id = mp.person_id
        join team t on t.id = mp.team_id
        join match m on m.id = mp.match_id
        where {vis} and t.name ilike %(team)s
        group by p.id, p.full_name, t.id, t.name
        order by t.name, p.full_name""", params)
    return _plain(rows)


def list_tags(user: User, match_id: int | None = None) -> list[dict]:
    vis, params = _visible_matches_clause(user)
    where = [vis]
    if match_id:
        where.append("m.id = %(match_id)s")
        params["match_id"] = match_id
    rows = db.fetch_all(f"""
        select g.id, g.match_id, m.played_on, g.set_number, g.label, g.video_time_s
        from tag g join match m on m.id = g.match_id
        where {' and '.join(where)} order by m.played_on, g.video_time_s""", params)
    for r in rows:
        if r["video_time_s"] is not None:
            t = float(r["video_time_s"])
            r["video_url"] = video_url(r["match_id"], max(0, t - 4), t + 4)
    return _plain(rows)


# ------------------------------------------------------------------ actions

ROTATION_EXPR = "case when a.team_id = m.home_team_id then r.home_setter_position else r.visiting_setter_position end"

# The team's own reception in the same possession as the touch (opponent blocks do not break it).
RECEPTION_QUALITY_EXPR = """(select rq.evaluation_code from action rq
    where rq.match_id = a.match_id and rq.point_id = a.point_id and rq.team_id = a.team_id and rq.skill = 'Reception'
      and rq.seq < a.seq and not exists (select 1 from action ox where ox.match_id = a.match_id
          and ox.point_id = a.point_id and ox.team_id <> a.team_id and ox.skill <> 'Block'
          and ox.seq > rq.seq and ox.seq < a.seq)
    order by rq.seq desc limit 1)"""


def _canonical_skill(skill: str) -> str:
    canonical = next((s for s in SKILLS if s.lower() == skill.lower()), None)
    if canonical is None:
        raise ValueError(f"skill must be one of {', '.join(SKILLS)}")
    return canonical


def _context_filters(where: list[str], params: dict, *, prev_skill=None, prev_evaluation=None, prev_skill_type=None,
                     serve_type=None, reception_evaluation=None, setter_position=None, late_set=None) -> None:
    """Rally context (needs aliases a = action, m = match, r = rally).

    prev_*: an earlier touch of the same team in the same possession (opponent blocks do not break it);
    for prev_skill='Serve' it is simply the rally's serve. serve_type / reception_evaluation describe the
    rally's serve and reception. setter_position is the rotation of the touch's team (setter in P1-P6).
    late_set: from 20 (12 in the fifth set) for either team.
    """
    if prev_skill:
        prev = _canonical_skill(prev_skill)
        cond = ["pv.match_id = a.match_id", "pv.point_id = a.point_id", "pv.seq < a.seq", "pv.skill = %(prev_skill)s"]
        params["prev_skill"] = prev
        if prev != "Serve":
            cond += ["pv.team_id = a.team_id",
                     """not exists (select 1 from action ox where ox.match_id = a.match_id and ox.point_id = a.point_id
                        and ox.team_id <> a.team_id and ox.skill <> 'Block' and ox.seq > pv.seq and ox.seq < a.seq)"""]
        if prev_evaluation:
            cond.append("pv.evaluation_code = any(%(prev_evaluation)s)")
            params["prev_evaluation"] = list(prev_evaluation)
        if prev_skill_type:
            cond.append("pv.skill_type ilike %(prev_skill_type)s")
            params["prev_skill_type"] = f"%{prev_skill_type}%"
        where.append(f"exists (select 1 from action pv where {' and '.join(cond)})")
    if serve_type:
        where.append("""exists (select 1 from action sv where sv.match_id = a.match_id and sv.point_id = a.point_id
                        and sv.skill = 'Serve' and sv.skill_type ilike %(serve_type)s)""")
        params["serve_type"] = f"%{serve_type}%"
    if reception_evaluation:
        where.append("""exists (select 1 from action rc where rc.match_id = a.match_id and rc.point_id = a.point_id
                        and rc.skill = 'Reception' and rc.evaluation_code = any(%(reception_evaluation)s))""")
        params["reception_evaluation"] = list(reception_evaluation)
    if setter_position:
        where.append(f"{ROTATION_EXPR} = %(setter_position)s")
        params["setter_position"] = int(setter_position)
    if late_set:
        where.append("greatest(r.home_score_start, r.visiting_score_start) >= case when r.set_number = 5 then 12 else 20 end")


def _zone_filters(where: list[str], params: dict, start_zone, end_zone, end_cone, end_subzone) -> None:
    """Court zones are 1-9. A scout records the attack direction as end_zone or as end_cone, not both."""
    for col, value in (("start_zone", start_zone), ("end_zone", end_zone), ("end_cone", end_cone)):
        if value is not None:
            where.append(f"a.{col} = %({col})s")
            params[col] = int(value)
    if end_subzone:
        where.append("a.end_subzone = %(end_subzone)s")
        params["end_subzone"] = end_subzone.upper()


def search_actions(user: User, *, player: str | None = None, team: str | None = None,
                   opponent: str | None = None, match_id: int | None = None, skill: str | None = None,
                   evaluation: list[str] | None = None, skill_type: str | None = None,
                   attack_code: str | None = None, set_number: int | None = None,
                   phase: str | None = None, start_zone: int | None = None, end_zone: int | None = None,
                   end_cone: int | None = None, end_subzone: str | None = None, prev_skill: str | None = None, prev_evaluation: list[str] | None = None,
                   prev_skill_type: str | None = None, serve_type: str | None = None,
                   reception_evaluation: list[str] | None = None, setter_position: int | None = None,
                   late_set: bool | None = None, 
                   limit: int = 100) -> list[dict]:
    vis, params = _visible_matches_clause(user)
    where = [vis]
    _zone_filters(where, params, start_zone, end_zone, end_cone, end_subzone)
    _context_filters(where, params, prev_skill=prev_skill, prev_evaluation=prev_evaluation,
                     prev_skill_type=prev_skill_type, serve_type=serve_type,
                     reception_evaluation=reception_evaluation, setter_position=setter_position, late_set=late_set)
    if player:
        where.append("(p.full_name ilike %(player)s or %(player_exact)s ilike any(p.aliases))")
        params.update(player=f"%{player}%", player_exact=player)
    if team:
        where.append("t.name ilike %(team)s")
        params["team"] = f"%{team}%"
    if opponent:
        where.append("""exists (select 1 from team o where o.id in (m.home_team_id, m.visiting_team_id)
                        and o.id <> a.team_id and o.name ilike %(opponent)s)""")
        params["opponent"] = f"%{opponent}%"
    if match_id:
        where.append("a.match_id = %(match_id)s")
        params["match_id"] = match_id
    if skill:
        canonical = next((s for s in SKILLS if s.lower() == skill.lower()), None)
        if canonical is None:
            raise ValueError(f"skill must be one of {', '.join(SKILLS)}")
        where.append("a.skill = %(skill)s")
        params["skill"] = canonical
    if evaluation:
        where.append("a.evaluation_code = any(%(evaluation)s)")
        params["evaluation"] = list(evaluation)
    if skill_type:
        where.append("a.skill_type ilike %(skill_type)s")
        params["skill_type"] = f"%{skill_type}%"
    if attack_code:
        where.append("a.attack_code = %(attack_code)s")
        params["attack_code"] = attack_code.upper()
    if set_number:
        where.append("a.set_number = %(set_number)s")
        params["set_number"] = set_number
    if phase:
        where.append("a.phase ilike %(phase)s")
        params["phase"] = phase
    params["limit"] = max(1, min(int(limit), MAX_ROWS))
    rows = db.fetch_all(f"""
        select a.id, a.match_id, m.played_on, h.name as home, v.name as visiting, a.set_number,
               a.home_score_start as home_score, a.visiting_score_start as visiting_score,
               t.name as team, a.shirt_number, p.full_name as player,
               a.skill, a.skill_type, a.evaluation_code, a.evaluation, a.attack_code, a.set_code,
               a.start_zone, a.end_zone, a.end_zone_source, a.end_subzone, a.end_cone,
               a.start_x, a.start_y, a.end_x, a.end_y, a.phase, {ROTATION_EXPR} as setter_position, a.video_time_s, a.code,
               exists (select 1 from video where match_id = a.match_id) as has_video
        from action a
        join match m on m.id = a.match_id
        join team h on h.id = m.home_team_id
        join team v on v.id = m.visiting_team_id
        join team t on t.id = a.team_id
        left join person p on p.id = a.person_id
        join rally r on r.match_id = a.match_id and r.point_id = a.point_id
        where {' and '.join(where)}
        order by m.played_on, a.seq
        limit %(limit)s""", params)
    for r in rows:
        if r["has_video"] and r["video_time_s"] is not None:
            t = float(r["video_time_s"])
            r["video_url"] = video_url(r["match_id"], max(0, t - 4), t + 4)
    return _plain(rows)


def stats(user: User, *, skill: str, group_by: str = "player", player: str | None = None,
          team: str | None = None, opponent: str | None = None, match_id: int | None = None,
          skill_type: str | None = None, attack_code: str | None = None, start_zone: int | None = None,
          end_zone: int | None = None, end_cone: int | None = None, end_subzone: str | None = None,
          phase: str | None = None, prev_skill: str | None = None, prev_evaluation: list[str] | None = None,
          prev_skill_type: str | None = None, serve_type: str | None = None,
          reception_evaluation: list[str] | None = None, setter_position: int | None = None,
          late_set: bool | None = None) -> list[dict]:
    """Counts per evaluation code plus the usual percentages for one skill."""
    groups = {
        "player": [("p.full_name", "player"), ("t.name", "team")],
        "team": [("t.name", "team")],
        "match": [("m.played_on", "played_on"), ("h.name", "home"), ("v.name", "visiting")],
        "skill_type": [("a.skill_type", "skill_type")],
        "attack_code": [("a.attack_code", "attack_code")],
        "set_number": [("a.set_number", "set_number")],
        "start_zone": [("a.start_zone", "start_zone")],
        "end_zone": [("a.end_zone", "end_zone")],
        "end_cone": [("a.end_cone", "end_cone")],
        "end_subzone": [("a.end_subzone", "end_subzone")],
        "direction": [("a.start_zone", "start_zone"), ("a.end_zone", "end_zone"), ("a.end_cone", "end_cone")],
        "rotation": [(ROTATION_EXPR, "setter_position")],
        "phase": [("a.phase", "phase")],
        "reception_quality": [(RECEPTION_QUALITY_EXPR, "reception_quality")],
    }
    keys = [k.strip() for k in group_by.split(",") if k.strip()]
    unknown = [k for k in keys if k not in groups]
    if not keys or unknown:
        raise ValueError(f"group_by: one or more (comma separated) of {', '.join(groups)}")
    canonical = _canonical_skill(skill)
    vis, params = _visible_matches_clause(user)
    where = [vis, "a.skill = %(skill)s"]
    params["skill"] = canonical
    _zone_filters(where, params, start_zone, end_zone, end_cone, end_subzone)
    _context_filters(where, params, prev_skill=prev_skill, prev_evaluation=prev_evaluation,
                     prev_skill_type=prev_skill_type, serve_type=serve_type,
                     reception_evaluation=reception_evaluation, setter_position=setter_position, late_set=late_set)
    if phase:
        where.append("a.phase ilike %(phase)s")
        params["phase"] = phase
    for key, clause, value in (
        ("player", "p.full_name ilike %(player)s", f"%{player}%" if player else None),
        ("team", "t.name ilike %(team)s", f"%{team}%" if team else None),
        ("match_id", "a.match_id = %(match_id)s", match_id),
        ("skill_type", "a.skill_type ilike %(skill_type)s", f"%{skill_type}%" if skill_type else None),
        ("attack_code", "a.attack_code = %(attack_code)s", attack_code.upper() if attack_code else None),
    ):
        if value:
            where.append(clause)
            params[key] = value
    if opponent:
        where.append("""exists (select 1 from team o where o.id in (m.home_team_id, m.visiting_team_id)
                        and o.id <> a.team_id and o.name ilike %(opponent)s)""")
        params["opponent"] = f"%{opponent}%"
    cols = list(dict.fromkeys(c for k in keys for c in groups[k]))
    select_cols = ", ".join(f"{expr} as {name}" for expr, name in cols)
    group_cols = ", ".join(expr for expr, _ in cols)
    result = db.fetch_all(f"""
        select {select_cols},
               count(*) as total,
               count(*) filter (where a.evaluation_code = '#') as "#",
               count(*) filter (where a.evaluation_code = '+') as "+",
               count(*) filter (where a.evaluation_code = '!') as "!",
               count(*) filter (where a.evaluation_code = '-') as "-",
               count(*) filter (where a.evaluation_code = '/') as "/",
               count(*) filter (where a.evaluation_code = '=') as "=",
               round(100.0 * count(*) filter (where a.evaluation_code = '#') / count(*), 1) as pct_perfect_or_point,
               round(100.0 * count(*) filter (where a.evaluation_code in ('#', '+')) / count(*), 1) as pct_positive,
               round(100.0 * count(*) filter (where a.evaluation_code = '=') / count(*), 1) as pct_error,
               {efficiency_sql(canonical, "a.evaluation_code")} as efficiency
        from action a
        join match m on m.id = a.match_id
        join team h on h.id = m.home_team_id
        join team v on v.id = m.visiting_team_id
        join team t on t.id = a.team_id
        left join person p on p.id = a.person_id
        join rally r on r.match_id = a.match_id and r.point_id = a.point_id
        where {' and '.join(where)}
        group by {group_cols}
        order by total desc""", params)
    return _plain(result)


# ------------------------------------------------------------------ clips

def _clip_public(row: dict) -> dict:
    out = {k: row[k] for k in ("id", "title", "caption", "description", "tags", "status", "duration_s", "source",
                               "matches", "players", "skills", "created_by", "created_at", "error")
           if row.get(k) not in (None, [], "")}
    if row.get("analysis"):
        out["set_flights"] = row["analysis"]
    if row.get("status") == "ready":
        out["url"] = auth.signed_url(f"/media/clips/{row['id']}.mp4")
    return _plain([out])[0]


def _default_caption(a: dict) -> str:
    who = f"#{a['shirt_number']} {a['player']}" if a.get("player") else a["team"]
    what = " ".join(x for x in (a["skill"], a.get("evaluation") or a.get("evaluation_code") or "") if x)
    return (f"Set {a['set_number']}   {a['home']} {a['home_score']}-{a['visiting_score']} {a['visiting']}"
            f"   {who} - {what}")


# The set before an attack: the previous touch of the same team when it is a Set; otherwise the setter on court
# (rally lineup at the setter's position), flagged as inferred.
_SET_INFO = """
    select case when prev.skill = 'Set' then prev.video_time_s end as set_time,
           coalesce(sp.aliases[1], split_part(sp.full_name, ' ', 1)) as setter,
           prev.skill is distinct from 'Set' as setter_inferred
    from (select 1) one
    left join lateral (select x.skill, x.video_time_s, x.person_id from action x
                       where x.match_id = a.match_id and x.point_id = a.point_id and x.team_id = a.team_id
                         and x.seq < a.seq order by x.seq desc limit 1) prev on true
    left join rally r on r.match_id = a.match_id and r.point_id = a.point_id
    left join match_player mp on mp.match_id = a.match_id and mp.team_id = a.team_id
         and mp.shirt_number = case when a.team_id = m.home_team_id then r.home_lineup[r.home_setter_position]
                                    else r.visiting_lineup[r.visiting_setter_position] end
    left join person sp on sp.id = case when prev.skill = 'Set' then prev.person_id else mp.person_id end"""


def _drop_no_clip(segments: list[dict], set_lines: bool = False) -> tuple[list[dict], list[dict], list[int]]:
    """Leave out segments that overlap a part of the video marked unusable (video.no_clips), and with set
    lines the matches whose camera does not allow them (video.set_lines_off)."""
    ids = sorted({x["match_id"] for x in segments})
    ranges: dict[int, list] = {}
    for r in db.fetch_all("select match_id, no_clips, set_lines_off from video where match_id = any(%s)", (ids,)):
        ranges.setdefault(r["match_id"], []).extend(r["no_clips"] or [])
        if set_lines and r["set_lines_off"]:
            ranges[r["match_id"]].append({"from_s": 0, "to_s": 1e9, "lines_off": True,
                                          "note": "no set lines for this match: " + r["set_lines_off"]
                                                  + " (give set_checks to use touches checked on the frames)"})
    keep, skipped = [], []
    for x in segments:
        bad = next((g for g in ranges.get(x["match_id"], [])
                    if not (g.get("lines_off") and (x.get("check") or {}).get("set_s") is not None)
                    if x["start"] < float(g["to_s"]) and x["end"] > float(g["from_s"])), None)
        if bad:
            item = {"action_id": x.get("action_id") or x.get("_aid"), "tag_id": x.get("_tid"),
                    "reason": bad.get("note") or "video not usable here"}
            skipped.append({k: v for k, v in item.items() if v is not None})
        else:
            keep.append(x)
    kept_ids = [x.get("action_id") or x.get("_aid") for x in keep]
    keep = [{k: v for k, v in x.items() if k not in ("_aid", "_tid")} for x in keep]   # not part of the hash
    return keep, skipped, [i for i in kept_ids if i]


def create_clip(user: User, *, action_ids: list[int] | None = None, tag_ids: list[int] | None = None,
                caption: str | None = None, title: str | None = None, before_s: float = 4.0,
                after_s: float = 4.0, slow_motion: bool = True,
                skill_offsets: dict[str, float] | None = None, set_lines: bool = False,
                set_freeze_s: float = 3.0, set_checks: dict | None = None) -> dict:
    """Queue a clip made of one segment per action/tag. The same request returns the same clip.
    set_lines: attacks only; each segment runs from before the set to after the attack, and the worker draws
    the set's flight and times it (setlines.py)."""
    action_ids = list(dict.fromkeys(action_ids or []))
    tag_ids = list(dict.fromkeys(tag_ids or []))
    checks = {}
    for k, v in (set_checks or {}).items():   # touches checked on the frames (video seconds), per action
        if not isinstance(v, dict):
            raise ValueError("set_checks: {action_id: {set_s, attack_s?, attacker_xy?}}")
        c = {"set_s": float(v["set_s"])} if v.get("set_s") is not None else {}
        if v.get("attack_s") is not None:
            c["attack_s"] = float(v["attack_s"])
        if v.get("attacker_xy") is not None:
            c["attacker_xy"] = [float(v["attacker_xy"][0]), float(v["attacker_xy"][1])]
        if c:
            checks[int(k)] = c
    if not action_ids and not tag_ids:
        raise ValueError("give action_ids and/or tag_ids")
    if len(action_ids) + len(tag_ids) > 60:
        raise ValueError("at most 60 segments per clip")
    offsets = dict(config.CLIP_SKILL_OFFSETS if skill_offsets is None else skill_offsets)
    offsets = {_canonical_skill(k): max(-10.0, min(float(v), 10.0)) for k, v in offsets.items()}
    before_s = max(0.0, min(float(before_s), 30.0))
    after_s = max(0.0, min(float(after_s), 30.0))
    vis, params = _visible_matches_clause(user)

    segments: list[dict] = []
    if action_ids:
        params["ids"] = action_ids
        rows = db.fetch_all(f"""
            select a.id, a.match_id, a.set_number, a.home_score_start as home_score,
                   a.visiting_score_start as visiting_score, h.name as home, v.name as visiting,
                   t.name as team, a.shirt_number, p.full_name as player, a.skill, a.evaluation,
                   a.evaluation_code, a.video_time_s, vid.storage_key, vid.calibration, a.team_id,
                   a.start_zone, set_info.set_time, set_info.setter, set_info.setter_inferred
            from action a
            join match m on m.id = a.match_id
            join team h on h.id = m.home_team_id join team v on v.id = m.visiting_team_id
            join team t on t.id = a.team_id
            left join person p on p.id = a.person_id
            left join video vid on vid.match_id = a.match_id
            left join lateral ({_SET_INFO}) set_info on true
            where a.id = any(%(ids)s) and {vis}""", params)
        found = {r["id"]: r for r in rows}
        missing = [i for i in action_ids if i not in found]
        if missing:
            raise NotFound(f"actions not found or not visible: {missing}")
        for i in action_ids:
            r = found[i]
            if not r["storage_key"] or r["video_time_s"] is None:
                raise ValueError(f"action {i} has no video")
            t = float(r["video_time_s"]) + offsets.get(r["skill"], 0.0)  # recorded late? shift per skill
            if set_lines:
                seg = {"match_id": r["match_id"], "video": r["storage_key"], "caption": caption or _default_caption(r),
                       "action_id": i}
                if r["skill"] == "Attack":
                    ts = (float(r["set_time"]) + offsets.get("Set", 0.0)) if r["set_time"] is not None else t - 1.5
                    if not 0 <= t - ts <= 4:
                        ts = t - 1.5   # scout times out of order: trust the attack
                    chk = checks.get(i)
                    if chk:   # checked by eye: these win
                        seg["check"] = chk
                        ts = chk.get("set_s", ts)
                        t = chk.get("attack_s", t)
                    seg.update({"start": round(max(0.0, ts - 3.0), 2), "end": round(t + 2.5, 2),
                                "set_hint": round(ts, 2), "attack_hint": round(t, 2), "zone": r["start_zone"],
                                "set_number": r["set_number"], "team_id": r["team_id"], "setter": r["setter"],
                                "setter_inferred": bool(r["setter_inferred"]), "calibration": r["calibration"]})
                else:
                    seg.update({"start": round(max(0.0, t - before_s), 2), "end": round(t + after_s, 2)})
                segments.append(seg)
                continue
            segments.append({"match_id": r["match_id"], "video": r["storage_key"],
                             "start": round(max(0.0, t - before_s), 2), "end": round(t + after_s, 2),
                             "slowmo": [round(max(0.0, t - 1), 2), round(t + 1, 2)] if slow_motion else None,
                             "caption": caption or _default_caption(r), "_aid": i})
    if tag_ids:
        params["tag_ids"] = tag_ids
        rows = db.fetch_all(f"""
            select g.id, g.match_id, g.label, g.set_number, g.video_time_s, vid.storage_key
            from tag g join match m on m.id = g.match_id left join video vid on vid.match_id = g.match_id
            where g.id = any(%(tag_ids)s) and {vis}""", params)
        found = {r["id"]: r for r in rows}
        missing = [i for i in tag_ids if i not in found]
        if missing:
            raise NotFound(f"tags not found or not visible: {missing}")
        for i in tag_ids:
            r = found[i]
            if not r["storage_key"] or r["video_time_s"] is None:
                raise ValueError(f"tag {i} has no video")
            t = float(r["video_time_s"])
            segments.append({"match_id": r["match_id"], "video": r["storage_key"],
                             "start": round(max(0.0, t - before_s), 2), "end": round(t + after_s, 2),
                             "slowmo": [round(max(0.0, t - 1), 2), round(t + 1, 2)] if slow_motion else None,
                             "caption": caption or f"Set {r['set_number']}   {r['label']}", "_tid": i})

    segments, skipped, kept_actions = _drop_no_clip(segments, set_lines)
    if not segments:
        raise ValueError("no usable video for these actions: " + "; ".join(sorted({x["reason"] for x in skipped})))
    spec = {"version": 1, "segments": segments}
    if set_lines:
        if not action_ids or tag_ids:
            raise ValueError("set_lines works on attack actions (action_ids), not tags")
        spec["set_lines"] = True
        spec["set_freeze_s"] = round(max(0.0, min(float(set_freeze_s), 10.0)), 1)
        spec["set_zoom"] = "attacker"   # renderer version: the freeze zooms on who receives the set
    params_hash = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    with db.conn() as c:
        row = c.execute("select * from clip where params_hash = %s", (params_hash,)).fetchone()
        if row and row["status"] == "failed":
            row = c.execute("update clip set status = 'queued', error = null where id = %s returning *",
                            (row["id"],)).fetchone()
        if row is None:
            row = c.execute("""
                insert into clip (params_hash, title, caption, spec, created_by, match_ids)
                values (%s, %s, %s, %s, %s, %s) returning *""",
                (params_hash, title, caption, json.dumps(spec), user.name,
                 sorted({s["match_id"] for s in segments}))).fetchone()
            if action_ids:
                c.execute("insert into clip_action (clip_id, action_id) select %s, unnest(%s::bigint[])",
                          (row["id"], kept_actions))
    out = _clip_public(row)
    if skipped:
        out["skipped"] = skipped
    return out


def _visible_match_ids(user: User) -> list[int]:
    vis, params = _visible_matches_clause(user)
    return [r["id"] for r in db.fetch_all(f"select m.id from match m where {vis}", params)]


def _clip_visible(user: User, clip_id: int) -> dict:
    """Players see a clip only when every match in it is one of their teams' (files with no match: staff only)."""
    row = db.fetch_one("select * from clip where id = %s", (clip_id,))
    if row is None:
        raise NotFound(f"clip {clip_id} not found")
    if not user.sees_all_teams:
        ids = set(row["match_ids"] or [])
        if row["staff_only"] or not ids or not ids <= set(_visible_match_ids(user)):
            raise NotFound(f"clip {clip_id} not found")
    return row


_CLIP_CATALOGUE = """
    with c as (
        select c.*,
               (select array_agg(distinct p.full_name order by p.full_name) from clip_action ca
                  join action a on a.id = ca.action_id join person p on p.id = a.person_id
                 where ca.clip_id = c.id) as players,
               (select array_agg(distinct a.skill order by a.skill) from clip_action ca
                  join action a on a.id = ca.action_id where ca.clip_id = c.id) as skills,
               (select array_agg(m.played_on || ' ' || h.name || ' v ' || v.name order by m.played_on)
                  from match m join team h on h.id = m.home_team_id join team v on v.id = m.visiting_team_id
                 where m.id = any(c.match_ids)) as matches,
               (select array_agg(distinct m.season_id) from match m where m.id = any(c.match_ids)) as seasons,
               (select min(m.played_on) from match m where m.id = any(c.match_ids)) as first_date,
               (select max(m.played_on) from match m where m.id = any(c.match_ids)) as last_date
        from clip c
    )
    select *, to_tsvector('simple', concat_ws(' ', title, caption, description, array_to_string(tags, ' '),
                                              array_to_string(players, ' '), array_to_string(skills, ' '),
                                              array_to_string(matches, ' '))) as doc
    from c"""


def search_clips(user: User, text: str | None = None, player: str | None = None, team: str | None = None,
                 match_id: int | None = None, skill: str | None = None, tag: str | None = None,
                 season: str | None = None, date_from: str | None = None, date_to: str | None = None,
                 created_by: str | None = None, mine: bool = False, limit: int = 50) -> list[dict]:
    """The clip catalogue, best match first (newest first without text)."""
    words = re.findall(r"\w+", text or "")
    where, params = ["true"], {"limit": max(1, min(int(limit), MAX_ROWS))}
    if words:
        params["q"] = " | ".join(f"{w.lower()}:*" for w in words[:12])
        params["like"] = f"%{text.strip()}%"
        where.append("(doc @@ to_tsquery('simple', %(q)s) or concat_ws(' ', title, caption, description) ilike %(like)s)")
    for key, value, cond in (
            ("player", player, "array_to_string(players, '|') ilike %(player)s"),
            ("team", team, "array_to_string(matches, '|') ilike %(team)s"),
            ("skill", skill, "array_to_string(skills, '|') ilike %(skill)s"),
            ("tag", tag, "array_to_string(tags, '|') ilike %(tag)s"),
            ("created_by", created_by, "created_by ilike %(created_by)s")):
        if value:
            where.append(cond)
            params[key] = f"%{value}%"
    if match_id is not None:
        where.append("%(match_id)s = any(match_ids)"); params["match_id"] = int(match_id)
    if season:
        where.append("%(season)s = any(seasons)"); params["season"] = season
    if date_from:
        where.append("last_date >= %(df)s::date"); params["df"] = date_from
    if date_to:
        where.append("first_date <= %(dt)s::date"); params["dt"] = date_to
    if mine:
        where.append("created_by = %(me)s"); params["me"] = user.name
    if not user.sees_all_teams:
        where.append("not staff_only and cardinality(match_ids) > 0 and match_ids <@ %(vis)s::int[]")
        params["vis"] = _visible_match_ids(user)
    rank = "ts_rank(doc, to_tsquery('simple', %(q)s)) desc, " if words else ""
    rows = db.fetch_all(f"select * from ({_CLIP_CATALOGUE}) x where {' and '.join(where)} "
                        f"order by {rank}created_at desc limit %(limit)s", params)
    return [_clip_public(r) for r in rows]


def list_clips(user: User, mine: bool = False, limit: int = 50) -> list[dict]:
    return search_clips(user, mine=mine, limit=limit)


def update_clip(user: User, clip_id: int, title: str | None = None, description: str | None = None,
                tags: list[str] | None = None, staff_only: bool | None = None) -> dict:
    """Staff, or whoever made the clip: rename it, describe it, tag it (replaces the tags)."""
    row = _clip_visible(user, clip_id)
    if not user.is_staff and row["created_by"] != user.name:
        raise Forbidden("only staff or the clip's author can change it")
    if staff_only is not None and not user.is_staff:
        raise Forbidden("only staff can change who sees a clip")
    clean = None if tags is None else sorted({t.strip().lower() for t in tags if t and t.strip()})
    with db.conn() as c:
        c.execute("""update clip set title = coalesce(%s, title), description = coalesce(%s, description),
                     tags = coalesce(%s, tags), staff_only = coalesce(%s, staff_only) where id = %s""",
                  (title, description, clean, staff_only, clip_id))
    return get_clip(user, clip_id)


def get_clip(user: User, clip_id: int) -> dict:
    _clip_visible(user, clip_id)
    return _clip_public(db.fetch_one(f"select * from ({_CLIP_CATALOGUE}) x where id = %s", (clip_id,)))


# ------------------------------------------------------------------ staff

def run_query(user: User, sql: str, limit: int = 200) -> list[dict]:
    """Read-only SQL for staff, executed as a role that cannot see users or staff notes."""
    if not user.is_staff:
        raise Forbidden("only staff can run SQL")
    with db.conn() as c:
        with c.transaction():
            c.execute("set transaction read only")
            c.execute("set local role volleyhub_reader")
            c.execute("set local statement_timeout = '10s'")
            cur = c.execute(pgsql.SQL(sql))  # noqa: S608 - read-only role, read-only transaction
            rows = cur.fetchmany(max(1, min(limit, 2000))) if cur.description else []
    return _plain(rows)


def staff_notes(user: User, *, player: str | None = None, team: str | None = None, area: str | None = None,
                since: str | None = None, kind: str = "all") -> list[dict]:
    """Coach notes, newest first: on players (player set) and on the whole team (player null). Staff only."""
    if not user.is_staff:
        raise Forbidden("staff only")
    if kind not in ("all", "player", "team"):
        raise ValueError("kind must be all, player or team")
    where, params = ["true"], {}
    if player:
        where.append("(p.full_name ilike %(player)s or exists (select 1 from unnest(p.aliases) a where a ilike %(player)s))")
        params["player"] = f"%{player}%"
    if team:
        where.append("t.name ilike %(team)s")
        params["team"] = f"%{team}%"
    if area:
        where.append("n.area ilike %(area)s")
        params["area"] = f"%{area}%"
    if since:
        where.append("n.noted_on >= %(since)s::date")
        params["since"] = since
    if kind == "player" or player:
        where.append("n.person_id is not null")
    elif kind == "team":
        where.append("n.person_id is null")
    return _plain(db.fetch_all(f"""
        select n.noted_on, p.full_name as player, t.name as team, n.area, n.body as note
        from staff_note n left join person p on p.id = n.person_id left join team t on t.id = n.team_id
        where {" and ".join(where)}
        order by n.noted_on desc, p.full_name nulls first, n.id""", params))


def import_notes(team: str, players: list[dict], team_notes: list[dict]) -> str:
    """Replace the imported notes of one team: players [{date, player, area, note}], team [{date, area, note}].
    Players are matched by full name or alias, never by shirt number; unknown names are reported, not created."""
    with db.conn() as c:
        row = c.execute("select id from team where name = %s", (team,)).fetchone()
        if row is None:
            raise ValueError(f"unknown team: {team}")
        team_id = row["id"]
        people = {}
        for r in c.execute("select id, full_name, aliases from person").fetchall():
            for n in [r["full_name"], *r["aliases"]]:
                people.setdefault(n.strip().lower(), r["id"])
        unknown = sorted({n["player"] for n in players if n["player"].strip().lower() not in people})
        if unknown:
            raise ValueError("unknown players (add them with vh squad, or as aliases): " + ", ".join(unknown))
        c.execute("delete from staff_note where team_id = %s and created_by = 'import'", (team_id,))
        rows = [(people[n["player"].strip().lower()], n) for n in players] + [(None, n) for n in team_notes]
        for pid, n in rows:
            c.execute("""insert into staff_note (person_id, team_id, noted_on, area, body, created_by)
                         values (%s, %s, %s, %s, %s, 'import')""",
                      (pid, team_id, n["date"], n.get("area") or None, n["note"]))
    return f"{team}: {len(players)} player notes, {len(team_notes)} team notes"
