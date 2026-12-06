#!/usr/bin/env python3
"""
Fast numpy-based ridge enhancer & hybrid fingerprint matcher for 40x196 narrow
capacitive sensors (FocalTech FTE7001 / FT9391).

Matching combines:
  1. Bandpass ridge enhancement (box high-pass + mild 3x3 smoothing)
  2. Multi-angle FFT linear Normalized Cross-Correlation (NCC) over valid
     overlapping shifts (vectorized, ~50ms per template across ±16 deg)
  3. Local patch verification + ridge-orientation coherence at the peak
     alignment to strongly reject impostors that share only coarse straight lines.
"""
import numpy as np
from PIL import Image

H, W = 40, 196
FFT_H, FFT_W = 128, 512


def _box_blur(img: np.ndarray, r: int) -> np.ndarray:
    """Fast O(N) exact box filter using 2D integral image (edge-padded)."""
    padded = np.pad(img, ((r, r), (r, r)), mode="edge")
    # Integral image with 1 zero row & col
    cs = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1), dtype=np.float64)
    cs[1:, 1:] = np.cumsum(np.cumsum(padded, axis=0), axis=1)
    k = 2 * r + 1
    out = (cs[k:, k:] - cs[:-k, k:] - cs[k:, :-k] + cs[:-k, :-k]) / (k * k)
    return out.astype(np.float32)


def enhance_image(raw_u16: np.ndarray):
    """
    Convert (40, 196) uint16 raw sensor array into enhanced float32 ridge image
    (zero-mean unit-variance) + uint8 preview + quality metrics dict.
    """
    raw = raw_u16.astype(np.float32)
    # Remove fixed slow DC gradient (radius 5) and high-frequency pixel noise (radius 1)
    hp = raw - _box_blur(raw, 5)
    smooth = _box_blur(hp, 1)

    # Measure ridge energy (quality / no-finger gate)
    p02, p98 = np.percentile(smooth, [2, 98])
    span = float(p98 - p02)
    std = float(smooth.std())

    # Local RMS contrast map -> fraction of sensor covered by real ridges
    local_var = _box_blur(smooth * smooth, 4) - _box_blur(smooth, 4) ** 2
    local_std = np.sqrt(np.maximum(local_var, 0.0))
    # Empirical threshold: real ridges have local_std > ~12 ADC counts; empty sensor < ~5
    coverage = float(np.mean(local_std > 10.0))

    # Build uint8 display image (clamped to p1..p99)
    p01, p99 = np.percentile(smooth, [1, 99])
    u8 = np.clip((smooth - p01) / max(1.0, p99 - p01) * 255.0, 0, 255).astype(np.uint8)

    # Normalize locally (divide by local std + floor) so pressure differences don't hurt matching
    norm = smooth / (local_std + 8.0)
    norm -= norm.mean()
    nstd = norm.std()
    if nstd > 1e-5:
        norm /= nstd

    quality = {
        "span": span,
        "std": std,
        "coverage": coverage,
        "good": (span >= 45.0 and coverage >= 0.30),
    }
    return norm.astype(np.float32), u8, quality


def _orientation_field(img: np.ndarray):
    """Return complex doubled-angle orientation field exp(i * 2 * theta) (smoothed)."""
    gx = np.zeros_like(img)
    gy = np.zeros_like(img)
    gx[:, 1:-1] = img[:, 2:] - img[:, :-2]
    gy[1:-1, :] = img[2:, :] - img[:-2, :]
    gxx = _box_blur(gx * gx, 3)
    gyy = _box_blur(gy * gy, 3)
    gxy = _box_blur(gx * gy, 3)
    # Doubled orientation vector (cos 2theta, sin 2theta) = (gxx - gyy, 2*gxy)
    vx = gxx - gyy
    vy = 2.0 * gxy
    mag = np.sqrt(vx * vx + vy * vy) + 1e-6
    return (vx / mag).astype(np.float32), (vy / mag).astype(np.float32)


def _rotate_img(img: np.ndarray, angle_deg: float) -> tuple[np.ndarray, np.ndarray]:
    """Rotate float32 image and binary mask around center using bilinear interpolation."""
    if angle_deg == 0:
        return img, np.ones(img.shape, dtype=np.float32)
    pil_im = Image.fromarray(img, mode="F").rotate(angle_deg, resample=Image.BILINEAR, fillcolor=0.0)
    pil_mk = Image.fromarray(np.ones(img.shape, dtype=np.float32), mode="F").rotate(
        angle_deg, resample=Image.NEAREST, fillcolor=0.0
    )
    return np.asarray(pil_im, dtype=np.float32), np.asarray(pil_mk, dtype=np.float32)


def _fft_ncc_best(a: np.ndarray, ma: np.ndarray, b: np.ndarray, mb: np.ndarray,
                  max_dy: int = 16, max_dx: int = 90, min_overlap: float = 0.35):
    """Vectorized exact masked NCC via 2D FFT."""
    am = a * ma
    bm = b * mb
    fa = np.fft.rfft2(am, (FFT_H, FFT_W))
    fb = np.fft.rfft2(bm, (FFT_H, FFT_W))
    fa2 = np.fft.rfft2(am * am, (FFT_H, FFT_W))
    fb2 = np.fft.rfft2(bm * bm, (FFT_H, FFT_W))
    fma = np.fft.rfft2(ma, (FFT_H, FFT_W))
    fmb = np.fft.rfft2(mb, (FFT_H, FFT_W))

    corr = np.fft.irfft2(fa * np.conj(fb), (FFT_H, FFT_W))
    ea = np.maximum(np.fft.irfft2(fa2 * np.conj(fmb), (FFT_H, FFT_W)), 1e-6)
    eb = np.maximum(np.fft.irfft2(fma * np.conj(fb2), (FFT_H, FFT_W)), 1e-6)
    area = np.fft.irfft2(fma * np.conj(fmb), (FFT_H, FFT_W))

    # Extract only valid shift window [-max_dy..max_dy] x [-max_dx..max_dx]
    ys = np.arange(-max_dy, max_dy + 1) % FFT_H
    xs = np.arange(-max_dx, max_dx + 1) % FFT_W
    sub_corr = corr[np.ix_(ys, xs)]
    sub_ea = ea[np.ix_(ys, xs)]
    sub_eb = eb[np.ix_(ys, xs)]
    sub_area = area[np.ix_(ys, xs)]

    min_px = min_overlap * H * W
    ncc = np.where(sub_area >= min_px, sub_corr / np.sqrt(sub_ea * sub_eb), -1.0)
    flat_idx = int(np.argmax(ncc))
    iy, ix = divmod(flat_idx, ncc.shape[1])
    best_ncc = float(ncc[iy, ix])
    dy = iy - max_dy
    dx = ix - max_dx
    overlap = float(sub_area[iy, ix]) / (H * W)
    return best_ncc, dy, dx, overlap


def _patch_verify(a: np.ndarray, b: np.ndarray, mb: np.ndarray, dy: int, dx: int):
    """
    Verify alignment (dy, dx) with local overlapping 16x16 patches + orientation coherence.
    Returns (patch_ncc_median, orient_coherence, good_patch_frac).
    """
    # Overlap slices: a[y0a:y1a, x0a:x1a] aligns with b[y0b:y1b, x0b:x1b]
    y0a, y1a = max(0, dy), min(H, H + dy)
    x0a, x1a = max(0, dx), min(W, W + dx)
    y0b, y1b = y0a - dy, y1a - dy
    x0b, x1b = x0a - dx, x1a - dx

    oa = a[y0a:y1a, x0a:x1a]
    ob = b[y0b:y1b, x0b:x1b]
    om = mb[y0b:y1b, x0b:x1b]
    oh, ow = oa.shape
    if oh < 14 or ow < 24:
        return 0.0, 0.0, 0.0

    # Orientation field coherence across valid overlap
    vxa, vya = _orientation_field(oa)
    vxb, vyb = _orientation_field(ob)
    valid = om > 0.5
    if np.sum(valid) < 200:
        return 0.0, 0.0, 0.0
    # cos(2*(theta_a - theta_b)) in [-1, 1]
    orient_cos = float(np.mean((vxa * vxb + vya * vyb)[valid]))

    # Local 16x16 patch NCC (stride 8)
    ps = 16
    stride = 8
    pnccs = []
    for y in range(0, oh - ps + 1, stride):
        for x in range(0, ow - ps + 1, stride):
            pm = om[y : y + ps, x : x + ps]
            if np.mean(pm) < 0.85:
                continue
            pa = oa[y : y + ps, x : x + ps]
            pb = ob[y : y + ps, x : x + ps]
            pa = pa - pa.mean()
            pb = pb - pb.mean()
            denom = float(np.sqrt(np.sum(pa * pa) * np.sum(pb * pb)))
            if denom > 1e-4:
                pnccs.append(float(np.sum(pa * pb) / denom))

    if len(pnccs) < 4:
        return 0.0, orient_cos, 0.0
    arr = np.array(pnccs, dtype=np.float32)
    return float(np.median(arr)), orient_cos, float(np.mean(arr > 0.30))


def match_pair(probe_norm: np.ndarray, tpl_norm: np.ndarray,
               angles=(-16, -12, -8, -4, 0, 4, 8, 12, 16), allow_flip180: bool = False):
    """
    Match two enhanced (40, 196) float32 images.
    Returns dict with combined score and diagnostic sub-metrics.
    """
    ma = np.ones(probe_norm.shape, dtype=np.float32)
    search_angles = list(angles)
    if allow_flip180:
        search_angles += [180 + a for a in angles]

    best_ncc = -1.0
    best_state = None
    for ang in search_angles:
        rb, mb = _rotate_img(tpl_norm, ang)
        ncc, dy, dx, ov = _fft_ncc_best(probe_norm, ma, rb, mb)
        if ncc > best_ncc:
            best_ncc = ncc
            best_state = (ang, dy, dx, ov, rb, mb)

    ang, dy, dx, ov, rb, mb = best_state
    # Fine angle refinement (±2 deg around coarse best)
    for da in (-2, 2):
        rb2, mb2 = _rotate_img(tpl_norm, ang + da)
        ncc2, dy2, dx2, ov2 = _fft_ncc_best(probe_norm, ma, rb2, mb2)
        if ncc2 > best_ncc:
            best_ncc = ncc2
            ang, dy, dx, ov, rb, mb = ang + da, dy2, dx2, ov2, rb2, mb2

    pmed, ocoh, gfrac = _patch_verify(probe_norm, rb, mb, dy, dx)
    # Combined score heavily rewards both global ridge alignment & consistent local patches/orientation
    combined = 0.50 * max(0.0, best_ncc) + 0.35 * max(0.0, pmed) + 0.15 * max(0.0, ocoh)
    return {
        "score": float(combined),
        "ncc": float(best_ncc),
        "patch_med": float(pmed),
        "orient": float(ocoh),
        "good_patches": float(gfrac),
        "angle": ang,
        "shift": (dy, dx),
        "overlap": float(ov),
    }


def is_match(res: dict) -> bool:
    """
    Decision rule empirically tuned on live 40x196 FTE7001 captures:
      - Genuine presses: score=0.53..0.59, ncc=0.39..0.52, patch_med=0.56..0.61, orient=0.67..0.80
      - Impostor finger: score=0.24, ncc=0.30, patch_med=0.19, orient=0.14
    """
    if res is None:
        return False
    return (
        res["score"] >= 0.44
        and res["ncc"] >= 0.36
        and res["patch_med"] >= 0.36
        and res["orient"] >= 0.45
    )


def match_against_templates(probe_norm: np.ndarray, templates: list[np.ndarray],
                            allow_flip180: bool = False):
    best = None
    for idx, tpl in enumerate(templates):
        res = match_pair(probe_norm, tpl, allow_flip180=allow_flip180)
        res["tpl_idx"] = idx
        if best is None or res["score"] > best["score"]:
            best = res
    return best
