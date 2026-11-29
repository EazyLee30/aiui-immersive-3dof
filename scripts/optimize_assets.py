#!/usr/bin/env python3
"""Optimize AIUI image assets using hardware-verified native formats (JPEG + PNG-8 + lossless PNG).

Subcommands:
  opaque-jpeg   Flatten opaque/near-opaque PNGs (e.g. A=254 noise) to native JPEG (progressive SOF2 by default).
  alpha-png8    Zero hidden RGB under A=0 and quantize transparent sprites to indexed PNG-8 + tRNS.
  lossless-png  Zero hidden RGB under A=0 and crush PNGs losslessly with bit-exact visible RGBA.

Dependencies:
  Required: Pillow (python3 -m pip install Pillow)
  Optional: numpy (faster quantization), pyoxipng or oxipng CLI (smaller PNGs), cjpeg (libjpeg-turbo/mozjpeg).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import io
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from PIL import Image
except ImportError as exc:
    raise SystemExit(
        "Pillow is required for optimize_assets.py. Install it with: python3 -m pip install Pillow"
    ) from exc

try:
    import numpy as np
except ImportError:
    np = None

try:
    import oxipng as pyoxipng
except ImportError:
    pyoxipng = None


PNG_SIG = b"\x89PNG\r\n\x1a\n"
JPEG_SIG = b"\xff\xd8\xff"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def psnr_from_mse(mse: float) -> float:
    return 99.99 if mse <= 0.0 else round(10.0 * math.log10((255.0 * 255.0) / mse), 3)


def collect_inputs(input_path: Path, glob_pattern: str) -> list[tuple[Path, Path]]:
    src = input_path.resolve()
    if src.is_file():
        return [(src, Path(src.name))]
    if not src.is_dir():
        raise SystemExit(f"Input path does not exist: {input_path}")
    items = []
    for p in sorted(src.rglob(glob_pattern)):
        if p.is_symlink():
            raise SystemExit(f"Refusing symlink input: {p}")
        if p.is_file():
            items.append((p, p.relative_to(src)))
    if not items:
        raise SystemExit(f"No files matched '{glob_pattern}' under {input_path}")
    return items


def resolve_output_path(
    src_file: Path,
    rel_path: Path,
    input_is_file: bool,
    output_arg: Path | None,
    in_place: bool,
    new_suffix: str | None = None,
) -> Path:
    if in_place:
        return src_file.with_suffix(new_suffix) if new_suffix else src_file
    assert output_arg is not None
    out = output_arg.resolve()
    if input_is_file:
        if out.is_dir() or str(output_arg).endswith(("/", "\\")):
            name = src_file.with_suffix(new_suffix).name if new_suffix else src_file.name
            return out / name
        return out
    target = out / rel_path
    return target.with_suffix(new_suffix) if new_suffix else target


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.opt-tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def crush_png(raw_png: bytes, preserve_palette: bool = False, zopfli: bool = False) -> tuple[bytes, str]:
    if pyoxipng is not None:
        defl = pyoxipng.Deflaters.libdeflater(12)
        candidates = []
        if preserve_palette:
            candidates.append(
                pyoxipng.optimize_from_memory(
                    raw_png,
                    level=6,
                    palette_reduction=False,
                    color_type_reduction=False,
                    bit_depth_reduction=True,
                    strip=pyoxipng.StripChunks.safe(),
                    deflate=defl,
                )
            )
        candidates.append(
            pyoxipng.optimize_from_memory(
                raw_png,
                level=6,
                strip=pyoxipng.StripChunks.safe(),
                deflate=defl,
            )
        )
        best = min(candidates, key=len)
        if zopfli:
            zop = pyoxipng.optimize_from_memory(
                best,
                level=0,
                palette_reduction=False,
                color_type_reduction=False,
                bit_depth_reduction=False,
                strip=pyoxipng.StripChunks.none(),
                deflate=pyoxipng.Deflaters.zopfli(10),
            )
            if len(zop) < len(best):
                best = zop
        return (best if len(best) < len(raw_png) else raw_png), ("pyoxipng+zopfli" if zopfli else "pyoxipng")

    oxipng_bin = shutil.which("oxipng")
    if oxipng_bin:
        with tempfile.TemporaryDirectory(prefix="aiui-oxipng-") as td:
            p = Path(td) / "img.png"
            p.write_bytes(raw_png)
            cmd = [oxipng_bin, "-o", "4", "--strip", "safe", "--quiet"]
            if preserve_palette:
                cmd.append("--no-reductions")
            if zopfli:
                cmd.extend(["-Z", "-i", "10"])
            cmd.append(str(p))
            subprocess.run(cmd, check=True)
            out = p.read_bytes()
            return (out if len(out) < len(raw_png) else raw_png), "oxipng-cli"

    # Pillow optimize=True fallback
    im = Image.open(io.BytesIO(raw_png))
    buf = io.BytesIO()
    save_kwargs = {"format": "PNG", "optimize": True}
    if "transparency" in im.info:
        save_kwargs["transparency"] = im.info["transparency"]
    im.save(buf, **save_kwargs)
    out = buf.getvalue()
    return (out if len(out) < len(raw_png) else raw_png), "pillow"


def encode_jpeg_bytes(rgb_im: Image.Image, quality: int, baseline: bool, subsampling: str) -> tuple[bytes, str]:
    cjpeg_bin = shutil.which("cjpeg")
    if cjpeg_bin:
        ppm = io.BytesIO()
        rgb_im.save(ppm, format="PPM")
        cmd = [cjpeg_bin, "-quality", str(quality), "-optimize", "-sample", subsampling]
        if not baseline:
            cmd.append("-progressive")
        proc = subprocess.run(cmd, input=ppm.getvalue(), capture_output=True, check=True)
        return proc.stdout, "cjpeg"

    buf = io.BytesIO()
    rgb_im.save(
        buf,
        format="JPEG",
        quality=quality,
        optimize=True,
        progressive=not baseline,
        subsampling=2 if subsampling == "2x2" else 0,
    )
    return buf.getvalue(), "pillow"


def rgba_metrics(orig_im: Image.Image, dec_im: Image.Image) -> dict:
    w, h = orig_im.size
    if np is not None:
        a = np.array(orig_im.convert("RGBA"), dtype=np.int16)
        b = np.array(dec_im.convert("RGBA"), dtype=np.int16)
        alpha_diff_mask = a[:, :, 3] != b[:, :, 3]
        alpha_diff_px = int(np.sum(alpha_diff_mask))
        alpha_mse = float(np.mean((a[:, :, 3] - b[:, :, 3]) ** 2))
        vis = a[:, :, 3] > 0
        op = a[:, :, 3] == 255
        all_g_mse = float(np.mean((a[:, :, 1] - b[:, :, 1]) ** 2))
        all_rgb_mse = float(np.mean((a[:, :, :3] - b[:, :, :3]) ** 2))
        vis_g_mse = float(np.mean((a[vis, 1] - b[vis, 1]) ** 2)) if np.any(vis) else 0.0
        vis_rgb_mse = float(np.mean((a[vis, :3] - b[vis, :3]) ** 2)) if np.any(vis) else 0.0
        op_g_mse = float(np.mean((a[op, 1] - b[op, 1]) ** 2)) if np.any(op) else 0.0
        max_g_err = int(np.max(np.abs(a[:, :, 1] - b[:, :, 1])))
        max_op_g_err = int(np.max(np.abs(a[op, 1] - b[op, 1]))) if np.any(op) else 0
        vis_exact = bool(alpha_diff_px == 0 and (not np.any(vis) or np.array_equal(a[vis], b[vis])))
        return {
            "width": w,
            "height": h,
            "gPsnrDb": psnr_from_mse(all_g_mse),
            "rgbPsnrDb": psnr_from_mse(all_rgb_mse),
            "visibleGPsnrDb": psnr_from_mse(vis_g_mse),
            "visibleRgbPsnrDb": psnr_from_mse(vis_rgb_mse),
            "opaqueGPsnrDb": psnr_from_mse(op_g_mse),
            "alphaPsnrDb": psnr_from_mse(alpha_mse),
            "alphaDiffPixels": alpha_diff_px,
            "maxGErr": max_g_err,
            "maxOpaqueGErr": max_op_g_err,
            "visibleRgbaExact": vis_exact,
        }

    # Pure-Python fallback (no numpy required)
    ba = orig_im.convert("RGBA").tobytes()
    bb = dec_im.convert("RGBA").tobytes()
    n = w * h
    alpha_diff_px = 0
    se_a = se_all_g = se_all_rgb = se_vis_g = se_vis_rgb = se_op_g = 0
    vis_cnt = op_cnt = 0
    max_g_err = max_op_g_err = 0
    vis_exact = True
    for i in range(0, len(ba), 4):
        ra, ga, bba, aa = ba[i], ba[i + 1], ba[i + 2], ba[i + 3]
        rb, gb, bbb, ab = bb[i], bb[i + 1], bb[i + 2], bb[i + 3]
        da = aa - ab
        if da:
            alpha_diff_px += 1
            se_a += da * da
            vis_exact = False
        dr, dg, db = ra - rb, ga - gb, bba - bbb
        dg_abs = abs(dg)
        if dg_abs > max_g_err:
            max_g_err = dg_abs
        se_all_g += dg * dg
        se_all_rgb += dr * dr + dg * dg + db * db
        if aa > 0:
            vis_cnt += 1
            se_vis_g += dg * dg
            se_vis_rgb += dr * dr + dg * dg + db * db
            if dr or dg or db:
                vis_exact = False
        if aa == 255:
            op_cnt += 1
            se_op_g += dg * dg
            if dg_abs > max_op_g_err:
                max_op_g_err = dg_abs
    return {
        "width": w,
        "height": h,
        "gPsnrDb": psnr_from_mse(se_all_g / max(1, n)),
        "rgbPsnrDb": psnr_from_mse(se_all_rgb / max(1, n * 3)),
        "visibleGPsnrDb": psnr_from_mse(se_vis_g / max(1, vis_cnt)) if vis_cnt else 99.99,
        "visibleRgbPsnrDb": psnr_from_mse(se_vis_rgb / max(1, vis_cnt * 3)) if vis_cnt else 99.99,
        "opaqueGPsnrDb": psnr_from_mse(se_op_g / max(1, op_cnt)) if op_cnt else 99.99,
        "alphaPsnrDb": psnr_from_mse(se_a / max(1, n)),
        "alphaDiffPixels": alpha_diff_px,
        "maxGErr": max_g_err,
        "maxOpaqueGErr": max_op_g_err,
        "visibleRgbaExact": vis_exact,
    }


def _lloyd_1d_hist(hist: list[float], k_slots: int, floor_ratio: float) -> list[int]:
    nz = [v for v, c in enumerate(hist) if c > 0]
    if len(nz) <= k_slots:
        return nz
    mean_nz = sum(hist[v] for v in nz) / len(nz)
    w_hist = hist[:]
    for v in range(nz[0], nz[-1] + 1):
        w_hist[v] += floor_ratio * mean_nz
    total = sum(w_hist)
    cdf = []
    acc = 0.0
    for c in w_hist:
        acc += c
        cdf.append(acc / total)
    centers = []
    for k in range(k_slots):
        target = k / max(1, k_slots - 1)
        pos = 0
        while pos < 255 and cdf[pos] < target:
            pos += 1
        centers.append(float(pos))
    centers[0] = float(nz[0])
    centers[-1] = float(nz[-1])
    for _ in range(30):
        sums = [0.0] * k_slots
        wts = [0.0] * k_slots
        for v in range(256):
            w = w_hist[v]
            if w <= 0.0:
                continue
            best_k = min(range(k_slots), key=lambda k: abs(v - centers[k]))
            sums[best_k] += v * w
            wts[best_k] += w
        new_c = [sums[k] / wts[k] if wts[k] > 0.0 else centers[k] for k in range(k_slots)]
        new_c[0] = float(nz[0])
        new_c[-1] = float(nz[-1])
        if max(abs(a - b) for a, b in zip(new_c, centers)) < 1e-4:
            centers = new_c
            break
        centers = new_c
    return sorted({max(0, min(255, int(round(c)))) for c in centers})


def _learn_green_tint_lut(rgba_im: Image.Image) -> tuple[list[int], list[int]]:
    """Measure per-G mean R and B on visible pixels so any monochrome-green tint is preserved."""
    r_sum = [0.0] * 256
    b_sum = [0.0] * 256
    cnt = [0] * 256
    if np is not None:
        arr = np.array(rgba_im)
        vis = arr[:, :, 3] > 0
        g = arr[vis, 1].astype(np.int32)
        r = arr[vis, 0].astype(np.float64)
        b = arr[vis, 2].astype(np.float64)
        c = np.bincount(g, minlength=256)
        rs = np.bincount(g, weights=r, minlength=256)
        bs = np.bincount(g, weights=b, minlength=256)
        for v in range(256):
            cnt[v] = int(c[v])
            r_sum[v] = float(rs[v])
            b_sum[v] = float(bs[v])
    else:
        raw = rgba_im.tobytes()
        for i in range(0, len(raw), 4):
            if raw[i + 3] > 0:
                g = raw[i + 1]
                r_sum[g] += raw[i]
                b_sum[g] += raw[i + 2]
                cnt[g] += 1

    # Estimate global linear ratio as fallback for unobserved G bins
    tot_g = sum(v * cnt[v] for v in range(1, 256))
    r_ratio = (sum(r_sum[1:]) / tot_g) if tot_g else 0.25
    b_ratio = (sum(b_sum[1:]) / tot_g) if tot_g else 0.37
    r_lut = [
        int(round(r_sum[v] / cnt[v])) if cnt[v] > 0 else max(0, min(255, int(round(v * r_ratio))))
        for v in range(256)
    ]
    b_lut = [
        int(round(b_sum[v] / cnt[v])) if cnt[v] > 0 else max(0, min(255, int(round(v * b_ratio))))
        for v in range(256)
    ]
    return r_lut, b_lut


def encode_monochrome_green_png8(
    orig_im: Image.Image,
    max_colors: int,
    opaque_slots: int,
    alpha_weight: float,
    zopfli: bool,
) -> tuple[bytes, int, str]:
    rgba = orig_im.convert("RGBA")
    w, h = rgba.size
    r_lut, b_lut = _learn_green_tint_lut(rgba)

    if np is not None:
        arr = np.array(rgba)
        arr[arr[:, :, 3] == 0] = 0
        g_chan = arr[:, :, 1]
        a_chan = arr[:, :, 3]
        has_trans = bool(np.any(a_chan == 0))
        op_mask = a_chan == 255
        semi_mask = (a_chan > 0) & (a_chan < 255)
        op_hist = np.bincount(g_chan[op_mask], minlength=256).astype(float).tolist() if np.any(op_mask) else [0.0] * 256
        semi_by_a: dict[int, list[float]] = {}
        if np.any(semi_mask):
            sg = g_chan[semi_mask]
            sa = a_chan[semi_mask]
            for av in np.unique(sa):
                semi_by_a[int(av)] = np.bincount(sg[sa == av], minlength=256).astype(float).tolist()
    else:
        raw = bytearray(rgba.tobytes())
        has_trans = False
        op_hist = [0.0] * 256
        semi_by_a = defaultdict(lambda: [0.0] * 256)
        for i in range(0, len(raw), 4):
            a = raw[i + 3]
            if a == 0:
                raw[i] = raw[i + 1] = raw[i + 2] = 0
                has_trans = True
            elif a == 255:
                op_hist[raw[i + 1]] += 1.0
            else:
                semi_by_a[a][raw[i + 1]] += 1.0
        semi_by_a = dict(semi_by_a)

    avail = max_colors - (1 if has_trans else 0)
    uniq_op_count = sum(1 for c in op_hist if c > 0)
    n_op = min(uniq_op_count, opaque_slots, avail)
    n_semi = max(0, avail - n_op)
    op_gs = _lloyd_1d_hist(op_hist, n_op, floor_ratio=0.15) if n_op > 0 else []

    semi_pairs: list[tuple[int, int]] = []
    exact_alpha_possible = bool(semi_by_a) and len(semi_by_a) <= n_semi
    if exact_alpha_possible:
        uniq_sa = sorted(semi_by_a.keys())
        alloc = {av: 1 for av in uniq_sa}
        rem = n_semi - len(uniq_sa)
        if rem > 0:
            weights = {}
            for av in uniq_sa:
                h_a = semi_by_a[av]
                ug = sum(1 for c in h_a if c > 0)
                cnt_a = sum(h_a)
                weights[av] = math.sqrt(ug * cnt_a)
            w_tot = sum(weights.values()) or 1.0
            frac = {}
            used = 0
            for av in uniq_sa:
                exact_share = (weights[av] / w_tot) * rem
                add = int(math.floor(exact_share))
                alloc[av] += add
                used += add
                frac[av] = exact_share - add
            for av in sorted(uniq_sa, key=lambda k: -frac[k])[: rem - used]:
                alloc[av] += 1
        for av in uniq_sa:
            chosen = _lloyd_1d_hist(semi_by_a[av], alloc[av], floor_ratio=0.10)
            for gg in chosen:
                semi_pairs.append((gg, av))
    elif semi_by_a and n_semi > 0:
        # Fallback when an image has more unique semi-transparent alpha values than remaining palette slots:
        # quantize semi-transparent (G, A) pairs cleanly with deterministic farthest-point + Lloyd iterations.
        pts = []
        wts = []
        for av, h_a in sorted(semi_by_a.items()):
            for gg, cnt in enumerate(h_a):
                if cnt > 0:
                    pts.append((float(gg), float(av) * alpha_weight))
                    wts.append(float(cnt))
        if len(pts) <= n_semi:
            semi_pairs = sorted((int(round(p[0])), int(round(p[1] / alpha_weight))) for p in pts)
        else:
            c_idx = [max(range(len(pts)), key=lambda i: wts[i])]
            dist2 = [(pts[i][0] - pts[c_idx[0]][0]) ** 2 + (pts[i][1] - pts[c_idx[0]][1]) ** 2 for i in range(len(pts))]
            for _ in range(1, n_semi):
                nxt = max(range(len(pts)), key=lambda i: dist2[i] * math.sqrt(wts[i]))
                c_idx.append(nxt)
                px, py = pts[nxt]
                for i, (x, y) in enumerate(pts):
                    d = (x - px) ** 2 + (y - py) ** 2
                    if d < dist2[i]:
                        dist2[i] = d
            centers = [list(pts[i]) for i in c_idx]
            for _ in range(12):
                sx = [0.0] * n_semi
                sy = [0.0] * n_semi
                sw = [0.0] * n_semi
                for (x, y), w_pt in zip(pts, wts):
                    best_k = min(range(n_semi), key=lambda k: (x - centers[k][0]) ** 2 + (y - centers[k][1]) ** 2)
                    sx[best_k] += x * w_pt
                    sy[best_k] += y * w_pt
                    sw[best_k] += w_pt
                new_c = [[sx[k] / sw[k], sy[k] / sw[k]] if sw[k] > 0 else centers[k] for k in range(n_semi)]
                if max(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(new_c, centers)) < 0.2:
                    centers = new_c
                    break
                centers = new_c
            seen = {
                (max(0, min(255, int(round(cx)))), max(1, min(254, int(round(cy / alpha_weight)))))
                for cx, cy in centers
            }
            semi_pairs = sorted(seen, key=lambda t: (t[1], t[0]))

    # Order palette: A=0 first, then semi-transparent grouped by (A, G), then opaque sorted by G.
    # Keeps tRNS compact and preserves monotonic luminance order for PNG row filters.
    palette_rgba: list[tuple[int, int, int, int]] = []
    if has_trans:
        palette_rgba.append((0, 0, 0, 0))
    semi_start = len(palette_rgba)
    for gg, aa in semi_pairs:
        palette_rgba.append((r_lut[gg], gg, b_lut[gg], aa))
    op_start = len(palette_rgba)
    for gg in op_gs:
        palette_rgba.append((r_lut[gg], gg, b_lut[gg], 255))

    # Build lookup tables and map every pixel
    op_entries = [(p[1], idx) for idx, p in enumerate(palette_rgba[op_start:], start=op_start)]
    lut_op = [min(op_entries, key=lambda e: abs(e[0] - v))[1] for v in range(256)] if op_entries else [0] * 256

    by_alpha: dict[int, list[int]] = {}
    if exact_alpha_possible:
        grouped: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for idx, p in enumerate(palette_rgba[semi_start:op_start], start=semi_start):
            grouped[p[3]].append((p[1], idx))
        for av, ents in grouped.items():
            by_alpha[av] = [min(ents, key=lambda e: abs(e[0] - v))[1] for v in range(256)]

    if np is not None:
        idx_img = np.zeros((h, w), dtype=np.uint8)
        lut_op_arr = np.array(lut_op, dtype=np.uint8)
        if np.any(op_mask):
            idx_img[op_mask] = lut_op_arr[g_chan[op_mask]]
        if exact_alpha_possible:
            for av, lut_a in by_alpha.items():
                m = a_chan == av
                idx_img[m] = np.array(lut_a, dtype=np.uint8)[g_chan[m]]
        elif np.any(semi_mask):
            all_g = np.array([p[1] for p in palette_rgba], dtype=np.float32)
            all_a = np.array([p[3] for p in palette_rgba], dtype=np.float32)
            sg = g_chan[semi_mask].astype(np.float32)
            sa = a_chan[semi_mask].astype(np.float32)
            dg = sg[:, None] - all_g[None, :]
            da = (sa[:, None] - all_a[None, :]) * alpha_weight
            idx_img[semi_mask] = np.argmin(dg * dg + da * da, axis=1).astype(np.uint8)
        pil_p = Image.fromarray(idx_img)
    else:
        idx_bytes = bytearray(w * h)
        cache_semi: dict[tuple[int, int], int] = {}
        for p_idx in range(w * h):
            off = p_idx * 4
            a = raw[off + 3]
            if a == 0:
                idx_bytes[p_idx] = 0
            elif a == 255:
                idx_bytes[p_idx] = lut_op[raw[off + 1]]
            elif exact_alpha_possible:
                idx_bytes[p_idx] = by_alpha[a][raw[off + 1]]
            else:
                key = (raw[off + 1], a)
                hit = cache_semi.get(key)
                if hit is None:
                    gg, aa = key
                    hit = min(
                        range(len(palette_rgba)),
                        key=lambda k: (gg - palette_rgba[k][1]) ** 2 + ((aa - palette_rgba[k][3]) * alpha_weight) ** 2,
                    )
                    cache_semi[key] = hit
                idx_bytes[p_idx] = hit
        pil_p = Image.frombytes("P", (w, h), bytes(idx_bytes))

    flat_rgb = [c for p in palette_rgba for c in p[:3]] + [0] * (768 - 3 * len(palette_rgba))
    pil_p.putpalette(flat_rgb)
    trns = [p[3] for p in palette_rgba]
    while trns and trns[-1] == 255:
        trns.pop()

    buf = io.BytesIO()
    if trns:
        pil_p.save(buf, format="PNG", transparency=bytes(trns), optimize=False)
    else:
        pil_p.save(buf, format="PNG", optimize=False)
    crushed, crusher = crush_png(buf.getvalue(), preserve_palette=True, zopfli=zopfli)
    return crushed, len(palette_rgba), crusher


def encode_general_rgba_png8(orig_im: Image.Image, max_colors: int, zopfli: bool) -> tuple[bytes, int, str]:
    rgba = orig_im.convert("RGBA")
    if np is not None:
        arr = np.array(rgba)
        arr[arr[:, :, 3] == 0] = 0
        clean = Image.fromarray(arr)
    else:
        raw = bytearray(rgba.tobytes())
        for i in range(0, len(raw), 4):
            if raw[i + 3] == 0:
                raw[i] = raw[i + 1] = raw[i + 2] = 0
        clean = Image.frombytes("RGBA", rgba.size, bytes(raw))
    quantized = clean.quantize(colors=max_colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    buf = io.BytesIO()
    quantized.save(buf, format="PNG", optimize=False)
    crushed, crusher = crush_png(buf.getvalue(), preserve_palette=False, zopfli=zopfli)
    pal = quantized.getpalette()
    n_colors = (len(pal) // 3) if pal else max_colors
    return crushed, min(max_colors, n_colors), crusher


def cmd_opaque_jpeg(args: argparse.Namespace) -> dict:
    inputs = collect_inputs(args.input, args.glob)
    input_is_file = args.input.resolve().is_file()
    rows = []
    failures = []
    for src_file, rel_path in inputs:
        orig_bytes = src_file.read_bytes()
        orig_im = Image.open(io.BytesIO(orig_bytes)).convert("RGBA")
        min_alpha = orig_im.getchannel("A").getextrema()[0]
        if min_alpha < 255 - args.max_alpha_deviation and not args.force_opaque:
            raise SystemExit(
                f"{src_file}: image has transparency (min alpha={min_alpha} < {255 - args.max_alpha_deviation}); "
                "use alpha-png8 instead or pass --force-opaque."
            )
        rgb_im = orig_im.convert("RGB")
        jpg_bytes, encoder = encode_jpeg_bytes(rgb_im, args.quality, args.baseline, args.subsampling)
        if not jpg_bytes.startswith(JPEG_SIG):
            raise SystemExit(f"{src_file}: encoder produced invalid JPEG header")
        dec_im = Image.open(io.BytesIO(jpg_bytes)).convert("RGB")
        metrics = rgba_metrics(rgb_im, dec_im)
        if args.min_psnr is not None and metrics["gPsnrDb"] < args.min_psnr:
            failures.append(f"{rel_path.as_posix()}: G-PSNR {metrics['gPsnrDb']} dB < {args.min_psnr} dB")
        out_path = resolve_output_path(src_file, rel_path, input_is_file, args.output, args.in_place, new_suffix=".jpg")
        atomic_write(out_path, jpg_bytes)
        if args.in_place and args.remove_source and src_file.resolve() != out_path.resolve():
            src_file.unlink()
        rows.append(
            {
                "input": str(src_file),
                "output": str(out_path),
                "width": metrics["width"],
                "height": metrics["height"],
                "minSourceAlpha": int(min_alpha),
                "encoder": encoder,
                "progressive": not args.baseline,
                "quality": args.quality,
                "subsampling": args.subsampling,
                "beforeBytes": len(orig_bytes),
                "afterBytes": len(jpg_bytes),
                "savedBytes": len(orig_bytes) - len(jpg_bytes),
                "gPsnrDb": metrics["gPsnrDb"],
                "rgbPsnrDb": metrics["rgbPsnrDb"],
                "maxGErr": metrics["maxGErr"],
                "sha256": sha256(jpg_bytes),
            }
        )
    return {
        "mode": "opaque-jpeg",
        "files": rows,
        "count": len(rows),
        "beforeBytes": sum(r["beforeBytes"] for r in rows),
        "afterBytes": sum(r["afterBytes"] for r in rows),
        "savedBytes": sum(r["savedBytes"] for r in rows),
        "minGPsnrDb": min(r["gPsnrDb"] for r in rows),
        "minRgbPsnrDb": min(r["rgbPsnrDb"] for r in rows),
        "passed": len(failures) == 0,
        "failures": failures,
    }


def cmd_alpha_png8(args: argparse.Namespace) -> dict:
    inputs = collect_inputs(args.input, args.glob)
    input_is_file = args.input.resolve().is_file()
    rows = []
    failures = []
    for src_file, rel_path in inputs:
        orig_bytes = src_file.read_bytes()
        orig_im = Image.open(io.BytesIO(orig_bytes)).convert("RGBA")
        if args.general_rgba:
            out_bytes, n_colors, crusher = encode_general_rgba_png8(orig_im, args.colors, args.zopfli)
            strategy = "general-rgba"
        else:
            out_bytes, n_colors, crusher = encode_monochrome_green_png8(
                orig_im, args.colors, args.opaque_slots, args.alpha_weight, args.zopfli
            )
            strategy = "monochrome-green"
        if not out_bytes.startswith(PNG_SIG):
            raise SystemExit(f"{src_file}: encoder produced invalid PNG header")
        dec_raw = Image.open(io.BytesIO(out_bytes))
        if dec_raw.mode != "P":
            raise SystemExit(f"{src_file}: expected indexed PNG-8 mode 'P', got '{dec_raw.mode}'")
        metrics = rgba_metrics(orig_im, dec_raw)
        if args.require_exact_alpha and metrics["alphaDiffPixels"] != 0:
            failures.append(f"{rel_path.as_posix()}: alpha differed on {metrics['alphaDiffPixels']} pixels")
        if args.min_psnr is not None:
            metric_key = "visibleRgbPsnrDb" if args.general_rgba else "visibleGPsnrDb"
            if metrics[metric_key] < args.min_psnr:
                failures.append(f"{rel_path.as_posix()}: {metric_key} {metrics[metric_key]} dB < {args.min_psnr} dB")
        out_path = resolve_output_path(src_file, rel_path, input_is_file, args.output, args.in_place, new_suffix=".png")
        atomic_write(out_path, out_bytes)
        rows.append(
            {
                "input": str(src_file),
                "output": str(out_path),
                "width": metrics["width"],
                "height": metrics["height"],
                "strategy": strategy,
                "crusher": crusher,
                "paletteColors": n_colors,
                "beforeBytes": len(orig_bytes),
                "afterBytes": len(out_bytes),
                "savedBytes": len(orig_bytes) - len(out_bytes),
                "opaqueGPsnrDb": metrics["opaqueGPsnrDb"],
                "visibleGPsnrDb": metrics["visibleGPsnrDb"],
                "visibleRgbPsnrDb": metrics["visibleRgbPsnrDb"],
                "alphaPsnrDb": metrics["alphaPsnrDb"],
                "alphaDiffPixels": metrics["alphaDiffPixels"],
                "maxOpaqueGErr": metrics["maxOpaqueGErr"],
                "sha256": sha256(out_bytes),
            }
        )
    return {
        "mode": "alpha-png8",
        "files": rows,
        "count": len(rows),
        "beforeBytes": sum(r["beforeBytes"] for r in rows),
        "afterBytes": sum(r["afterBytes"] for r in rows),
        "savedBytes": sum(r["savedBytes"] for r in rows),
        "minVisibleGPsnrDb": min(r["visibleGPsnrDb"] for r in rows),
        "minVisibleRgbPsnrDb": min(r["visibleRgbPsnrDb"] for r in rows),
        "totalAlphaDiffPixels": sum(r["alphaDiffPixels"] for r in rows),
        "passed": len(failures) == 0,
        "failures": failures,
    }


def cmd_lossless_png(args: argparse.Namespace) -> dict:
    inputs = collect_inputs(args.input, args.glob)
    input_is_file = args.input.resolve().is_file()
    rows = []
    failures = []
    for src_file, rel_path in inputs:
        orig_bytes = src_file.read_bytes()
        orig_im = Image.open(io.BytesIO(orig_bytes)).convert("RGBA")
        if args.keep_transparent_rgb:
            seed_bytes = orig_bytes
        else:
            if np is not None:
                arr = np.array(orig_im)
                arr[arr[:, :, 3] == 0] = 0
                clean = Image.fromarray(arr)
            else:
                raw = bytearray(orig_im.tobytes())
                for i in range(0, len(raw), 4):
                    if raw[i + 3] == 0:
                        raw[i] = raw[i + 1] = raw[i + 2] = 0
                clean = Image.frombytes("RGBA", orig_im.size, bytes(raw))
            buf = io.BytesIO()
            clean.save(buf, format="PNG")
            seed_bytes = buf.getvalue()
        crushed, crusher = crush_png(seed_bytes, preserve_palette=False, zopfli=args.zopfli)
        chosen = crushed if len(crushed) <= len(orig_bytes) else orig_bytes
        dec_im = Image.open(io.BytesIO(chosen)).convert("RGBA")
        metrics = rgba_metrics(orig_im, dec_im)
        if not metrics["visibleRgbaExact"] or metrics["alphaDiffPixels"] != 0:
            failures.append(f"{rel_path.as_posix()}: lossless pixel verification failed")
        if args.keep_transparent_rgb and orig_im.tobytes() != dec_im.tobytes():
            failures.append(f"{rel_path.as_posix()}: full RGBA bytes changed under --keep-transparent-rgb")
        out_path = resolve_output_path(src_file, rel_path, input_is_file, args.output, args.in_place, new_suffix=".png")
        atomic_write(out_path, chosen)
        rows.append(
            {
                "input": str(src_file),
                "output": str(out_path),
                "width": metrics["width"],
                "height": metrics["height"],
                "crusher": crusher,
                "beforeBytes": len(orig_bytes),
                "afterBytes": len(chosen),
                "savedBytes": len(orig_bytes) - len(chosen),
                "alphaDiffPixels": metrics["alphaDiffPixels"],
                "visibleRgbaExact": metrics["visibleRgbaExact"],
                "sha256": sha256(chosen),
            }
        )
    return {
        "mode": "lossless-png",
        "files": rows,
        "count": len(rows),
        "beforeBytes": sum(r["beforeBytes"] for r in rows),
        "afterBytes": sum(r["afterBytes"] for r in rows),
        "savedBytes": sum(r["savedBytes"] for r in rows),
        "totalAlphaDiffPixels": sum(r["alphaDiffPixels"] for r in rows),
        "allVisibleRgbaExact": all(r["visibleRgbaExact"] for r in rows),
        "passed": len(failures) == 0,
        "failures": failures,
    }


def add_common_io_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--input", required=True, type=Path, help="Input image file or directory")
    dest = sub.add_mutually_exclusive_group(required=True)
    dest.add_argument("--output", type=Path, help="Output file or directory")
    dest.add_argument("--in-place", action="store_true", help="Write next to / replace source files in place")
    sub.add_argument("--glob", default="*.png", help="Glob pattern when --input is a directory (default: *.png)")
    sub.add_argument("--report", type=Path, help="Optional path to write full JSON metrics report")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    p_jpg = sub.add_parser("opaque-jpeg", help="Flatten opaque/near-opaque PNGs to native JPEG")
    add_common_io_args(p_jpg)
    p_jpg.add_argument("--quality", type=int, default=87, help="JPEG quality 1-100 (default: 87)")
    p_jpg.add_argument("--baseline", action="store_true", help="Encode baseline SOF0 JPEG instead of progressive SOF2")
    p_jpg.add_argument("--subsampling", choices=["2x2", "1x1"], default="2x2", help="Chroma subsampling (default: 2x2)")
    p_jpg.add_argument("--max-alpha-deviation", type=int, default=2, help="Allow alpha >= 255-N as opaque noise (default: 2)")
    p_jpg.add_argument("--force-opaque", action="store_true", help="Allow flattening images with real transparency")
    p_jpg.add_argument("--remove-source", action="store_true", help="With --in-place, remove replaced source PNG")
    p_jpg.add_argument("--min-psnr", type=float, help="Fail non-zero if any image G-PSNR falls below this dB value")
    p_jpg.set_defaults(func=cmd_opaque_jpeg)

    p_png8 = sub.add_parser("alpha-png8", help="Quantize transparent sprites to indexed PNG-8 + tRNS")
    add_common_io_args(p_png8)
    mode = p_png8.add_mutually_exclusive_group()
    mode.add_argument("--monochrome-green", action="store_true", help="Exact-alpha 1D green-luminance per-alpha palette (default)")
    mode.add_argument("--general-rgba", action="store_true", help="General full-color RGBA FASTOCTREE PNG-8 quantization")
    p_png8.add_argument("--colors", type=int, default=256, help="Maximum palette entries 2-256 (default: 256)")
    p_png8.add_argument("--opaque-slots", type=int, default=56, help="Opaque green levels for --monochrome-green (default: 56)")
    p_png8.add_argument("--alpha-weight", type=float, default=1.3, help="Alpha error weight for fallback 2D quantization (default: 1.3)")
    p_png8.add_argument("--zopfli", action="store_true", help="Run extra single-pass zopfli deflate via oxipng when available")
    p_png8.add_argument("--min-psnr", type=float, help="Fail non-zero if visible G-PSNR (or RGB-PSNR in --general-rgba) is below threshold")
    p_png8.add_argument("--require-exact-alpha", action="store_true", help="Fail non-zero if any alpha pixel differs")
    p_png8.set_defaults(func=cmd_alpha_png8)

    p_ll = sub.add_parser("lossless-png", help="Zero hidden A=0 RGB and losslessly optimize PNGs")
    add_common_io_args(p_ll)
    p_ll.add_argument("--keep-transparent-rgb", action="store_true", help="Keep invisible RGB bytes under A=0 unchanged")
    p_ll.add_argument("--zopfli", action="store_true", help="Run extra single-pass zopfli deflate via oxipng when available")
    p_ll.set_defaults(func=cmd_lossless_png)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    result = args.func(args)
    if args.report:
        report_path = args.report.resolve()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {k: v for k, v in result.items() if k != "files"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
