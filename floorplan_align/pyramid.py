"""Scale-unknown registration of two floorplan sheets of the same building.

Pipeline (see the paper, Section "Registration of AR and ST sheets"):

1. **Deskew** -- the dominant direction of the line segments (Canny + probabilistic Hough,
   orientation modulo 90 deg, length-weighted histogram) is measured and undone, so that
   only right-angle rotations, scale and translation remain.
2. **Line-map pyramid** -- each sheet is turned into a buffered line map (area averaging
   plus a light Gaussian blur, normalised at the 99th percentile) at 64, 128, 256 and 512 px.
3. **Approximation** -- the ink centroid and RMS radius of each sheet give an initial scale
   ``k0 = r_tgt / r_src`` and the offset that superimposes the centroids.
4. **Coarse search (64 px)** -- hypotheses from a global grid (15 log scales in 0.3-3,
   7x7 translations in +-45 %) and from the approximation (13 scales around ``k0``,
   5x5 translations in +-12 %), for the four right-angle rotations, scored with the
   normalised mutual information (NMI) over the whole frame. Six distinct hypotheses are kept.
5. **Refinement (128/256/512 px)** -- local search of scale (+-12/6/3 %) and translation
   (+-5/2.5/1.2 %), keeping 6/3/1 hypotheses.

The result maps *source* native pixels onto *target* native pixels. The scale of the
source sheet is inherited from the target: ``s_src = k * s_tgt`` (see :func:`inherited_scale`).
Every stage is stored in ``Alignment.meta["stages"]`` so the transform can be saved as metadata.

The orthogonalisation (deskew) is applied to both sheets, and its angles are stored with the rotation of the
registration, so every sheet carries R, T and S relative to the reference sheet.

Each step is a standard technique (Hough skew detection, moment initialisation, mutual
information, coarse-to-fine pyramids); none is claimed as new.
"""
from __future__ import annotations

import math

import numpy as np
from PIL import Image

from .register import Alignment

Image.MAX_IMAGE_PIXELS = None

__all__ = ["register_pyramid", "deskew_angle", "inherited_scale"]

_ROTS = (0, 90, 180, 270)


# ------------------------------------------------------------------ helpers

def _as_pil(image) -> Image.Image:
    if isinstance(image, Image.Image):
        return image
    if isinstance(image, np.ndarray):
        return Image.fromarray(image)
    return Image.open(image)


def _import_cv2():
    try:
        import cv2
    except ImportError as e:                                    # pragma: no cover
        raise ImportError("floorplan_align.pyramid needs opencv-python (cv2)") from e
    return cv2


def deskew_angle(image, work: int = 1400, min_len: float = 0.15) -> float:
    """Skew of the sheet in degrees, in (-45, 45]: the dominant line direction modulo 90.

    Canny edges and probabilistic Hough segments are computed at ``work`` px (long side);
    segments shorter than ``min_len * work`` are ignored, and the orientation histogram
    (0.1 deg bins, weight = length squared) is smoothed circularly. Returns 0 if no segment
    passes the length threshold."""
    cv2 = _import_cv2()
    from scipy import ndimage as ndi
    g = np.asarray(_as_pil(image).convert("L"), np.uint8)
    s = work / max(g.shape)
    g = cv2.resize(g, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    e = cv2.Canny(g, 60, 160)
    L = cv2.HoughLinesP(e, 1, np.pi / 1440, threshold=80, minLineLength=int(min_len * work), maxLineGap=4)
    if L is None:
        return 0.0
    L = np.asarray(L).reshape(-1, 4)
    a = np.degrees(np.arctan2(L[:, 3] - L[:, 1], L[:, 2] - L[:, 0])) % 90
    w = np.hypot(L[:, 2] - L[:, 0], L[:, 3] - L[:, 1])
    h, _ = np.histogram(a, bins=900, range=(0, 90), weights=w ** 2)
    h = ndi.gaussian_filter1d(h, 4, mode="wrap")
    p = (np.argmax(h) + 0.5) * 0.1
    return float(p if p < 45 else p - 90)


def _rotate_about_centre(img: Image.Image, ang: float, expand: bool = False):
    """Rotate by ``-ang`` about the image centre; returns the image and the 3x3 matrix mapping
    original -> deskewed pixels. With ``expand`` the canvas grows so that no content is cut
    (used for the target, whose frame is the reference); otherwise the canvas is unchanged."""
    W, H = img.size
    th = math.radians(-ang)
    c, s = math.cos(th), math.sin(th)
    R = np.array([[c, -s], [s, c]])
    if expand:
        W2, H2 = int(math.ceil(abs(c) * W + abs(s) * H)), int(math.ceil(abs(s) * W + abs(c) * H))
    else:
        W2, H2 = W, H
    t = np.array([W2 / 2, H2 / 2]) - R @ np.array([W / 2, H / 2])
    M = np.vstack([np.hstack([R, t[:, None]]), [0, 0, 1]])
    out = img.transform((W2, H2), Image.AFFINE, data=np.linalg.inv(M)[:2].flatten().tolist(),
                        resample=Image.BILINEAR, fillcolor=255)
    return out, M


def _line_map(img: Image.Image, f: float, sigma: float = 0.8) -> np.ndarray:
    """Buffered line map: area-averaged ink (thin lines stay visible as grey), light blur,
    99th-percentile normalisation. Returns uint8, 255 = background."""
    cv2 = _import_cv2()
    g = np.asarray(img.convert("L"), np.float32)
    a = np.clip(1 - g / 255.0, 0, 1)
    a = cv2.resize(a, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    a = cv2.GaussianBlur(a, (0, 0), sigma)
    p = np.percentile(a[a > 0], 99) if (a > 0).any() else 1.0
    return (255 * (1 - np.clip(a / max(p, 1e-6), 0, 1))).astype(np.uint8)


def _nmi_u8(a: np.ndarray, b: np.ndarray) -> float:
    """Normalised mutual information of two uint8 arrays, 32 bins."""
    h = np.bincount(((a >> 3).astype(np.int32) * 32 + (b >> 3)).ravel(), minlength=1024).astype(np.float64)
    p = h / h.sum()
    px, py = p.reshape(32, 32).sum(1), p.reshape(32, 32).sum(0)
    e = lambda q: -(q[q > 0] * np.log(q[q > 0])).sum()
    return float((e(px) + e(py)) / e(p))


class _Level:
    """Both sheets at one resolution (same scale factor ``f``, relative to the target's long side)."""

    def __init__(self, src: Image.Image, tgt: Image.Image, long_side: int):
        self.f = long_side / max(tgt.size)
        self.t, self.s = _line_map(tgt, self.f), _line_map(src, self.f)
        self.Ht, self.Wt = self.t.shape
        self.Hs, self.Ws = self.s.shape

    def matrix(self, rot, k, tx, ty):
        """2x3 matrix in thumbnail space; ``tx, ty`` are native target pixels (offset of centres)."""
        th = math.radians(rot)
        R = k * np.array([[math.cos(th), -math.sin(th)], [math.sin(th), math.cos(th)]])
        ct = np.array([self.Wt / 2, self.Ht / 2])
        cs = np.array([self.Ws / 2, self.Hs / 2])
        return np.hstack([R, (ct + self.f * np.array([tx, ty]) - R @ cs)[:, None]])

    def score(self, rot, k, tx, ty):
        cv2 = _import_cv2()
        w = cv2.warpAffine(self.s, self.matrix(rot, k, tx, ty), (self.Wt, self.Ht),
                           flags=cv2.INTER_LINEAR, borderValue=255)
        return _nmi_u8(self.t, w)


def _moments(img: Image.Image, long_side: int = 512):
    """Ink centroid (native px) and RMS radius (native px)."""
    cv2 = _import_cv2()
    g = np.asarray(img.convert("L"), np.float32)
    s = long_side / max(g.shape)
    g = cv2.resize(g, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    a = cv2.GaussianBlur(np.clip(1 - g / 255.0, 0, 1), (0, 0), 2)
    w = a / a.sum()
    yy, xx = np.indices(a.shape)
    cx, cy = (w * xx).sum(), (w * yy).sum()
    r = math.sqrt((w * ((xx - cx) ** 2 + (yy - cy) ** 2)).sum())
    return np.array([cx, cy]) / s, r / s


# ------------------------------------------------------------------ public API

def register_pyramid(source, target, *, deskew: bool = True, deskew_target: bool = True,
                     min_deskew_deg: float = 0.3, use_moments: bool = True,
                     levels=(64, 128, 256, 512), n_keep: int = 6, min_nmi: float = 1.01) -> Alignment:
    """Register ``source`` onto ``target`` with unknown scale, rotation and translation.

    Parameters
    ----------
    source, target : path, PIL image or array. ``target`` is kept fixed (e.g. the sheet whose
        scale is known); ``source`` is moved onto it.
    deskew : undo the dominant skew of the source first (step 1).
    deskew_target : do the same for the target; the target is rotated on an enlarged canvas and the
        result is mapped back to the *original* target pixels. A skew below ``min_deskew_deg``
        (measurement noise) is not applied to the target, which keeps an upright target untouched.
    use_moments : add the centroid/moment approximation to the hypotheses (step 3).
    levels : long sides of the pyramid in px; the first is the coarse level.
    n_keep : hypotheses kept after the coarse level (halved, then 1, at the next levels).
    min_nmi : final NMI below which ``status`` is ``"weak"`` (not calibrated as a confidence).

    Returns an :class:`~floorplan_align.register.Alignment` (``model="pyramid"``) whose
    ``matrix`` maps source native pixels to target native pixels; ``meta`` holds ``nmi``,
    ``deskew_deg``, ``k0`` and the list ``stages`` for storage as metadata.
    """
    src, tgt0 = _as_pil(source), _as_pil(target)
    stages, Ms, Sd, ang = [], np.eye(3), src, 0.0
    tgt, Mtg, ang_t = tgt0, np.eye(3), 0.0
    if deskew_target:
        ang_t = deskew_angle(tgt0)
        if abs(ang_t) >= min_deskew_deg:
            tgt, Mtg = _rotate_about_centre(tgt0, ang_t, expand=True)
        stages.append(dict(stage="deskew_target", angle_deg=round(ang_t, 3), applied=bool(abs(ang_t) >= min_deskew_deg)))
    if deskew:
        ang = deskew_angle(src)
        Sd, Ms = _rotate_about_centre(src, ang)
        stages.append(dict(stage="deskew", angle_deg=round(ang, 3)))
    Wn, Hn = tgt.size
    L0 = _Level(Sd, tgt, levels[0])
    cands = []
    for rot in _ROTS:                                                    # global grid
        for k in np.exp(np.linspace(math.log(0.3), math.log(3.0), 15)):
            for tx in np.linspace(-0.45, 0.45, 7) * Wn:
                for ty in np.linspace(-0.45, 0.45, 7) * Hn:
                    cands.append((L0.score(rot, k, tx, ty), rot, k, tx, ty))
    k0 = None
    if use_moments:                                                      # approximation seeds
        cs, rs = _moments(Sd)
        ct, rt = _moments(tgt)
        k0 = rt / rs
        stages.append(dict(stage="moments", k0=round(float(k0), 3)))
        for rot in _ROTS:
            th = math.radians(rot)
            R = np.array([[math.cos(th), -math.sin(th)], [math.sin(th), math.cos(th)]])
            for k in k0 * np.exp(np.linspace(-0.3, 0.3, 13)):
                c = ct - k * R @ cs
                t0 = c + k * R @ np.array([Sd.size[0] / 2, Sd.size[1] / 2]) - np.array([Wn / 2, Hn / 2])
                for dx in np.linspace(-0.12, 0.12, 5) * Wn:
                    for dy in np.linspace(-0.12, 0.12, 5) * Hn:
                        cands.append((L0.score(rot, k, t0[0] + dx, t0[1] + dy), rot, k, t0[0] + dx, t0[1] + dy))
    cands.sort(key=lambda c: -c[0])
    top = []                                                             # distinct hypotheses
    for c in cands:
        if all(not (c[1] == t[1] and abs(math.log(c[2] / t[2])) < 0.12 and abs(c[3] - t[3]) < 0.1 * Wn
                    and abs(c[4] - t[4]) < 0.1 * Hn) for t in top):
            top.append(c)
        if len(top) >= n_keep:
            break
    stages.append(dict(stage=f"L{levels[0]}", nmi=round(top[0][0], 4), rot=top[0][1], k=round(float(top[0][2]), 3)))
    spans = [(0.12, 0.05, 7), (0.06, 0.025, 7), (0.03, 0.012, 5)]        # (scale half-range, shift fraction, steps)
    keep = [n_keep, max(1, n_keep // 2), 1]
    cur = [(c[1], c[2], c[3], c[4]) for c in top]
    best_nmi = top[0][0]
    for li, ls in enumerate(levels[1:]):
        Lv = _Level(Sd, tgt, ls)
        ks, tf, n = spans[min(li, len(spans) - 1)]
        res = []
        for (rot, k, tx, ty) in cur:
            best = (-1.0, rot, k, tx, ty)
            for kk in k * np.exp(np.linspace(-ks, ks, n)):
                for dx in np.linspace(-tf * Wn, tf * Wn, n):
                    for dy in np.linspace(-tf * Hn, tf * Hn, n):
                        v = Lv.score(rot, kk, tx + dx, ty + dy)
                        if v > best[0]:
                            best = (v, rot, kk, tx + dx, ty + dy)
            res.append(best)
        res.sort(key=lambda r: -r[0])
        res = res[:keep[min(li, len(keep) - 1)]]
        best_nmi = res[0][0]
        stages.append(dict(stage=f"L{ls}", nmi=round(res[0][0], 4), rot=res[0][1], k=round(float(res[0][2]), 3),
                           tx=round(float(res[0][3]), 1), ty=round(float(res[0][4]), 1)))
        cur = [(r[1], r[2], r[3], r[4]) for r in res]
    rot, k, tx, ty = cur[0]
    Lf = _Level(Sd, tgt, levels[-1])
    Mt = np.vstack([Lf.matrix(rot, k, tx, ty), [0, 0, 1]])
    Mn = (np.linalg.inv(Mtg) @ np.diag([1 / Lf.f, 1 / Lf.f, 1.0]) @ Mt @ np.diag([Lf.f, Lf.f, 1.0]) @ Ms)[:2]
    stages.append(dict(stage="final", matrix=[[round(float(x), 6) for x in r] for r in Mn]))
    status = "ok" if best_nmi >= min_nmi else "weak"
    return Alignment(Mn, "pyramid", status, 0, float("inf"), 0, 0, method="pyramid",
                     meta={"nmi": round(float(best_nmi), 4), "confidence_nmi": round(float(best_nmi), 3),
                           "deskew_deg": round(float(ang), 3), "deskew_target_deg": round(float(ang_t), 3), "k0": None if k0 is None else round(float(k0), 3),
                           "stages": stages})


def inherited_scale(alignment: Alignment, target_units_per_px: float) -> float:
    """Scale of the source sheet in drawing units per source pixel: ``s_src = k * s_tgt``,
    where ``k`` is the scale of the source->target matrix (target pixels per source pixel)."""
    return float(alignment.scale) * float(target_units_per_px)
