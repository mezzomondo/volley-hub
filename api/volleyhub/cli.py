"""Admin commands.

    volleyhub create-user --name "Casey Hudson" --role player --team "Onyx NVL"
    volleyhub list-users
    volleyhub revoke --name "Casey Hudson"
    volleyhub rotate-token --name "Casey Hudson"
"""

import argparse
import json
import sys

from . import analysis, auth, db, oauth


def _team_ids(names: list[str]) -> list[int]:
    ids = []
    for n in names:
        row = db.fetch_one("select id from team where name = %s", (n,))
        if row is None:
            sys.exit(f"unknown team: {n}")
        ids.append(row["id"])
    return ids


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="volleyhub")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("--name", required=True)
    c.add_argument("--role", required=True, choices=["player", "staff", "admin"])
    c.add_argument("--team", action="append", default=[], help="repeatable; required for players")
    sub.add_parser("list-users")
    r = sub.add_parser("revoke")
    r.add_argument("--name", required=True)
    t = sub.add_parser("rotate-token")
    t.add_argument("--name", required=True)
    k = sub.add_parser("scout-check", help="list scouting inconsistencies of one match")
    k.add_argument("--match-id", type=int)
    k.add_argument("--source-file", help="the .dvw file name the match was loaded from")
    sc = sub.add_parser("set-competition", help="name the competition of a match (kept when the match is reloaded)")
    sc.add_argument("--match-id", type=int, required=True)
    sc.add_argument("--competition", required=True)
    st = sub.add_parser("set-serve-types", help="serve types a player really uses (scout-check flags only others)")
    st.add_argument("--name", required=True)
    st.add_argument("--types", required=True, help='comma separated, e.g. "Jump serve,Jump-float serve"; "" to clear')
    il = sub.add_parser("import-library", help="load a season of the drill library (bundle from scripts/library-bundle.py)")
    il.add_argument("bundle")
    cal = sub.add_parser("set-calibration", help="where the net is in a match video (for set lines)")
    cal.add_argument("--match-id", type=int, required=True)
    cal.add_argument("--left", type=int, required=True, help="x of the left post in the 1280x720 frame")
    cal.add_argument("--right", type=int, required=True, help="x of the right post")
    cal.add_argument("--net-y", type=int, required=True, help="y of the net top")
    cal.add_argument("--left-base", type=int, required=True, help="y of the left post's base (floor)")
    cal.add_argument("--right-base", type=int, required=True, help="y of the right post's base (floor)")
    nc = sub.add_parser("no-clips", help="mark part of a match video as unusable for clips (stats stay)")
    nc.add_argument("--match-id", type=int, required=True)
    nc.add_argument("--set", type=int, help="the whole set (from its first rally to its last)")
    nc.add_argument("--from-s", type=float, help="video seconds (alternative to --set)")
    nc.add_argument("--to-s", type=float, help="video seconds; default: end of the video")
    nc.add_argument("--note", help='why, e.g. "set 3: tripod hit by the ball"')
    nc.add_argument("--clear", action="store_true", help="remove all ranges of this match")
    so = sub.add_parser("set-lines-off", help="this match's camera does not allow set lines (create_clip says why)")
    so.add_argument("--match-id", type=int, required=True)
    so.add_argument("--note", help='why, e.g. "camera low behind the baseline"; omit to turn set lines back on')
    ic = sub.add_parser("import-clips", help="add clips made outside the hub (manifest from scripts/clip-manifest.py)")
    ic.add_argument("manifest")
    nt = sub.add_parser("import-notes", help="replace a team's imported coach notes (JSON from vh notes)")
    nt.add_argument("file", help="JSON file, or - for stdin")
    args = ap.parse_args(argv)

    if args.cmd == "create-user":
        if args.role == "player" and not args.team:
            sys.exit("players need at least one --team")
        token = auth.new_token()
        with db.conn() as conn:
            conn.execute("insert into app_user (name, role, team_ids, token_hash) values (%s, %s, %s, %s)",
                         (args.name, args.role, _team_ids(args.team), auth.hash_token(token)))
        print(f"user {args.name} ({args.role}) created. Access code (shown only now):\n{token}")
    elif args.cmd == "list-users":
        for u in db.fetch_all("""
            select u.name, u.role, u.active, coalesce(string_agg(t.name, ', '), '') as teams
            from app_user u left join team t on t.id = any(u.team_ids)
            group by u.id order by u.name"""):
            print(f"{u['name']:<30} {u['role']:<11} {'active' if u['active'] else 'revoked':<8} {u['teams']}")
    elif args.cmd == "revoke":
        with db.conn() as conn:
            row = conn.execute("update app_user set active = false where name = %s returning id",
                               (args.name,)).fetchone()
            if row:
                oauth.revoke_user_sessions(conn, row["id"])
        print("revoked, connected apps signed out" if row else "no such user")
    elif args.cmd == "scout-check":
        match_id = args.match_id
        if args.source_file:
            row = db.fetch_one("select id from match where source_file = %s order by ingested_at desc limit 1",
                               (args.source_file,))
            if row is None:
                sys.exit(f"no match loaded from {args.source_file}")
            match_id = row["id"]
        findings = analysis.scout_check(auth.User(0, "cli", "staff"), match_id=match_id)
        print(f"scout check: {len(findings)} findings" + (" (ask your AI for scout_check to see them with clips)"
                                                          if findings else ""))
        for f in findings:
            where = f"set {f['set_number']} {f['score']}" if f["score"] else (f"set {f['set_number']}" if f["set_number"] else "")
            print(f"  [{f['rule']}] match {f['match_id']} {where}: {f['message']}")
    elif args.cmd == "set-competition":
        with db.conn() as conn:
            n = conn.execute("update match set competition = %s where id = %s", (args.competition, args.match_id)).rowcount
        print("ok" if n else "no such match")
    elif args.cmd == "set-serve-types":
        types = [t.strip() for t in args.types.split(",") if t.strip()] or None
        with db.conn() as conn:
            n = conn.execute("update person set serve_types = %s where lower(full_name) = lower(%s)", (types, args.name)).rowcount
        print("ok" if n else "no such person")
    elif args.cmd == "import-library":
        from . import library
        print(library.import_bundle(args.bundle))
    elif args.cmd == "set-calibration":
        with db.conn() as conn:
            row = conn.execute("update video set calibration = %s where match_id = %s returning id",
                               (json.dumps({"left": args.left, "right": args.right, "net_y": args.net_y,
                                           "left_base": args.left_base, "right_base": args.right_base}),
                                args.match_id)).fetchone()
        print("calibration saved" if row else "no video for that match")
    elif args.cmd == "no-clips":
        with db.conn() as conn:
            if args.clear:
                conn.execute("update video set no_clips = '[]' where match_id = %s", (args.match_id,))
                print("cleared")
                return
            if args.set is not None:
                r = conn.execute("""select min(video_start_s) - 5 as a, max(video_end_s) + 5 as b from rally
                                    where match_id = %s and set_number = %s""", (args.match_id, args.set)).fetchone()
                if r["a"] is None:
                    sys.exit(f"no rallies with video times in set {args.set}")
                start, end = float(r["a"]), float(r["b"])
            elif args.from_s is not None:
                start, end = args.from_s, args.to_s if args.to_s is not None else 1e9
            else:
                sys.exit("give --set or --from-s")
            note = args.note or (f"set {args.set}: video not usable for clips" if args.set else "video not usable for clips")
            row = conn.execute("""update video set no_clips = no_clips || %s::jsonb where match_id = %s
                                  returning no_clips""",
                               (json.dumps([{"from_s": round(start, 1), "to_s": round(end, 1), "note": note}]),
                                args.match_id)).fetchone()
        print(f"no clips from {start:.0f} s to {end:.0f} s ({note})" if row else "no video for that match")
    elif args.cmd == "set-lines-off":
        with db.conn() as conn:
            row = conn.execute("update video set set_lines_off = %s where match_id = %s returning id",
                               (args.note or None, args.match_id)).fetchone()
        print(("set lines off: " + args.note if args.note else "set lines on") if row else "no video for that match")
    elif args.cmd == "import-notes":
        from . import core
        data = json.load(sys.stdin if args.file == "-" else open(args.file))
        try:
            print(core.import_notes(data["team"], data["players"], data["team_notes"]))
        except ValueError as e:
            sys.exit(str(e))
    elif args.cmd == "import-clips":
        from . import clipfiles
        print(clipfiles.import_manifest(args.manifest))
    elif args.cmd == "rotate-token":
        token = auth.new_token()
        with db.conn() as conn:
            row = conn.execute("update app_user set token_hash = %s, active = true where name = %s returning id",
                               (auth.hash_token(token), args.name)).fetchone()
            if row:
                oauth.revoke_user_sessions(conn, row["id"])  # the old code may have leaked
        print(f"new access code for {args.name} (shown only now; connected apps must sign in again):\n{token}"
              if row else "no such user")


if __name__ == "__main__":
    main()
