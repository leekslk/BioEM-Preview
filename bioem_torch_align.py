import os
import sys
import re
import time
import math
import json
import random
import shutil
import argparse
import contextlib
import ctypes
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape as xml_escape

import numpy as np
import torch
import tifffile
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import lsqr

# Force line-buffered stdout so parent GUI/watcher apps receive progress immediately
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

TILE_PATTERN = re.compile(r"Tile[_-](\d+)[_-](\d+)[_-](\d+)", re.IGNORECASE)


def format_eta(seconds):
    seconds = max(0.0, float(seconds))
    if seconds < 60.0:
        return "%.1fs" % seconds
    mins, secs = divmod(int(round(seconds)), 60)
    if mins < 60:
        return "%dm %02ds" % (mins, secs)
    hrs, mins = divmod(mins, 60)
    return "%dh %02dm %02ds" % (hrs, mins, secs)


def find_fiji_executable(explicit_path=None):
    """Locates the standard Java 8 Fiji executable on Windows or macOS."""
    if explicit_path and os.path.exists(explicit_path):
        return explicit_path
    env_path = os.environ.get("FIJI_EXE")
    if env_path and os.path.exists(env_path):
        return env_path

    candidates = [
        "C:/Fiji.app/ImageJ-win64.exe",
        "D:/Fiji.app/ImageJ-win64.exe",
        os.path.join(os.path.expanduser("~"), "Fiji.app", "ImageJ-win64.exe"),
        os.path.join(os.path.expanduser("~"), "Desktop", "Fiji.app", "ImageJ-win64.exe"),
        "/Applications/Fiji.app/Contents/MacOS/ImageJ-macosx",
        os.path.join(os.path.expanduser("~"), "Applications", "Fiji.app", "Contents", "MacOS", "ImageJ-macosx"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def launch_trakem2_in_fiji(fiji_path, xml_path):
    """Opens Fiji and loads the TrakEM2 XML project as an independent GUI process."""
    if not fiji_path or not os.path.exists(fiji_path):
        print("Notice: Fiji executable not found automatically. Open manually: " + xml_path, flush=True)
        return False

    print("Launching Fiji & TrakEM2 project: " + xml_path, flush=True)
    fiji_dir = os.path.dirname(os.path.abspath(fiji_path))
    kwargs = {"close_fds": True, "cwd": fiji_dir}
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP so Fiji stays open if applet exits
        kwargs["creationflags"] = 0x00000008 | 0x00000200
    subprocess.Popen([fiji_path, xml_path], **kwargs)
    return True


# 
# (1) Cross-Platform Device Detection (Dual CUDA GPUs vs. macOS MPS / CPU)
# 
def detect_compute_devices():
    if torch.cuda.is_available() and torch.cuda.device_count() > 0:
        n = torch.cuda.device_count()
        devs = [torch.device("cuda:%d" % i) for i in range(n)]
        names = [torch.cuda.get_device_name(i) for i in range(n)]
        return devs, "CUDA (%d GPU(s): %s)" % (n, ", ".join(names))

    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        try:
            mps_dev = torch.device("mps")
            probe = torch.randn((16, 16), device=mps_dev, dtype=torch.float32)
            _ = torch.fft.irfft2(torch.fft.rfft2(probe), s=(16, 16))
            return [mps_dev], "Apple Silicon MPS (GPU)"
        except Exception:
            pass

    return [torch.device("cpu")], "CPU (%d threads, Apple Accelerate / MKL)" % torch.get_num_threads()


# ==============================================================================
# (2) PyTorch Bandpass FFT Phase Correlation Engine (Cached Masks + Batched FFT)
# ==============================================================================
_PHASE_CORR_CACHE = {}
_PHASE_CORR_CACHE_LOCK = threading.Lock()
_OFFSETS_11_CACHE = {}


def _tukey_window_1d(length, alpha, device):
    """Flat-top Tukey window (alpha=0 -> rectangular, alpha=1 -> Hann)."""
    if alpha <= 0.0 or length <= 2:
        return torch.ones(length, device=device, dtype=torch.float32)
    if alpha >= 1.0:
        return torch.hann_window(length, periodic=False, device=device, dtype=torch.float32)
    x = torch.linspace(0.0, 1.0, length, device=device, dtype=torch.float32)
    w = torch.ones(length, device=device, dtype=torch.float32)
    half_alpha = 0.5 * alpha
    left = x < half_alpha
    right = x > (1.0 - half_alpha)
    w[left] = 0.5 * (1.0 + torch.cos(math.pi * (x[left] / half_alpha - 1.0)))
    w[right] = 0.5 * (1.0 + torch.cos(math.pi * ((x[right] - 1.0) / half_alpha + 1.0)))
    return w


def _get_phase_corr_masks(h, w, linear_pad, tukey_alpha, device):
    """Returns cached (win, bandpass, valid_mask, fft_h, fft_w) on `device`."""
    key = (int(h), int(w), bool(linear_pad), round(float(tukey_alpha), 4), str(device))
    with _PHASE_CORR_CACHE_LOCK:
        cached = _PHASE_CORR_CACHE.get(key)
        if cached is not None:
            return cached

    fft_h = (2 * h) if linear_pad else h
    fft_w = (2 * w) if linear_pad else w

    wy = _tukey_window_1d(h, tukey_alpha, device)[:, None]
    wx = _tukey_window_1d(w, tukey_alpha, device)[None, :]
    win = wy * wx

    fy = torch.fft.fftfreq(fft_h, device=device, dtype=torch.float32)[:, None]
    fx = torch.fft.rfftfreq(fft_w, device=device, dtype=torch.float32)[None, :]
    freq_r = torch.sqrt(fy * fy + fx * fx)
    highpass = 1.0 - torch.exp(-((freq_r / 0.015) ** 2))
    lowpass = torch.exp(-((freq_r / 0.35) ** 2))
    bandpass = highpass * lowpass
    bandpass[0, 0] = 0.0

    valid_mask = None
    if linear_pad:
        max_sy = max(4, int(h * 0.80))
        max_sx = max(4, int(w * 0.80))
        sy_grid = torch.arange(fft_h, device=device)
        sx_grid = torch.arange(fft_w, device=device)
        sy_signed = torch.where(sy_grid >= fft_h // 2, sy_grid - fft_h, sy_grid)
        sx_signed = torch.where(sx_grid >= fft_w // 2, sx_grid - fft_w, sx_grid)
        valid_mask = (torch.abs(sy_signed)[:, None] <= max_sy) & (torch.abs(sx_signed)[None, :] <= max_sx)

    entry = (win, bandpass, valid_mask, fft_h, fft_w)
    with _PHASE_CORR_CACHE_LOCK:
        if len(_PHASE_CORR_CACHE) >= 64:
            _PHASE_CORR_CACHE.clear()
        _PHASE_CORR_CACHE[key] = entry
    return entry


def _get_patch_offsets_11(device):
    key = str(device)
    with _PHASE_CORR_CACHE_LOCK:
        cached = _OFFSETS_11_CACHE.get(key)
        if cached is not None:
            return cached
    rng = torch.arange(-5, 6, device=device, dtype=torch.long)
    oy = rng[None, :, None]
    ox = rng[None, None, :]
    entry = (oy, ox)
    with _PHASE_CORR_CACHE_LOCK:
        _OFFSETS_11_CACHE[key] = entry
    return entry


@torch.inference_mode()
def _extract_peaks_from_corr_batch(corr, valid_mask, valid_std_mask, downsample, linear_pad):
    """
    Extracts (shift_x, shift_y, snr) for every item in a batched correlation map
    `corr` of shape (B, fft_h, fft_w) using a SINGLE GPU->CPU synchronization.
    """
    B, fft_h, fft_w = corr.shape
    device = corr.device

    if valid_mask is not None:
        corr_search = corr.masked_fill(~valid_mask[None, :, :], float("-inf"))
    else:
        corr_search = corr

    flat_idx = torch.argmax(corr_search.reshape(B, -1), dim=1)
    py = torch.div(flat_idx, fft_w, rounding_mode="floor")
    px = flat_idx % fft_w

    b_idx = torch.arange(B, device=device, dtype=torch.long)
    peak_val = corr[b_idx, py, px]

    c_ym = corr[b_idx, (py - 1) % fft_h, px]
    c_yp = corr[b_idx, (py + 1) % fft_h, px]
    c_xm = corr[b_idx, py, (px - 1) % fft_w]
    c_xp = corr[b_idx, py, (px + 1) % fft_w]

    # Exact background mean & std excluding the 11x11 window around (py, px)
    oy, ox = _get_patch_offsets_11(device)
    patch_y = (py[:, None, None] + oy) % fft_h
    patch_x = (px[:, None, None] + ox) % fft_w
    patch_vals = corr[b_idx[:, None, None], patch_y, patch_x]

    s_all = corr.sum(dim=(1, 2))
    s2_all = (corr * corr).sum(dim=(1, 2))
    s_patch = patch_vals.sum(dim=(1, 2))
    s2_patch = (patch_vals * patch_vals).sum(dim=(1, 2))

    n_bg = float(max(1, fft_h * fft_w - 121))
    bg_mean = (s_all - s_patch) / n_bg
    bg_var = ((s2_all - s2_patch) - n_bg * bg_mean * bg_mean).clamp_min(0.0) / max(1.0, n_bg - 1.0)
    bg_std = torch.sqrt(bg_var) + 1e-8

    # Single batched host transfer for all B items
    packed = torch.stack(
        [
            valid_std_mask.to(torch.float32),
            py.to(torch.float32),
            px.to(torch.float32),
            peak_val,
            bg_mean,
            bg_std,
            c_ym,
            c_yp,
            c_xm,
            c_xp,
        ],
        dim=1,
    ).cpu().numpy()

    results = []
    half_h = fft_h // 2
    half_w = fft_w // 2
    for row in packed:
        if row[0] < 0.5:
            results.append((0.0, 0.0, 0.0))
            continue
        py_i = int(row[1])
        px_i = int(row[2])
        pk, bm, bs, ym, yp, xm, xp = float(row[3]), float(row[4]), float(row[5]), float(row[6]), float(row[7]), float(row[8]), float(row[9])
        snr = (pk - bm) / bs
        denom_y = 2.0 * (ym - 2.0 * pk + yp)
        denom_x = 2.0 * (xm - 2.0 * pk + xp)
        sub_y = max(-0.5, min(0.5, (ym - yp) / denom_y)) if abs(denom_y) > 1e-8 else 0.0
        sub_x = max(-0.5, min(0.5, (xm - xp) / denom_x)) if abs(denom_x) > 1e-8 else 0.0
        shift_y = (py_i - fft_h if py_i >= half_h else py_i) + sub_y
        shift_x = (px_i - fft_w if px_i >= half_w else px_i) + sub_x
        results.append((float(shift_x * downsample), float(shift_y * downsample), float(snr)))
    return results


@torch.inference_mode()
def _torch_compute_fft_batch(imgs_cpu, device, downsample=1, linear_pad=False, tukey_alpha=0.20):
    """
    Normalizes, windows, and computes batched rfft2 for a list of same-shape 2D numpy arrays.
    Returns (ffts_tensor, valid_std_mask, h, w).
    """
    if not imgs_cpu:
        return None, None, 0, 0
    if downsample > 1:
        slices = [img[::downsample, ::downsample] for img in imgs_cpu]
    else:
        slices = imgs_cpu
    h = min(s.shape[0] for s in slices)
    w = min(s.shape[1] for s in slices)
    if h < 16 or w < 16:
        return None, None, h, w

    stack_np = np.stack([np.ascontiguousarray(s[:h, :w], dtype=np.float32) for s in slices], axis=0)
    t = torch.from_numpy(stack_np).to(device=device, non_blocking=True)
    mean = t.mean(dim=(1, 2), keepdim=True)
    std = t.std(dim=(1, 2), keepdim=True)
    valid_std = (std.squeeze(2).squeeze(1) >= 1e-4)
    t = (t - mean) / std.clamp_min(1e-4)

    win, _, _, fft_h, fft_w = _get_phase_corr_masks(h, w, linear_pad, tukey_alpha, device)
    t = t * win[None, :, :]
    ffts = torch.fft.rfft2(t, s=(fft_h, fft_w))
    return ffts, valid_std, h, w


@torch.inference_mode()
def _torch_phase_correlate_from_ffts(fa, fb, valid_a, valid_b, h, w, device, downsample=1, linear_pad=False, tukey_alpha=0.20):
    _, bandpass, valid_mask, fft_h, fft_w = _get_phase_corr_masks(h, w, linear_pad, tukey_alpha, device)
    cross = fa * torch.conj(fb)
    cps = (cross / (torch.abs(cross) + 1e-8)) * bandpass[None, :, :]
    corr = torch.fft.irfft2(cps, s=(fft_h, fft_w))
    return _extract_peaks_from_corr_batch(corr, valid_mask, valid_a & valid_b, downsample, linear_pad)


@torch.inference_mode()
def _torch_phase_correlate_batch(list_a_cpu, list_b_cpu, device, downsample=1, linear_pad=False, tukey_alpha=0.20):
    if not list_a_cpu:
        return []
    if downsample > 1:
        sa = [a[::downsample, ::downsample] for a in list_a_cpu]
        sb = [b[::downsample, ::downsample] for b in list_b_cpu]
    else:
        sa = list_a_cpu
        sb = list_b_cpu

    h = min(min(x.shape[0] for x in sa), min(x.shape[0] for x in sb))
    w = min(min(x.shape[1] for x in sa), min(x.shape[1] for x in sb))
    if h < 16 or w < 16:
        return [(0.0, 0.0, 0.0)] * len(list_a_cpu)

    a_np = np.stack([np.ascontiguousarray(x[:h, :w], dtype=np.float32) for x in sa], axis=0)
    b_np = np.stack([np.ascontiguousarray(x[:h, :w], dtype=np.float32) for x in sb], axis=0)

    a = torch.from_numpy(a_np).to(device=device, non_blocking=True)
    b = torch.from_numpy(b_np).to(device=device, non_blocking=True)

    mean_a = a.mean(dim=(1, 2), keepdim=True)
    std_a = a.std(dim=(1, 2), keepdim=True)
    mean_b = b.mean(dim=(1, 2), keepdim=True)
    std_b = b.std(dim=(1, 2), keepdim=True)
    valid_std = (std_a.squeeze(2).squeeze(1) >= 1e-4) & (std_b.squeeze(2).squeeze(1) >= 1e-4)

    a = (a - mean_a) / std_a.clamp_min(1e-4)
    b = (b - mean_b) / std_b.clamp_min(1e-4)

    win, bandpass, valid_mask, fft_h, fft_w = _get_phase_corr_masks(h, w, linear_pad, tukey_alpha, device)
    a = a * win[None, :, :]
    b = b * win[None, :, :]

    fa = torch.fft.rfft2(a, s=(fft_h, fft_w))
    fb = torch.fft.rfft2(b, s=(fft_h, fft_w))

    cross = fa * torch.conj(fb)
    cps = (cross / (torch.abs(cross) + 1e-8)) * bandpass[None, :, :]
    corr = torch.fft.irfft2(cps, s=(fft_h, fft_w))

    return _extract_peaks_from_corr_batch(corr, valid_mask, valid_std, downsample, linear_pad)


@torch.inference_mode()
def _torch_phase_correlate(strip_a_cpu, strip_b_cpu, device, downsample=1, linear_pad=False, tukey_alpha=0.20):
    return _torch_phase_correlate_batch(
        [strip_a_cpu], [strip_b_cpu], device,
        downsample=downsample, linear_pad=linear_pad, tukey_alpha=tukey_alpha
    )[0]


# 
# (3) Pass 1: Intra-Layer 2D Montaging (Auto-Overlap + Multi-Block 1x + IRLS)
# 
def _match_pair_coarse_to_fine(
    img_a, img_b, tile_w, tile_h, nom_dx, nom_dy, max_drift_px, dev, min_snr=5.5, precomputed_stage1=None
):
    """
    Two-stage registration for an adjacent tile pair (A -> B):
      Stage 1: Zero-padded linear FFT at downsample=ds1 around nominal overlap (wrap-free).
      Stage 2: Extract exact overlapping sub-rectangle at downsample=1 across up to 3 blocks
               along the seam (batched on GPU/CPU) and return the consensus shift.
    """
    is_horiz = abs(nom_dx) >= abs(nom_dy)

    if precomputed_stage1 is not None:
        rel_x_c, rel_y_c, snr1 = precomputed_stage1
    else:
        max_dim = max(tile_w, tile_h)
        ds1 = 4 if max_dim >= 3072 else (2 if max_dim >= 1024 else 1)
        if is_horiz:
            expected_ov = max(16, int(round(tile_w - abs(nom_dx))))
            coarse_w = min(tile_w, max(expected_ov + int(tile_w * 0.12), int(tile_w * 0.24)))
            xa0 = tile_w - coarse_w
            xb0 = 0
            crop_a = img_a[:, xa0:tile_w]
            crop_b = img_b[:, xb0:coarse_w]
            dx_s1, dy_s1, snr1 = _torch_phase_correlate(crop_a, crop_b, dev, downsample=ds1, linear_pad=True)
            rel_x_c = (xa0 - xb0) + dx_s1
            rel_y_c = dy_s1
        else:
            expected_ov = max(16, int(round(tile_h - abs(nom_dy))))
            coarse_h = min(tile_h, max(expected_ov + int(tile_h * 0.12), int(tile_h * 0.24)))
            ya0 = tile_h - coarse_h
            yb0 = 0
            crop_a = img_a[ya0:tile_h, :]
            crop_b = img_b[yb0:coarse_h, :]
            dx_s1, dy_s1, snr1 = _torch_phase_correlate(crop_a, crop_b, dev, downsample=ds1, linear_pad=True)
            rel_x_c = dx_s1
            rel_y_c = (ya0 - yb0) + dy_s1

    if snr1 < (min_snr * 0.7) or math.hypot(rel_x_c - nom_dx, rel_y_c - nom_dy) > max_drift_px:
        return None

    # Stage 2: Exact overlapping sub-rectangle at full 1x resolution
    rx_i = int(round(rel_x_c))
    ry_i = int(round(rel_y_c))
    ix0 = max(0, rx_i)
    iy0 = max(0, ry_i)
    ix1 = min(tile_w, rx_i + tile_w)
    iy1 = min(tile_h, ry_i + tile_h)
    ov_w = ix1 - ix0
    ov_h = iy1 - iy0
    if ov_w < 12 or ov_h < 12:
        return None

    ov_a = img_a[iy0:iy1, ix0:ix1]
    ov_b = img_b[iy0 - ry_i:iy1 - ry_i, ix0 - rx_i:ix1 - rx_i]
    t_alpha = 0.12 if min(ov_w, ov_h) < 48 else 0.22

    # Split seam into up to 3 overlapping blocks along the long axis (batched in 1 FFT call)
    n_blocks = 3 if (ov_h >= 240 if is_horiz else ov_w >= 240) else 1
    block_results = []
    if n_blocks == 1:
        dx2, dy2, snr2 = _torch_phase_correlate(ov_a, ov_b, dev, downsample=1, linear_pad=False, tukey_alpha=t_alpha)
        if snr2 >= min_snr and math.hypot(dx2, dy2) <= 12.0:
            block_results.append((rx_i + dx2, ry_i + dy2, snr2))
    else:
        blocks_a = []
        blocks_b = []
        for b_idx in range(n_blocks):
            if is_horiz:
                seg_h = int(ov_h * 0.45)
                s0 = int((ov_h - seg_h) * (b_idx / float(n_blocks - 1)))
                blocks_a.append(ov_a[s0:s0 + seg_h, :])
                blocks_b.append(ov_b[s0:s0 + seg_h, :])
            else:
                seg_w = int(ov_w * 0.45)
                s0 = int((ov_w - seg_w) * (b_idx / float(n_blocks - 1)))
                blocks_a.append(ov_a[:, s0:s0 + seg_w])
                blocks_b.append(ov_b[:, s0:s0 + seg_w])

        batch_res = _torch_phase_correlate_batch(
            blocks_a, blocks_b, dev, downsample=1, linear_pad=False, tukey_alpha=t_alpha
        )
        for dx2, dy2, snr2 in batch_res:
            if snr2 >= min_snr and math.hypot(dx2, dy2) <= 12.0:
                block_results.append((rx_i + dx2, ry_i + dy2, snr2))

    if not block_results:
        return None

    if len(block_results) >= 2:
        xs = sorted(r[0] for r in block_results)
        ys = sorted(r[1] for r in block_results)
        med_x = xs[len(xs) // 2]
        med_y = ys[len(ys) // 2]
        inliers = [r for r in block_results if math.hypot(r[0] - med_x, r[1] - med_y) <= 3.5]
        if not inliers:
            return None
        w_sum = sum(r[2] for r in inliers)
        final_x = sum(r[0] * r[2] for r in inliers) / w_sum
        final_y = sum(r[1] * r[2] for r in inliers) / w_sum
        best_snr = max(r[2] for r in inliers)
    else:
        # Single block only: require stronger SNR to guard against blank-resin false peaks
        if block_results[0][2] < (min_snr * 1.3):
            return None
        final_x, final_y, best_snr = block_results[0]

    if math.hypot(final_x - nom_dx, final_y - nom_dy) > max_drift_px:
        return None
    return (final_x, final_y, best_snr)


def estimate_grid_overlap(layer_tiles, tile_w, tile_h, default_overlap_frac, devices, io_pool=None):
    """
    Probes central horizontal and vertical tile pairs in parallel/batched FFTs
    to auto-detect actual X and Y tile overlap fractions (handles 1%..30% overlap).
    """
    coords = sorted(layer_tiles.keys())
    if not coords:
        return default_overlap_frac, default_overlap_frac
    coord_set = set(coords)
    mid_r = sum(r for r, _ in coords) / float(len(coords))
    mid_c = sum(c for _, c in coords) / float(len(coords))

    h_pairs = sorted(
        [((r, c), (r, c + 1)) for (r, c) in coords if (r, c + 1) in coord_set],
        key=lambda pair: abs(pair[0][0] - mid_r) + abs(pair[0][1] - mid_c),
    )[:6]
    v_pairs = sorted(
        [((r, c), (r + 1, c)) for (r, c) in coords if (r + 1, c) in coord_set],
        key=lambda pair: abs(pair[0][0] - mid_r) + abs(pair[0][1] - mid_c),
    )[:6]
    if not h_pairs and not v_pairs:
        return default_overlap_frac, default_overlap_frac

    needed = sorted({rc for pair in (h_pairs + v_pairs) for rc in pair})
    if io_pool is not None:
        imgs = dict(io_pool.map(lambda rc: (rc, tifffile.imread(layer_tiles[rc])), needed))
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(needed))) as pool:
            imgs = dict(pool.map(lambda rc: (rc, tifffile.imread(layer_tiles[rc])), needed))

    dev = devices[0]
    ds = 4 if max(tile_w, tile_h) >= 2048 else 2

    ov_x_samples = []
    if h_pairs:
        strip_w = min(tile_w, max(64, int(tile_w * 0.30)))
        xa0 = tile_w - strip_w
        h_a = [imgs[a][:, xa0:tile_w] for a, _ in h_pairs]
        h_b = [imgs[b][:, 0:strip_w] for _, b in h_pairs]
        for dx, dy, snr in _torch_phase_correlate_batch(h_a, h_b, dev, downsample=ds, linear_pad=True):
            rel_x = xa0 + dx
            ov = (tile_w - rel_x) / float(tile_w)
            if snr >= 7.0 and 0.01 <= ov <= 0.30 and abs(dy) <= tile_h * 0.08:
                ov_x_samples.append(ov)

    ov_y_samples = []
    if v_pairs:
        strip_h = min(tile_h, max(64, int(tile_h * 0.30)))
        ya0 = tile_h - strip_h
        v_a = [imgs[a][ya0:tile_h, :] for a, _ in v_pairs]
        v_b = [imgs[b][0:strip_h, :] for _, b in v_pairs]
        for dx, dy, snr in _torch_phase_correlate_batch(v_a, v_b, dev, downsample=ds, linear_pad=True):
            rel_y = ya0 + dy
            ov = (tile_h - rel_y) / float(tile_h)
            if snr >= 7.0 and 0.01 <= ov <= 0.30 and abs(dx) <= tile_w * 0.08:
                ov_y_samples.append(ov)

    ov_x = sorted(ov_x_samples)[len(ov_x_samples) // 2] if ov_x_samples else default_overlap_frac
    ov_y = sorted(ov_y_samples)[len(ov_y_samples) // 2] if ov_y_samples else default_overlap_frac
    return float(ov_x), float(ov_y)


def _is_connected(n_nodes, edges):
    if n_nodes <= 1:
        return True
    adj = [[] for _ in range(n_nodes)]
    for ia, ib in edges:
        adj[ia].append(ib)
        adj[ib].append(ia)
    seen = {0}
    stack = [0]
    while stack:
        u = stack.pop()
        for v in adj[u]:
            if v not in seen:
                seen.add(v)
                stack.append(v)
    return len(seen) == n_nodes


def solve_2d_layer(
    layer_tiles, tile_w, tile_h, overlap_frac, devices, min_snr=5.5,
    preloaded_imgs=None, io_pool=None, compute_pool=None
):
    coords = sorted(layer_tiles.keys())
    if not coords:
        return {}

    if isinstance(overlap_frac, (tuple, list)):
        ov_x, ov_y = float(overlap_frac[0]), float(overlap_frac[1])
    else:
        ov_x = ov_y = float(overlap_frac)

    min_r = min(r for r, _ in coords)
    min_c = min(c for _, c in coords)
    step_x = tile_w * (1.0 - ov_x)
    step_y = tile_h * (1.0 - ov_y)

    nominal_pos = {
        (r, c): ((c - min_c) * step_x, (r - min_r) * step_y)
        for (r, c) in coords
    }
    if len(coords) == 1:
        return nominal_pos

    if preloaded_imgs is not None:
        tile_imgs = preloaded_imgs
    else:
        def _read_tile(rc):
            return rc, tifffile.imread(layer_tiles[rc])

        if io_pool is not None:
            tile_imgs = dict(io_pool.map(_read_tile, coords))
        else:
            with ThreadPoolExecutor(max_workers=8) as local_io_pool:
                tile_imgs = dict(local_io_pool.map(_read_tile, coords))

    h_pairs = []
    v_pairs = []
    coord_set = set(coords)
    for (r, c) in coords:
        if (r, c + 1) in coord_set:
            h_pairs.append(((r, c), (r, c + 1)))
        if (r + 1, c) in coord_set:
            v_pairs.append(((r, c), (r + 1, c)))

    pairs = h_pairs + v_pairs
    if not pairs:
        return nominal_pos

    max_drift_px = max(tile_w, tile_h) * 0.12
    n_devs = len(devices)
    max_dim = max(tile_w, tile_h)
    ds1 = 4 if max_dim >= 3072 else (2 if max_dim >= 1024 else 1)

    # Batched Stage 1: all H-pairs share identical strip dimensions; all V-pairs share identical strip dimensions
    stage1_results = {}
    max_batch = 16

    if h_pairs:
        expected_ov_x = max(16, int(round(tile_w - abs(step_x))))
        coarse_w = min(tile_w, max(expected_ov_x + int(tile_w * 0.12), int(tile_w * 0.24)))
        xa0 = tile_w - coarse_w
        for b_idx, start in enumerate(range(0, len(h_pairs), max_batch)):
            chunk = h_pairs[start:start + max_batch]
            dev = devices[b_idx % n_devs]
            list_a = [tile_imgs[a][:, xa0:tile_w] for a, _ in chunk]
            list_b = [tile_imgs[b][:, 0:coarse_w] for _, b in chunk]
            for pair, (dx_s1, dy_s1, snr1) in zip(
                chunk, _torch_phase_correlate_batch(list_a, list_b, dev, downsample=ds1, linear_pad=True)
            ):
                stage1_results[pair] = (xa0 + dx_s1, dy_s1, snr1)

    if v_pairs:
        expected_ov_y = max(16, int(round(tile_h - abs(step_y))))
        coarse_h = min(tile_h, max(expected_ov_y + int(tile_h * 0.12), int(tile_h * 0.24)))
        ya0 = tile_h - coarse_h
        for b_idx, start in enumerate(range(0, len(v_pairs), max_batch)):
            chunk = v_pairs[start:start + max_batch]
            dev = devices[b_idx % n_devs]
            list_a = [tile_imgs[a][ya0:tile_h, :] for a, _ in chunk]
            list_b = [tile_imgs[b][0:coarse_h, :] for _, b in chunk]
            for pair, (dx_s1, dy_s1, snr1) in zip(
                chunk, _torch_phase_correlate_batch(list_a, list_b, dev, downsample=ds1, linear_pad=True)
            ):
                stage1_results[pair] = (dx_s1, ya0 + dy_s1, snr1)

    def _match_pair(job):
        idx, (rc_a, rc_b) = job
        dev = devices[idx % n_devs]
        nom_dx = nominal_pos[rc_b][0] - nominal_pos[rc_a][0]
        nom_dy = nominal_pos[rc_b][1] - nominal_pos[rc_a][1]
        res = _match_pair_coarse_to_fine(
            tile_imgs[rc_a], tile_imgs[rc_b], tile_w, tile_h, nom_dx, nom_dy, max_drift_px, dev,
            min_snr=min_snr, precomputed_stage1=stage1_results.get((rc_a, rc_b))
        )
        if res is None:
            return None
        rel_x, rel_y, snr = res
        return (rc_a, rc_b, rel_x, rel_y, snr)

    valid_edges = []
    if compute_pool is not None:
        for res in compute_pool.map(_match_pair, enumerate(pairs)):
            if res is not None:
                valid_edges.append(res)
    else:
        workers = n_devs * 2 if devices[0].type == "cuda" else 4
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(_match_pair, enumerate(pairs)):
                if res is not None:
                    valid_edges.append(res)

    if not valid_edges:
        return nominal_pos

    idx_map = {rc: i for i, rc in enumerate(coords)}
    n_tiles = len(coords)

    def _solve_edges(edge_list):
        degrees = [0] * n_tiles
        for rc_a, rc_b, _, _, _ in edge_list:
            degrees[idx_map[rc_a]] += 1
            degrees[idx_map[rc_b]] += 1

        n_eqs = len(edge_list) + n_tiles
        A = lil_matrix((n_eqs, n_tiles), dtype=np.float64)
        bx = np.zeros(n_eqs, dtype=np.float64)
        by = np.zeros(n_eqs, dtype=np.float64)

        row = 0
        for rc_a, rc_b, rel_x, rel_y, snr in edge_list:
            w_edge = min(10.0, max(1.0, snr / min_snr))
            ia, ib = idx_map[rc_a], idx_map[rc_b]
            A[row, ib] = w_edge
            A[row, ia] = -w_edge
            bx[row] = w_edge * rel_x
            by[row] = w_edge * rel_y
            row += 1

        for rc, i in idx_map.items():
            # Pin tile 0; keep weak anchor only for disconnected tiles so nominal spring doesn't fight real seams
            w = 50.0 if i == 0 else (5.0 if degrees[i] == 0 else 0.01)
            A[row, i] = w
            bx[row] = w * nominal_pos[rc][0]
            by[row] = w * nominal_pos[rc][1]
            row += 1

        A_csr = A.tocsr()
        sx = lsqr(A_csr, bx, atol=1e-7, btol=1e-7)[0]
        sy = lsqr(A_csr, by, atol=1e-7, btol=1e-7)[0]
        return sx, sy

    sol_x, sol_y = _solve_edges(valid_edges)

    # IRLS outlier edge pruning: drop inconsistent edges (> 6 px residual) if graph connectivity permits
    active_edges = list(valid_edges)
    for _ in range(4):
        if len(active_edges) <= n_tiles - 1:
            break
        residuals = []
        for e_idx, (rc_a, rc_b, rel_x, rel_y, _) in enumerate(active_edges):
            ia, ib = idx_map[rc_a], idx_map[rc_b]
            err = math.hypot((sol_x[ib] - sol_x[ia]) - rel_x, (sol_y[ib] - sol_y[ia]) - rel_y)
            residuals.append((err, e_idx))
        worst_err, worst_idx = max(residuals, key=lambda t: t[0])
        if worst_err <= 6.0:
            break
        candidate = [e for k, e in enumerate(active_edges) if k != worst_idx]
        if _is_connected(n_tiles, [(idx_map[e[0]], idx_map[e[1]]) for e in candidate]):
            active_edges = candidate
            sol_x, sol_y = _solve_edges(active_edges)
        else:
            break

    return {rc: (float(sol_x[i]), float(sol_y[i])) for rc, i in idx_map.items()}


# 
# (4) Pass 2: Layer-as-Rigid-Unit Z-Alignment (2D Procrustes Fit)
# 
def fit_rigid_2d_procrustes(Q_pts, P_pts, outlier_thresh_px=35.0):
    n = len(Q_pts)
    if n == 0:
        return None

    if n >= 3:
        dxs = sorted([P_pts[i][0] - Q_pts[i][0] for i in range(n)])
        dys = sorted([P_pts[i][1] - Q_pts[i][1] for i in range(n)])
        med_dx, med_dy = dxs[n // 2], dys[n // 2]

        in_Q, in_P = [], []
        for i in range(n):
            err_x = (P_pts[i][0] - Q_pts[i][0]) - med_dx
            err_y = (P_pts[i][1] - Q_pts[i][1]) - med_dy
            if math.hypot(err_x, err_y) <= outlier_thresh_px:
                in_Q.append(Q_pts[i])
                in_P.append(P_pts[i])
        if in_Q:
            Q_pts, P_pts = in_Q, in_P
            n = len(Q_pts)

    qx_mean = sum(q[0] for q in Q_pts) / float(n)
    qy_mean = sum(q[1] for q in Q_pts) / float(n)
    px_mean = sum(p[0] for p in P_pts) / float(n)
    py_mean = sum(p[1] for p in P_pts) / float(n)

    num, den = 0.0, 0.0
    for i in range(n):
        ux = Q_pts[i][0] - qx_mean
        uy = Q_pts[i][1] - qy_mean
        vx = P_pts[i][0] - px_mean
        vy = P_pts[i][1] - py_mean
        num += (ux * vy - uy * vx)
        den += (ux * vx + uy * vy)

    theta = math.atan2(num, den)
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    tx = px_mean - (cos_t * qx_mean - sin_t * qy_mean)
    ty = py_mean - (sin_t * qx_mean + cos_t * qy_mean)
    return theta, tx, ty, n


def _read_z_crop(path, tile_w, tile_h, ds):
    margin_x = int(tile_w * 0.125)
    margin_y = int(tile_h * 0.125)
    img = tifffile.imread(path)
    return np.ascontiguousarray(img[margin_y:tile_h - margin_y:ds, margin_x:tile_w - margin_x:ds])


def align_z_pair_rigid(
    ref_tiles, ref_pos_2d, mov_tiles, mov_pos_2d, tile_w, tile_h, devices, min_snr=5.5,
    ref_crops=None, mov_crops=None, ref_ffts=None, return_mov_ffts=False, io_pool=None
):
    shared_rcs = sorted(set(ref_tiles.keys()) & set(mov_tiles.keys()))
    if not shared_rcs:
        return ((0.0, 0.0, 0.0, 0), None) if return_mov_ffts else (0.0, 0.0, 0.0, 0)

    cx_local = tile_w / 2.0
    cy_local = tile_h / 2.0
    n_devs = len(devices)
    ds = 4 if max(tile_w, tile_h) >= 2048 else (2 if max(tile_w, tile_h) >= 512 else 1)

    # Load missing cropped/downsampled tiles in parallel (zero I/O if preloaded or cached)
    missing_ref = [rc for rc in shared_rcs if (ref_ffts is None or rc not in ref_ffts) and (ref_crops is None or rc not in ref_crops)]
    missing_mov = [rc for rc in shared_rcs if (mov_crops is None or rc not in mov_crops)]

    local_ref_crops = dict(ref_crops) if ref_crops is not None else {}
    local_mov_crops = dict(mov_crops) if mov_crops is not None else {}

    if missing_ref or missing_mov:
        jobs = [("ref", rc, ref_tiles[rc]) for rc in missing_ref] + [("mov", rc, mov_tiles[rc]) for rc in missing_mov]

        def _load_job(j):
            kind, rc, path = j
            return kind, rc, _read_z_crop(path, tile_w, tile_h, ds)

        if io_pool is not None:
            loaded = io_pool.map(_load_job, jobs)
        else:
            with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
                loaded = list(pool.map(_load_job, jobs))
        for kind, rc, crop in loaded:
            if kind == "ref":
                local_ref_crops[rc] = crop
            else:
                local_mov_crops[rc] = crop

    # Compute/reuse batched FFTs in chunks (<= 16 tiles per GPU launch)
    max_batch = 16
    mov_ffts_out = {} if return_mov_ffts else None
    Q_pts, P_pts = [], []
    max_shift = max(tile_w, tile_h) * 0.25

    for c_idx, start in enumerate(range(0, len(shared_rcs), max_batch)):
        chunk_rcs = shared_rcs[start:start + max_batch]
        dev = devices[c_idx % n_devs]

        # Build moving FFTs for this chunk
        mov_imgs = [local_mov_crops[rc] for rc in chunk_rcs]
        fb, valid_b, h, w = _torch_compute_fft_batch(mov_imgs, dev, downsample=1, linear_pad=False)
        if fb is None:
            continue

        if return_mov_ffts:
            for i, rc in enumerate(chunk_rcs):
                mov_ffts_out[rc] = (fb[i:i + 1], valid_b[i:i + 1], h, w, dev)

        # Reuse reference FFTs if all chunk_rcs are cached on `dev` with matching (h, w)
        can_reuse_ref = (
            ref_ffts is not None
            and all(
                rc in ref_ffts and ref_ffts[rc][2] == h and ref_ffts[rc][3] == w and ref_ffts[rc][4] == dev
                for rc in chunk_rcs
            )
        )
        if can_reuse_ref:
            fa = torch.cat([ref_ffts[rc][0] for rc in chunk_rcs], dim=0)
            valid_a = torch.cat([ref_ffts[rc][1] for rc in chunk_rcs], dim=0)
        else:
            ref_imgs = [local_ref_crops[rc] for rc in chunk_rcs]
            fa, valid_a, _, _ = _torch_compute_fft_batch(ref_imgs, dev, downsample=1, linear_pad=False)
            if fa is None:
                continue

        batch_res = _torch_phase_correlate_from_ffts(
            fa, fb, valid_a, valid_b, h, w, dev, downsample=ds, linear_pad=False
        )
        for rc, (dx, dy, snr) in zip(chunk_rcs, batch_res):
            if snr < min_snr or math.hypot(dx, dy) > max_shift:
                continue
            rx, ry = ref_pos_2d[rc]
            mx, my = mov_pos_2d[rc]
            q_in_mov_frame = (mx + cx_local, my + cy_local)
            p_ref = (rx + cx_local + dx, ry + cy_local + dy)
            Q_pts.append(q_in_mov_frame)
            P_pts.append(p_ref)

    fit = fit_rigid_2d_procrustes(Q_pts, P_pts, outlier_thresh_px=35.0)
    result = (0.0, 0.0, 0.0, 0) if fit is None else fit
    return (result, mov_ffts_out) if return_mov_ffts else result


# 
# (5) Direct Native TrakEM2 XML Writer (Java 8 Fiji Ready)
# 
def detect_lut_inversion_from_fei(first_path, fei_meta=None, photometric=None):
    """
    Determines whether TrakEM2 display LUT inversion should be enabled from the first TIFF's
    FEI metadata (`Image.DigitalContrast`) or PhotometricInterpretation.
    - DigitalContrast < 0 (e.g. -1): already inverted at acquisition -> False
    - DigitalContrast > 0 (e.g. +1): native uninverted BSE/SEM signal -> True
    """
    if fei_meta is None and first_path:
        try:
            with tifffile.TiffFile(first_path) as tf:
                fei_meta = tf.fei_metadata
                if photometric is None and tf.pages:
                    photometric = getattr(tf.pages[0], "photometric", None)
        except Exception:
            fei_meta = {}

    if isinstance(fei_meta, dict):
        img_sec = fei_meta.get("Image", {})
        det_sec = fei_meta.get("Detectors", {})
        det_name = str(det_sec.get("Name", "") or "").strip() if isinstance(det_sec, dict) else ""
        sig_sec = fei_meta.get(det_name, {}) if det_name else {}
        signal = str(sig_sec.get("Signal", "") or "").strip() if isinstance(sig_sec, dict) else ""
        det_desc = f"{det_name}/{signal}".strip("/") or "FEI"

        dc_raw = img_sec.get("DigitalContrast") if isinstance(img_sec, dict) else None
        if dc_raw not in (None, ""):
            try:
                dc_val = float(str(dc_raw).strip())
                if dc_val < 0:
                    return False, f"FEI DigitalContrast={dc_val:g} ({det_desc}): already inverted at acquisition -> keeping LUT."
                if dc_val > 0:
                    return True, f"FEI DigitalContrast={dc_val:g} ({det_desc}): uninverted signal -> enabling TrakEM2 Invert filter."
            except Exception:
                pass

    if photometric is not None and int(getattr(photometric, "value", photometric)) == 0:
        return False, "TIFF PhotometricInterpretation=MINISWHITE (0): already inverted -> keeping LUT."

    return False, f"No FEI DigitalContrast metadata in {os.path.basename(first_path)}; keeping default LUT."


def write_trakem2_xml(xml_path, layer_records, tile_w, tile_h, is_16bit, invert_lut=False):
    out_dir = os.path.dirname(os.path.abspath(xml_path))
    proj_title = os.path.splitext(os.path.basename(xml_path))[0]

    # Clean up any stale prior trakem2.<unuid> mipmap folders in out_dir so re-alignments stay tidy
    try:
        for entry in os.listdir(out_dir):
            if entry.startswith("trakem2."):
                stale_dir = os.path.join(out_dir, entry)
                if os.path.isdir(stale_dir):
                    shutil.rmtree(stale_dir, ignore_errors=True)
    except Exception:
        pass

    unuid = "%d.%d.%d" % (
        int(time.time() * 1000),
        random.randint(100000000, 999999999),
        random.randint(100000000, 999999999)
    )
    mipmaps_rel = "trakem2.%s/trakem2.mipmaps/" % unuid
    mipmaps_abs = os.path.join(out_dir, "trakem2.%s" % unuid, "trakem2.mipmaps")
    if not os.path.exists(mipmaps_abs):
        os.makedirs(mipmaps_abs)

    corners = [(0.0, 0.0), (float(tile_w), 0.0), (0.0, float(tile_h)), (float(tile_w), float(tile_h))]
    min_x, min_y = float("inf"), float("inf")
    max_x, max_y = float("-inf"), float("-inf")

    for rec in layer_records:
        for p in rec["patches"]:
            m00, m10, m01, m11, tx, ty = p["matrix"]
            for cx, cy in corners:
                wx = m00 * cx + m01 * cy + tx
                wy = m10 * cx + m11 * cy + ty
                min_x = min(min_x, wx)
                min_y = min(min_y, wy)
                max_x = max(max_x, wx)
                max_y = max(max_y, wy)

    if not math.isfinite(min_x):
        min_x, min_y, max_x, max_y = 0.0, 0.0, float(tile_w), float(tile_h)

    layer_w = max(1, int(math.ceil(max_x - min_x)))
    layer_h = max(1, int(math.ceil(max_y - min_y)))
    patch_type = "1" if is_16bit else "0"
    max_val = "65535.0" if is_16bit else "255.0"

    oid_counter = 3
    first_layer_id = 3

    with open(xml_path, "w", encoding="ISO-8859-1") as f:
        f.write('<?xml version="1.0" encoding="ISO-8859-1"?>\n')
        f.write('<!DOCTYPE trakem2_anything [\n')
        f.write('\t<!ELEMENT trakem2 (project,t2_layer_set,t2_display)>\n')
        f.write('\t<!ELEMENT project (anything)>\n')
        f.write('\t<!ATTLIST project id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project unuid NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project title NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project preprocessor NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project mipmaps_folder NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project storage_folder NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project mipmaps_format NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project image_resizing_mode NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST project first_mipmap_level_saved NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT anything EMPTY>\n')
        f.write('\t<!ATTLIST anything id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST anything expanded NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_prop EMPTY>\n')
        f.write('\t<!ATTLIST t2_prop key NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_prop value NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_linked_prop EMPTY>\n')
        f.write('\t<!ATTLIST t2_linked_prop target_id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_linked_prop key NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_linked_prop value NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_annot EMPTY>\n')
        f.write('\t<!ELEMENT t2_layer (t2_patch,t2_label,t2_layer_set,t2_profile)>\n')
        f.write('\t<!ATTLIST t2_layer oid NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer thickness NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer z NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_layer_set (t2_prop,t2_linked_prop,t2_annot,t2_layer,t2_pipe,t2_ball,t2_area_list,t2_calibration,t2_stack,t2_treeline)>\n')
        f.write('\t<!ATTLIST t2_layer_set oid NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set layer_id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set transform NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set style NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set locked NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set visible NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set title NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set links NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set composite NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set layer_width NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set layer_height NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set rot_x NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set rot_y NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set rot_z NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set snapshots_quality NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set color_cues NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set area_color_cues NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set avoid_color_cue_colors NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set n_layers_color_cue NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set paint_arrows NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set paint_tags NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set paint_edge_confidence_boxes NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_layer_set preload_ahead NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_calibration EMPTY>\n')
        f.write('\t<!ATTLIST t2_calibration pixelWidth NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration pixelHeight NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration pixelDepth NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration xOrigin NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration yOrigin NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration zOrigin NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration info NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration valueUnit NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration timeUnit NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_calibration unit NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_filter EMPTY>\n')
        f.write('\t<!ELEMENT t2_patch (t2_prop,t2_linked_prop,t2_annot,ict_transform,ict_transform_list,t2_filter)>\n')
        f.write('\t<!ATTLIST t2_patch oid NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch layer_id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch transform NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch style NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch locked NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch visible NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch title NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch links NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch composite NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch file_path NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch original_path NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch type NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch false_color NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch ct NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch o_width NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch o_height NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch min NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch max NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch pps NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch mres NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch ct_id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_patch alpha_mask_id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ELEMENT t2_display EMPTY>\n')
        f.write('\t<!ATTLIST t2_display id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display layer_id NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display x NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display y NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display magnification NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display srcrect_x NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display srcrect_y NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display srcrect_width NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display srcrect_height NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display scroll_step NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display c_alphas NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display c_alphas_state NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_enabled NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_min_max_enabled NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_min NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_max NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_invert NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_clahe_enabled NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_clahe_block_size NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_clahe_histogram_bins NMTOKEN #REQUIRED>\n')
        f.write('\t<!ATTLIST t2_display filter_clahe_max_slope NMTOKEN #REQUIRED>\n')
        f.write('] >\n\n')

        f.write('<trakem2>\n')
        f.write('\t<project\n')
        f.write('\t\tid="0"\n')
        f.write('\t\ttitle="%s"\n' % xml_escape(proj_title, {'"': '&quot;'}))
        f.write('\t\tunuid="%s"\n' % unuid)
        f.write('\t\tmipmaps_folder="%s"\n' % xml_escape(mipmaps_rel, {'"': '&quot;'}))
        f.write('\t\tstorage_folder="./"\n')
        f.write('\t\tmipmaps_format="4"\n')
        f.write('\t\timage_resizing_mode="AreaDownsampling"\n')
        f.write('\t\tfirst_mipmap_level_saved="0"\n')
        f.write('\t>\n')
        f.write('\t</project>\n')

        f.write('\t<t2_layer_set\n')
        f.write('\t\toid="1"\n')
        f.write('\t\twidth="%.1f"\n' % float(layer_w))
        f.write('\t\theight="%.1f"\n' % float(layer_h))
        f.write('\t\ttransform="matrix(1.0,0.0,0.0,1.0,0.0,0.0)"\n')
        f.write('\t\ttitle="Top level"\n')
        f.write('\t\tlinks=""\n')
        f.write('\t\tlayer_width="%.1f"\n' % float(layer_w))
        f.write('\t\tlayer_height="%.1f"\n' % float(layer_h))
        f.write('\t\trot_x="0.0"\n')
        f.write('\t\trot_y="0.0"\n')
        f.write('\t\trot_z="0.0"\n')
        f.write('\t\tsnapshots_quality="true"\n')
        f.write('\t\tsnapshots_mode="Full"\n')
        f.write('\t\tcolor_cues="true"\n')
        f.write('\t\tarea_color_cues="true"\n')
        f.write('\t\tavoid_color_cue_colors="false"\n')
        f.write('\t\tn_layers_color_cue="0"\n')
        f.write('\t\tpaint_arrows="true"\n')
        f.write('\t\tpaint_tags="true"\n')
        f.write('\t\tpaint_edge_confidence_boxes="true"\n')
        f.write('\t\tprepaint="false"\n')
        f.write('\t\tpreload_ahead="1"\n')
        f.write('\t>\n')
        f.write('\t\t<t2_calibration\n')
        f.write('\t\t\tpixelWidth="1.0"\n')
        f.write('\t\t\tpixelHeight="1.0"\n')
        f.write('\t\t\tpixelDepth="1.0"\n')
        f.write('\t\t\txOrigin="0.0"\n')
        f.write('\t\t\tyOrigin="0.0"\n')
        f.write('\t\t\tzOrigin="0.0"\n')
        f.write('\t\t\tinfo=""\n')
        f.write('\t\t\tvalueUnit="Gray Value"\n')
        f.write('\t\t\ttimeUnit="sec"\n')
        f.write('\t\t\tunit="pixel"\n')
        f.write('\t\t/>\n')

        for idx, rec in enumerate(layer_records):
            layer_id = oid_counter
            oid_counter += 1
            if idx == 0:
                first_layer_id = layer_id

            f.write('\t\t<t2_layer oid="%d" thickness="1.0" z="%.1f" title="z_%06d">\n' % (
                layer_id, float(idx), rec["z_orig"]))

            for p in rec["patches"]:
                patch_id = oid_counter
                oid_counter += 1
                m00, m10, m01, m11, tx, ty = p["matrix"]
                tx_norm = tx - min_x
                ty_norm = ty - min_y
                mat_str = "matrix(%.6f,%.6f,%.6f,%.6f,%.3f,%.3f)" % (
                    m00, m10, m01, m11, tx_norm, ty_norm)
                fname = os.path.basename(p["path"])
                try:
                    abs_out = os.path.abspath(out_dir)
                    abs_img = os.path.abspath(p["path"])
                    if os.path.commonpath([abs_out, abs_img]) == abs_out:
                        patch_fp = os.path.relpath(abs_img, abs_out).replace("\\", "/")
                    else:
                        patch_fp = p["path"]
                except Exception:
                    patch_fp = p["path"]

                f.write(
                    '\t\t\t<t2_patch oid="%d" width="%.1f" height="%.1f" transform="%s" '
                    'title="%s" links="" type="%s" file_path="%s" style="fill-opacity:1.0;stroke:#ffff00;" '
                    'o_width="%d" o_height="%d" min="0.0" max="%s" mres="32" ct_id="0" alpha_mask_id="0" />\n' % (
                        patch_id, float(tile_w), float(tile_h), mat_str,
                        xml_escape(fname, {'"': '&quot;'}),
                        patch_type, xml_escape(patch_fp, {'"': '&quot;'}),
                        tile_w, tile_h, max_val
                    )
                )

            f.write('\t\t</t2_layer>\n')

        f.write('\t</t2_layer_set>\n')
        filter_flag = "true" if invert_lut else "false"
        f.write(
            '\t<t2_display id="%d" layer_id="%d" c_alphas="-1" c_alphas_state="-1" '
            'x="0" y="0" magnification="0.15" srcrect_x="0" srcrect_y="0" '
            'srcrect_width="%d" srcrect_height="%d" scroll_step="1" '
            'filter_enabled="%s" filter_min_max_enabled="false" filter_min="0" filter_max="255" '
            'filter_invert="%s" filter_clahe_enabled="false" filter_clahe_block_size="127" '
            'filter_clahe_histogram_bins="256" filter_clahe_max_slope="3.0" />\n' % (
                oid_counter, first_layer_id, layer_w, layer_h, filter_flag, filter_flag
            )
        )
        f.write('</trakem2>\n')


def _get_z_crop_cache_budget_bytes():
    """Returns a safe RAM budget for caching Pass-1 downsampled Z-crops (25% avail RAM, 1..16 GB)."""
    fallback = 1536 * 1024 * 1024
    try:
        if os.name == "nt":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                avail = int(stat.ullAvailPhys)
                return max(1024 * 1024 * 1024, min(16 * 1024 * 1024 * 1024, avail // 4))
        elif hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                total = int(pages) * int(page_size)
                return max(1024 * 1024 * 1024, min(16 * 1024 * 1024 * 1024, total // 4))
    except Exception:
        pass
    return fallback


# 
# (6) Main Entrypoint
# 
def run_pipeline(
    target_dir,
    project_name,
    rows,
    cols,
    mode="auto",
    overlap_pct=10.0,
    fiji_exe=None,
    open_fiji=True,
    output_dir=None,
    progress_callback=None,
):
    def _emit(stage, progress_frac, elapsed_s, eta_s, message):
        if progress_callback is not None:
            try:
                progress_callback({
                    "stage": stage,
                    "progress": max(0.0, min(1.0, float(progress_frac))),
                    "elapsed": elapsed_s,
                    "eta": eta_s,
                    "message": message,
                })
            except Exception:
                pass

    t_start = time.time()
    target_dir = target_dir.replace("\\", "/")
    out_dir = output_dir.replace("\\", "/") if output_dir else target_dir
    if not os.path.exists(out_dir):
        os.makedirs(out_dir)
    xml_path = os.path.join(out_dir, project_name + ".xml").replace("\\", "/")

    devices, backend_desc = detect_compute_devices()
    print("=================================================================", flush=True)
    print("BioEM PyTorch Aligner -> Native TrakEM2 XML", flush=True)
    print("Compute Backend: " + backend_desc, flush=True)
    print("Project: %s | Grid: %dx%d | Source: %s" % (project_name, rows, cols, target_dir), flush=True)
    print("=================================================================", flush=True)
    _emit("init", 0.02, 0.0, None, "Initializing %s..." % backend_desc)

    tile_files = []
    for root, _, dir_files in os.walk(target_dir):
        for fname in sorted(dir_files):
            if fname.lower().endswith((".tif", ".tiff")):
                tile_files.append(os.path.join(root, fname).replace("\\", "/"))
    if not tile_files:
        raise RuntimeError("No .tif files found in " + target_dir)

    tiles_by_z = {}
    first_path = None
    for full_p in tile_files:
        m = TILE_PATTERN.search(os.path.basename(full_p))
        if m:
            r, c, z = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if first_path is None:
                first_path = full_p
            tiles_by_z.setdefault(z, {})[(r, c)] = full_p

    if not tiles_by_z:
        if mode == "z-stack" and (rows * cols) <= 1:
            def _nat_key(p):
                return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", os.path.basename(p))]
            for z_idx, full_p in enumerate(sorted(tile_files, key=_nat_key), start=1):
                if first_path is None:
                    first_path = full_p
                tiles_by_z[z_idx] = {(1, 1): full_p}
        else:
            raise RuntimeError("No files matched Tile_XXX-XXX-XXXXXX pattern.")

    with tifffile.TiffFile(first_path) as tf:
        page = tf.pages[0]
        tile_h, tile_w = page.shape[:2]
        is_16bit = (page.dtype == np.uint16)
        fei_meta = tf.fei_metadata
        photometric = getattr(page, "photometric", None)

    invert_lut, lut_reason = detect_lut_inversion_from_fei(first_path, fei_meta=fei_meta, photometric=photometric)

    sorted_zs = sorted(tiles_by_z.keys())
    total_z = len(sorted_zs)
    is_spatial_mosaic = (rows * cols) > 1 or any(len(v) > 1 for v in tiles_by_z.values())
    overlap_frac = overlap_pct / 100.0

    print("Tiles: %d across %d Z-sections | Tile size: %dx%d (%s)" % (
        sum(len(v) for v in tiles_by_z.values()), total_z,
        tile_w, tile_h, "16-bit" if is_16bit else "8-bit"), flush=True)
    print("[LUT] " + lut_reason, flush=True)

    # Progress weights across passes (Pass 1 = 0..0.55, Pass 2 = 0.55..0.95, Pass 3 = 0.95..1.0)
    p1_span = 0.55 if (is_spatial_mosaic and total_z > 1) else (0.95 if is_spatial_mosaic else 0.0)
    p2_span = 0.95 - p1_span if total_z > 1 else 0.0

    io_workers = min(12, max(4, (os.cpu_count() or 4)))
    n_devs = len(devices)
    compute_workers = (n_devs * 2) if devices[0].type == "cuda" else 4

    ds_z = 4 if max(tile_w, tile_h) >= 2048 else (2 if max(tile_w, tile_h) >= 512 else 1)
    margin_x = int(tile_w * 0.125)
    margin_y = int(tile_h * 0.125)
    z_crop_cache = {}
    z_crop_cache_bytes = 0
    z_crop_budget_bytes = _get_z_crop_cache_budget_bytes()
    cache_lock = threading.Lock()
    progress_lock = threading.Lock()

    def _load_layer_imgs(layer_tiles, pool):
        coords = sorted(layer_tiles.keys())
        return dict(pool.map(lambda rc: (rc, tifffile.imread(layer_tiles[rc])), coords))

    def _load_layer_z_crops(layer_tiles, pool):
        coords = sorted(layer_tiles.keys())
        return dict(pool.map(lambda rc: (rc, _read_z_crop(layer_tiles[rc], tile_w, tile_h, ds_z)), coords))

    def _cache_layer_z_crops(z_key, imgs_dict):
        nonlocal z_crop_cache_bytes
        if total_z <= 1:
            return
        with cache_lock:
            if z_crop_cache_bytes >= z_crop_budget_bytes:
                return
        layer_crops = {}
        layer_bytes = 0
        for rc, img in imgs_dict.items():
            crop = np.ascontiguousarray(img[margin_y:tile_h - margin_y:ds_z, margin_x:tile_w - margin_x:ds_z])
            layer_crops[rc] = crop
            layer_bytes += crop.nbytes
        with cache_lock:
            if z_crop_cache_bytes < z_crop_budget_bytes:
                z_crop_cache[z_key] = layer_crops
                z_crop_cache_bytes += layer_bytes

    pos_2d_by_z = {}
    cumulative_rigid = {sorted_zs[0]: (0.0, 0.0, 0.0)}

    with ThreadPoolExecutor(max_workers=io_workers) as io_pool, \
         ThreadPoolExecutor(max_workers=compute_workers) as compute_pool:

        # 
        # PASS 1: 2D Intra-Section Montaging (Multi-GPU Parallel Z-Sections + Double-Buffered I/O)
        # 
        if is_spatial_mosaic:
            t1 = time.time()
            probe_z = sorted_zs[total_z // 2]
            ov_x, ov_y = estimate_grid_overlap(
                tiles_by_z[probe_z], tile_w, tile_h, overlap_frac, devices, io_pool=io_pool
            )
            print("\n[Pass 1/3] Detected overlap: X=%.2f%%, Y=%.2f%%" % (ov_x * 100.0, ov_y * 100.0), flush=True)
            print("[Pass 1/3] 2D Intra-Section Montaging (%d sections)..." % total_z, flush=True)
            _emit("pass1", 0.02, 0.0, None, "[Pass 1/3] Starting 2D Montaging (ov X=%.1f%%, Y=%.1f%%)..." % (ov_x * 100.0, ov_y * 100.0))

            if n_devs > 1 and total_z > 1:
                # Multi-GPU path (e.g. 2x RTX A4000): run 1 independent Z-section per GPU concurrently
                next_idx = [0]
                done_count = [0]
                idx_lock = threading.Lock()

                def _pass1_gpu_worker(dev):
                    stream_ctx = torch.cuda.stream(torch.cuda.Stream(device=dev)) if dev.type == "cuda" else contextlib.nullcontext()
                    with stream_ctx:
                        while True:
                            with idx_lock:
                                if next_idx[0] >= total_z:
                                    break
                                my_idx = next_idx[0]
                                next_idx[0] += 1
                            z = sorted_zs[my_idx]
                            curr_imgs = _load_layer_imgs(tiles_by_z[z], io_pool)
                            layer_pos = solve_2d_layer(
                                tiles_by_z[z], tile_w, tile_h, (ov_x, ov_y), [dev],
                                preloaded_imgs=curr_imgs, io_pool=io_pool
                            )
                            _cache_layer_z_crops(z, curr_imgs)
                            del curr_imgs
                            with progress_lock:
                                pos_2d_by_z[z] = layer_pos
                                done_count[0] += 1
                                done = done_count[0]
                                elapsed = time.time() - t1
                                eta = (elapsed / done) * (total_z - done)
                                pct = (100.0 * done) / total_z
                                msg = "[Pass 1/3] 2D Montage %d/%d (%.1f%%) | Elapsed: %s | Remaining: %s" % (
                                    done, total_z, pct, format_eta(elapsed), format_eta(eta)
                                )
                                print("  " + msg, flush=True)
                                _emit("pass1", p1_span * (float(done) / total_z), elapsed, eta, msg)

                with ThreadPoolExecutor(max_workers=n_devs) as gpu_pool:
                    list(gpu_pool.map(_pass1_gpu_worker, devices))
            else:
                prefetch_pool = ThreadPoolExecutor(max_workers=1)
                try:
                    next_future = prefetch_pool.submit(_load_layer_imgs, tiles_by_z[sorted_zs[0]], io_pool)
                    for idx, z in enumerate(sorted_zs):
                        curr_imgs = next_future.result()
                        if idx + 1 < total_z:
                            next_future = prefetch_pool.submit(_load_layer_imgs, tiles_by_z[sorted_zs[idx + 1]], io_pool)
                        else:
                            next_future = None

                        pos_2d_by_z[z] = solve_2d_layer(
                            tiles_by_z[z], tile_w, tile_h, (ov_x, ov_y), devices,
                            preloaded_imgs=curr_imgs, io_pool=io_pool, compute_pool=compute_pool
                        )
                        _cache_layer_z_crops(z, curr_imgs)
                        del curr_imgs

                        done = idx + 1
                        elapsed = time.time() - t1
                        eta = (elapsed / done) * (total_z - done)
                        pct = (100.0 * done) / total_z
                        msg = "[Pass 1/3] 2D Montage %d/%d (%.1f%%) | Elapsed: %s | Remaining: %s" % (
                            done, total_z, pct, format_eta(elapsed), format_eta(eta)
                        )
                        print("  " + msg, flush=True)
                        _emit("pass1", p1_span * (float(done) / total_z), elapsed, eta, msg)
                finally:
                    prefetch_pool.shutdown(wait=True)
            print("[Pass 1/3] Completed in %s." % format_eta(time.time() - t1), flush=True)
        else:
            print("\n[Pass 1/3] Skipped (single tile per Z-section).", flush=True)
            for z in sorted_zs:
                pos_2d_by_z[z] = {rc: (0.0, 0.0) for rc in tiles_by_z[z]}

        # 
        # PASS 2: Layer-as-Rigid-Unit Z-Alignment (Multi-GPU Split + Batched FFT Reuse + Prefetch)
        # 
        if total_z > 1:
            t2 = time.time()
            total_trans = total_z - 1
            print("\n[Pass 2/3] Layer-as-Rigid-Unit Z-Alignment (%d transitions)..." % total_trans, flush=True)
            _emit("pass2", p1_span, 0.0, None, "[Pass 2/3] Starting Z-Alignment (%d transitions)..." % total_trans)

            pairwise_results = [None] * total_z  # index i holds (d_theta, d_tx, d_ty, n_inliers) for z[i-1] -> z[i]

            if n_devs > 1 and total_trans >= 2:
                # Partition transitions into contiguous chunks (1 per GPU) so each GPU reuses prev_ffts cleanly
                chunk_ranges = []
                base_sz, rem = divmod(total_trans, n_devs)
                cur = 1
                for d_i in range(n_devs):
                    sz = base_sz + (1 if d_i < rem else 0)
                    if sz > 0:
                        chunk_ranges.append((devices[d_i], cur, cur + sz))
                        cur += sz

                done_trans = [0]

                def _pass2_gpu_worker(job):
                    dev, start_i, end_i = job
                    stream_ctx = torch.cuda.stream(torch.cuda.Stream(device=dev)) if dev.type == "cuda" else contextlib.nullcontext()
                    with stream_ctx:
                        z_init = sorted_zs[start_i - 1]
                        prev_crops = z_crop_cache.get(z_init)
                        if prev_crops is None:
                            prev_crops = _load_layer_z_crops(tiles_by_z[z_init], io_pool)
                        prev_ffts = None
                        for i in range(start_i, end_i):
                            z_prev = sorted_zs[i - 1]
                            z_curr = sorted_zs[i]
                            curr_crops = z_crop_cache.get(z_curr)
                            if curr_crops is None:
                                curr_crops = _load_layer_z_crops(tiles_by_z[z_curr], io_pool)

                            res, prev_ffts = align_z_pair_rigid(
                                tiles_by_z[z_prev], pos_2d_by_z[z_prev],
                                tiles_by_z[z_curr], pos_2d_by_z[z_curr],
                                tile_w, tile_h, [dev],
                                ref_crops=prev_crops if prev_ffts is None else None,
                                mov_crops=curr_crops,
                                ref_ffts=prev_ffts,
                                return_mov_ffts=True,
                                io_pool=io_pool,
                            )
                            prev_crops = curr_crops
                            pairwise_results[i] = res

                            with progress_lock:
                                done_trans[0] += 1
                                d_cnt = done_trans[0]
                                elapsed = time.time() - t2
                                eta = (elapsed / d_cnt) * (total_trans - d_cnt)
                                pct = (100.0 * d_cnt) / total_trans
                                msg = "[Pass 2/3] Z-Align %d/%d (%.1f%%, inliers=%d) | Elapsed: %s | Remaining: %s" % (
                                    d_cnt, total_trans, pct, res[3], format_eta(elapsed), format_eta(eta)
                                )
                                print("  " + msg, flush=True)
                                _emit("pass2", p1_span + p2_span * (float(d_cnt) / total_trans), elapsed, eta, msg)

                with ThreadPoolExecutor(max_workers=len(chunk_ranges)) as gpu_pool:
                    list(gpu_pool.map(_pass2_gpu_worker, chunk_ranges))
                z_crop_cache.clear()
            else:
                prefetch_pool = ThreadPoolExecutor(max_workers=1)
                try:
                    z0 = sorted_zs[0]
                    ref_crops_0 = z_crop_cache.pop(z0, None)
                    if ref_crops_0 is None:
                        ref_crops_0 = _load_layer_z_crops(tiles_by_z[z0], io_pool)

                    def _get_or_load_z(z_key):
                        cached = z_crop_cache.pop(z_key, None)
                        if cached is not None:
                            return cached
                        return _load_layer_z_crops(tiles_by_z[z_key], io_pool)

                    next_z_future = prefetch_pool.submit(_get_or_load_z, sorted_zs[1])
                    prev_ffts = None
                    prev_crops = ref_crops_0

                    for i in range(1, total_z):
                        z_prev = sorted_zs[i - 1]
                        z_curr = sorted_zs[i]

                        curr_crops = next_z_future.result()
                        if i + 1 < total_z:
                            next_z_future = prefetch_pool.submit(_get_or_load_z, sorted_zs[i + 1])
                        else:
                            next_z_future = None

                        res, prev_ffts = align_z_pair_rigid(
                            tiles_by_z[z_prev], pos_2d_by_z[z_prev],
                            tiles_by_z[z_curr], pos_2d_by_z[z_curr],
                            tile_w, tile_h, devices,
                            ref_crops=prev_crops if prev_ffts is None else None,
                            mov_crops=curr_crops,
                            ref_ffts=prev_ffts,
                            return_mov_ffts=True,
                            io_pool=io_pool,
                        )
                        prev_crops = curr_crops
                        pairwise_results[i] = res

                        elapsed = time.time() - t2
                        eta = (elapsed / i) * (total_trans - i)
                        pct = (100.0 * i) / total_trans
                        msg = "[Pass 2/3] Z-Align %d/%d (%.1f%%, inliers=%d) | Elapsed: %s | Remaining: %s" % (
                            i, total_trans, pct, res[3], format_eta(elapsed), format_eta(eta)
                        )
                        print("  " + msg, flush=True)
                        _emit("pass2", p1_span + p2_span * (float(i) / total_trans), elapsed, eta, msg)
                finally:
                    prefetch_pool.shutdown(wait=True)

            # Accumulate pairwise rigid transforms in exact Z order
            for i in range(1, total_z):
                z_prev = sorted_zs[i - 1]
                z_curr = sorted_zs[i]
                d_theta, d_tx, d_ty, _ = pairwise_results[i]
                prev_th, prev_tx, prev_ty = cumulative_rigid[z_prev]
                c_p, s_p = math.cos(prev_th), math.sin(prev_th)
                cum_th = prev_th + d_theta
                cum_tx = c_p * d_tx - s_p * d_ty + prev_tx
                cum_ty = s_p * d_tx + c_p * d_ty + prev_ty
                cumulative_rigid[z_curr] = (cum_th, cum_tx, cum_ty)

            print("[Pass 2/3] Completed in %s." % format_eta(time.time() - t2), flush=True)
        else:
            print("\n[Pass 2/3] Skipped (single Z-section).", flush=True)

    # 
    # PASS 3: Export Native TrakEM2 XML Project
    # 
    t3 = time.time()
    print("\n[Pass 3/3] Writing Native TrakEM2 Project XML...", flush=True)
    _emit("pass3", 0.97, time.time() - t_start, 0.0, "[Pass 3/3] Writing TrakEM2 XML project...")
    layer_records = []
    for z in sorted_zs:
        th, stx, sty = cumulative_rigid[z]
        cos_t, sin_t = math.cos(th), math.sin(th)
        patches = []
        for rc, (px, py) in sorted(pos_2d_by_z[z].items()):
            w_tx = cos_t * px - sin_t * py + stx
            w_ty = sin_t * px + cos_t * py + sty
            patches.append({
                "path": tiles_by_z[z][rc],
                "matrix": (cos_t, sin_t, -sin_t, cos_t, w_tx, w_ty)
            })
        layer_records.append({"z_orig": z, "patches": patches})

    write_trakem2_xml(xml_path, layer_records, tile_w, tile_h, is_16bit, invert_lut=invert_lut)
    print("[Pass 3/3] TrakEM2 XML written in %s." % format_eta(time.time() - t3), flush=True)

    total_time = time.time() - t_start
    print("\n=================================================================", flush=True)
    print("--- BioEM PyTorch Pipeline Completed in %s ---" % format_eta(total_time), flush=True)
    print("TrakEM2 Project Ready: " + xml_path, flush=True)
    print("=================================================================", flush=True)
    _emit("done", 1.0, total_time, 0.0, "Alignment complete in %s. Opening Fiji..." % format_eta(total_time))

    if open_fiji:
        resolved_fiji = find_fiji_executable(fiji_exe)
        launch_trakem2_in_fiji(resolved_fiji, xml_path)

    return xml_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BioEM Cross-Platform PyTorch Aligner")
    parser.add_argument("arg_string", nargs="?", help="Pipe-separated string: targetPath|projectName|rows|cols|mode")
    parser.add_argument("--fiji-exe", default=None, help="Path to Java 8 Fiji executable")
    parser.add_argument("--overlap", type=float, default=10.0, help="Nominal tile overlap percentage")
    parser.add_argument("--output-dir", default=None, help="Output directory for TrakEM2 XML project")
    parser.add_argument("--no-open", action="store_true", help="Do not launch Fiji automatically on completion")
    parser.add_argument("--progress-json", action="store_true", help="Emit __BIOEM_PROGRESS__ JSON lines to stdout")
    args = parser.parse_args()

    if not args.arg_string:
        print("Usage: python bioem_torch_align.py \"/path/to/tiles|proj_name|4|3|mosaic-z\"")
        sys.exit(1)

    def _cli_progress(info):
        if args.progress_json:
            print("__BIOEM_PROGRESS__:" + json.dumps(info), flush=True)

    parts = args.arg_string.split("|")
    out_xml = run_pipeline(
        target_dir=parts[0],
        project_name=parts[1],
        rows=int(parts[2]),
        cols=int(parts[3]),
        mode=parts[4] if len(parts) >= 5 else "auto",
        overlap_pct=args.overlap,
        fiji_exe=args.fiji_exe,
        open_fiji=not args.no_open,
        output_dir=args.output_dir,
        progress_callback=_cli_progress if args.progress_json else None,
    )
    if args.progress_json:
        print("__BIOEM_RESULT__:" + json.dumps({"xml_path": out_xml}), flush=True)