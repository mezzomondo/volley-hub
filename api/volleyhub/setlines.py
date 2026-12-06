"""Set lines: find the ball's flight from the set to the attack on the match video and draw it with a timer.

1. track(): a small ONNX model (models/ball.onnx, see NOTICE.md) finds the ball in every frame of the segment.
2. find_set(): between two touches the ball flies freely, so in the image x(t) and y(t) are close to quadratics.
   The track is split into such pieces (dynamic programming: fit error + a penalty per piece); a boundary is a
   touch. The set is the piece that starts near the scouted set time and ends near the scouted attack time at
   the attack zone (left or right part of the net, depending on the zone and on which side of the net the team
   plays, which the worker settles per set). Touch times are where neighbouring pieces meet, to a frame or so.
3. The worker draws the fitted flight while the ball travels, keeps earlier lines on screen (fixed camera) and
   adds a timer in tenths of a second.

Net calibration (video.calibration): x of the left and right posts and y of the net top in the 1280x720 image.
"""

from pathlib import Path

import numpy as np

FPS = 30.0
MODEL = Path(__file__).with_name("models") / "ball.onnx"
IN_W, IN_H, SEQ = 512, 288, 9
DEFAULT_CALIBRATION = {"left": 215, "right": 745, "net_y": 250}   # Onyx home hall, camera in the corner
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


def track(small: list[np.ndarray], width: int, height: int) -> np.ndarray:
    """Ball position per frame from 512x288 grayscale frames: rows (frame, x, y) in full-size pixels."""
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
            _, binary = cv2.threshold(heat[i], 0.5, 1.0, cv2.THRESH_BINARY)
            cs, _ = cv2.findContours((binary * 255).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if cs:
                m = cv2.moments(max(cs, key=cv2.contourArea))
                if m["m00"]:
                    out.append((b + i, m["m10"] / m["m00"] * width / IN_W, m["m01"] / m["m00"] * height / IN_H))
    return np.array(out, dtype=float).reshape(-1, 3)


# ------------------------------------------------------------------ flights

def _clean(a: np.ndarray) -> np.ndarray:
    """Drop isolated jumps (a detection far from both neighbours)."""
    keep = np.ones(len(a), bool)
    for i in range(1, len(a) - 1):
        d1 = np.hypot(*(a[i, 1:] - a[i - 1, 1:])) / max(1, a[i, 0] - a[i - 1, 0])
        d2 = np.hypot(*(a[i, 1:] - a[i + 1, 1:])) / max(1, a[i + 1, 0] - a[i, 0])
        keep[i] = not (d1 > 60 and d2 > 60)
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
            out[-1] = {"i": p["i"], "j": b["j"], "f0": p["f0"], "f1": b["f1"], "cx": cx, "cy": cy}
        else:
            out.append(b)
    return out


def flights(a: np.ndarray) -> list[dict]:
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
    for k in range(1, len(pieces) - 1):
        P, A, N = pieces[k - 1], pieces[k], pieces[k + 1]
        (t0, g0), (t1, g1) = _meet(P, A), _meet(A, N)
        if g0 > 40:   # the tracker lost the ball at the touch: the flight's own first point
            t0 = (A["f0"] - 0.5) / FPS
        if g1 > 40:   # ... or last point (a hard hit is often missed for a few frames)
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
        faster = np.linalg.norm(_vel(N, t1 + 0.04)) > 1.2 * np.linalg.norm(_vel(A, t1 - 0.04))
        score = (-abs(t0 - set_hint) - abs(t1 - attack_hint) + apex_inside + faster + 0.5 * min(dur, 1.2))
        if best is None or score > best["score"]:
            best = {"score": score, "t_set": t0, "t_attack": t1, "cx": A["cx"], "cy": A["cy"]}
    return best


def polyline(s: dict, t_end: float | None = None, n: int = 160) -> np.ndarray:
    te = s["t_attack"] if t_end is None else min(t_end, s["t_attack"])
    ts = np.linspace(s["t_set"], te, max(2, int(n * (te - s["t_set"]) / max(s["t_attack"] - s["t_set"], 1e-3))))
    return np.array([pos(s, t) for t in ts]).round().astype(np.int32)
