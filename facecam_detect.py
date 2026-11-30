"""Find the facecam box in a gameplay video, locally, without any online AI.

A streamer's webcam is a rectangle near the edge of the frame that holds the same face across many moments of the video.
Game panels (minimap, HUD, chat) also have static straight borders, so a border alone is not enough:

  1. look at ~14 frames spread through the video,
  2. mark the pixels that carry an edge in (almost) every frame: static borders,
  3. list the best rectangles anchored at a corner/edge whose inner borders are static,
  4. run the small YuNet face detector (MIT licence, 230 KB, models/face_detection_yunet_2023mar.onnx) inside each candidate,
     and require the face to stay in the same local spot, at the same size, across most of the samples,
  5. if no bordered rectangle qualifies, only accept a high-confidence *tracked* face that stays in an edge area for the
     whole sample set. A single face in one frame is never enough.

Only a sure answer is returned. With no convincing webcam the answer is "no facecam": no box is invented from a cutscene
face, poster or game NPC. Needs numpy + OpenCV (both already required by the app).
"""
import math
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import storage

try:
    import cv2
except ImportError:      # the app lists opencv-python-headless; without it detection is simply unavailable
    cv2 = None

BW, BH = 640, 360          # frames kept for face detection
W, H = 320, 180            # frames used for the border search
FRAMES = 14
MODEL = Path(__file__).resolve().parent / 'models' / 'face_detection_yunet_2023mar.onnx'
MIN_FACE_SCORE = 0.55
MIN_FACE_RATE = 0.55
MIN_TRACK_RATE = 0.72
MIN_LIVE = 0.35      # a channel logo, drawn avatar or still picture does not change between frames; a real webcam always does a little


def _duration(path):
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)], capture_output=True, text=True, timeout=30)
    return float(r.stdout.strip() or 0)


def sample_frames(path, n=FRAMES, with_times=False):
    """n BGR frames (n, BH, BW, 3) from evenly spread moments of the video.

    `with_times=True` also returns the source timestamps, used by the face tracker.
    """
    dur = _duration(path)
    if dur <= 0:
        raise ValueError('Could not read the video.')
    lo, hi = dur * .06, dur * .94
    times = [lo + (hi - lo) * i / max(1, n - 1) for i in range(n)] if dur > 8 else [dur * (i + .5) / n for i in range(n)]
    frames, used = [], []
    with tempfile.TemporaryDirectory(dir=str(storage.TMP_ROOT)) as d:
        for i, t in enumerate(times):
            out = Path(d) / f'f{i}.png'
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-ss', f'{t:.2f}', '-i', str(path), '-frames:v', '1', '-vf', f'scale={BW}:{BH}', str(out)],
                           capture_output=True, timeout=60)
            if out.exists():
                img = cv2.imread(str(out), cv2.IMREAD_COLOR)
                if img is not None and img.shape[:2] == (BH, BW):
                    frames.append(img)
                    used.append(t)
    if len(frames) < 6:
        raise ValueError('Not enough frames could be read from this video.')
    stack = np.stack(frames)
    return (stack, used) if with_times else stack


def _gray_small(frames):
    return np.stack([cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (W, H), interpolation=cv2.INTER_AREA).astype(np.float32) for f in frames])


def static_edges(gray):
    """(thin, thick): pixels on an edge in at least 75% of the frames; thick is dilated by one pixel so a border that
    shifts by a pixel still counts."""
    freq = np.zeros(gray.shape[1:], np.float32)
    for f in gray:
        g = cv2.GaussianBlur(f, (3, 3), 0)
        gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
        freq += (np.hypot(gx, gy) > 60).astype(np.float32)
    freq /= len(gray)
    thin = (freq >= .75).astype(np.uint8)
    return thin, cv2.dilate(thin, np.ones((3, 3), np.uint8)).astype(np.float32)


def _vseg(cs, x, y0, y1):
    """Mean of the static-edge mask along column x between rows y0 and y1 (cs = cumulative sums down the rows)."""
    if x < 0 or x >= W or y1 <= y0:
        return 0.0
    top = cs[y0 - 1, x] if y0 > 0 else 0.0
    return float((cs[min(y1, H) - 1, x] - top) / (min(y1, H) - y0))


def _hseg(cs, y, x0, x1):
    """Mean of the static-edge mask along row y between columns x0 and x1 (cs = cumulative sums along the columns)."""
    if y < 0 or y >= H or x1 <= x0:
        return 0.0
    left = cs[y, x0 - 1] if x0 > 0 else 0.0
    return float((cs[y, min(x1, W) - 1] - left) / (min(x1, W) - x0))


def _runs(line, min_len, gap=3):
    """(start, end) of runs of non-zero values in a 1-D array, bridging gaps of up to `gap` pixels."""
    idx = np.flatnonzero(line)
    if idx.size == 0:
        return []
    cuts = np.flatnonzero(np.diff(idx) > gap)
    starts = np.r_[idx[0], idx[cuts + 1]]
    ends = np.r_[idx[cuts], idx[-1]]
    return [(int(a), int(b)) for a, b in zip(starts, ends) if b - a + 1 >= min_len]


def _segments(mask, vertical, min_len):
    """Static straight segments as (pos, start, end), one per cluster of neighbouring lines, plus the frame edge itself."""
    raw = []
    n = W if vertical else H
    span = H if vertical else W
    for p in range(n):
        line = mask[:, p] if vertical else mask[p, :]
        for a, b in _runs(line, min_len):
            raw.append((p, a, b))
    clusters = []
    for p, a, b in raw:
        for c in clusters:
            if abs(p - c['last']) <= 1 and min(b, c['b']) - max(a, c['a']) > .6 * min(b - a, c['b'] - c['a']):
                c['pos'].append(p)
                c['last'] = p
                c['a'], c['b'] = min(a, c['a']), max(b, c['b'])
                break
        else:
            clusters.append({'pos': [p], 'last': p, 'a': a, 'b': b})
    out = [(int(np.median(c['pos'])), c['a'], c['b']) for c in clusters]
    out += [(0, 0, span - 1), (n - 1, 0, span - 1)]                      # the frame's own edges
    return out


def candidates(gray, limit=24, min_border=.55):
    """Best distinct rectangles (small-frame pixels) whose four sides are static straight lines or the frame edge."""
    thin, thick = static_edges(gray)
    cs_r, cs_c = np.cumsum(thick, axis=0), np.cumsum(thick, axis=1)
    std = gray.std(axis=0)
    mean = gray.mean(axis=0)
    min_w, max_w = int(W * .09), int(W * .46)
    min_h, max_h = int(H * .12), int(H * .66)
    seen, vs = set(), []
    for seg in _segments(thin, True, int(H * .10)) + _segments(thick, True, int(H * .10)):     # thin lines and bridged lines both count
        key = (seg[0], seg[1] // 3, seg[2] // 3)
        if key not in seen:
            seen.add(key)
            vs.append(seg)
    found = []
    for xl, yl0, yl1 in vs:
        for xr, yr0, yr1 in vs:
            w = xr - xl
            if not min_w <= w <= max_w:
                continue
            y0, y1 = max(yl0, yr0), min(yl1, yr1)
            h = y1 - y0
            if not min_h <= h <= max_h or not .45 <= w / float(h) <= 2.3:
                continue
            top = 1.0 if y0 <= 2 else max(_hseg(cs_c, yy, xl, xr) for yy in (y0 - 1, y0, y0 + 1) if 0 <= yy < H)
            bot = 1.0 if y1 >= H - 3 else max(_hseg(cs_c, yy, xl, xr) for yy in (y1 - 1, y1, y1 + 1) if 0 <= yy < H)
            left = 1.0 if xl <= 1 else max(_vseg(cs_r, xx, y0, y1) for xx in (xl - 1, xl, xl + 1) if 0 <= xx < W)
            right = 1.0 if xr >= W - 2 else max(_vseg(cs_r, xx, y0, y1) for xx in (xr - 1, xr, xr + 1) if 0 <= xx < W)
            border = min(top, bot, left, right)
            if border >= min_border:
                touches = [xl <= 1, xr >= W - 2, y0 <= 2, y1 >= H - 3]
                if sum(touches) >= 3:       # most of the frame, not a webcam
                    continue
                found.append((border, xl, y0, w, h, 'edge' if any(touches) else 'float'))
    found.sort(key=lambda c: (-round(c[0], 2), -c[3] * c[4]))
    picked = []
    for b, x0, y0, w, h, kind in found:
        if any(_iou((x0, y0, w, h), (p['x0'], p['y0'], p['w'], p['h'])) > .7 for p in picked):      # nested boxes are kept on purpose
            continue
        inside = std[y0 + 2:y0 + h - 2, x0 + 2:x0 + w - 2]
        ya, yb, xa, xb = max(0, y0 - 6), min(H, y0 + h + 6), max(0, x0 - 6), min(W, x0 + w + 6)
        outer = mean[ya:yb, xa:xb]
        mask = np.ones_like(outer, bool)
        mask[y0 - ya:y0 - ya + h, x0 - xa:x0 - xa + w] = False
        contrast = abs(float(mean[y0 + 3:y0 + h - 3, x0 + 3:x0 + w - 3].mean()) - float(outer[mask].mean())) if mask.any() else 0.0
        picked.append({'border': float(b), 'x0': x0, 'y0': y0, 'w': w, 'h': h, 'corner': kind,
                       'calm': float(inside.mean()) if inside.size else 99.0, 'contrast': contrast})
        if len(picked) >= limit:
            break
    return picked, float(np.median(std))


def _iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix, iy = max(0, min(ax + aw, bx + bw) - max(ax, bx)), max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    return inter / float(aw * ah + bw * bh - inter + 1e-9)


class Faces:
    """YuNet wrapper: faces(image) -> [(x, y, w, h, score)]."""
    def __init__(self):
        if not MODEL.exists():
            raise FileNotFoundError(f'Face model missing: {MODEL}')
        self.det = cv2.FaceDetectorYN.create(str(MODEL), '', (320, 320), 0.6, 0.3, 500)

    def find(self, img):
        h, w = img.shape[:2]
        self.det.setInputSize((w, h))
        _, out = self.det.detect(img)
        return [] if out is None else [(float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[14])) for r in out]


def is_live(calm):
    """False for a picture that never changes (typical logo or avatar box), True for moving video."""
    return calm >= MIN_LIVE


def _crop_motion(frames, x0, y0, w, h, size=(80, 45)):
    """Mean pixel change between consecutive samples inside a source-pixel rectangle."""
    crops = []
    for f in frames:
        crop = f[max(0, y0):min(BH, y0 + h), max(0, x0):min(BW, x0 + w)]
        if crop.size == 0:
            return 0.0
        crops.append(cv2.resize(crop, size, interpolation=cv2.INTER_AREA).astype(np.float32))
    return float(np.abs(np.diff(np.stack(crops), axis=0)).mean())


def _best_face(crop, faces):
    """Best face inside a webcam crop: confident, reasonably large and not clipped by the crop edge."""
    scale = max(1.0, 192.0 / min(crop.shape[:2]))
    if scale > 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    cw, ch = crop.shape[1], crop.shape[0]
    best = None
    for r in faces.find(crop):
        x, y, fw, fh, score = r
        if score < MIN_FACE_SCORE or fw < .08 * cw or fh < .10 * ch or fw > .96 * cw or fh > .96 * ch:
            continue
        cx, cy = (x + fw / 2) / cw, (y + fh / 2) / ch
        if not (.08 <= cx <= .92 and .08 <= cy <= .92):
            continue
        rank = score * min(fw * fh / float(cw * ch), .6)
        if best is None or rank > best[0]:
            best = (rank, cx, cy, fw / cw, fh / ch, score)
    return None if best is None else best[1:]


def face_evidence(frames, cand, faces):
    """Temporal/local face evidence for a candidate (candidate in small-frame pixels)."""
    sx, sy = BW / W, BH / H
    x0, y0 = int(cand['x0'] * sx), int(cand['y0'] * sy)
    w, h = int(cand['w'] * sx), int(cand['h'] * sy)
    found = []
    for f in frames:
        crop = f[y0:y0 + h, x0:x0 + w]
        if crop.size == 0:
            continue
        face = _best_face(crop, faces)
        if face:
            found.append(face)
    n = max(1, len(frames))
    rate = len(found) / float(n)
    if found:
        centers = np.array([[p[0], p[1]] for p in found])
        sizes = np.array([[p[2], p[3]] for p in found])
        drift = float(np.mean(np.abs(centers - np.median(centers, axis=0))))
        med = np.median(sizes, axis=0)
        jitter = float(np.mean(np.abs(sizes - med) / np.maximum(med, 1e-3)))
        score = float(np.mean([p[4] for p in found]))
        area = float(np.median(sizes[:, 0] * sizes[:, 1]))
    else:
        drift, jitter, score, area = 1.0, 1.0, 0.0, 0.0
    stability = max(0.0, 1.0 - drift / .18) * max(0.0, 1.0 - jitter / .30)
    motion = _crop_motion(frames, x0, y0, w, h)
    return {'rate': round(rate, 3), 'score': round(score, 3), 'drift': round(drift, 3), 'jitter': round(jitter, 3),
            'stability': round(stability, 3), 'face_area': round(area, 3), 'motion': round(motion, 3)}


def face_rate(frames, cand, faces):
    """Backwards-compatible wrapper: share of frames with a confident, stable face in the candidate."""
    return face_evidence(frames, cand, faces)['rate']


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _link_tracks(detections_by_frame, max_gap=3, max_dist=.13):
    """Greedy short-track assignment. A jump, a big size change or a gap breaks the track."""
    tracks = []
    for index, detections in enumerate(detections_by_frame):
        used = set()
        for cx, cy, fw, fh, score in detections:
            chosen, chosen_key = None, 1e9
            for ti, track in enumerate(tracks):
                if ti in used:
                    continue
                last = track['points'][-1]
                gap = index - last['i']
                if gap > max_gap:
                    continue
                px, py = last['cx'], last['cy']
                if len(track['points']) >= 2:
                    prev = track['points'][-2]
                    step = gap / float(max(1, last['i'] - prev['i']))
                    px = _clamp(last['cx'] + (last['cx'] - prev['cx']) * step, last['cx'] - .06, last['cx'] + .06)
                    py = _clamp(last['cy'] + (last['cy'] - prev['cy']) * step, last['cy'] - .06, last['cy'] + .06)
                dist = math.hypot(cx - px, cy - py)
                ratio = max(fw / max(last['fw'], 1e-3), fh / max(last['fh'], 1e-3))
                small = min(fw / max(last['fw'], 1e-3), fh / max(last['fh'], 1e-3))
                if dist > max_dist or ratio > 1.8 or small < .55:
                    continue
                key = dist + .03 * abs(math.log(ratio)) + .004 * gap
                if key < chosen_key:
                    chosen, chosen_key = (ti, track), key
            if chosen is None:
                chosen = (len(tracks), {'points': []})
                tracks.append(chosen[1])
            used.add(chosen[0])
            chosen[1]['points'].append({'i': index, 'cx': cx, 'cy': cy, 'fw': fw, 'fh': fh, 'score': score})
    return tracks


def _best_track(tracks, count):
    """The longest track that survives the identity/stability checks; no short or jumpy track qualifies."""
    if not tracks:
        return None
    track = max(tracks, key=lambda t: (len(t['points']), min(p['score'] for p in t['points'])))
    points = track['points']
    rate = len(points) / float(max(1, count))
    if rate < MIN_TRACK_RATE:
        return None
    centers = np.array([[p['cx'], p['cy']] for p in points])
    sizes = np.array([[p['fw'], p['fh']] for p in points])
    drift = float(np.mean(np.abs(centers - np.median(centers, axis=0))))
    med = np.median(sizes, axis=0)
    jitter = float(np.mean(np.abs(sizes - med) / np.maximum(med, 1e-3)))
    score = float(np.mean([p['score'] for p in points]))
    if drift > .10 or jitter > .30 or score < .66:
        return None
    return {'points': points, 'rate': rate, 'drift': drift, 'jitter': jitter, 'score': score}


def _edge_candidate(cx, cy, fw, fh):
    """A webcam sits on an edge. Reject faces in the middle of the action (NPC, cutscene, poster)."""
    if not (cy <= .34 or cy >= .66 or cx <= .28 or cx >= .72):
        return False
    return not (.30 < cx < .70 and .24 < cy < .76)


def _scaled_faces(img, faces, target=192):
    """Run YuNet on a square, upscaled crop; small webcam faces on a 640x360 frame are otherwise missed."""
    h, w = img.shape[:2]
    scale = max(1.0, float(target) / w, float(target) / h)
    if scale > 1:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return [(x / scale, y / scale, fw / scale, fh / scale, score) for x, y, fw, fh, score in faces.find(img)]


def _dedupe_faces(detections):
    out = []
    for d in sorted(detections, key=lambda x: -x[4]):
        if any(math.hypot(d[0] - o[0], d[1] - o[1]) < .05 and abs(d[2] - o[2]) < .04 for o in out):
            continue
        out.append(d)
    return out


def _face_detections_by_frame(frames, faces):
    """Full-frame YuNet detections kept only when they sit in a plausible facecam edge area."""
    per_frame = []
    for frame in frames:
        detections = []
        for x, y, fw, fh, score in faces.find(frame):
            cx, cy = (x + fw / 2) / BW, (y + fh / 2) / BH
            fnw, fnh = fw / BW, fh / BH
            if score < .62 or fnw < .035 or fnw > .30 or fnh < .05 or fnh > .32 or not _edge_candidate(cx, cy, fnw, fnh):
                continue
            detections.append((cx, cy, fnw, fnh, score))
        per_frame.append(_dedupe_faces(detections))
    return per_frame


def _track_faces(frames, faces):
    """Faces YuNet sees on the full frame, restricted to an edge area."""
    return _link_tracks(_face_detections_by_frame(frames, faces))


def _edge_windows():
    """Small square windows along the frame edges. YuNet is much more reliable on a tight face-sized crop than on a
    whole gameplay frame; overlapping detections are deduplicated before tracking."""
    size = 70
    xs = list(range(0, BW - size + 1, 70))
    ys = list(range(0, BH - size + 1, 70))
    windows = []
    for x in xs:
        windows += [(x, 0), (x, 35), (x, BH - size), (x, BH - size - 35)]
    for y in ys:
        windows += [(0, y), (35, y), (BW - size, y), (BW - size - 35, y)]
    return windows


def _edge_tracks(frames, faces):
    """Look for a face in small windows along the edges. This finds a webcam when YuNet misses it on the full frame;
    every detection is mapped back to full-frame coordinates before tracking."""
    windows = _edge_windows()
    per_frame = []
    for frame in frames:
        detections = []
        for x0, y0 in windows:
            for x, y, fw, fh, score in _scaled_faces(frame[y0:y0 + 70, x0:x0 + 70], faces):
                cx, cy = (x0 + x + fw / 2) / BW, (y0 + y + fh / 2) / BH
                gw, gh = fw / BW, fh / BH
                if score < .60 or gw < .035 or gw > .30 or gh < .05 or gh > .32 or not _edge_candidate(cx, cy, gw, gh):
                    continue
                detections.append((cx, cy, gw, gh, score))
        per_frame.append(_dedupe_faces(detections))
    return _link_tracks(per_frame)


def _boxes_from_track(points, times):
    """One conservative box size for the whole track; only x/y move, so FFmpeg can follow it smoothly."""
    bw = _clamp(max(p['fw'] for p in points) * 2.8, .16, .36)
    bh = _clamp(max(p['fh'] for p in points) * 2.4, .20, .46)
    return [{'t': float(times[p['i']]), 'x': round(_clamp(p['cx'] - bw * .50, 0, 1 - bw), 4),
             'y': round(_clamp(p['cy'] - bh * .45, 0, 1 - bh), 4), 'w': round(bw, 4), 'h': round(bh, 4)}
            for p in points]


def face_track(frames, times, faces):
    """High-confidence fallback: a face that stays in an edge area for most samples (moving/borderless webcam).

    This is deliberately strict: one face, a HUD portrait, a cutscene or a poster is not enough.
    """
    best = _best_track(_track_faces(frames, faces), len(frames))
    if best is None:
        best = _best_track(_edge_tracks(frames, faces), len(frames))
    if best is None:
        return None
    points = best['points']
    boxes = _boxes_from_track(points, times)
    xs0, ys0 = min(b['x'] for b in boxes), min(b['y'] for b in boxes)
    xs1, ys1 = max(b['x'] + b['w'] for b in boxes), max(b['y'] + b['h'] for b in boxes)
    cam = (xs0, ys0, xs1 - xs0, ys1 - ys0)
    motion = _crop_motion(frames, int(xs0 * BW), int(ys0 * BH), int(cam[2] * BW), int(cam[3] * BH))
    if motion < .35:
        return None
    confidence = min(.78, best['rate'] * .55 + best['score'] * .25
                     + max(0, 1 - best['drift'] / .10) * .10 + max(0, 1 - best['jitter'] / .30) * .10)
    return {'found': True, 'method': 'face-track', 'confidence': round(confidence, 2), 'corner': 'edge',
            'cam': {'x': round(xs0, 4), 'y': round(ys0, 4), 'w': round(cam[2], 4), 'h': round(cam[3], 4)},
            'cam_track': boxes, 'face_rate': round(best['rate'], 2), 'face_score': round(best['score'], 2),
            'face_drift': round(best['drift'], 3), 'face_size_jitter': round(best['jitter'], 3),
            'inside_motion': round(motion, 2),
            'limitation': 'Box inferred from a tracked face rather than a visible border; review it before relying on it.'}


def borderless_face(frames, times, faces):
    """Original-style face-only fallback: a face that recurs near an edge in most sampled frames.

    The strict single-track fallback breaks when a long stream moves its webcam between two stable positions. This
    restores the original's tolerant per-frame consensus instead of requiring one uninterrupted identity track, while
    keeping a per-frame track so the renderer can follow the webcam.
    """
    per_frame = _face_detections_by_frame(frames, faces)
    best = None
    for reference in [d for detections in per_frame for d in detections]:
        matched = []
        for i, detections in enumerate(per_frame):
            pick = None
            for d in detections:
                if d[4] < MIN_FACE_SCORE:
                    continue
                # Original allowed ~45% of the face size; 60% still rejects unrelated faces/portraits but survives pose changes.
                if abs(d[0] - reference[0]) > max(.045, reference[2] * .60):
                    continue
                if abs(d[1] - reference[1]) > max(.070, reference[3] * .60):
                    continue
                ratio = max(d[2] / max(reference[2], 1e-3), reference[2] / max(d[2], 1e-3),
                            d[3] / max(reference[3], 1e-3), reference[3] / max(d[3], 1e-3))
                if ratio > 1.8:
                    continue
                if pick is None or d[4] > pick[4]:
                    pick = d
            if pick is not None:
                matched.append((i, pick))
        if not matched:
            continue
        rate = len(matched) / float(max(1, len(frames)))
        score = sum(p[4] for _, p in matched) / len(matched)
        key = (round(rate, 3), score)
        if best is None or key > best[0]:
            best = (key, matched)
    if not best or best[0][0] < .60 or best[0][1] < MIN_FACE_SCORE:
        return None
    matched = best[1]
    left = min(_clamp(p[0] - p[2] * .50, 0, 1) for _, p in matched)
    top = min(_clamp(p[1] - p[3] * .50, 0, 1) for _, p in matched)
    right = max(_clamp(p[0] + p[2] * .50, 0, 1) for _, p in matched)
    bottom = max(_clamp(p[1] + p[3] * .50, 0, 1) for _, p in matched)
    pad_x, pad_y = max(.02, (right - left) * .18), max(.03, (bottom - top) * .16)
    x0, y0 = _clamp(left - pad_x, 0, 1), _clamp(top - pad_y, 0, 1)
    x1, y1 = _clamp(right + pad_x, 0, 1), _clamp(bottom + pad_y, 0, 1)
    cam = (x0, y0, x1 - x0, y1 - y0)
    motion = _crop_motion(frames, int(x0 * BW), int(y0 * BH), int(cam[2] * BW), int(cam[3] * BH))
    if motion < MIN_LIVE:
        return None
    points = [{'i': i, 'cx': p[0], 'cy': p[1], 'fw': p[2], 'fh': p[3], 'score': p[4]} for i, p in matched]
    return {'found': True, 'method': 'face-only', 'confidence': round(min(.78, best[0][0] * .65 + best[0][1] * .25), 2),
            'corner': 'edge',
            'cam': {'x': round(x0, 4), 'y': round(y0, 4), 'w': round(cam[2], 4), 'h': round(cam[3], 4)},
            'cam_track': _boxes_from_track(points, times),
            'face_rate': round(best[0][0], 2), 'face_score': round(best[0][1], 2),
            'inside_motion': round(motion, 2),
            'limitation': 'Box inferred from a repeating face near an edge rather than a visible border; review it before relying on it.'}


def rect_track(frames, times, faces, x0, y0, w, h):
    """Per-frame boxes for a face inside a bordered candidate, so a moving webcam can be followed."""
    sx, sy = BW / W, BH / H
    px0, py0 = int(x0 * sx), int(y0 * sy)
    pw, ph = int(w * sx), int(h * sy)
    per_frame = [[] for _ in frames]
    for i, frame in enumerate(frames):
        crop = frame[py0:py0 + ph, px0:px0 + pw]
        face = _best_face(crop, faces) if crop.size else None
        if face:
            cx, cy, fw, fh, score = face
            per_frame[i].append(((x0 + cx * w) / W, (y0 + cy * h) / H, fw * w / W, fh * h / H, score))
    best = _best_track(_link_tracks(per_frame, max_gap=2), len(frames))
    return None if best is None else _boxes_from_track(best['points'], times)


def detect_from_frames(frames, faces=None, times=None):
    gray = _gray_small(frames)
    cands, game_motion = candidates(gray)
    faces = faces or Faces()
    times = times or [float(i) / max(1, len(frames) - 1) for i in range(len(frames))]
    scored = []
    for c in cands:
        ev = face_evidence(frames, c, faces)
        c['faces'] = ev['rate']
        c['evidence'] = ev
        area = c['w'] * c['h'] / float(W * H)
        if (ev['rate'] < MIN_FACE_RATE or ev['score'] < .55 or ev['stability'] < .25 or ev['motion'] < .25
                or c['border'] < .58 or not .015 <= area <= .30):
            continue
        size_fit = max(0.0, 1.0 - abs(ev['face_area'] - .55) / .55)
        # Border strength matters as much as the face itself: a loose box around a face is not a webcam edge.
        score = (.34 * ev['rate'] + .12 * ev['score'] + .10 * ev['stability'] + .24 * c['border']
                 + .08 * min(ev['motion'] / 6.0, 1.0) + .07 * size_fit + .05 * min(area / .12, 1.0))
        scored.append((score, c))
    if scored:
        score, face_c = max(scored, key=lambda t: t[0])
        ev = face_c['evidence']
        c = face_c
        # YuNet can find the face inside a framed webcam but miss it on the full frame with a white border. Keep the
        # face evidence, but return the smallest enclosing static-border rectangle so the crop includes the frame.
        enclosing = [o for o in cands if o is not c
                     and o['x0'] <= c['x0'] + 2 and o['y0'] <= c['y0'] + 2
                     and o['x0'] + o['w'] >= c['x0'] + c['w'] - 2 and o['y0'] + o['h'] >= c['y0'] + c['h'] - 2
                     and o['w'] * o['h'] > c['w'] * c['h']
                     and o['w'] * o['h'] <= 6 * c['w'] * c['h'] and o['w'] * o['h'] / float(W * H) <= .30
                     and o['border'] >= max(.72, c['border'] - .08)
                     and sum((o['x0'] <= 1, o['x0'] + o['w'] >= W - 2, o['y0'] <= 2, o['y0'] + o['h'] >= H - 3)) <= 2]
        if enclosing:
            c = min(enclosing, key=lambda x: x['w'] * x['h'])
        result = {'found': True, 'method': 'border+face', 'confidence': round(min(1.0, score), 2), 'corner': c['corner'],
                  'cam': {'x': round(c['x0'] / W, 4), 'y': round(c['y0'] / H, 4), 'w': round(c['w'] / W, 4), 'h': round(c['h'] / H, 4)},
                  'face_rate': ev['rate'], 'face_score': ev['score'], 'face_drift': ev['drift'], 'face_size_jitter': ev['jitter'],
                  'inside_motion': ev['motion'], 'border': round(c['border'], 2), 'calm': round(c['calm'], 1),
                  'game_motion': round(game_motion, 1)}
        track = rect_track(frames, times, faces, face_c['x0'], face_c['y0'], face_c['w'], face_c['h'])
        if track:
            result['cam_track'] = track
        return result
    tracked = face_track(frames, times, faces)
    if not tracked:
        tracked = borderless_face(frames, times, faces)
    if tracked:
        tracked['game_motion'] = round(game_motion, 1)
        return tracked
    return {'found': False, 'confidence': 0.0, 'game_motion': round(game_motion, 1),
            'reason': 'no steady edge region holds the same face across the sampled moments, and no tracked face was reliable enough'}


def _inset_rect(c, inset=.006):
    return {'x': round(_clamp(c['x'] + inset, 0, 1), 4), 'y': round(_clamp(c['y'] + inset, 0, 1), 4),
            'w': round(max(.02, min(c['w'] - 2 * inset, 1 - c['x'] - inset)), 4),
            'h': round(max(.02, min(c['h'] - 2 * inset, 1 - c['y'] - inset)), 4)}


def complement_rect(c):
    """Largest gameplay strip left after removing the webcam box (normalized coordinates)."""
    x, y, w, h = float(c['x']), float(c['y']), float(c['w']), float(c['h'])
    strips = [{'x': 0.0, 'y': 0.0, 'w': x, 'h': 1.0},
              {'x': x + w, 'y': 0.0, 'w': 1.0 - x - w, 'h': 1.0},
              {'x': 0.0, 'y': 0.0, 'w': 1.0, 'h': y},
              {'x': 0.0, 'y': y + h, 'w': 1.0, 'h': 1.0 - y - h}]
    strips = [s for s in strips if s['w'] >= .05 and s['h'] >= .05]
    if not strips:
        return {'x': 0, 'y': 0, 'w': 1, 'h': 1}
    best = max(strips, key=lambda s: s['w'] * s['h'])
    return {k: round(v, 4) for k, v in best.items()}


def detect(path):
    """Detect the facecam in a video file, with normalized cam/game boxes and (when reliable) a cam track."""
    if cv2 is None:
        return {'found': False, 'reason': 'OpenCV is not installed (pip install opencv-python-headless)', 'confidence': 0.0}
    frames, times = sample_frames(path, with_times=True)
    res = detect_from_frames(frames, times=times)
    if res['found']:
        res['cam'] = _inset_rect(res['cam'])
        if res.get('cam_track'):
            res['cam_track'] = [{**_inset_rect(point), 't': round(float(point['t']), 2)} for point in res['cam_track']]
        res['game'] = complement_rect(res['cam'])
        res['limitation'] = res.get('limitation') or (
            'A baked-in webcam may still appear in layouts that reuse the full source; the gameplay crop only avoids it where a crop is possible.')
    return res


def attach(app, data):
    from fastapi import HTTPException

    @app.post('/facecam/detect')
    def facecam_detect(b: dict):
        sid = str(b.get('id', ''))
        p = Path(data) / (sid + '.mp4')
        if not sid.isalnum() or not p.exists():
            raise HTTPException(400, 'Add a video first (wait for it to finish loading).')
        try:
            return detect(p)
        except (ValueError, FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
            raise HTTPException(400, 'Could not look for a facecam: ' + str(e)[:150])
