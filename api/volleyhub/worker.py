"""Clip renderer: takes queued clips from the database and renders them with ffmpeg.

    python -m volleyhub.worker
"""

import json
import logging
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from . import config, db

log = logging.getLogger("volleyhub.worker")
W, H, FPS = 1280, 720, 30


def _has_audio(path: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return bool(out.stdout.strip())


def _duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                          str(path)], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def _caption_filter(caption_file: Path) -> str:
    font = config.FONT_FILE.replace(":", r"\:")
    path = str(caption_file).replace(":", r"\:")
    return (f"drawtext=fontfile={font}:textfile={path}:fontsize=26:fontcolor=white:"
            f"box=1:boxcolor=black@0.65:boxborderw=10:x=24:y=24")


def render_segment(seg: dict, out: Path, work: Path) -> None:
    src = config.VIDEO_DIR / seg["video"]
    if not src.is_file():
        raise FileNotFoundError(f"video not found: {seg['video']}")
    start, end = float(seg["start"]), float(seg["end"])
    dur = end - start
    caption = work / f"{out.stem}.txt"
    caption.write_text(seg.get("caption") or "")
    base = f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS}"
    audio_in = "[0:a:0]" if _has_audio(src) else "[1:a]"
    inputs = ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src)]
    if audio_in == "[1:a]":
        inputs += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
    afmt = "aresample=48000,aformat=channel_layouts=stereo"

    slow = seg.get("slowmo")
    if slow:
        s1 = max(0.0, float(slow[0]) - start)
        s2 = min(dur, float(slow[1]) - start)
    if slow and 0 < s1 < s2 < dur:
        fc = (
            f"[0:v]{base},split=3[v1][v2][v3];"
            f"[v1]trim=0:{s1:.3f},setpts=PTS-STARTPTS[a];"
            f"[v2]trim={s1:.3f}:{s2:.3f},setpts=2*(PTS-STARTPTS)[b];"
            f"[v3]trim={s2:.3f}:{dur:.3f},setpts=PTS-STARTPTS[c];"
            f"{audio_in}{afmt},asplit=2[x1][x3];"
            f"[x1]atrim=0:{s1:.3f},asetpts=PTS-STARTPTS[xa];"
            f"anullsrc=r=48000:cl=stereo,atrim=0:{2 * (s2 - s1):.3f}[xb];"
            f"[x3]atrim={s2:.3f}:{dur:.3f},asetpts=PTS-STARTPTS[xc];"
            f"[a][xa][b][xb][c][xc]concat=n=3:v=1:a=1[cv][ca];"
            f"[cv]{_caption_filter(caption)},format=yuv420p[v]"
        )
    else:
        fc = f"[0:v]{base},{_caption_filter(caption)},format=yuv420p[v];{audio_in}{afmt}[ca]"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", *inputs, "-filter_complex", fc,
           "-map", "[v]", "-map", "[ca]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


# ------------------------------------------------------------------ set lines

SETTER_COLORS = [(0, 235, 255), (0, 120, 255), (255, 200, 0), (200, 80, 255), (80, 220, 80)]  # BGR
_patches: dict = {}


def _text_patch(text: str, size: int, color=(255, 255, 255), box=True):
    """Text rendered once with DejaVu (any language), as an opaque BGR patch."""
    key = (text, size, color, box)
    if key not in _patches:
        from PIL import Image, ImageDraw, ImageFont
        font = ImageFont.truetype(config.FONT_FILE, size)
        x0, y0, x1, y1 = font.getbbox(text)
        pad = 10 if box else 2
        img = Image.new("RGB", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), (20, 20, 20) if box else (0, 0, 0))
        ImageDraw.Draw(img).text((pad - x0, pad - y0), text, font=font, fill=color[::-1])
        _patches[key] = np.asarray(img)[:, :, ::-1].copy()
    return _patches[key]


def _paste(frame, patch, x, y):
    h, w = patch.shape[:2]
    h, w = min(h, frame.shape[0] - y), min(w, frame.shape[1] - x)
    if h > 0 and w > 0:
        frame[y:y + h, x:x + w] = patch[:h, :w]


def _read(cap, start: float, end: float, fps: float):
    import cv2
    cap.set(cv2.CAP_PROP_POS_FRAMES, round(start * fps))
    for _ in range(max(1, round((end - start) * fps))):
        ok, img = cap.read()
        if not ok:
            return
        if img.shape[1] != W or img.shape[0] != H:
            img = cv2.resize(img, (W, H))
        yield img


def _zoom(frame, clean, box, color) -> None:
    """Two insets at the bottom right (usually empty floor in front of the camera) on the attacker at the set
    touch: the whole body, and the feet larger; the attacker is also boxed on the court."""
    import cv2
    x1, y1, x2, y2 = [float(v) for v in box]
    h = y2 - y1
    cx = (x1 + x2) / 2
    parts = []
    for (a, b, c, d) in ((cx - 0.55 * h, y1 - 0.15 * h, cx + 0.55 * h, y2 + 0.1 * h),     # body
                         (cx - 0.45 * h, y1 + 0.62 * h, cx + 0.45 * h, y2 + 0.12 * h)):   # feet
        a, b, c, d = int(max(0, a)), int(max(0, b)), int(min(W, c)), int(min(H, d))
        crop = clean[b:d, a:c]
        if crop.size == 0:
            return
        sc = 250 / crop.shape[0]
        parts.append(cv2.resize(crop, (int(crop.shape[1] * sc), 250), interpolation=cv2.INTER_CUBIC))
    body, feet = parts
    Y = H - 70 - 250
    X = W - 20 - feet.shape[1] - 10 - body.shape[1]
    for img, x in ((body, X), (feet, X + body.shape[1] + 10)):
        frame[Y:Y + 250, x:x + img.shape[1]] = img
        cv2.rectangle(frame, (x - 2, Y - 2), (x + img.shape[1] + 1, Y + 251), color, 2)
    cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), color, 2)
    _paste(frame, _text_patch("attacker at the set contact  |  feet", 18, color), X, Y - 34)


class _Resampler:
    """Writes source frames of any rate into the 30 fps clip by repeating or skipping them, so the clip plays at
    real speed whatever the camera's frame rate (24, 25, 30, 60...). Stills are written as they are."""

    def __init__(self, writer):
        self.w, self.src_t, self.out_n = writer, 0.0, 0

    def write(self, img, dt: float | None = None) -> None:
        if dt is None:   # a still frame: one output frame
            self.w.write(img)
            return
        self.src_t += dt
        while self.out_n / FPS < self.src_t:
            self.w.write(img)
            self.out_n += 1

    def hold(self, n: int) -> None:
        """Account for n still frames written in between (they do not move the source clock)."""
        self.src_t += n / FPS
        self.out_n += n

    def release(self) -> None:
        self.w.release()


def render_set_lines(spec: dict, final: Path, work: Path) -> list[dict]:
    """Attack clips with the set's flight drawn on the video and timed (see setlines.py)."""
    import cv2
    from . import setlines

    segs = spec["segments"]
    caps: dict[str, cv2.VideoCapture] = {}

    def cap_for(seg):
        if seg["video"] not in caps:
            src = config.VIDEO_DIR / seg["video"]
            if not src.is_file():
                raise FileNotFoundError(f"video not found: {seg['video']}")
            caps[seg["video"]] = cv2.VideoCapture(str(src))
        c = caps[seg["video"]]
        return c, c.get(cv2.CAP_PROP_FPS) or FPS

    # pass 1: track the ball, candidate sets for either side of the net
    for seg in segs:
        if seg.get("attack_hint") is None:
            continue
        cap, fps = cap_for(seg)
        small = [setlines.small_frame(img) for img in _read(cap, seg["start"], seg["end"], fps)]
        setlines.FPS = fps   # times in seconds come from frame numbers: use this video's frame rate
        pieces = setlines.flights(setlines.track(small, W, H))
        cal = seg.get("calibration") or setlines.DEFAULT_CALIBRATION
        seg["_cand"] = {side: setlines.find_set(pieces, seg["set_hint"] - seg["start"],
                                                seg["attack_hint"] - seg["start"], seg.get("zone"), side, cal)
                        for side in ("near", "far")}
    # which side of the net each team played in each set: the side that explains more of its attacks
    votes: dict = {}
    for seg in segs:
        for side, c in seg.get("_cand", {}).items():
            v = votes.setdefault((seg["match_id"], seg.get("set_number"), seg.get("team_id")), {"near": [0, 0], "far": [0, 0]})
            if c:
                v[side][0] += 1
                v[side][1] += c["score"]
    side_of = {k: max(v, key=lambda s: tuple(v[s])) for k, v in votes.items()}

    # pass 2: draw
    freeze = float(spec.get("set_freeze_s") or 0)
    colors: dict[str, tuple] = {}
    raw = work / "raw.mp4"
    out = _Resampler(cv2.VideoWriter(str(raw), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H)))
    results, past, group, last = [], [], [], None

    def closing_still():
        if last is None or len([r for r in group if r.get("flight_s")]) < 2:
            return
        img = cv2.addWeighted(last, 0.7, np.zeros_like(last), 0.3, 0)
        for line, color in past:
            cv2.polylines(img, [line], False, color, 1, cv2.LINE_AA)
            cv2.circle(img, tuple(line[0]), 2, color, -1, cv2.LINE_AA)
            cv2.circle(img, tuple(line[-1]), 2, color, -1, cv2.LINE_AA)
        done = [r for r in group if r.get("flight_s")]
        fl = [r["flight_s"] for r in done]
        _paste(img, _text_patch(f"{len(fl)} sets, mean flight {np.mean(fl):.1f} s (min {min(fl):.1f}, "
                                f"max {max(fl):.1f})", 26), 20, 20)
        y = 70
        for name in dict.fromkeys(r["setter"] for r in done if r.get("setter")):
            f = [r["flight_s"] for r in done if r.get("setter") == name]
            _paste(img, _text_patch(f"{name}: {len(f)} sets, mean {np.mean(f):.1f} s", 22, colors[name]), 20, y)
            y += 44
        y = max(y + 10, H - 30 - 26 * len(done) - (24 if any(r.get("setter_inferred") for r in done) else 0))
        for r in done:
            star = "*" if r.get("setter_inferred") else ""
            _paste(img, _text_patch(f"{r['flight_s']:.1f} s  {r['caption']}  ({r.get('setter') or '?'}{star})",
                                    17, colors.get(r.get("setter"), (255, 255, 255))), 20, y)
            y += 26
        if any(r.get("setter_inferred") for r in done):
            _paste(img, _text_patch("* set not scouted: the setter on court", 15), 20, y)
        for _ in range(int(FPS * 5)):
            out.write(img)
        out.hold(int(FPS * 5))

    for i, seg in enumerate(segs):
        if i and seg["match_id"] != segs[i - 1]["match_id"]:   # another camera: start the picture again
            closing_still()
            past, group = [], []
        cap, fps = cap_for(seg)
        setlines.FPS = fps
        cand = seg.get("_cand") or {}
        s = cand.get(side_of.get((seg["match_id"], seg.get("set_number"), seg.get("team_id")), "near"))
        unconfirmed = False
        if s and s.get("lost_end"):   # the ball was lost at the end of the set: was it really hit there?
            cal = seg.get("calibration") or setlines.DEFAULT_CALIBRATION
            at = next(iter(_read(cap, seg["start"] + s["t_attack"], seg["start"] + s["t_attack"] + 1 / fps, fps)), None)
            try:
                ok = setlines.hand_at_ball(at, tuple(setlines.pos(s, s["t_attack"])), cal) if at is not None else None
            except Exception as e:  # noqa: BLE001 - keep the set when the check cannot run
                log.warning("touch check failed: %s", e)
                ok = None
            if ok is False:
                s, unconfirmed = None, True
        chk = seg.get("check") or {}
        checked = chk.get("set_s") is not None
        if checked:   # touches checked on the frames win over the automatic ones
            t_set = chk["set_s"] - seg["start"]
            t_att = chk["attack_s"] - seg["start"] if chk.get("attack_s") is not None else None
            same = s and abs(s["t_set"] - t_set) < 0.25 and (t_att is None or abs(s["t_attack"] - t_att) < 0.25)
            if same:   # keep the tracked flight for the line, at the checked times
                s = dict(s, t_set=t_set, t_attack=t_att if t_att is not None else s["t_attack"])
            else:
                s = {"t_set": t_set, "t_attack": t_att, "cx": None, "cy": None}
            unconfirmed = False
        setter = seg.get("setter")
        color = colors.setdefault(setter, SETTER_COLORS[len(colors) % len(SETTER_COLORS)]) if setter else SETTER_COLORS[0]
        caption = seg.get("caption") or ""
        label = f"{caption}   set by {setter}{'*' if seg.get('setter_inferred') else ''}" if setter else caption
        r = {"action_id": seg.get("action_id"), "caption": caption, "setter": setter,
             "setter_inferred": seg.get("setter_inferred") or None,
             "flight_s": round(s["t_attack"] - s["t_set"], 2) if s and s.get("t_attack") is not None else None,
             "note": "ball lost before the attack: no time" if unconfirmed else None,
             "checked": True if checked else None}
        if seg.get("attack_hint") is not None:
            results.append(r)
            group.append(r)
        frozen = False
        attacker = None
        if s and freeze > 0 and chk.get("attacker_xy"):   # pointed at on the frames: the player nearest to it
            at = next(iter(_read(cap, seg["start"] + s["t_set"], seg["start"] + s["t_set"] + 1 / fps, fps)), None)
            if at is not None:
                attacker = setlines.person_near(at, chk["attacker_xy"])
        elif s and freeze > 0 and s.get("cx") is not None and s.get("t_attack") is not None:
            # who receives the set: followed back from the attack touch (setlines.py)
            cal = seg.get("calibration") or setlines.DEFAULT_CALIBRATION
            side = side_of.get((seg["match_id"], seg.get("set_number"), seg.get("team_id")), "near")
            span = list(_read(cap, seg["start"] + s["t_set"], seg["start"] + s["t_attack"] + 0.5 / fps, fps))
            if len(span) >= 5:
                try:
                    attacker = setlines.attacker_at_set(span, tuple(setlines.pos(s, s["t_attack"])), side, cal)
                except Exception as e:  # noqa: BLE001 - the zoom is optional
                    log.warning("attacker not found: %s", e)
            del span
        for k, img in enumerate(_read(cap, seg["start"], seg["end"], fps)):
            t = k / fps
            last = img.copy()   # the closing still starts from a clean frame
            for line, c in past:
                cv2.polylines(img, [line], False, c, 1, cv2.LINE_AA)
            if s and s.get("cx") is not None and t >= s["t_set"]:
                line = setlines.polyline(s, t)
                cv2.polylines(img, [line], False, color, 2, cv2.LINE_AA)
                cv2.circle(img, tuple(line[0]), 2, color, -1, cv2.LINE_AA)
                if t >= s["t_attack"]:
                    cv2.circle(img, tuple(line[-1]), 2, color, -1, cv2.LINE_AA)
            if s and s.get("t_attack") is not None:
                shown = 0.0 if t < s["t_set"] else min(t, s["t_attack"]) - s["t_set"]
                _paste(img, _text_patch(f"set flight {shown:.1f} s", 34, color if t >= s["t_set"] else (255, 255, 255)),
                       20, 20)
            elif s:
                pass   # set touch checked, attack touch not given: freeze only, no timer
            elif seg.get("attack_hint") is not None:
                _paste(img, _text_patch("set not confirmed on video" if unconfirmed else "set not found on video",
                                        24), 20, 20)
            _paste(img, _text_patch(label, 22), 20, H - 62)
            out.write(img, 1 / fps)   # source frames at the video's rate, the clip at 30 fps
            if s and freeze > 0 and not frozen and t >= s["t_set"]:
                frozen = True
                still = img.copy()
                _paste(still, _text_patch("set contact (checked)" if checked else "set contact", 24, color), 20, 84)
                if attacker is not None:
                    _zoom(still, last, attacker, color)
                for _ in range(int(FPS * freeze)):
                    out.write(still)
                out.hold(int(FPS * freeze))
        if s and s.get("cx") is not None:
            past.append((setlines.polyline(s), color))
    closing_still()
    out.release()
    for c in caps.values():
        c.release()
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(raw), "-c:v", "libx264", "-preset",
                    "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(final)],
                   check=True, capture_output=True, text=True)
    return results


def render_clip(clip: dict) -> tuple[str, float, list | None]:
    spec = clip["spec"] if isinstance(clip["spec"], dict) else json.loads(clip["spec"])
    config.CLIP_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{clip['id']:06d}.mp4"
    final = config.CLIP_DIR / name
    if spec.get("set_lines"):
        with tempfile.TemporaryDirectory() as tmp:
            analysis = render_set_lines(spec, final, Path(tmp))
        return name, _duration(final), analysis
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        parts = []
        for i, seg in enumerate(spec["segments"]):
            part = work / f"part{i:03d}.mp4"
            render_segment(seg, part, work)
            parts.append(part)
        if len(parts) == 1:
            parts[0].replace(final)
        else:
            listing = work / "parts.txt"
            listing.write_text("".join(f"file '{p}'\n" for p in parts))
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0",
                            "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(final)],
                           check=True, capture_output=True, text=True)
    return name, _duration(final), None


def fill_video_durations() -> None:
    """Match videos get their duration here (ingest only records the file name)."""
    with db.conn() as c:
        rows = c.execute("select id, storage_key from video where duration_s is null and storage_key is not null").fetchall()
    for r in rows:
        path = config.VIDEO_DIR / r["storage_key"]
        if not path.is_file():
            continue
        try:
            d = _duration(path)
        except (subprocess.CalledProcessError, ValueError) as e:
            log.warning("no duration for %s: %s", path.name, e)
            continue
        with db.conn() as c:
            c.execute("update video set duration_s = %s where id = %s", (round(d, 2), r["id"]))
        log.info("video %s: %.0f s", path.name, d)


def claim_next() -> dict | None:
    with db.conn() as c:
        return c.execute("""
            update clip set status = 'rendering'
            where id = (select id from clip where status = 'queued' order by id
                        for update skip locked limit 1)
            returning *""").fetchone()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Clips left 'rendering' by a crash go back in the queue.
    with db.conn() as c:
        c.execute("update clip set status = 'queued' where status = 'rendering'")
    log.info("worker started")
    next_scan = 0.0
    while True:
        clip = claim_next()
        if clip is None:
            if time.monotonic() >= next_scan:
                fill_video_durations()
                next_scan = time.monotonic() + 60
            time.sleep(2)
            continue
        log.info("rendering clip %s (%d segments)", clip["id"], len(clip["spec"]["segments"]))
        try:
            name, duration, analysis = render_clip(clip)
            with db.conn() as c:
                c.execute("update clip set status = 'ready', storage_key = %s, duration_s = %s, error = null, "
                          "analysis = %s where id = %s",
                          (name, round(duration, 2), json.dumps(analysis) if analysis is not None else None,
                           clip["id"]))
            log.info("clip %s ready (%.1f s)", clip["id"], duration)
        except Exception as e:  # noqa: BLE001 - record any failure on the clip
            detail = getattr(e, "stderr", None) or str(e)
            log.error("clip %s failed: %s", clip["id"], detail)
            with db.conn() as c:
                c.execute("update clip set status = 'failed', error = %s where id = %s",
                          (str(detail)[-2000:], clip["id"]))


if __name__ == "__main__":
    main()
