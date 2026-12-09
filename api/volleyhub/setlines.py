"""Set lines: find the ball's flight from the set to the attack on the match video and draw it with a timer.

1. track(): a small ONNX model (models/ball.onnx, see NOTICE.md) finds the ball in every frame of the segment.
2. find_set(): between two touches the ball flies freely, so in the image x(t) and y(t) are close to quadratics.
   The track is split into such pieces (dynamic programming: fit error + a penalty per piece); a boundary is a
   touch. The set is the piece that starts near the scouted set time and ends near the scouted attack time at
   the attack zone (left or right part of the net, depending on the zone and on which side of the net the team
   plays, which the worker settles per set). Touch times are where neighbouring pieces meet, to a frame or so.
3. The worker draws the fitted flight while the ball travels, keeps earlier lines on screen (fixed camera) and
   adds a timer in tenths of a second.

4. attacker_at_set(): a person detector (YOLOX-tiny, Apache 2.0, downloaded into the image by the Dockerfile)
   finds the players at the ball at the attack touch; each is followed back frame by frame (overlap, size,
   shirt colours) to the set touch, and the attacker is the one whose feet are then clearly on his team's half
   (at the touch the blocker's hands are at the ball too). If none qualifies there is no zoom.

Net calibration (video.calibration), in the 1280x720 image: x of the left and right posts, y of the net top,
and y of the left and right post bases (the floor line under the net).
"""

import os

from pathlib import Path

import numpy as np

FPS = 30.0   # frame rate of the video being analysed: the worker sets it per video (cameras record 24-60)
MODEL = Path(__file__).with_name("models") / "ball.onnx"
IN_W, IN_H, SEQ = 512, 288, 9
# Onyx home hall, camera in the corner (Wessex match)
DEFAULT_CALIBRATION = {"left": 215, "right": 745, "net_y": 250, "left_base": 435, "right_base": 378}
PERSON_MODEL = Path(os.environ.get("PERSON_MODEL", "/opt/models/yolox_tiny.onnx"))
PENALTY, CAP, MIN_PTS = 900.0, 12.0 ** 2, 5

_session = None


# ------------------------------------------------------------------ tracking

def _model():
    global _session
    if _session is None:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        _session = ort.InferenceSession(str(MODEL), opts, providers=["CPUExecutionProvider"])
    return _session


def small_frame(img) -> np.ndarray:
    import cv2
    return cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (IN_W, IN_H), interpolation=cv2.INTER_AREA)


HIGH, LOW = 0.5, 0.25   # model confidence: sure / only if it sits on the flight already found (see flights)


def track(small: list[np.ndarray], width: int, height: int) -> np.ndarray:
    """Ball position per frame from 512x288 grayscale frames: rows (frame, x, y, confidence) in full-size
    pixels, confidence >= LOW. Near the hands and the net band the model is often unsure (0.3-0.5) about a
    ball it sees well elsewhere: those points are kept and used only where they continue a flight."""
    import cv2
    sess = _model()
    name = sess.get_inputs()[0].name
    out = []
    for b in range(0, len(small), SEQ):
        batch = small[b:b + SEQ]
        n = len(batch)
        batch = batch + [batch[-1]] * (SEQ - n)
        x = (np.stack(batch).astype(np.float32) / 255.0)[None]
        heat = sess.run(None, {name: x})[0][0]
        for i in range(n):
            hm = heat[i]
            conf = float(hm.max())
            if conf < LOW:
                continue
            _, binary = cv2.threshold(hm, max(LOW, conf * 0.5), 1.0, cv2.THRESH_BINARY)
            cs, _ = cv2.findContours((binary * 255).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if cs:
                m = cv2.moments(max(cs, key=cv2.contourArea))
                if m["m00"]:
                    out.append((b + i, m["m10"] / m["m00"] * width / IN_W, m["m01"] / m["m00"] * height / IN_H,
                                conf))
    return np.array(out, dtype=float).reshape(-1, 4)


# ------------------------------------------------------------------ flights

def _clean(a: np.ndarray) -> np.ndarray:
    """Drop short jumps: runs of 1-3 detections far from the points before and after them (the model locked on
    a head or a hand for a frame or two), when the points around the run agree with each other."""
    keep = np.ones(len(a), bool)
    speed = lambda i, j: np.hypot(*(a[j, 1:] - a[i, 1:])) / max(1, abs(a[j, 0] - a[i, 0]))  # noqa: E731
    for run in (1, 2, 3):
        for i in range(1, len(a) - run):
            j = i + run   # a[i:j] is the run, a[i-1] before, a[j] after
            if not keep[i - 1] or not keep[j] or not keep[i:j].all() or a[j, 0] - a[i - 1, 0] > run + 6:
                continue
            if speed(i - 1, i) > 40 and speed(j - 1, j) > 40 and speed(i - 1, j) < 25:
                keep[i:j] = False
    return a[keep]


def _fit(seg, deg=2):
    t = seg[:, 0] / FPS
    cx, cy = np.polyfit(t, seg[:, 1], deg), np.polyfit(t, seg[:, 2], deg)
    r2 = (np.polyval(cx, t) - seg[:, 1]) ** 2 + (np.polyval(cy, t) - seg[:, 2]) ** 2
    return cx, cy, float(np.minimum(r2, CAP).sum())


def _segment(a):
    n = len(a)
    best = np.full(n + 1, np.inf)
    best[0] = 0
    prev = np.zeros(n + 1, int)
    for j in range(MIN_PTS, n + 1):
        for i in range(max(0, j - 90), j - MIN_PTS + 1):
            if not np.isfinite(best[i]):
                continue
            seg = a[i:j]
            if seg[-1, 0] - seg[0, 0] > 3 * len(seg) + 6 or np.diff(seg[:, 0]).max() > 10:
                continue
            c = best[i] + _fit(seg)[2] + PENALTY
            if c < best[j]:
                best[j], prev[j] = c, i
    cuts, j = [], n
    while j > 0:
        if not np.isfinite(best[j]):
            j -= 1
            continue
        cuts.append((prev[j], j))
        j = prev[j]
    return [{"i": i, "j": j, "f0": a[i, 0], "f1": a[j - 1, 0], "cx": (f := _fit(a[i:j]))[0], "cy": f[1]}
            for i, j in reversed(cuts)]


def pos(p, t):
    return np.array([np.polyval(p["cx"], t), np.polyval(p["cy"], t)])


def _vel(p, t):
    return np.array([np.polyval(np.polyder(p["cx"]), t), np.polyval(np.polyder(p["cy"]), t)])


def _meet(a, b):
    ts = np.linspace((a["f1"] - 2) / FPS, (b["f0"] + 2) / FPS, 120)
    d = [np.hypot(*(pos(a, t) - pos(b, t))) for t in ts]
    k = int(np.argmin(d))
    return float(ts[k]), float(d[k])


def _merge(a, pieces):
    """Join neighbouring pieces with no real touch between them (perspective bends long flights)."""
    out = pieces[:1]
    for b in pieces[1:]:
        p = out[-1]
        t, gap = _meet(p, b)
        va, vb = _vel(p, t), _vel(b, t)
        if gap < 15 and np.linalg.norm(va - vb) < 0.3 * max(np.linalg.norm(va), np.linalg.norm(vb), 1):
            cx, cy, _ = _fit(a[p["i"]:b["j"]], 3)
            out[-1] = {"i": p["i"], "j": b["j"], "f0": p["f0"], "f1": b["f1"], "cx": cx, "cy": cy, "deg": 3}
        else:
            out.append(b)
    return out


def _promote(a: np.ndarray) -> np.ndarray:
    """Keep the unsure detections that sit on the local trajectory: for each one, a quadratic through the
    nearest sure points before it (or after it), at most 8 frames away, must pass within 12 px. Accepted
    points count as sure for the next ones, so a flight can be followed through a few doubtful frames."""
    sure = {int(r[0]): r[1:3] for r in a if r[3] >= HIGH}
    unsure = {int(r[0]): r[1:3] for r in a if r[3] < HIGH}
    for direction in (1, -1):
        for f in sorted(unsure, reverse=direction < 0):
            if f in sure:
                continue
            near = [g for g in sorted(sure, reverse=direction > 0) if 0 < (f - g) * direction <= 8][:6]
            if len(near) < 4:
                continue
            t = np.array(near, float) / FPS
            xy = np.array([sure[g] for g in near])
            pred = np.array([np.polyval(np.polyfit(t, xy[:, k], 2), f / FPS) for k in (0, 1)])
            if np.hypot(*(pred - unsure[f])) <= 12:
                sure[f] = unsure[f]
    return np.array([(f, *sure[f]) for f in sorted(sure)], dtype=float).reshape(-1, 3)


def flights(a: np.ndarray) -> list[dict]:
    if a.shape[1] == 4:   # clean the sure points, then let unsure ones join where they continue a flight
        sure = _clean(a[a[:, 3] >= HIGH][:, :3])
        a = _promote(np.vstack([np.hstack([sure, np.ones((len(sure), 1))]), a[a[:, 3] < HIGH]]))
    a = _clean(a)
    return _merge(a, _segment(a)) if len(a) >= MIN_PTS * 2 else []


def attack_zone_x(zone: int | None, side: str, cal: dict) -> tuple[float, float] | None:
    """Image x range of the attack touch: zone 4/5 is the left of the net for the team near the camera."""
    left, right = cal["left"], cal["right"]
    w = right - left
    by_zone = {4: "L", 5: "L", 2: "R", 1: "R", 3: "M", 6: "M"}.get(zone)
    if by_zone is None:
        return None
    if side == "far" and by_zone != "M":
        by_zone = "R" if by_zone == "L" else "L"
    return {"L": (left - 0.18 * w, left + 0.4 * w), "R": (right - 0.4 * w, right + 0.18 * w),
            "M": (left + 0.2 * w, right - 0.2 * w)}[by_zone]


def find_set(pieces: list[dict], set_hint: float, attack_hint: float, zone: int | None, side: str,
             cal: dict) -> dict | None:
    """The flight from the set to the attack; times in seconds from the start of the segment."""
    xr = attack_zone_x(zone, side, cal)
    front_row = zone in (2, 3, 4)
    best = None
    for k in range(len(pieces)):
        # the first or last flight of the segment has no neighbour (e.g. the ball is lost after an attack
        # error): its own first/last point is the touch
        P, A = (pieces[k - 1] if k else None), pieces[k]
        N = pieces[k + 1] if k + 1 < len(pieces) else None
        t0, g0 = _meet(P, A) if P else (0.0, 1e9)
        t1, g1 = _meet(A, N) if N else (0.0, 1e9)
        if g0 > 40:   # the tracker lost the ball at the touch: the flight's own first point
            t0 = (A["f0"] - 0.5) / FPS
        lost_end = N is None or g1 > 40
        if lost_end:   # ... or last point (a hard hit is often missed for a few frames)
            t1 = (A["f1"] + 0.5) / FPS
        dur = t1 - t0
        if not 0.3 <= dur <= 2.3 or abs(t0 - set_hint) > 2.2 or abs(t1 - attack_hint) > 2.2:
            continue
        hx, hy = pos(A, t1)
        if xr and not xr[0] <= hx <= xr[1]:
            continue
        if front_row and hy > cal["net_y"] + 70:
            continue
        ys = np.polyval(A["cy"], np.linspace(t0, t1, 50))
        apex_inside = 2 < int(np.argmin(ys)) < 47
        faster = N is not None and np.linalg.norm(_vel(N, t1 + 0.04)) > 1.2 * np.linalg.norm(_vel(A, t1 - 0.04))
        score = (-abs(t0 - set_hint) - abs(t1 - attack_hint) + apex_inside + faster + 0.5 * min(dur, 1.2))
        if best is None or score > best["score"]:
            best = {"score": score, "t_set": t0, "t_attack": t1, "cx": A["cx"], "cy": A["cy"], "lost_end": lost_end}
    return best


def polyline(s: dict, t_end: float | None = None, n: int = 160) -> np.ndarray:
    te = s["t_attack"] if t_end is None else min(t_end, s["t_attack"])
    ts = np.linspace(s["t_set"], te, max(2, int(n * (te - s["t_set"]) / max(s["t_attack"] - s["t_set"], 1e-3))))
    return np.array([pos(s, t) for t in ts]).round().astype(np.int32)


# ------------------------------------------------------------------ the attacker at the set touch

class People:
    """YOLOX person detector on a crop (input 416x416, letterboxed, raw BGR 0..255)."""
    IN = 416

    def __init__(self):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self.s = ort.InferenceSession(str(PERSON_MODEL), opts, providers=["CPUExecutionProvider"])
        grids, strides = [], []
        for st in (8, 16, 32):
            n = self.IN // st
            yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), st))
        self.grid, self.stride = np.concatenate(grids), np.concatenate(strides)

    def __call__(self, img, conf=0.3) -> np.ndarray:
        import cv2
        h, w = img.shape[:2]
        r = min(self.IN / h, self.IN / w)
        pad = np.full((self.IN, self.IN, 3), 114, np.uint8)
        pad[:int(h * r), :int(w * r)] = cv2.resize(img, (int(w * r), int(h * r)))
        o = self.s.run(None, {"images": pad.transpose(2, 0, 1)[None].astype(np.float32)})[0][0]
        xy = (o[:, :2] + self.grid) * self.stride
        wh = np.exp(o[:, 2:4]) * self.stride
        score = o[:, 4] * o[:, 5]          # objectness x person
        k = score > conf
        if not k.any():
            return np.zeros((0, 5))
        boxes = np.concatenate([xy[k] - wh[k] / 2, xy[k] + wh[k] / 2], 1) / r
        rects = [[float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])] for b in boxes]
        idx = np.array(cv2.dnn.NMSBoxes(rects, score[k].tolist(), conf, 0.45)).reshape(-1)
        return np.concatenate([boxes[idx], score[k][idx, None]], 1)


_people = None


def _iou(a, b):
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter + 1e-6)


def _shirt(img, b):
    import cv2
    x1, y1, x2, y2 = [int(v) for v in b[:4]]
    h = y2 - y1
    roi = img[max(0, y1 + int(0.15 * h)):max(0, y1 + int(0.55 * h)), max(0, x1):max(0, x2)]
    if roi.size == 0:
        return None
    hist = cv2.calcHist([cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)], [0, 1, 2], None, [12, 4, 4], [0, 180, 0, 256, 0, 256])
    return cv2.normalize(hist, hist).flatten()


def _floor_y(x, cal):
    x1, y1, x2, y2 = cal["left"], cal["left_base"], cal["right"], cal["right_base"]
    return y1 + (y2 - y1) * (x - x1) / (x2 - x1)


def attacker_at_set(frames: list[np.ndarray], ball: tuple[float, float], side: str, cal: dict):
    """Box (x1, y1, x2, y2) of the attacker in frames[0] (the set touch); frames[-1] is the attack touch and
    ball the ball there. None when no player can be followed back with confidence."""
    import cv2
    global _people
    if not PERSON_MODEL.is_file() or "left_base" not in cal:
        return None
    if _people is None:
        _people = People()
    roi_w, roi_h = 640, 560
    bx, by = ball
    x0 = int(np.clip(bx - roi_w / 2, 0, frames[0].shape[1] - roi_w))
    y0 = int(np.clip(by - 120, 0, frames[0].shape[0] - roi_h))
    found: dict[int, np.ndarray] = {}

    def people(i):
        if i not in found:
            p = _people(frames[i][y0:y0 + roi_h, x0:x0 + roi_w])
            p[:, [0, 2]] += x0
            p[:, [1, 3]] += y0
            found[i] = p
        return found[i]

    last = len(frames) - 1
    starts = []
    for b in people(last):
        w, h = b[2] - b[0], b[3] - b[1]
        if not (b[0] - 0.4 * w <= bx <= b[2] + 0.4 * w and b[1] - 0.7 * h <= by <= b[1] + 0.35 * h):
            continue
        if abs(b[3] - _floor_y((b[0] + b[2]) / 2, cal)) > 0.8 * h:   # at the net, not a line judge
            continue
        starts.append((np.hypot(bx - (b[0] + b[2]) / 2, by - b[1]) / h, b))
    for _, b0 in sorted(starts, key=lambda x: x[0]):
        ref = _shirt(frames[last], b0)
        cur, vel, lost, ok = b0, np.zeros(4), 0, ref is not None
        for i in range(last - 1, -1, -1):
            if not ok:
                break
            pred = cur[:4] + vel
            ph = pred[3] - pred[1]
            best = None
            for c in people(i):
                hc = _shirt(frames[i], c)
                if hc is None:
                    continue
                o, ratio = _iou(pred, c), (c[3] - c[1]) / max(ph, 1)
                sim = cv2.compareHist(ref, hc, cv2.HISTCMP_CORREL)
                if o > 0.2 and 0.7 <= ratio <= 1.45 and sim > 0.2 and (best is None or o + 0.7 * sim > best[0]):
                    best = (o + 0.7 * sim, c, hc)
            if best:
                vel = 0.6 * vel + 0.4 * (best[1][:4] - cur[:4])
                cur, lost = best[1], 0
                ref = 0.9 * ref + 0.1 * best[2]
            else:
                lost += 1
                ok = lost <= 6
                cur = np.concatenate([pred, [0]])
        if not ok:
            continue
        # at the set touch the attacker is starting his approach: feet clearly on his half, away from the net
        h = cur[3] - cur[1]
        fy, ly = cur[3], _floor_y((cur[0] + cur[2]) / 2, cal)
        if (fy > ly + 0.12 * h) if side == "near" else (fy < ly - 0.12 * h):
            return cur[:4]
    return None


def hand_at_ball(frame: np.ndarray, ball: tuple[float, float], cal: dict) -> bool | None:
    """Is a player at the net touching the ball here (a raised hand at it)? Used when the ball was lost at the
    end of the set: if nobody is at the ball, the ball was lost before the attack, not hit, and the time would
    be too short. None when the person detector is not available."""
    global _people
    if not PERSON_MODEL.is_file() or "left_base" not in cal:
        return None
    if _people is None:
        _people = People()
    bx, by = ball
    x0 = int(np.clip(bx - 320, 0, frame.shape[1] - 640))
    y0 = int(np.clip(by - 120, 0, frame.shape[0] - 560))
    for b in _people(frame[y0:y0 + 560, x0:x0 + 640]):
        b = b.copy()
        b[[0, 2]] += x0
        b[[1, 3]] += y0
        w, h = b[2] - b[0], b[3] - b[1]
        if (b[0] - 0.25 * w <= bx <= b[2] + 0.25 * w and b[1] - 0.45 * h <= by <= b[1] + 0.2 * h
                and abs(b[3] - _floor_y((b[0] + b[2]) / 2, cal)) <= 0.8 * h):
            return True
    return False


def person_near(frame: np.ndarray, xy) -> np.ndarray | None:
    """Box of the player nearest to a point given by whoever checked the frame (within about a body height)."""
    global _people
    if not PERSON_MODEL.is_file():
        return None
    if _people is None:
        _people = People()
    x, y = float(xy[0]), float(xy[1])
    best = None
    for b in _people(frame):
        h = b[3] - b[1]
        d = np.hypot((b[0] + b[2]) / 2 - x, (b[1] + b[3]) / 2 - y)
        if d <= 0.8 * h and (best is None or d < best[0]):
            best = (d, b[:4])
    return best[1] if best else None
