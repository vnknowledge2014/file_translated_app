"""Vectorized 2D Harmonic Gradient-Aware Inpainting Engine.

Pure Python + NumPy implementation (zero OpenCV / SciPy dependencies):
- Extracts tight bounding patches (+ margin) per connected mask component so
  even 4K pages execute in milliseconds.
- Fits a robust 2D affine color plane c(x, y) = a*x + b*y + d via least squares
  on the dilated border ring around the mask (exact on linear and diagonal
  gradients with zero horizontal banding).
- Runs vectorized red-black Gauss-Seidel Laplace relaxation anchored to valid
  non-mask border pixels (smoothly recovers curved gradients, vignettes, and
  multi-stop poster backgrounds).
- Estimates high-frequency border luminance noise variance; when genuine paper
  grain or scan texture is detected (and not a flat UI fill or smooth gradient),
  injects deterministic seeded micro-grain matching local border texture.
- Guarantees strict 100% bit-exact pixel invariance outside the mask.
"""

from __future__ import annotations

import numpy as np


def _dilate_bool_2d(mask: np.ndarray, radius: int) -> np.ndarray:
    """Pure NumPy separable square binary dilation (O(4*radius) slice ORs)."""
    if radius <= 0 or not np.any(mask):
        return mask.copy()
    h, w = mask.shape
    pad_x = np.pad(mask, ((0, 0), (radius, radius)), mode="constant", constant_values=False)
    horiz = np.zeros_like(mask, dtype=bool)
    for dx in range(-radius, radius + 1):
        x0 = radius + dx
        horiz |= pad_x[:, x0 : x0 + w]
    pad_y = np.pad(horiz, ((radius, radius), (0, 0)), mode="constant", constant_values=False)
    out = np.zeros_like(mask, dtype=bool)
    for dy in range(-radius, radius + 1):
        y0 = radius + dy
        out |= pad_y[y0 : y0 + h, :]
    return out


def find_mask_components(
    mask: np.ndarray,
) -> list[tuple[int, int, int, int, list[tuple[int, int, int]]]]:
    """Extract 8-connected components of a 2D boolean mask via row-run union-find.

    Returns list of ``(y0, x0, y1, x1, runs)`` where ``runs`` contains
    ``(y, run_x0, run_x1)`` triples belonging to that component.
    Uses a linear two-pointer scan between adjacent rows so dense 4K text masks
    remain O(total_runs).
    """
    active_y = np.flatnonzero(mask.any(axis=1))
    if active_y.size == 0:
        return []

    runs: list[tuple[int, int, int]] = []
    runs_by_y: dict[int, list[tuple[int, int, int]]] = {}
    for y_raw in active_y:
        y = int(y_raw)
        row = mask[y]
        padded = np.empty(row.shape[0] + 2, dtype=np.bool_)
        padded[0] = False
        padded[-1] = False
        padded[1:-1] = row
        edges = np.flatnonzero(padded[1:] != padded[:-1])
        starts = edges[0::2]
        ends = edges[1::2]
        row_runs: list[tuple[int, int, int]] = []
        for s_raw, e_raw in zip(starts, ends):
            idx = len(runs)
            s = int(s_raw)
            e = int(e_raw)
            runs.append((y, s, e))
            row_runs.append((idx, s, e))
        runs_by_y[y] = row_runs

    parent = list(range(len(runs)))

    def find(i: int) -> int:
        root = i
        while parent[root] != root:
            root = parent[root]
        while parent[i] != root:
            nxt = parent[i]
            parent[i] = root
            i = nxt
        return root

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    # Linear two-pointer overlap scan between row y and row y+1 (8-connectivity).
    for y in sorted(runs_by_y):
        nxt_runs = runs_by_y.get(y + 1)
        if not nxt_runs:
            continue
        cur_runs = runs_by_y[y]
        j = 0
        n_nxt = len(nxt_runs)
        for idx1, x0_1, x1_1 in cur_runs:
            while j < n_nxt and nxt_runs[j][2] < x0_1 - 1:
                j += 1
            k = j
            while k < n_nxt and nxt_runs[k][1] <= x1_1 + 1:
                union(idx1, nxt_runs[k][0])
                k += 1

    blobs: dict[int, list[tuple[int, int, int]]] = {}
    for idx, run in enumerate(runs):
        blobs.setdefault(find(idx), []).append(run)

    components: list[tuple[int, int, int, int, list[tuple[int, int, int]]]] = []
    for b_runs in blobs.values():
        by0 = min(r[0] for r in b_runs)
        by1 = max(r[0] for r in b_runs) + 1
        bx0 = min(r[1] for r in b_runs)
        bx1 = max(r[2] for r in b_runs)
        components.append((by0, bx0, by1, bx1, b_runs))
    return components


def fit_affine_color_plane(
    xs: np.ndarray,
    ys: np.ndarray,
    values: np.ndarray,
    width: int,
    height: int,
    *,
    color_channels: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Fit a robust 2D affine color plane ``c(x, y) = a*x + b*y + d``.

    Returns ``(coeffs, center_scale, inlier_mask, residuals)`` where:
    - ``coeffs`` has shape ``(3, C)`` in normalized patch coordinates.
    - ``center_scale`` is ``(cx, cy, sx, sy)``.
    - ``inlier_mask`` marks border pixels kept after MAD outlier rejection.
    - ``residuals`` is Euclidean RGB residual per border pixel.
    """
    cx = (width - 1) * 0.5
    cy = (height - 1) * 0.5
    sx = max(1.0, (width - 1) * 0.5)
    sy = max(1.0, (height - 1) * 0.5)

    xn = (xs.astype(np.float64) - cx) / sx
    yn = (ys.astype(np.float64) - cy) / sy
    design = np.column_stack([xn, yn, np.ones_like(xn)])

    if values.shape[0] < 3:
        med = np.median(values, axis=0)
        coeffs = np.zeros((3, values.shape[1]), dtype=np.float64)
        coeffs[2] = med
        res = np.linalg.norm(
            values[:, :color_channels] - med[:color_channels], axis=-1
        )
        return (
            coeffs,
            np.array([cx, cy, sx, sy], dtype=np.float64),
            np.ones(values.shape[0], dtype=bool),
            res,
        )

    coeffs, _, _, _ = np.linalg.lstsq(design, values, rcond=None)
    # Prevent wild slopes when border samples lie nearly on a single row/column.
    if float(np.std(xn)) < 1e-4:
        coeffs[0] = 0.0
    if float(np.std(yn)) < 1e-4:
        coeffs[1] = 0.0

    pred = design @ coeffs
    residuals = np.linalg.norm(
        values[:, :color_channels] - pred[:, :color_channels], axis=-1
    )
    inliers = np.ones(values.shape[0], dtype=bool)
    if values.shape[0] >= 16:
        mad = float(np.median(residuals))
        if mad > 0.0:
            thresh = max(8.0, 3.5 * 1.4826 * mad)
            cand = residuals <= thresh
            if int(cand.sum()) >= max(6, values.shape[0] // 2) and not bool(
                cand.all()
            ):
                inliers = cand
                design_in = design[inliers]
                vals_in = values[inliers]
                coeffs, _, _, _ = np.linalg.lstsq(design_in, vals_in, rcond=None)
                if float(np.std(design_in[:, 0])) < 1e-4:
                    coeffs[0] = 0.0
                if float(np.std(design_in[:, 1])) < 1e-4:
                    coeffs[1] = 0.0
                pred = design @ coeffs
                residuals = np.linalg.norm(
                    values[:, :color_channels] - pred[:, :color_channels], axis=-1
                )

    return coeffs, np.array([cx, cy, sx, sy], dtype=np.float64), inliers, residuals


def _eval_affine_plane(
    coeffs: np.ndarray,
    center_scale: np.ndarray,
    height: int,
    width: int,
) -> np.ndarray:
    """Evaluate fitted 2D affine color plane across full patch ``(H, W, C)``."""
    cx, cy, sx, sy = center_scale
    xn = (np.arange(width, dtype=np.float64) - cx) / sx
    yn = (np.arange(height, dtype=np.float64) - cy) / sy
    # Shape: (H, W, C)
    plane = (
        yn[:, None, None] * coeffs[1][None, None, :]
        + xn[None, :, None] * coeffs[0][None, None, :]
        + coeffs[2][None, None, :]
    )
    return plane


def solve_harmonic_patch(
    patch: np.ndarray,
    blob_mask: np.ndarray,
    valid_mask: np.ndarray,
    init_values: np.ndarray,
    *,
    max_iter: int = 160,
    tol: float = 0.15,
) -> np.ndarray:
    """Solve discrete Laplace equation inside ``blob_mask`` via red-black Gauss-Seidel.

    Only pixels where ``valid_mask`` is True act as fixed Dirichlet anchors or
    neighbors (so adjacent masked glyphs never bleed ink across borders, and
    out-of-bounds canvas edges do not introduce artificial reflections).
    """
    h, w, c = patch.shape
    u = patch.astype(np.float64, copy=True)
    u[blob_mask] = init_values[blob_mask]

    # A neighbor contributes if it is either part of this blob or a trusted non-mask pixel.
    trust = blob_mask | valid_mask
    trust_pad = np.pad(trust, 1, mode="constant", constant_values=False)

    w_n = trust_pad[:-2, 1:-1].astype(np.float64)
    w_s = trust_pad[2:, 1:-1].astype(np.float64)
    w_w = trust_pad[1:-1, :-2].astype(np.float64)
    w_e = trust_pad[1:-1, 2:].astype(np.float64)
    w_tot = w_n + w_s + w_w + w_e

    solvable = blob_mask & (w_tot > 0.0)
    if not np.any(solvable):
        return u

    w_tot_safe = np.where(w_tot > 0.0, w_tot, 1.0)[..., None]
    w_n3 = w_n[..., None]
    w_s3 = w_s[..., None]
    w_w3 = w_w[..., None]
    w_e3 = w_e[..., None]

    yy, xx = np.indices((h, w))
    red_mask = solvable & (((yy + xx) & 1) == 0)
    black_mask = solvable & (((yy + xx) & 1) == 1)

    u_pad = np.zeros((h + 2, w + 2, c), dtype=np.float64)
    u_pad[1:-1, 1:-1] = u

    eff_iter = max(1, min(int(max_iter), max(32, min(h, w) * 3)))
    for it in range(eff_iter):
        if red_mask.any():
            nb = (
                w_n3 * u_pad[:-2, 1:-1]
                + w_s3 * u_pad[2:, 1:-1]
                + w_w3 * u_pad[1:-1, :-2]
                + w_e3 * u_pad[1:-1, 2:]
            ) / w_tot_safe
            if (it & 7) == 7:
                delta_r = float(np.max(np.abs(nb[red_mask] - u_pad[1:-1, 1:-1][red_mask])))
            else:
                delta_r = tol + 1.0
            u_pad[1:-1, 1:-1][red_mask] = nb[red_mask]
        else:
            delta_r = 0.0

        if black_mask.any():
            nb = (
                w_n3 * u_pad[:-2, 1:-1]
                + w_s3 * u_pad[2:, 1:-1]
                + w_w3 * u_pad[1:-1, :-2]
                + w_e3 * u_pad[1:-1, 2:]
            ) / w_tot_safe
            if (it & 7) == 7:
                delta_b = float(np.max(np.abs(nb[black_mask] - u_pad[1:-1, 1:-1][black_mask])))
            else:
                delta_b = tol + 1.0
            u_pad[1:-1, 1:-1][black_mask] = nb[black_mask]
        else:
            delta_b = 0.0

        if (it & 7) == 7 and max(delta_r, delta_b) < tol:
            break

    return u_pad[1:-1, 1:-1]


def _estimate_hf_grain_std(
    patch_color: np.ndarray,
    border_mask: np.ndarray,
    plane_color: np.ndarray,
) -> float:
    """Estimate stochastic high-frequency noise std from adjacent border residuals.

    Uses pairwise differences between horizontally/vertically adjacent valid
    border pixels of the plane-subtracted residual so smooth curved gradients
    and vignettes yield near-zero values while scanned paper grain yields its
    true noise sigma.
    """
    resid = patch_color - plane_color
    lum = resid.mean(axis=-1)
    diffs: list[np.ndarray] = []

    if lum.shape[1] > 1:
        pair_h = border_mask[:, :-1] & border_mask[:, 1:]
        if pair_h.any():
            diffs.append(lum[:, 1:][pair_h] - lum[:, :-1][pair_h])
    if lum.shape[0] > 1:
        pair_v = border_mask[:-1, :] & border_mask[1:, :]
        if pair_v.any():
            diffs.append(lum[1:, :][pair_v] - lum[:-1, :][pair_v])

    if not diffs:
        return 0.0
    all_diffs = np.concatenate(diffs, axis=0)
    if all_diffs.size < 12:
        return 0.0
    mad = float(np.median(np.abs(all_diffs)))
    # Robust sigma estimate for difference of two i.i.d. normals: MAD * 1.4826 / sqrt(2)
    return (mad * 1.4826) / 1.4142135623730951


def inpaint_harmonic_2d(
    image: np.ndarray,
    mask: np.ndarray,
    *,
    border_radius: int = 3,
    max_iter: int = 160,
    tol: float = 0.15,
    grain_std_threshold: float = 2.5,
    enable_grain: bool = True,
) -> np.ndarray:
    """Inpaint masked regions using 2D affine plane + harmonic relaxation + micro-grain.

    Preserves input shape and dtype (supports 2D grayscale, 1ch, 3ch RGB, and 4ch RGBA).
    Strictly guarantees ``np.array_equal(result[~mask], image[~mask])``.
    """
    if not isinstance(image, np.ndarray):
        image = np.asarray(image)
    if not isinstance(mask, np.ndarray):
        mask = np.asarray(mask, dtype=bool)
    else:
        mask = mask.astype(bool, copy=False)

    if image.ndim not in (2, 3):
        raise ValueError(f"image must be 2D or 3D array, got shape {image.shape}")
    if mask.ndim != 2 or mask.shape != image.shape[:2]:
        raise ValueError(
            f"M_text shape {mask.shape} does not match image spatial shape {image.shape[:2]}"
        )
    if not np.any(mask):
        return image.copy()

    out = image.copy()
    is_2d = image.ndim == 2
    img_3d = image[:, :, None] if is_2d else image
    out_3d = out[:, :, None] if is_2d else out

    h, w, num_ch = img_3d.shape
    color_ch = min(num_ch, 3)
    is_int = np.issubdtype(image.dtype, np.integer)
    pad = max(2, int(border_radius) + 1)

    components = find_mask_components(mask)
    for by0, bx0, by1, bx1, b_runs in components:
        py0 = max(0, by0 - pad)
        py1 = min(h, by1 + pad)
        px0 = max(0, bx0 - pad)
        px1 = min(w, bx1 + pad)
        lh = py1 - py0
        lw = px1 - px0

        local_blob = np.zeros((lh, lw), dtype=bool)
        for ry, rx0, rx1 in b_runs:
            local_blob[ry - py0, rx0 - px0 : rx1 - px0] = True

        dilated = _dilate_bool_2d(local_blob, max(2, int(border_radius)))
        local_mask = mask[py0:py1, px0:px1]
        local_valid = ~local_mask
        local_border = dilated & local_valid

        if not np.any(local_border):
            fill_val = 255 if is_int else 1.0
            out_3d[py0:py1, px0:px1][local_blob] = fill_val
            continue

        local_patch = img_3d[py0:py1, px0:px1].astype(np.float64)
        border_vals = local_patch[local_border]
        med_color = np.median(border_vals, axis=0)

        border_rgb = border_vals[:, :color_ch]
        med_rgb = med_color[:color_ch]
        max_dev = np.max(np.abs(border_rgb - med_rgb), axis=-1)
        flat_frac = float((max_dev <= 4.0).mean())
        exact_flat_frac = float((max_dev <= 1.0).mean())
        ptp_max = (
            float(np.ptp(border_rgb, axis=0).max()) if border_rgb.shape[0] > 1 else 0.0
        )
        lum = border_rgb.mean(axis=-1)
        inliers_flat = max_dev <= 4.0
        inlier_std = (
            float(np.std(lum[inliers_flat])) if np.any(inliers_flat) else float(np.std(lum))
        )

        # True flat UI fill (including a flat card touching a sharp border stroke).
        if ptp_max <= 2.0 or (
            flat_frac >= 0.60 and (exact_flat_frac >= 0.50 or inlier_std < 1.5)
        ):
            fill_rounded = (
                np.clip(np.rint(med_color), 0.0, 255.0) if is_int else med_color
            )
            fill_cast = fill_rounded.astype(image.dtype)
            out_patch = out_3d[py0:py1, px0:px1]
            out_patch[local_blob] = fill_cast
            if not np.array_equal(out_patch[local_valid], img_3d[py0:py1, px0:px1][local_valid]):
                raise ValueError("100% pixel invariance violated outside M_text!")
            continue

        # Fit 2D affine color plane with MAD outlier rejection on the border ring.
        ys, xs = np.nonzero(local_border)
        coeffs, cs, inlier_sel, residuals = fit_affine_color_plane(
            xs, ys, border_vals, lw, lh, color_channels=color_ch
        )
        inlier_border_mask = np.zeros_like(local_border)
        inlier_border_mask[ys[inlier_sel], xs[inlier_sel]] = True
        inlier_vals = border_vals[inlier_sel]

        plane = _eval_affine_plane(coeffs, cs, lh, lw)
        # Bound plane extrapolation by inlier border range (exact on linear/diagonal planes).
        lo_bound = np.min(inlier_vals, axis=0) - 0.5
        hi_bound = np.max(inlier_vals, axis=0) + 0.5
        if is_int:
            lo_bound = np.clip(lo_bound, 0.0, 255.0)
            hi_bound = np.clip(hi_bound, 0.0, 255.0)
        plane = np.clip(plane, lo_bound, hi_bound)

        inlier_res = residuals[inlier_sel]
        plane_rmse = (
            float(np.sqrt(np.mean(inlier_res * inlier_res))) if inlier_res.size else 0.0
        )

        if plane_rmse <= 1.25:
            # Pure linear or diagonal gradient: the affine plane is already harmonic.
            solved = plane
        else:
            # Curved gradient, vignette, or textured background: run red-black Gauss-Seidel
            # anchored strictly to non-outlier border pixels (plus trusted non-mask pixels).
            solver_valid = local_valid.copy()
            if not bool(inlier_sel.all()):
                outlier_mask = local_border & (~inlier_border_mask)
                solver_valid &= ~outlier_mask
            solved = solve_harmonic_patch(
                local_patch,
                local_blob,
                solver_valid,
                plane,
                max_iter=max_iter,
                tol=tol,
            )

        # Deterministic micro-grain synthesis when border carries true paper/scan grain.
        if enable_grain and inlier_border_mask.sum() >= 16:
            hf_std = _estimate_hf_grain_std(
                local_patch[:, :, :color_ch],
                inlier_border_mask,
                plane[:, :, :color_ch],
            )
            if hf_std > grain_std_threshold:
                eff_sigma = min(hf_std, 18.0)
                seed = (
                    (by0 * 73856093)
                    ^ (bx0 * 19349663)
                    ^ (by1 * 83492791)
                    ^ (bx1 * 2971215073)
                    ^ int(local_blob.sum())
                ) & 0xFFFFFFFF
                rng = np.random.default_rng(seed)
                n_blob = int(local_blob.sum())
                luma_noise = np.clip(
                    rng.normal(0.0, eff_sigma, size=n_blob),
                    -2.5 * eff_sigma,
                    2.5 * eff_sigma,
                )
                solved_blob = solved[local_blob].copy()
                solved_blob[:, :color_ch] += luma_noise[:, None]
                solved[local_blob] = solved_blob

        # Keep uniform alpha channel strictly invariant when RGBA alpha is constant.
        if num_ch == 4:
            a_vals = border_vals[:, 3]
            if float(np.ptp(a_vals)) == 0.0:
                solved[:, :, 3] = a_vals[0]

        out_patch = out_3d[py0:py1, px0:px1]
        if is_int:
            out_patch[local_blob] = np.clip(
                np.rint(solved[local_blob]), 0.0, 255.0
            ).astype(image.dtype)
        else:
            out_patch[local_blob] = solved[local_blob].astype(image.dtype)
        if not np.array_equal(out_patch[local_valid], img_3d[py0:py1, px0:px1][local_valid]):
            raise ValueError("100% pixel invariance violated outside M_text!")

    return out
