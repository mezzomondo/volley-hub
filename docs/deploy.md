# Deploy

One VM (EC2, Ubuntu 24.04) running Docker Compose: Postgres, API + MCP, clip worker, Caddy (HTTPS).
State lives on a separate EBS volume mounted at `/data`; videos, scouts, originals and nightly
backups go to an S3 bucket. No SSH: admin goes through AWS Systems Manager.

## First time

```sh
scripts/bootstrap-state.sh            # once: private S3 bucket for the Terraform state, writes backend.hcl
cd infra/terraform
terraform init -backend-config=backend.hcl
terraform plan -out tfplan
terraform apply tfplan
```

The first boot takes about 10 minutes (packages, image builds, certificate). Follow it with
`scripts/vh run 'tail -n 30 /var/log/volley-hub-bootstrap.log'`. Then `terraform output url` should answer.

Without a `domain` variable the site is `https://<ip-with-dashes>.sslip.io` (a public wildcard DNS
that maps the name to the IP, so Let's Encrypt works without any DNS setup). To use your own name, point an
A record to `terraform output public_ip`, set `domain` and update `DOMAIN` in `/opt/volley-hub/.env.prod`
on the server (`vh shell`), then `vh update`.

The Terraform state lives in S3 (versioned, locked with a lock file): it contains the generated
secrets, so never copy it into the repo. The data volume has `prevent_destroy`: `terraform destroy` refuses to delete it.

## Day to day (from your computer)

`scripts/vh` reads the bucket and instance from the Terraform outputs and uses the AWS profile
`volley-hub` (override with `VH_AWS_PROFILE`).

```sh
# our team and its squad (CSV: player,aliases,role)
scripts/vh squad --team "Onyx NVL" --season 2026-27 --dv-names "Onyx,Onyx London" \
    --gender men --league "Men's Division 2 South" giocatori.csv

# a match: scout + video (transcoded to 720p H.264 on your Mac, then uploaded)
scripts/vh publish --team "Onyx NVL" --dvw 2026-11-22_Onyx_Wessex.dvw --video Onyx_Wessex_2026-11-22.MOV

# part of the video unusable for clips (camera knocked over...): the stats stay, create_clip skips those actions
scripts/vh publish --team "Onyx NVL" --dvw match.dvw --video match.MOV --no-clips-set 3 \
    --no-clips-note "set 3: tripod hit by the ball"
scripts/vh admin no-clips --match-id 5 --from-s 3150 --note "..."     # or by video seconds; --clear to undo

# coach notes (staff only): player_notes.csv (date,player,area,note) and team_notes.csv (date,area,note) from a
# folder; each load replaces the team's previously loaded notes. Players are matched by name or alias.
# The file is deleted from S3 after loading; the AI reads them with staff_notes (SQL queries cannot).
scripts/vh notes --team "Onyx NVL" ~/Documents/Onyx/2026-27/Onyx_NVL/stagione

# people
scripts/vh user create-user --name "Casey Hudson" --role player --team "Onyx NVL"
scripts/vh user create-user --name "Club Chair" --role staff
scripts/vh user list-users
scripts/vh user revoke --name "Casey Hudson"

scripts/vh update     # deploy the latest commit
scripts/vh backup     # backup now (it also runs every night at 03:30 UTC)
scripts/vh shell      # shell on the server
```

Reports (asked from any AI with `create_report`) run the coach's R scripts on the server. The scripts are not in
git: upload them once, and again whenever they change (reports made with older scripts are redone on request):

```sh
scripts/vh tools ~/path/to/strumenti     # season_lib.R, season_report.R, setter_flow.R
```

Drill library (staff only; see [library.md](library.md)):

```sh
scripts/vh library "~/Documents/Coaching/Season 2025-26"   # publish a season (text only; --diagrams, --pdfs)
```

Clip catalogue: `search_clips` finds clips by words, player, team or opponent, skill, tag, season or date;
`update_clip` renames, describes and tags them. Clips made outside the hub (your own ffmpeg scripts) join the
catalogue from a manifest you can edit first (titles, description, tags, `"skip": true`, `"staff_only": true`).
A clip linked to a match on the hub is visible to that match's teams; the others are staff only:

```sh
python3 -I scripts/clip-manifest.py ~/Documents/Onyx/2026-27 > clips.json   # partite/*/clip/, analisi/clip/
scripts/vh clips clips.json            # upload and import; again after editing = update, no duplicates
```

Set lines: `create_clip` with `set_lines: true` (attack actions) finds the ball on the video
(`api/volleyhub/setlines.py`, model in `api/volleyhub/models/`), draws each set's flight with a timer in tenths,
keeps the lines on screen, colours them by setter and ends with a still of all of them; at the set touch the
video stops (`set_freeze_s`) with a zoom on the attacker who receives the set (YOLOX-tiny person detector, Apache
2.0, fetched by the Dockerfile; no zoom when he cannot be followed back from the attack with confidence); `get_clip` then lists
`set_flights`. It needs the net position in the frame; the default fits the Onyx home hall. For another camera:

```sh
scripts/vh admin set-calibration --match-id 7 --left 215 --right 745 --net-y 250 --left-base 435 --right-base 378
# posts' x, net top y, posts' base y (floor line under the net), in the 1280x720 frame
```

From an AI, staff calibrate without the terminal: "calibrate the net of match N" → `video_frame` (a frame with a
pixel ruler, `zoom` on each post) and `set_calibration`; the current calibration is drawn in magenta to check it.
The camera is never in the same place: do it after each new match.

Set lines need a camera high and to the side (like the Onyx home hall): with a low camera behind the baseline
the set and the attack overlap the net and the players and the times are wrong. Turn them off for such a match
(create_clip set_lines then leaves its attacks out and says why; normal clips are not affected):

```sh
scripts/vh admin set-lines-off --match-id 5 --note "camera low behind the baseline"   # no --note: back on
```

The automatic touches are proposals: from an AI, Claude checks them with `video_frames` (consecutive frames,
crop on the setter's hands) and passes what it saw in `create_clip` `set_checks` ({action_id: {set_s, attack_s,
attacker_xy}}), which win over the automatic values and work also on matches with set lines off.

Setter names in the clip are the person's first alias, else the first name.

Other admin commands:

```sh
scripts/vh admin scout-check --match-id 2
scripts/vh admin set-competition --match-id 2 --competition "NVL Division 2"   # kept across reloads
scripts/vh admin set-serve-types --name "Will Zapata" --types "Jump serve,Jump-float serve"
```

Logs: every request, MCP tool call (user, tool, arguments, duration, error) and sign-in is one JSON object.
The api writes them to `$DATA_DIR/logs/events/YYYY-MM-DD.jsonl`; every hour (and at shutdown) they are synced to
`s3://<bucket>/logs/events/`, and all containers' output goes to `s3://<bucket>/logs/raw/`. S3 keeps both 365
days. Tokens, access codes and signed-link signatures are never logged.

From an AI, admins ask in plain words ("who used volley-hub this week, and for what?"): the `usage_log` and
`log_query` (DuckDB SQL) tools answer. From your computer:

```sh
scripts/vh logs                         # today: who called what
scripts/vh logs --days 7 --user JJ      # last week, one person
scripts/vh logs --event login           # sign-ins (ok=False = wrong code)
scripts/vh logs --raw                   # everything, all services
duckdb -c "create secret (type s3, provider credential_chain, profile 'volley-hub', region 'eu-west-2');
  select \"user\", tool, count(*) from read_json('s3://<bucket>/logs/events/*.jsonl') where event = 'tool' group by all"
```

Roles: `player` sees only their teams' matches; `staff` sees everything and also gets the read-only `query`
tool (SQL), staff notes and scout checks; `admin` has all of that plus the investigation tools (`usage_log`,
`log_query`).

## Connecting an AI assistant (MCP)

Everyone gets a personal **access code** from `vh user create-user` (send it privately). With it:

**Apps with connectors (Claude desktop, web and mobile, ChatGPT and other OAuth clients)**

1. Add a custom connector (in Claude: Settings, Connectors, Add custom connector) with the URL
   `https://<host>/mcp`. Nothing else to fill in.
2. Press Connect: a sign-in page opens. Paste the access code once.
3. Done. The app stays connected (it renews its own tokens for up to 90 days of inactivity).

Revoking someone (`vh user revoke --name ...`) or issuing a new code (`vh user rotate-token --name ...`)
signs out every app they connected.

**Developer tools that accept a header (Claude Code, Cursor, VS Code, Gemini CLI, LibreChat...)**
can also use the code directly as a bearer token:

```sh
claude mcp add --transport http volley-hub https://<host>/mcp --header "Authorization: Bearer <access code>"
```

**Scripts:** the same functions are a REST API (`https://<host>/api/...`, schema at
`https://<host>/openapi.json`), with the same header.

There are no web pages apart from the sign-in form: clips and match videos are signed links to mp4
files (valid 7 days).

### How sign-in works

volley-hub is its own OAuth 2.1 authorization server, as the MCP specification describes: protected
resource metadata (RFC 9728) at `/.well-known/oauth-protected-resource/mcp`, server metadata
(RFC 8414), dynamic client registration (RFC 7591), authorization code with PKCE (S256), rotating
refresh tokens and revocation (RFC 7009). Access tokens last one hour. Codes and tokens are stored
only as SHA-256 hashes. Redirect URIs must be https, a loopback http address or an app scheme.

## Schema changes

`db/schema.sql` is the baseline and runs only when the database is created. Later changes are SQL
files in `api/volleyhub/migrations/` (`002_something.sql`, ...): the API applies the new ones at start,
once, in order, and records them in `schema_migration`. `vh update` is enough to roll them out.
