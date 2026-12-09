"""Net calibration from the AI console: look at a frame of the match video with a pixel ruler, save the numbers.

video_frame() returns a frame (1280x720) with a grid, optionally a zoomed region with a fine ruler, and the
current calibration drawn on it (to check). set_calibration() stores the posts' x, the net top y and the posts'
base y that setlines.py uses to find sets and attackers."""

import hashlib
import json
from pathlib import Path

import numpy as np

from . import auth, config, db
from .auth import User
from .core import Forbidden, NotFound

W, H = 1280, 720
CAL_KEYS = ("left", "right", "net_y", "left_base", "right_base")
HELP = ("left/right: x of the left and right net posts; net_y: y of the net top (the white band) midway; "
        "left_base/right_base: y where each post meets the floor (the floor line under the net). Pixels of the "
        "1280x720 frame.")


def _require_staff(user: User) -> None:
    if not user.is_staff:
        raise Forbidden("calibration is for staff")


def _video(match_id: int) -> dict:
    row = db.fetch_one("select * from video where match_id = %s and storage_key is not null order by id limit 1",
                       (match_id,))
    if row is None:
        raise NotFound(f"no video for match {match_id}")
    return row


def _ruler(img, x0: int, y0: int, scale: float, step: int, label_every: int) -> None:
    """Ticks every step pixels of the original frame, full lines with labels every label_every."""
    import cv2
    h, w = img.shape[:2]
    for x in range(x0 + (-x0) % step, x0 + int(w / scale) + 1, step):
        px = int((x - x0) * scale)
        if x % label_every == 0:
            cv2.line(img, (px, 0), (px, h), (0, 0, 255), 1, cv2.LINE_AA)
            cv2.putText(img, str(x), (px + 2, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 255), 1, cv2.LINE_AA)
        else:
            cv2.line(img, (px, 0), (px, 10), (0, 0, 255), 1)
    for y in range(y0 + (-y0) % step, y0 + int(h / scale) + 1, step):
        py = int((y - y0) * scale)
        if y % label_every == 0:
            cv2.line(img, (0, py), (w, py), (255, 0, 0), 1, cv2.LINE_AA)
            cv2.putText(img, str(y), (2, py - 2), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 0, 0), 1, cv2.LINE_AA)
        else:
            cv2.line(img, (0, py), (10, py), (255, 0, 0), 1)


def _draw_calibration(img, cal: dict, x0=0, y0=0, scale=1.0) -> None:
    import cv2
    p = lambda x, y: (int((x - x0) * scale), int((y - y0) * scale))  # noqa: E731
    c = (255, 0, 255)
    cv2.line(img, p(cal["left"], cal["net_y"]), p(cal["right"], cal["net_y"]), c, 2, cv2.LINE_AA)
    cv2.line(img, p(cal["left"], cal["left_base"]), p(cal["right"], cal["right_base"]), c, 2, cv2.LINE_AA)
    for x, base in ((cal["left"], cal["left_base"]), (cal["right"], cal["right_base"])):
        cv2.line(img, p(x, cal["net_y"] - 40), p(x, base), c, 2, cv2.LINE_AA)


def video_frame(user: User, match_id: int, t: float | None = None, set_number: int | None = None,
                zoom: list[int] | None = None, show_calibration: bool = True) -> dict:
    _require_staff(user)
    import cv2
    v = _video(match_id)
    if t is None:
        r = db.fetch_one("""select percentile_cont(0.5) within group (order by video_start_s) as t from rally
                            where match_id = %s and (%s::int is null or set_number = %s)""",
                         (match_id, set_number, set_number))
        if r is None or r["t"] is None:
            raise NotFound("no rally times for that match/set: give t (video seconds)")
        t = float(r["t"])
    cap = cv2.VideoCapture(str(config.VIDEO_DIR / v["storage_key"]))
    cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000)
    ok, img = cap.read()
    cap.release()
    if not ok:
        raise ValueError(f"no frame at {t} s")
    img = cv2.resize(img, (W, H)) if img.shape[:2] != (H, W) else img
    cal = v.get("calibration")
    if zoom:
        if len(zoom) != 4:
            raise ValueError("zoom is [x0, y0, x1, y1] in frame pixels")
        x0, y0, x1, y1 = [int(np.clip(z, 0, m)) for z, m in zip(zoom, (W, H, W, H))]
        if x1 - x0 < 20 or y1 - y0 < 20:
            raise ValueError("zoom region too small")
        scale = min(4.0, 1100 / (x1 - x0), 700 / (y1 - y0))
        out = cv2.resize(img[y0:y1, x0:x1], None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        if cal and show_calibration:
            _draw_calibration(out, cal, x0, y0, scale)
        _ruler(out, x0, y0, scale, 5, 10 if scale >= 2.5 else 20)
    else:
        out = img.copy()
        if cal and show_calibration:
            _draw_calibration(out, cal)
        _ruler(out, 0, 0, 1.0, 10, 50)
    name = "frame-" + hashlib.sha256(json.dumps([match_id, round(t, 2), zoom, cal if show_calibration else None,
                                                v["storage_key"]]).encode()).hexdigest()[:24] + ".jpg"
    path = config.DRAWING_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), out, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return {"match_id": match_id, "t": round(t, 2), "zoom": zoom, "calibration": cal, "file": name,
            "url": auth.signed_url(f"/media/drawings/{name}"),
            "how_to": "Read the posts and net on the ruler (red x, blue y); zoom on each post for precision; then "
                      "set_calibration. " + HELP}


def video_frames(user: User, match_id: int, t: float, before: int = 3, after: int = 3, step: int = 1,
                 crop: list[int] | None = None) -> dict:
    """Consecutive frames around video second t (each labelled with its exact time), optionally a crop of each
    enlarged: to pick the exact frame of a touch (e.g. crop on the setter's hands) or find a player."""
    _require_staff(user)
    import cv2
    v = _video(match_id)
    before, after, step = max(0, min(int(before), 11)), max(0, min(int(after), 11)), max(1, min(int(step), 15))
    if before + after + 1 > 12:
        raise ValueError("at most 12 frames: lower before/after")
    cap = cv2.VideoCapture(str(config.VIDEO_DIR / v["storage_key"]))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    f_mid = round(float(t) * fps)
    frames = list(range(f_mid - before * step, f_mid + after * step + 1, step))
    cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, frames[0]))
    want, tiles, times = set(frames), [], []
    f = max(0, frames[0])
    while f <= frames[-1]:
        ok, img = cap.read()
        if not ok:
            break
        if f in want:
            img = cv2.resize(img, (W, H)) if img.shape[:2] != (H, W) else img
            if crop:
                if len(crop) != 4:
                    raise ValueError("crop is [x0, y0, x1, y1] in frame pixels")
                x0, y0, x1, y1 = [int(np.clip(z, 0, m)) for z, m in zip(crop, (W, H, W, H))]
                img = img[y0:y1, x0:x1]
            tile_w = 420 if crop else 480
            tile = cv2.resize(img, (tile_w, max(1, int(img.shape[0] * tile_w / img.shape[1]))),
                              interpolation=cv2.INTER_CUBIC)
            label = f"{f / fps:.2f}s ({f - f_mid:+d})"
            cv2.rectangle(tile, (0, 0), (len(label) * 11 + 10, 24), (20, 20, 20), -1)
            cv2.putText(tile, label, (5, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 230, 255), 1, cv2.LINE_AA)
            tiles.append(tile)
            times.append(round(f / fps, 3))
        f += 1
    cap.release()
    if not tiles:
        raise ValueError(f"no frames at {t} s")
    h = max(x.shape[0] for x in tiles)
    tiles = [np.vstack([x, np.zeros((h - x.shape[0], x.shape[1], 3), np.uint8)]) for x in tiles]
    while len(tiles) % 4:
        tiles.append(np.zeros_like(tiles[0]))
    sheet = np.vstack([np.hstack(tiles[i:i + 4]) for i in range(0, len(tiles), 4)])
    name = "frames-" + hashlib.sha256(json.dumps([match_id, round(float(t), 3), before, after, step, crop,
                                                  v["storage_key"]]).encode()).hexdigest()[:24] + ".jpg"
    path = config.DRAWING_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), sheet, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return {"match_id": match_id, "frames_s": times, "file": name, "url": auth.signed_url(f"/media/drawings/{name}")}


def set_calibration(user: User, match_id: int, left: int, right: int, net_y: int, left_base: int,
                    right_base: int) -> dict:
    _require_staff(user)
    cal = {"left": int(left), "right": int(right), "net_y": int(net_y), "left_base": int(left_base),
           "right_base": int(right_base)}
    if not (0 <= cal["left"] < cal["right"] <= W):
        raise ValueError("left must be left of right, both within 0..1280")
    if not all(0 <= cal[k] <= H for k in ("net_y", "left_base", "right_base")):
        raise ValueError("y values within 0..720")
    if not (cal["net_y"] < cal["left_base"] and cal["net_y"] < cal["right_base"]):
        raise ValueError("the net top is above the post bases (smaller y)")
    _video(match_id)
    with db.conn() as c:
        c.execute("update video set calibration = %s where match_id = %s", (json.dumps(cal), match_id))
    return {"match_id": match_id, "calibration": cal,
            "note": "check it with video_frame (show_calibration draws it in magenta)"}


def frame_path(name: str) -> Path:
    return config.DRAWING_DIR / name
