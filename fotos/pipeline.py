# Photo editing for listings: puts the item on the grey concrete floor
# (fotos/vorlagen/untergrund.png) in a natural way.
#
# Rules (from the user's photo guidelines):
# - Nothing is cut off the item: only the floor around it is replaced.
#   Holes inside the outline are filled from the surrounding garment.
# - The new floor follows the camera angle of the original photo (perspective
#   from the floor tile seams) and its light falloff, plus a soft shadow.
# - Portrait 3:4 (3024x4032), item centred with ~10 % margin.
# - Close-ups (labels, details): crop, slight brighten; visible floor is
#   replaced by the flat concrete (no perspective).
# - Minimal retouching: slight brighten, a bit less saturation (whites not
#   yellow), red hands toned down on blue items, slight sharpening.
#   Stains and wear stay visible.
#
# Heavy dependencies (numpy, opencv, rembg/onnxruntime) are only needed for
# this module: requirements-app.txt. They are imported lazily so the bot runs
# without them (e.g. on the Raspberry Pi).

import logging
import math
import random
from pathlib import Path

logger = logging.getLogger(__name__)

TEMPLATE = Path(__file__).parent / "vorlagen" / "untergrund.png"
# The template is small (554 px): it is shown about 2.3 times across the frame
# and quilted, so the fine grain stays sharp instead of being upscaled 5x.
TEMPLATE_REPEAT = 2.3
MAX_TILT = 0.5  # radians (~29 deg): steeper estimates squash the far floor into streaks
OUT_W, OUT_H = 3024, 4032
MARGIN = 0.10  # free space around the item, share of the frame
WORK_LONG_SIDE = 2400  # processing resolution (long side) before the final resize
MASK_LONG_SIDE = 1024  # input size for the segmentation model
DEFAULT_MODEL = "birefnet-general"

_sessions: dict = {}


class MissingDependencies(RuntimeError):
    pass


def _deps():
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        import rembg  # noqa: F401
    except ImportError as exc:
        raise MissingDependencies(
            "Bildbearbeitung nicht installiert. Im Bot-Ordner ausführen: pip install -r requirements-app.txt"
        ) from exc


def _session(model: str):
    import rembg
    if model not in _sessions:
        logger.info(f"Loading segmentation model {model} (first time downloads it)")
        import onnxruntime as ort
        opts = ort.SessionOptions()
        # no memory arena: otherwise RAM grows with every photo and is never returned
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        _sessions[model] = rembg.new_session(model, sess_opts=opts)
    return _sessions[model]


# ---------------------------------------------------------------------------
# Loading and mask
# ---------------------------------------------------------------------------

def load_image(path: Path):
    """Upright RGB image (EXIF rotation applied) as uint8 array, scaled to WORK_LONG_SIDE."""
    import numpy as np
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    scale = WORK_LONG_SIDE / max(im.size)
    if scale < 1:
        im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
    return np.asarray(im).copy()


def item_mask(rgb, model: str = DEFAULT_MODEL):
    """Soft alpha (float32 0..1) of the item. Holes inside the outline are closed."""
    import cv2
    import numpy as np
    import rembg
    from PIL import Image

    h, w = rgb.shape[:2]
    s = MASK_LONG_SIDE / max(h, w)
    small = cv2.resize(rgb, (round(w * s), round(h * s)), interpolation=cv2.INTER_AREA)
    alpha = rembg.remove(Image.fromarray(small), session=_session(model), only_mask=True)
    alpha = cv2.resize(np.asarray(alpha), (w, h), interpolation=cv2.INTER_CUBIC).astype(np.float32) / 255
    alpha = np.clip(alpha, 0, 1)

    hard = (alpha > 0.5).astype(np.uint8)
    # keep the item (largest part) and parts of similar size, drop specks
    n, labels, stats, _ = cv2.connectedComponentsWithStats(hard, 8)
    if n > 1:
        areas = stats[1:, cv2.CC_STAT_AREA]
        keep = [i + 1 for i, a in enumerate(areas) if a >= 0.03 * areas.max()]
        hard = np.isin(labels, keep).astype(np.uint8)
    # fill small holes = background specks not connected to the image border
    # (notches, gaps the model missed). Large enclosed areas are real floor,
    # e.g. between legs that touch at the hem: they get the new floor.
    inv = 1 - hard
    n, labels, stats, _ = cv2.connectedComponentsWithStats(inv, 4)
    border = set(np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]])))
    max_hole = 0.004 * max(1, int(hard.sum()))
    holes = np.isin(labels, [i for i in range(1, n)
                             if i not in border and stats[i, cv2.CC_STAT_AREA] <= max_hole])
    hard[holes] = 1
    alpha = np.where(hard > 0, np.maximum(alpha, 0.5), np.minimum(alpha, 0.49))
    alpha[holes] = 1.0
    # tidy soft edge: no halo far away from the item
    near = cv2.dilate(hard, np.ones((7, 7), np.uint8))
    alpha *= near
    return alpha.astype(np.float32), holes


def is_closeup(alpha) -> bool:
    """Close-up/detail shot: the item fills most of the frame or runs off 3+ sides."""
    import numpy as np
    hard = alpha > 0.5
    touches = sum(bool(e.mean() > 0.15) for e in (hard[0], hard[-1], hard[:, 0], hard[:, -1]))
    return hard.mean() > 0.6 or touches >= 3


# ---------------------------------------------------------------------------
# Camera angle from floor seams
# ---------------------------------------------------------------------------

def floor_tilt(rgb, alpha) -> float:
    """Angle (radians) between camera axis and floor normal, 0 = straight top-down.
    Read from the vanishing point of the floor's tile seams; 0 if none found."""
    import cv2
    import numpy as np
    h, w = rgb.shape[:2]
    f = 0.7515 * max(h, w)
    # line segments (LSD) on a half-size copy, only on the floor around the item
    hh, hw = h // 2, w // 2
    gray = cv2.resize(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), (hw, hh), interpolation=cv2.INTER_AREA)
    floor = cv2.dilate((cv2.resize(alpha, (hw, hh)) > 0.1).astype(np.uint8), np.ones((21, 21), np.uint8)) == 0
    found = cv2.createLineSegmentDetector().detect(cv2.GaussianBlur(gray, (3, 3), 0))[0]
    if found is None:
        return 0.0
    segs = []
    for x1, y1, x2, y2 in found.reshape(-1, 4) * 2:
        length = math.hypot(x2 - x1, y2 - y1)
        if length < max(h, w) / 25:
            continue
        mx, my = int((x1 + x2) / 4), int((y1 + y2) / 4)
        if not floor[min(my, hh - 1), min(mx, hw - 1)]:
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180
        if 20 < ang < 160:  # receding (roughly vertical) seams only
            segs.append((x1, y1, x2, y2, length))
    if len(segs) < 2:
        return 0.0
    # vanishing point by RANSAC over pairwise intersections
    best, best_score = None, 0.0
    rng = random.Random(1)
    for _ in range(300):
        a, b = rng.sample(segs, 2)
        p = _intersect(a, b)
        if p is None or p[1] > 0:  # must lie above the image
            continue
        score = sum(s[4] for s in segs if _angle_to(s, p) < 1.5)
        if score > best_score:
            best, best_score = p, score
    if best is None or best_score < 0.25 * sum(s[4] for s in segs):
        return 0.0
    cy = h / 2
    tilt = math.atan(f / (cy - best[1]))
    if not 0.05 < tilt < 1.1:  # 3°..63°, else ignore
        return 0.0
    return min(tilt, MAX_TILT)


def _intersect(a, b):
    x1, y1, x2, y2, _ = a
    x3, y3, x4, y4, _ = b
    d = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(d) < 1e-6:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / d
    return x1 + t * (x2 - x1), y1 + t * (y2 - y1)


def _angle_to(seg, p) -> float:
    x1, y1, x2, y2, _ = seg
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    a1 = math.atan2(y2 - y1, x2 - x1)
    a2 = math.atan2(p[1] - my, p[0] - mx)
    d = abs(math.degrees(a1 - a2)) % 180
    return min(d, 180 - d)


# ---------------------------------------------------------------------------
# Background
# ---------------------------------------------------------------------------

_template_cache: dict = {}


def _template():
    """Template as float RGB with its own light gradient removed (the light
    falloff of each photo is applied separately)."""
    import cv2
    import numpy as np
    if "t" not in _template_cache:
        t = cv2.cvtColor(cv2.imread(str(TEMPLATE), cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB).astype(np.float32)
        base = cv2.GaussianBlur(t, (0, 0), 70)
        t = np.clip(t / np.maximum(base, 1) * base.reshape(-1, 3).mean(0), 0, 255)
        _template_cache["t"] = t
    return _template_cache["t"]


def _quilt(src, out_w: int, out_h: int, seed: int, P: int = 300, O: int = 70, ncand: int = 50):
    """Image quilting: patches from the template that best match the already
    placed neighbours (random pick among the 3 best, penalty for reusing the
    same spot), feathered together. Sizes in template pixels."""
    import numpy as np
    th, tw = src.shape[:2]
    src = src[: int(th * 0.85)]
    P = min(P, src.shape[0] - 1, tw - 1)
    step = P - O
    acc = np.zeros((out_h + P, out_w + P, 3), np.float32)
    wsum = np.zeros((out_h + P, out_w + P, 1), np.float32)
    ramp = np.minimum(1, np.minimum(np.arange(P) + 1, P - np.arange(P)) / O).astype(np.float32)
    win = (ramp[:, None] * ramp[None, :])[..., None]
    rng = np.random.default_rng(seed)
    used = []
    for y in range(0, out_h, step):
        for x in range(0, out_w, step):
            cur = acc[y:y + P, x:x + P] / np.maximum(wsum[y:y + P, x:x + P], 1e-6)
            have = wsum[y:y + P, x:x + P, 0][::4, ::4] > 0
            cands = []
            for _ in range(ncand):
                sy = int(rng.integers(0, src.shape[0] - P + 1))
                sx = int(rng.integers(0, tw - P + 1))
                flip = rng.random() < 0.5
                patch = src[sy:sy + P, sx:sx + P]
                if flip:
                    patch = patch[:, ::-1]
                d = ((patch[::4, ::4] - cur[::4, ::4]) ** 2).sum(-1)[have].mean() if have.any() else 0.0
                reuse = sum(1 for uy, ux in used if abs(uy - sy) < P / 3 and abs(ux - sx) < P / 3)
                cands.append((d * (1 + 0.3 * reuse), sy, sx, flip))
            cands.sort(key=lambda c: c[0])
            _, sy, sx, flip = cands[int(rng.integers(0, min(3, len(cands))))]
            used.append((sy, sx))
            patch = src[sy:sy + P, sx:sx + P]
            if flip:
                patch = patch[:, ::-1]
            acc[y:y + P, x:x + P] += patch * win
            wsum[y:y + P, x:x + P] += win
    return (acc / np.maximum(wsum, 1e-6))[:out_h, :out_w]


def _texture(scale_px: float, need_w: int, need_h: int, seed: int):
    """Floor texture of need_w x need_h pixels; scale_px = frame width at the
    bottom, which shows the template TEMPLATE_REPEAT times."""
    import cv2
    tpl = _template()
    k = (scale_px / TEMPLATE_REPEAT) / tpl.shape[1]
    small = _quilt(tpl, math.ceil(need_w / k) + 2, math.ceil(need_h / k) + 2, seed)
    return cv2.resize(small, (need_w, need_h), interpolation=cv2.INTER_CUBIC)


def render_floor(box, img_w: int, img_h: int, tilt: float, seed: int = 0):
    """Concrete floor for the crop box (x0, y0, x1, y1 in image pixels, may lie
    outside the image), seen from the original camera (tilt about the x axis)."""
    import cv2
    import numpy as np
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    f = 0.7515 * max(img_w, img_h)
    cx, cy = img_w / 2, img_h / 2
    xs = np.arange(x0, x1, dtype=np.float32) - cx
    ys = np.arange(y0, y1, dtype=np.float32) - cy
    X, Y = np.meshgrid(xs, ys)
    c, s = math.cos(tilt), math.sin(tilt)
    # ray (X, Y, f) rotated into the floor frame; floor plane at depth 1
    ry = Y * c - f * s
    rz = Y * s + f * c
    rz = np.maximum(rz, 1e-3)
    u = X / rz
    v = ry / rz
    # floor units: 1 unit = 1 crop pixel at the bottom centre of the crop
    by = (y1 - 1) - cy
    rz_b = by * s + f * c
    k = rz_b  # ray length scale at the bottom row
    u *= k
    v *= k
    v_b = (by * c - f * s) / rz_b * k
    u -= u.min()
    v = v - v_b  # bottom row -> 0, farther rows negative
    need_w = int(math.ceil(u.max())) + 4
    need_h = int(math.ceil(-v.min())) + 4
    need_w = min(need_w, bw * 3)
    need_h = min(need_h, bh * 3)
    tex = _texture(bw, need_w, need_h, seed)
    map_x = u.astype(np.float32)
    map_y = (need_h - 3 + v).astype(np.float32)
    floor = cv2.remap(tex, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    return floor


def light_falloff(rgb, alpha, box):
    """Quadratic fit of the original floor brightness, as gain map for the crop box."""
    import numpy as np
    h, w = rgb.shape[:2]
    lum = rgb.astype(np.float32).mean(axis=2)
    floor = alpha < 0.02
    ys, xs = np.nonzero(floor)
    if len(xs) < 500:
        return None
    pick = np.random.default_rng(0).choice(len(xs), min(20000, len(xs)), replace=False)
    xs, ys = xs[pick], ys[pick]
    vals = lum[ys, xs]
    # robust: ignore very dark (furniture, cables) and very bright (reflections) floor pixels
    lo, hi = np.percentile(vals, [10, 95])
    ok = (vals > lo) & (vals < hi)
    xs, ys, vals = xs[ok] / w, ys[ok] / h, vals[ok]
    A = np.stack([np.ones_like(xs), xs, ys, xs * xs, ys * ys, xs * ys], 1)
    coef, *_ = np.linalg.lstsq(A, vals, rcond=None)
    x0, y0, x1, y1 = box
    gx, gy = np.meshgrid(np.arange(x0, x1) / w, np.arange(y0, y1) / h)
    gx, gy = np.clip(gx, -0.1, 1.1), np.clip(gy, -0.1, 1.1)
    fit = coef[0] + coef[1] * gx + coef[2] * gy + coef[3] * gx * gx + coef[4] * gy * gy + coef[5] * gx * gy
    gain = fit / np.median(vals)
    return np.clip(gain, 0.8, 1.15).astype(np.float32)


# ---------------------------------------------------------------------------
# Item colour
# ---------------------------------------------------------------------------

def retouch(rgb, alpha):
    """Slight brighten, less yellow, red hands toned down on blue items, light sharpening."""
    import cv2
    import numpy as np
    img = rgb.astype(np.float32) / 255
    inside = alpha > 0.5
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    blue_item = inside.any() and np.mean((hsv[..., 0][inside] > 90) & (hsv[..., 0][inside] < 130)) > 0.4

    img = np.power(img, 0.93)  # slight brighten, keeps contrast
    hls = cv2.cvtColor(img, cv2.COLOR_RGB2HLS)
    hls[..., 2] *= 0.92  # a bit less saturation so whites aren't yellow
    if blue_item:
        hue = hls[..., 0]
        skin = ((hue < 30) | (hue > 340)) & (hls[..., 2] > 0.25)
        skin = cv2.GaussianBlur(skin.astype(np.float32), (0, 0), 3)
        hls[..., 2] *= 1 - 0.4 * skin
    img = cv2.cvtColor(hls, cv2.COLOR_HLS2RGB)
    blur = cv2.GaussianBlur(img, (0, 0), 1.5)
    img = np.clip(img + 0.35 * (img - blur), 0, 1)
    return img * 255


def _decontaminate(fg, alpha):
    """Replaces the colour of the soft edge with nearby garment colour so no floor
    colour shines through (the alpha itself stays: nothing is cut off)."""
    import cv2
    import numpy as np
    core = (alpha > 0.85).astype(np.uint8)
    band = ((alpha > 0.01) & (alpha <= 0.85)).astype(np.uint8)
    if not band.any():
        return fg
    band = cv2.dilate(band, np.ones((3, 3), np.uint8)) & (1 - core)
    filled = cv2.inpaint(np.clip(fg, 0, 255).astype(np.uint8), band, 3, cv2.INPAINT_TELEA).astype(np.float32)
    m = band.astype(bool)
    fg = fg.copy()
    fg[m] = filled[m]
    return fg


# ---------------------------------------------------------------------------
# Main entry points
# ---------------------------------------------------------------------------

def crop_box(alpha, img_w: int, img_h: int):
    """3:4 crop around the item with MARGIN on each side. May reach outside the
    image (the floor is rendered there) except on sides where the item itself is
    cut off by the photo's edge."""
    import numpy as np
    ys, xs = np.nonzero(alpha > 0.5)
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    bw, bh = x1 - x0, y1 - y0
    W = max(bw / (1 - 2 * MARGIN), bh / (1 - 2 * MARGIN) * 3 / 4)
    H = W * 4 / 3
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    bx0, by0 = cx - W / 2, cy - H / 2
    # sides where the item touches the photo edge stay at the edge
    if x0 <= 1:
        bx0 = 0
    elif x1 >= img_w - 1:
        bx0 = img_w - W
    if y0 <= 1:
        by0 = 0
    elif y1 >= img_h - 1:
        by0 = img_h - H
    return int(round(bx0)), int(round(by0)), int(round(bx0 + W)), int(round(by0 + H))


def edit_full(rgb, alpha, holes=None, seed: int = 0):
    """Full shot: new concrete floor with perspective, light falloff and shadow."""
    import cv2
    import numpy as np
    h, w = rgb.shape[:2]
    tilt = floor_tilt(rgb, alpha)
    box = crop_box(alpha, w, h)
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0

    floor = render_floor(box, w, h, tilt, seed)
    gain = light_falloff(rgb, alpha, box)
    if gain is not None:
        floor *= gain[..., None]
    # fine grain so the enlarged near floor isn't mushy
    noise = np.random.default_rng(seed).normal(0, 2.2, floor.shape[:2]).astype(np.float32)
    floor += cv2.GaussianBlur(noise, (0, 0), 0.7)[..., None]

    # item layer in crop coordinates
    a = np.zeros((bh, bw), np.float32)
    fg = np.zeros((bh, bw, 3), np.float32)
    sx0, sy0, sx1, sy1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
    dx0, dy0 = sx0 - x0, sy0 - y0
    item = retouch(rgb, alpha)
    if holes is not None and holes.any():
        # holes inside the outline: fill with surrounding garment, not the old floor
        item = cv2.inpaint(np.clip(item, 0, 255).astype(np.uint8), holes.astype(np.uint8), 7,
                           cv2.INPAINT_TELEA).astype(np.float32)
    item = _decontaminate(item, alpha)
    a[dy0:dy0 + sy1 - sy0, dx0:dx0 + sx1 - sx0] = alpha[sy0:sy1, sx0:sx1]
    fg[dy0:dy0 + sy1 - sy0, dx0:dx0 + sx1 - sx0] = item[sy0:sy1, sx0:sx1]

    # soft contact shadow, shifted slightly down (warpAffine, not roll: no wrap-around)
    sh = cv2.GaussianBlur(a, (0, 0), max(6, bw / 120))
    M = np.float32([[1, 0, bw / 300], [0, 1, bh / 220]])
    sh = cv2.warpAffine(sh, M, (bw, bh))
    floor *= (1 - 0.3 * sh)[..., None]

    out = fg * a[..., None] + floor * (1 - a[..., None])
    out = np.clip(out, 0, 255).astype(np.uint8)
    return cv2.resize(out, (OUT_W, OUT_H), interpolation=cv2.INTER_LANCZOS4 if bw < OUT_W else cv2.INTER_AREA), tilt


def _crop34(rgb):
    h, w = rgb.shape[:2]
    if w / h > 3 / 4:
        nw = round(h * 3 / 4)
        return rgb[:, (w - nw) // 2:(w - nw) // 2 + nw].copy()
    nh = round(w * 4 / 3)
    return rgb[(h - nh) // 2:(h - nh) // 2 + nh].copy()


def edit_closeup(rgb):
    """Close-up without floor: centre crop to 3:4, slight brighten."""
    import cv2
    import numpy as np
    rgb = _crop34(rgb)
    img = np.power(rgb.astype(np.float32) / 255, 0.95) * 255
    out = np.clip(img, 0, 255).astype(np.uint8)
    return cv2.resize(out, (OUT_W, OUT_H), interpolation=cv2.INTER_LANCZOS4)


def edit_closeup_floor(rgb, model: str = DEFAULT_MODEL, seed: int = 0):
    """Close-up: centre crop to 3:4; where floor is visible it becomes the flat
    concrete (no perspective) with the photo's light falloff and a soft shadow.
    If the mask finds (almost) no floor or (almost) only floor, it stays a plain close-up."""
    import cv2
    import numpy as np
    rgb = _crop34(rgb)
    h, w = rgb.shape[:2]
    alpha, holes = item_mask(rgb, model)
    floor_share = float((alpha < 0.5).mean())
    if floor_share < 0.03 or floor_share > 0.9:
        return edit_closeup(rgb)
    floor = _texture(w, w, h, seed).astype(np.float32)
    gain = light_falloff(rgb, alpha, (0, 0, w, h))
    if gain is not None:
        floor *= gain[..., None]
    noise = np.random.default_rng(seed).normal(0, 2.2, floor.shape[:2]).astype(np.float32)
    floor += cv2.GaussianBlur(noise, (0, 0), 0.7)[..., None]
    item = retouch(rgb, alpha)
    if holes is not None and holes.any():
        item = cv2.inpaint(np.clip(item, 0, 255).astype(np.uint8), holes.astype(np.uint8), 7,
                           cv2.INPAINT_TELEA).astype(np.float32)
    item = _decontaminate(item, alpha)
    sh = cv2.GaussianBlur(alpha, (0, 0), max(6, w / 120))
    M = np.float32([[1, 0, w / 300], [0, 1, h / 220]])
    floor *= (1 - 0.3 * cv2.warpAffine(sh, M, (w, h)))[..., None]
    out = item * alpha[..., None] + floor * (1 - alpha[..., None])
    out = np.clip(out, 0, 255).astype(np.uint8)
    return cv2.resize(out, (OUT_W, OUT_H), interpolation=cv2.INTER_LANCZOS4)


def edit_photo(src: Path, dst: Path, kind: str = "auto", model: str = DEFAULT_MODEL, seed: int = 0) -> str:
    """Edits one photo and writes dst (JPEG). kind: "ganz", "detail" or "auto".
    Returns the kind actually used."""
    _deps()
    from PIL import Image
    rgb = load_image(src)
    if kind == "detail":
        out = edit_closeup_floor(rgb, model, seed)
    else:
        alpha, holes = item_mask(rgb, model)
        if kind == "auto":
            kind = "detail" if is_closeup(alpha) or alpha.max() < 0.5 else "ganz"
        if kind == "detail":
            out = edit_closeup_floor(rgb, model, seed)
        else:
            out, tilt = edit_full(rgb, alpha, holes, seed)
            logger.info(f"Edited {src.name}: full shot, floor tilt {math.degrees(tilt):.0f}°")
    dst.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(out).save(dst, "JPEG", quality=92, optimize=True)
    return kind


def edit_batch(jobs: list, model: str = DEFAULT_MODEL) -> list:
    """Edits [(src, dst, kind, seed), ...] and returns the kinds used (or an error
    text per photo). Meant to run in a child process: the segmentation model
    needs several GB of RAM, which are freed when the process ends."""
    logging.basicConfig(level=logging.INFO)
    results = []
    for src, dst, kind, seed in jobs:
        try:
            results.append(edit_photo(Path(src), Path(dst), kind, model, seed))
        except MissingDependencies:
            raise
        except Exception as exc:  # one bad photo must not stop the others
            logger.exception(f"Editing {src} failed")
            results.append(f"error: {exc}")
    return results


def edit_batch_isolated(jobs: list, model: str = DEFAULT_MODEL) -> list:
    """edit_batch in a separate process (spawn works on Windows and Linux)."""
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures.process import BrokenProcessPool
    _deps()
    with ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn")) as pool:
        try:
            return pool.submit(edit_batch, jobs, model).result()
        except BrokenProcessPool as exc:
            raise RuntimeError("Bildbearbeitung abgebrochen, vermutlich zu wenig Arbeitsspeicher. "
                               "In config.json \"freistell_modell\": \"isnet-general-use\" setzen.") from exc
