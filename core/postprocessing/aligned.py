"""
core.postprocessing.aligned — 3D CT volume loading, spline oblique sampling,
applicator orientation detection, geometry validation, and aligned DICOM export.
"""
from __future__ import annotations

import math
import os
import numpy as np
import scipy.ndimage
from pydicom.uid import generate_uid

from core.locale_utils import tr_ui
from .dicom_io import read_dicom_dataset


def sort_slice_paths_by_z(slice_paths: list[str]) -> list[str]:
    """Return CT slice file paths sorted ascending by ImagePositionPatient[2]."""
    def _z_key(fp: str) -> float:
        try:
            ds = read_dicom_dataset(fp, stop_before_pixels=True, specific_tags=["ImagePositionPatient"])
            ipp = getattr(ds, "ImagePositionPatient", None)
            if ipp is not None and len(ipp) >= 3:
                return float(ipp[2])
        except Exception:
            pass
        return 0.0

    return sorted(slice_paths, key=_z_key)


def load_ct_volume_data(
    sorted_files: list,
    on_progress=None,
    is_cancelled=None
) -> tuple[np.ndarray, list[float], tuple[float, float, float]] | None:
    """
    Extracts 3D CT HU volume and coordinate metadata from DICOM slice files.
    Returns (vol, ipp0, (dy, dx, dz)) or None.
    """
    if not sorted_files:
        return None
    try:
        total_files = len(sorted_files)
        slices_ds = []

        for idx, item in enumerate(sorted_files):
            if is_cancelled and is_cancelled():
                return None
            fp = item[0] if isinstance(item, tuple) else item
            try:
                ds = read_dicom_dataset(fp)
                if (
                    hasattr(ds, "ImagePositionPatient")
                    and hasattr(ds, "pixel_array")
                    and getattr(ds, "Modality", "CT") == "CT"
                    and ds.pixel_array.ndim == 2
                ):
                    slices_ds.append(ds)
            except Exception:
                pass

            if on_progress and (idx % 2 == 0 or idx == total_files - 1):
                on_progress(idx + 1, total_files)

        if not slices_ds:
            return None

        slices_ds.sort(key=lambda s: float(s.ImagePositionPatient[2]))
        n_z = len(slices_ds)
        rows = int(slices_ds[0].Rows)
        cols = int(slices_ds[0].Columns)
        ipp0 = [float(x) for x in slices_ds[0].ImagePositionPatient]
        ipp_last = [float(x) for x in slices_ds[-1].ImagePositionPatient]
        spacing = [float(x) for x in slices_ds[0].PixelSpacing]
        dy, dx = float(spacing[0]), float(spacing[1])
        dz = abs(float(ipp_last[2] - ipp0[2])) / (n_z - 1) if n_z > 1 else 3.0
        if dz <= 0:
            dz = 3.0

        vol = np.zeros((n_z, rows, cols), dtype=np.float32)
        for i in range(n_z):
            s = slices_ds[i]
            slices_ds[i] = None  # Free raw DICOM dataset immediately after copying pixel array
            slope = float(getattr(s, "RescaleSlope", 1.0) or 1.0)
            intercept = float(getattr(s, "RescaleIntercept", 0.0) or 0.0)
            vol[i] = s.pixel_array.astype(np.float32) * slope + intercept
        slices_ds.clear()

        return vol, ipp0, (dy, dx, dz)
    except Exception:
        return None


def compute_cubic_spline_coeffs(vol: np.ndarray) -> np.ndarray:
    """Precompute 3D float32 cubic B-spline coefficients for sharp order=3 resampling."""
    return scipy.ndimage.spline_filter(vol, order=3, output=np.float32, mode="constant")


def sample_oblique_slice(
    vol: np.ndarray,
    coords: np.ndarray,
    spline_coeffs: np.ndarray | None = None,
    order: int = 3,
    clamp_neighbors: bool = True
) -> np.ndarray:
    """
    Resample a 2D slice from 3D volume using cached cubic B-spline (order=3 with 8-neighbor clamping)
    or fast trilinear interpolation (order=1) for interactive MPR viewport dragging.
    """
    if order != 3:
        return scipy.ndimage.map_coordinates(
            vol,
            coords,
            order=int(order),
            mode="constant",
            cval=-1000.0,
            prefilter=False
        )

    if spline_coeffs is None or spline_coeffs.shape != vol.shape:
        spline_coeffs = compute_cubic_spline_coeffs(vol)
    slice_hu = scipy.ndimage.map_coordinates(
        spline_coeffs,
        coords,
        order=3,
        mode="constant",
        cval=-1000.0,
        prefilter=False
    )
    if not clamp_neighbors or vol.ndim != 3:
        return slice_hu
    nz, nr, nc = vol.shape
    if nz < 2 or nr < 2 or nc < 2:
        return slice_hu

    fz, fy, fx = coords[0], coords[1], coords[2]
    inside = (
        (fz >= 0.0) & (fz <= float(nz - 1)) &
        (fy >= 0.0) & (fy <= float(nr - 1)) &
        (fx >= 0.0) & (fx <= float(nc - 1))
    )
    if not np.any(inside):
        return slice_hu

    z0 = np.clip(np.floor(fz[inside]).astype(np.intp), 0, nz - 2)
    y0 = np.clip(np.floor(fy[inside]).astype(np.intp), 0, nr - 2)
    x0 = np.clip(np.floor(fx[inside]).astype(np.intp), 0, nc - 2)

    if vol.flags["C_CONTIGUOUS"]:
        flat = vol.reshape(-1)
        s_row = nc
        s_sl = nr * nc
        idx0 = (z0 * nr + y0) * nc + x0
        corners = (
            flat[idx0], flat[idx0 + 1],
            flat[idx0 + s_row], flat[idx0 + s_row + 1],
            flat[idx0 + s_sl], flat[idx0 + s_sl + 1],
            flat[idx0 + s_sl + s_row], flat[idx0 + s_sl + s_row + 1],
        )
    else:
        z1, y1, x1 = z0 + 1, y0 + 1, x0 + 1
        corners = (
            vol[z0, y0, x0], vol[z0, y0, x1],
            vol[z0, y1, x0], vol[z0, y1, x1],
            vol[z1, y0, x0], vol[z1, y0, x1],
            vol[z1, y1, x0], vol[z1, y1, x1],
        )

    v_min = corners[0].copy()
    v_max = corners[0].copy()
    for c in corners[1:]:
        np.minimum(v_min, c, out=v_min)
        np.maximum(v_max, c, out=v_max)
    slice_hu[inside] = np.clip(slice_hu[inside], v_min, v_max)
    return slice_hu


_Z_BSPLINE_CACHE: dict[tuple[int, int], tuple[np.ndarray, ...]] = {}


def resample_slice_z_isotropic(slice_2d: np.ndarray, target_h: int) -> np.ndarray:
    """
    Upsample a 2D orthogonal Coronal/Sagittal slice (n_z, width) along Z using
    clamped 1D cubic B-spline interpolation without ringing artifacts.
    """
    n_z = int(slice_2d.shape[0])
    target_h = int(target_h)
    if n_z < 2 or target_h <= n_z:
        return slice_2d

    key = (n_z, target_h)
    cached = _Z_BSPLINE_CACHE.get(key)
    if cached is None:
        z_coords = np.linspace(0.0, float(n_z - 1), target_h, dtype=np.float32)
        k = np.clip(np.floor(z_coords).astype(np.intp), 0, n_z - 2)
        f = (z_coords - k)[:, None]
        omf = np.float32(1.0) - f
        w_m1 = (omf * omf * omf) * np.float32(1.0 / 6.0)
        w_0 = (np.float32(3.0) * f * f * f - np.float32(6.0) * f * f + np.float32(4.0)) * np.float32(1.0 / 6.0)
        w_1 = (np.float32(-3.0) * f * f * f + np.float32(3.0) * f * f + np.float32(3.0) * f + np.float32(1.0)) * np.float32(1.0 / 6.0)
        w_2 = (f * f * f) * np.float32(1.0 / 6.0)
        im1 = np.clip(k - 1, 0, n_z - 1)
        i0 = k
        i1 = k + 1
        i2 = np.clip(k + 2, 0, n_z - 1)
        if len(_Z_BSPLINE_CACHE) >= 16:
            _Z_BSPLINE_CACHE.clear()
        cached = (im1, i0, i1, i2, w_m1, w_0, w_1, w_2)
        _Z_BSPLINE_CACHE[key] = cached

    im1, i0, i1, i2, w_m1, w_0, w_1, w_2 = cached
    src = np.ascontiguousarray(slice_2d, dtype=np.float32)
    c1d = scipy.ndimage.spline_filter1d(src, order=3, axis=0, mode="mirror")
    out = w_m1 * c1d[im1] + w_0 * c1d[i0] + w_1 * c1d[i1] + w_2 * c1d[i2]
    v_min = np.minimum(src[i0], src[i1])
    v_max = np.maximum(src[i0], src[i1])
    return np.clip(out, v_min, v_max)


def compute_rotation_matrix_deg(rot_x: float, rot_y: float, rot_z: float) -> np.ndarray:
    """Compute intrinsic MPR alignment rotation matrix Ry @ Rx @ Rz from degree angles."""
    rx, ry, rz = np.radians([rot_x, rot_y, rot_z])
    Rx = np.array([[1, 0, 0], [0, np.cos(rx), -np.sin(rx)], [0, np.sin(rx), np.cos(rx)]], dtype=np.float64)
    Ry = np.array([[np.cos(ry), 0, np.sin(ry)], [0, 1, 0], [-np.sin(ry), 0, np.cos(ry)]], dtype=np.float64)
    Rz = np.array([[np.cos(rz), np.sin(rz), 0], [-np.sin(rz), np.cos(rz), 0], [0, 0, 1]], dtype=np.float64)
    return Ry @ Rx @ Rz


def compute_world_cursor_mm(
    rot_matrix: np.ndarray,
    origin_mm: np.ndarray,
    float_cur: list[float] | tuple[float, float, float],
    spacing: tuple[float, float, float]
) -> np.ndarray:
    """Map rotated-frame voxel cursor (sx, sy, sz) to 3D volume coordinates in mm."""
    dy, dx, dz = float(spacing[0]), float(spacing[1]), float(spacing[2])
    s_mm = np.array([
        float(float_cur[0]) * dx,
        float(float_cur[1]) * dy,
        float(float_cur[2]) * dz,
    ], dtype=np.float64)
    return origin_mm + rot_matrix @ s_mm


ALIGN_DESC_PREFIX = "DWD_ALIGN:"


def format_align_description(
    rot_x: float,
    rot_y: float,
    rot_z: float,
    origin_mm: np.ndarray | list[float] | tuple[float, float, float],
) -> str:
    """Encode rigid alignment angles (deg) and origin offset (mm) for DICOM DerivationDescription."""
    return (
        f"{ALIGN_DESC_PREFIX}"
        f"{float(rot_x):.6f},{float(rot_y):.6f},{float(rot_z):.6f},"
        f"{float(origin_mm[0]):.6f},{float(origin_mm[1]):.6f},{float(origin_mm[2]):.6f}"
    )


def parse_align_transform_from_dicom(slice_path: str) -> tuple[np.ndarray, np.ndarray] | None:
    """Read (R_align, origin_align_mm) from a DICOM slice's DerivationDescription if present."""
    if not slice_path:
        return None
    try:
        ds = read_dicom_dataset(
            slice_path,
            stop_before_pixels=True,
            specific_tags=["DerivationDescription"],
        )
        desc = str(getattr(ds, "DerivationDescription", "") or "")
        idx = desc.find(ALIGN_DESC_PREFIX)
        if idx < 0:
            return None
        payload = desc[idx + len(ALIGN_DESC_PREFIX):].strip().split()[0]
        parts = [float(x) for x in payload.split(",")]
        if len(parts) < 6:
            return None
        rx, ry, rz, ox, oy, oz = parts[:6]
        return compute_rotation_matrix_deg(rx, ry, rz), np.array([ox, oy, oz], dtype=np.float64)
    except Exception:
        return None


def validate_aligned_export_geometry(
    slice_paths: list[str],
    vol: np.ndarray | None = None
) -> tuple[bool, str]:
    """
    Validate that source CT slices follow standard axial HFS geometry without gantry tilt
    and have uniform Z spacing so aligned DICOM export preserves clinical 3D geometry.
    """
    if not slice_paths or len(slice_paths) < 2:
        return False, tr_ui(
            "viewer_mpr_err_unsupported_geometry",
            tr_ui("viewer_mpr_geom_slice_count", len(slice_paths) if slice_paths else 0)
        )

    if vol is not None and len(slice_paths) != vol.shape[0]:
        return False, tr_ui(
            "viewer_mpr_err_unsupported_geometry",
            tr_ui("viewer_mpr_geom_slice_count", f"{len(slice_paths)} != {vol.shape[0]}")
        )

    expected_iop = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    ref_shape = None
    ref_ps = None
    z_positions = []

    for fp in slice_paths:
        try:
            ds = read_dicom_dataset(fp, stop_before_pixels=True)
        except Exception as e:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", str(e))

        iop = getattr(ds, "ImageOrientationPatient", None)
        if iop is None or len(iop) != 6:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_orientation"))
        try:
            if max(abs(float(v) - e) for v, e in zip(iop, expected_iop)) > 1e-3:
                return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_orientation"))
        except (TypeError, ValueError):
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_orientation"))

        tilt = getattr(ds, "GantryDetectorTilt", None)
        if tilt is not None and str(tilt).strip() != "":
            try:
                tilt_val = float(tilt)
            except (TypeError, ValueError):
                tilt_val = 0.0
            if abs(tilt_val) > 0.5:
                return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_tilt", tilt_val))

        rows = getattr(ds, "Rows", None)
        cols = getattr(ds, "Columns", None)
        ps = getattr(ds, "PixelSpacing", None)
        if rows is None or cols is None or ps is None or len(ps) < 2:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_spacing"))
        try:
            cur_shape = (int(rows), int(cols))
            cur_ps = (float(ps[0]), float(ps[1]))
        except (TypeError, ValueError):
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_spacing"))
        if cur_ps[0] <= 0.0 or cur_ps[1] <= 0.0:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_spacing"))
        if vol is not None and cur_shape != vol.shape[1:]:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_spacing"))
        if ref_shape is None:
            ref_shape = cur_shape
            ref_ps = cur_ps
        elif cur_shape != ref_shape or abs(cur_ps[0] - ref_ps[0]) > 1e-3 or abs(cur_ps[1] - ref_ps[1]) > 1e-3:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_spacing"))

        ipp = getattr(ds, "ImagePositionPatient", None)
        if ipp is None or len(ipp) < 3:
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_z_step"))
        try:
            z_positions.append(float(ipp[2]))
        except (TypeError, ValueError):
            return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_z_step"))

    diffs = np.diff(np.array(z_positions, dtype=np.float64))
    if np.any(diffs <= 1e-4):
        return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_z_step"))
    mean_dz = float(np.mean(diffs))
    max_dev = float(np.max(np.abs(diffs - mean_dz)))
    if max_dev > max(0.1, 0.05 * mean_dz):
        return False, tr_ui("viewer_mpr_err_unsupported_geometry", tr_ui("viewer_mpr_geom_z_step"))

    return True, ""


def _extract_slice_metal_components(
    metal_mask: np.ndarray,
    dx: float,
    dy: float,
    dz: float,
) -> tuple[np.ndarray, dict[int, list[dict]]]:
    """Extract 2D high-density connected components per slice in physical mm."""
    z_slices = np.flatnonzero(np.any(metal_mask, axis=(1, 2)))
    slice_comps: dict[int, list[dict]] = {}
    voxel_area_mm2 = dx * dy
    for z in z_slices:
        z_int = int(z)
        lbl, num = scipy.ndimage.label(metal_mask[z_int])
        if num == 0:
            continue
        comps: list[dict] = []
        z_mm = float(z_int) * dz
        for comp_id in range(1, num + 1):
            pts = np.argwhere(lbl == comp_id)
            cy, cx = pts.mean(axis=0)
            comps.append({
                "z": z_int,
                "cx": float(cx),
                "cy": float(cy),
                "x_mm": float(cx) * dx,
                "y_mm": float(cy) * dy,
                "z_mm": z_mm,
                "area_mm2": float(len(pts)) * voxel_area_mm2,
                "vox": int(len(pts)),
                "matched": False,
            })
        if comps:
            slice_comps[z_int] = comps
    return z_slices, slice_comps


def _fit_track_slope_xy(
    clean_pts: list[dict],
    from_end: bool = True,
    window_mm: float = 20.0,
) -> tuple[float, float, np.ndarray] | None:
    """Fit local linear direction (dx/dz, dy/dz) over a physical Z window."""
    if len(clean_pts) < 2:
        return None
    anchor_z = clean_pts[-1]["z_mm"] if from_end else clean_pts[0]["z_mm"]
    window_pts = [
        p for p in clean_pts
        if abs(p["z_mm"] - anchor_z) <= window_mm
    ]
    if len(window_pts) < 3:
        window_pts = clean_pts[-4:] if from_end else clean_pts[:4]
    else:
        window_pts = window_pts[-10:] if from_end else window_pts[:10]

    zs = np.array([p["z_mm"] for p in window_pts], dtype=np.float64)
    xs = np.array([p["x_mm"] for p in window_pts], dtype=np.float64)
    ys = np.array([p["y_mm"] for p in window_pts], dtype=np.float64)
    z0 = float(zs.mean())
    dz_vec = zs - z0
    denom = float(np.dot(dz_vec, dz_vec))
    if denom < 1e-4:
        return None
    vx = max(-1.5, min(1.5, float(np.dot(dz_vec, xs - xs.mean()) / denom)))
    vy = max(-1.5, min(1.5, float(np.dot(dz_vec, ys - ys.mean()) / denom)))
    center = np.array([float(xs.mean()), float(ys.mean()), z0], dtype=np.float64)
    return vx, vy, center


def _predict_track_xy(
    clean_pts: list[dict],
    target_z_mm: float,
    from_end: bool = True,
) -> tuple[float, float]:
    """Predict (x_mm, y_mm) at target_z_mm by tangent extrapolation from clean points."""
    fit = _fit_track_slope_xy(clean_pts, from_end=from_end)
    if fit is None:
        anchor = clean_pts[-1] if from_end else clean_pts[0]
        return float(anchor["x_mm"]), float(anchor["y_mm"])
    vx, vy, center = fit
    dz_step = float(target_z_mm - center[2])
    return float(center[0] + vx * dz_step), float(center[1] + vy * dz_step)


def _merge_collinear_segments(
    tracks: list[dict],
    max_gap_mm: float = 45.0,
    max_residual_mm: float = 4.5,
) -> None:
    """Re-link collinear upper/lower tandem segments separated by a shield, collar, or marker gap."""
    merged = True
    while merged:
        merged = False
        tracks.sort(key=lambda t: t["z_top_mm"] - t["clean"][-1]["z_mm"], reverse=True)
        for i, hi in enumerate(tracks):
            if len(hi["clean"]) < 2:
                continue
            hi_bot_z = hi["clean"][-1]["z_mm"]
            for j, lo in enumerate(tracks):
                if i == j or len(lo["clean"]) < 2:
                    continue
                lo_top_z = lo["clean"][0]["z_mm"]
                gap = hi_bot_z - lo_top_z
                if gap <= 0.0 or gap > max_gap_mm:
                    continue
                px_hi, py_hi = _predict_track_xy(hi["clean"], lo_top_z, from_end=True)
                if math.hypot(lo["clean"][0]["x_mm"] - px_hi, lo["clean"][0]["y_mm"] - py_hi) > max_residual_mm:
                    continue
                # Also verify bottom segment extrapolates smoothly back into upper segment if >= 3 pts
                if len(lo["clean"]) >= 3:
                    px_lo, py_lo = _predict_track_xy(lo["clean"], hi_bot_z, from_end=False)
                    if math.hypot(hi["clean"][-1]["x_mm"] - px_lo, hi["clean"][-1]["y_mm"] - py_lo) > max_residual_mm * 1.35:
                        continue
                hi["clean"].extend(lo["clean"])
                hi["all"].extend(lo["all"])
                hi["bridged_zs"].extend(lo["bridged_zs"])
                tracks.pop(j)
                merged = True
                break
            if merged:
                break


def _select_central_applicator_track(
    metal_mask: np.ndarray,
    spacing: tuple[float, float, float],
    min_span_mm: float = 30.0,
    max_gap_mm: float = 22.0,
) -> tuple[dict, dict[int, list[dict]]] | None:
    """
    Trace slender high-density tubular tracks top-to-bottom using tangent prediction and
    merge bridging, then select the central intrauterine applicator (tandem/metrostat).
    """
    dy, dx, dz = float(spacing[0]), float(spacing[1]), float(spacing[2])
    _, rows, cols = metal_mask.shape
    z_slices, slice_comps = _extract_slice_metal_components(metal_mask, dx, dy, dz)
    if len(z_slices) < 4:
        return None

    tracks: list[dict] = []
    min_vox_dim = max(0.25, min(dx, dy))
    pred_rad_px = max(2, int(math.ceil(3.5 / min_vox_dim)))

    for z in range(int(z_slices.max()), int(z_slices.min()) - 1, -1):
        comps = slice_comps.get(z, [])
        z_mm = float(z) * dz

        for tr in sorted(
            tracks,
            key=lambda t: (t["z_top_mm"] - t["clean"][-1]["z_mm"], len(t["clean"])),
            reverse=True,
        ):
            if (tr["last_z_mm"] - z_mm) > max_gap_mm:
                continue

            med_area = float(np.median([p["area_mm2"] for p in tr["clean"]]))
            # Allow natural modest caliber changes while rejecting ovoid/ring merges
            clean_area_cap = max(55.0, 2.4 * med_area)
            px_mm, py_mm = _predict_track_xy(tr["clean"], z_mm, from_end=True)
            gap_mm = tr["clean"][-1]["z_mm"] - z_mm
            has_tangent = len(tr["clean"]) >= 3
            tol_mm = min(10.0, (4.0 if has_tangent else 6.0) + 0.25 * gap_mm)

            best_clean = None
            best_d = tol_mm
            for comp in comps:
                if comp["matched"] or comp["area_mm2"] > clean_area_cap:
                    continue
                d = math.hypot(comp["x_mm"] - px_mm, comp["y_mm"] - py_mm)
                if d < best_d:
                    best_d = d
                    best_clean = comp

            # Check if high-density metal covers predicted continuation (e.g. clamp/ring merge)
            ix = int(round(px_mm / dx))
            iy = int(round(py_mm / dy))
            y0, y1 = max(0, iy - pred_rad_px), min(rows, iy + pred_rad_px + 1)
            x0, x1 = max(0, ix - pred_rad_px), min(cols, ix + pred_rad_px + 1)
            has_metal_at_pred = bool(y1 > y0 and x1 > x0 and np.any(metal_mask[z, y0:y1, x0:x1]))

            if best_clean is not None and (best_d <= 4.5 or not has_metal_at_pred):
                best_clean["matched"] = True
                tr["clean"].append(best_clean)
                tr["all"].append(best_clean)
                tr["last_z_mm"] = z_mm
                continue

            if has_metal_at_pred:
                tr["last_z_mm"] = z_mm
                tr["bridged_zs"].append(z)
                for comp in comps:
                    if not comp["matched"] and math.hypot(comp["x_mm"] - px_mm, comp["y_mm"] - py_mm) <= 3.5:
                        comp["matched"] = True
                        tr["all"].append(comp)

        # Spawn new tracks only from reasonably slender hardware (skip massive joint prostheses)
        for comp in comps:
            if not comp["matched"] and comp["area_mm2"] <= 120.0:
                comp["matched"] = True
                tracks.append({
                    "clean": [comp],
                    "all": [comp],
                    "bridged_zs": [],
                    "z_top_mm": z_mm,
                    "last_z_mm": z_mm,
                })

    _merge_collinear_segments(tracks)

    valid: list[tuple[dict, float, float, float]] = []
    for tr in tracks:
        all_pts = tr["all"]
        span_mm = float(all_pts[0]["z_mm"] - all_pts[-1]["z_mm"])
        med_area = float(np.median([p["area_mm2"] for p in tr["clean"]]))
        if span_mm >= min_span_mm and len(tr["clean"]) >= 4 and med_area <= 150.0:
            valid.append((tr, span_mm, float(all_pts[0]["z_mm"]), med_area))

    if not valid:
        return None

    # Central intrauterine tandem rises highest cranially above lateral ovoids/rings
    max_top_mm = max(item[2] for item in valid)
    upper_cands = [item for item in valid if item[2] >= max_top_mm - 12.0]

    # When multiple parallel tracks reach nearly the same cranial height, prefer the central one
    if len(upper_cands) > 1 and len(valid) >= 3:
        all_cx = float(np.median([float(np.mean([p["x_mm"] for p in item[0]["clean"]])) for item in valid]))
        all_cy = float(np.median([float(np.mean([p["y_mm"] for p in item[0]["clean"]])) for item in valid]))

        def _cand_key(item: tuple[dict, float, float, float]) -> tuple[float, float, float, int]:
            tr, span_mm, _, med_area = item
            mx = float(np.mean([p["x_mm"] for p in tr["clean"]]))
            my = float(np.mean([p["y_mm"] for p in tr["clean"]]))
            dist_center = math.hypot(mx - all_cx, my - all_cy)
            return (round(span_mm, 1), -dist_center, -med_area, len(tr["clean"]))

        best_tr = max(upper_cands, key=_cand_key)[0]
    else:
        best_tr = max(
            upper_cands,
            key=lambda item: (item[1], -item[3], len(item[0]["clean"])),
        )[0]

    return best_tr, slice_comps


def _estimate_ovoid_plane_angle(
    slice_comps: dict[int, list[dict]],
    mean_shaft: np.ndarray,
    v_shaft: np.ndarray,
    A: np.ndarray,
    max_ovoid_z: int,
    dz: float,
) -> float | None:
    """
    Estimate transverse axial rotation (rot_z in radians) from symmetric bilateral
    colpostat/ovoid pairs flanking the central tandem shaft.
    """
    ovoid_angles: list[float] = []
    vz = float(v_shaft[2])
    if abs(vz) < 1e-6:
        return None

    for z_idx in range(0, max_ovoid_z + 1):
        comps = slice_comps.get(z_idx)
        if not comps or len(comps) < 2:
            continue
        t_z = (float(z_idx) * dz - float(mean_shaft[2])) / vz
        tandem_ref = mean_shaft + t_z * v_shaft

        cands: list[tuple[float, float, float]] = []
        for comp in comps:
            if comp["area_mm2"] > 120.0:
                continue
            p_mm = np.array([comp["x_mm"], comp["y_mm"], comp["z_mm"]], dtype=np.float64)
            q_pt = (p_mm - tandem_ref) @ A
            u_c, v_c = float(q_pt[0]), float(q_pt[1])
            rad = math.hypot(u_c, v_c)
            if 6.0 <= rad <= 42.0:
                cands.append((u_c, v_c, rad))

        # Fragmented annular ring slices produce >3 blobs around the center; skip them
        if len(cands) < 2 or len(cands) > 3:
            continue

        best_span = 0.0
        best_pair = None
        for i in range(len(cands)):
            ui, vi, ri = cands[i]
            for j in range(i + 1, len(cands)):
                uj, vj, rj = cands[j]
                cos_ang = (ui * uj + vi * vj) / (ri * rj)
                if cos_ang > -0.25:
                    continue
                if min(ri, rj) / max(ri, rj) < 0.45:
                    continue
                span = math.hypot(uj - ui, vj - vi)
                if span > best_span:
                    best_span = span
                    best_pair = ((ui, vi), (uj, vj))

        if best_pair is not None and best_span >= 12.0:
            (u0, v0), (u1, v1) = best_pair
            du, dv = u1 - u0, v1 - v0
            if du < 0.0 or (abs(du) < 1e-4 and dv > 0.0):
                du, dv = -du, -dv
            ovoid_angles.append(math.atan2(-dv, du))

    if len(ovoid_angles) < 4:
        return None
    rads = np.array(ovoid_angles, dtype=np.float64)
    s2 = float(np.median(np.sin(2.0 * rads)))
    c2 = float(np.median(np.cos(2.0 * rads)))
    return 0.5 * math.atan2(s2, c2)


def _compute_sagittal_plane_dev_max(
    pts_mm: np.ndarray,
    pivot_pt_mm: np.ndarray,
    rot_x: float,
    rot_y: float,
    rot_z: float,
) -> float:
    """Return maximum orthogonal distance (mm) of central tandem points from Sagittal plane."""
    R = compute_rotation_matrix_deg(rot_x, rot_y, rot_z)
    return float(np.max(np.abs((pts_mm - pivot_pt_mm) @ R[:, 0])))


def _fit_tandem_curve_plane_angles(
    pts_clean_mm: np.ndarray,
    v_shaft: np.ndarray,
    evecs_all: np.ndarray,
) -> tuple[float, float, float] | None:
    """
    Compute intrinsic (rot_x, rot_y, rot_z) aligning Sagittal plane to the best-fit 2D plane
    containing both the stem and curved tip of a bent intrauterine tandem.
    """
    x_ax = np.array(evecs_all[:, 0], dtype=np.float64)
    if x_ax[0] < 0.0:
        x_ax = -x_ax
    z_ax = v_shaft - float(np.dot(v_shaft, x_ax)) * x_ax
    z_norm = float(np.linalg.norm(z_ax))
    if z_norm <= 1e-6:
        return None
    z_ax /= z_norm
    if z_ax[2] < 0.0:
        z_ax = -z_ax
    y_ax = np.cross(z_ax, x_ax)
    R_pl = np.column_stack([x_ax, y_ax, z_ax])

    rx_pl = float(np.degrees(-math.asin(max(-1.0, min(1.0, float(R_pl[1, 2]))))))
    cos_rx_pl = math.cos(math.radians(rx_pl))
    ry_pl = (
        float(np.degrees(math.asin(max(-1.0, min(1.0, float(R_pl[0, 2]) / cos_rx_pl)))))
        if abs(cos_rx_pl) > 1e-4 else 0.0
    )
    rx_r, ry_r = math.radians(rx_pl), math.radians(ry_pl)
    A_pl = (
        np.array([[math.cos(ry_r), 0.0, math.sin(ry_r)], [0.0, 1.0, 0.0], [-math.sin(ry_r), 0.0, math.cos(ry_r)]])
        @ np.array([[1.0, 0.0, 0.0], [0.0, math.cos(rx_r), -math.sin(rx_r)], [0.0, math.sin(rx_r), math.cos(rx_r)]])
    )
    Rz_pl = A_pl.T @ R_pl
    rz_pl = float(np.degrees(math.atan2(float(Rz_pl[0, 1]), float(Rz_pl[0, 0]))))
    while rz_pl > 90.0:
        rz_pl -= 180.0
    while rz_pl < -90.0:
        rz_pl += 180.0
    return rx_pl, ry_pl, rz_pl


def detect_applicator_orientation(
    vol: np.ndarray,
    spacing: tuple[float, float, float]
) -> dict | None:
    """
    Detects high-density metallic brachytherapy applicator (tandem/metrocolpostat) in 3D volume.
    Calculates primary shaft tilt (rot_x, rot_y), ovoid/bend plane angle (rot_z), and pivot voxel.
    """
    if vol is None or vol.ndim != 3:
        return None

    dy, dx, dz = float(spacing[0]), float(spacing[1]), float(spacing[2])
    n_z, rows, cols = vol.shape

    selected = None
    for thresh in (2000.0, 1850.0):
        cand_mask = vol > thresh
        if int(np.sum(cand_mask)) < 20:
            continue
        cand = _select_central_applicator_track(cand_mask, spacing)
        if cand is not None:
            selected = cand
            break

    if selected is None:
        return None

    best_tr, slice_comps = selected
    clean_pts = best_tr["clean"]
    all_pts = best_tr["all"]

    pts_clean_mm = np.array(
        [[p["x_mm"], p["y_mm"], p["z_mm"]] for p in clean_pts],
        dtype=np.float64,
    )
    pts_all_mm = np.array(
        [[p["x_mm"], p["y_mm"], p["z_mm"]] for p in all_pts],
        dtype=np.float64,
    )

    z_top_mm = float(pts_all_mm[0, 2])
    z_bot_mm = float(pts_all_mm[-1, 2])
    split_z_mm = z_bot_mm + 0.60 * (z_top_mm - z_bot_mm)

    shaft_pts = pts_clean_mm[pts_clean_mm[:, 2] <= split_z_mm]
    if len(shaft_pts) < 3:
        shaft_pts = pts_clean_mm

    mean_shaft = np.mean(shaft_pts, axis=0)
    cov = np.cov(shaft_pts - mean_shaft, rowvar=False)
    _, eigvecs = np.linalg.eigh(cov)
    v_shaft = eigvecs[:, -1]
    if v_shaft[2] < 0:
        v_shaft = -v_shaft

    rot_x = float(np.degrees(-np.arcsin(np.clip(v_shaft[1], -1.0, 1.0))))
    cos_rx = math.cos(math.radians(rot_x))
    if abs(cos_rx) > 1e-4:
        rot_y = float(np.degrees(np.arcsin(np.clip(v_shaft[0] / cos_rx, -1.0, 1.0))))
    else:
        rot_y = 0.0

    t_piv = (split_z_mm - float(mean_shaft[2])) / max(1e-6, float(v_shaft[2]))
    pivot_pt_mm = mean_shaft + t_piv * v_shaft
    pivot_fx = float(np.clip(pivot_pt_mm[0] / dx, 0.0, float(cols - 1)))
    pivot_fy = float(np.clip(pivot_pt_mm[1] / dy, 0.0, float(rows - 1)))
    pivot_fz = float(np.clip(pivot_pt_mm[2] / dz, 0.0, float(n_z - 1)))
    cur_x = int(round(pivot_fx))
    cur_y = int(round(pivot_fy))
    cur_z = int(round(pivot_fz))

    rx = math.radians(rot_x)
    ry = math.radians(rot_y)
    Rx = np.array([[1, 0, 0], [0, math.cos(rx), -math.sin(rx)], [0, math.sin(rx), math.cos(rx)]])
    Ry = np.array([[math.cos(ry), 0, math.sin(ry)], [0, 1, 0], [-math.sin(ry), 0, math.cos(ry)]])
    A = Ry @ Rx

    max_ovoid_z = min(n_z - 1, cur_z + 3)
    ovoid_rad = _estimate_ovoid_plane_angle(
        slice_comps, mean_shaft, v_shaft, A, max_ovoid_z, dz
    )

    mean_all = np.mean(pts_clean_mm, axis=0)
    cov_all = np.cov(pts_clean_mm - mean_all, rowvar=False)
    evals_all, evecs_all = np.linalg.eigh(cov_all)
    is_planar_curve = (
        float(evals_all[1]) >= 2.0
        and float(evals_all[1]) / max(0.01, float(evals_all[0])) >= 15.0
    )

    if ovoid_rad is not None:
        rz_ov = float(np.degrees(ovoid_rad))
        sag_at_ov = _compute_sagittal_plane_dev_max(
            pts_clean_mm, pivot_pt_mm, rot_x, rot_y, rz_ov
        )
        if sag_at_ov <= 1.5 or not is_planar_curve:
            rot_z = rz_ov
        else:
            fitted = _fit_tandem_curve_plane_angles(pts_clean_mm, v_shaft, evecs_all)
            if fitted is not None:
                rot_x, rot_y, rot_z = fitted
                # Nudge toward bilateral ovoids only as far as full tandem visibility stays within 0.8 mm
                diff_deg = (rz_ov - rot_z + 90.0) % 180.0 - 90.0
                best_rz = rot_z
                for frac in (0.5, 0.35, 0.25, 0.15, 0.08):
                    cand_rz = rot_z + diff_deg * frac
                    while cand_rz > 90.0:
                        cand_rz -= 180.0
                    while cand_rz < -90.0:
                        cand_rz += 180.0
                    if _compute_sagittal_plane_dev_max(pts_clean_mm, pivot_pt_mm, rot_x, rot_y, cand_rz) <= 0.8:
                        best_rz = cand_rz
                        break
                rot_z = best_rz
            else:
                rot_z = rz_ov
    elif is_planar_curve:
        fitted = _fit_tandem_curve_plane_angles(pts_clean_mm, v_shaft, evecs_all)
        if fitted is not None:
            rot_x, rot_y, rot_z = fitted
        else:
            rot_z = 0.0
    else:
        rot_z = 0.0

    return {
        "cur_x": cur_x,
        "cur_y": cur_y,
        "cur_z": cur_z,
        "float_cur": [pivot_fx, pivot_fy, pivot_fz],
        "rot_x": round(rot_x, 1),
        "rot_y": round(rot_y, 1),
        "rot_z": round(rot_z, 1),
    }


def export_aligned_volume_slices(
    slice_paths: list[str],
    vol: np.ndarray,
    spacing: tuple[float, float, float],
    rot_x: float,
    rot_y: float,
    rot_z: float,
    float_cur: list[float] | tuple[float, float, float],
    origin_mm: np.ndarray | list[float],
    output_dir: str,
    mode: str = "new",
    series_uid: str | None = None,
    frame_of_reference_uid: str | None = None,
    series_desc: str | None = None,
    file_prefix: str = "DERIVED_ALIGNED_",
    window_center: float | None = None,
    window_width: float | None = None,
    spline_coeffs: np.ndarray | None = None,
    on_progress=None,
    is_cancelled=None,
) -> dict | None:
    """
    Resample a 3D HU volume along rotated axes and write compliant DICOM CT slices
    with a fresh FrameOfReferenceUID and standard axial HFS orientation.
    """
    n_slices = len(slice_paths)
    if n_slices == 0 or vol is None:
        return None

    dy, dx, dz = float(spacing[0]), float(spacing[1]), float(spacing[2])
    _, rows, cols = vol.shape
    origin_arr = np.array(origin_mm, dtype=np.float64)
    fc = [float(float_cur[0]), float(float_cur[1]), float(float_cur[2])]

    R = compute_rotation_matrix_deg(rot_x, rot_y, rot_z)
    c_world = compute_world_cursor_mm(R, origin_arr, fc, (dy, dx, dz))
    cx_rot, cy_rot, cz_rot = float(c_world[0]), float(c_world[1]), float(c_world[2])

    u_ax = (np.arange(cols, dtype=np.float32) - np.float32(fc[0])) * np.float32(dx)
    v_ax = (np.arange(rows, dtype=np.float32) - np.float32(fc[1])) * np.float32(dy)
    uu, vv = np.meshgrid(u_ax, v_ax)

    if spline_coeffs is None or spline_coeffs.shape != vol.shape:
        spline_coeffs = compute_cubic_spline_coeffs(vol)

    new_series_uid = series_uid or generate_uid()
    new_for_uid = frame_of_reference_uid or generate_uid()
    if mode == "new":
        os.makedirs(output_dir, exist_ok=True)

    out_files = []
    final_series_desc = series_desc or "CT (Aligned)"
    inv_dz = np.float32(1.0 / dz)
    inv_dy = np.float32(1.0 / dy)
    inv_dx = np.float32(1.0 / dx)
    coords = np.empty((3, rows, cols), dtype=np.float32)

    for k in range(n_slices):
        if is_cancelled and is_cancelled():
            return None

        in_fp = slice_paths[k]
        if on_progress:
            on_progress(k + 1, n_slices)

        w = (k - fc[2]) * dz
        px = np.float32(cx_rot + w * R[0, 2]) + uu * np.float32(R[0, 0]) + vv * np.float32(R[0, 1])
        py = np.float32(cy_rot + w * R[1, 2]) + uu * np.float32(R[1, 0]) + vv * np.float32(R[1, 1])
        pz = np.float32(cz_rot + w * R[2, 2]) + uu * np.float32(R[2, 0]) + vv * np.float32(R[2, 1])

        coords[0] = pz * inv_dz
        coords[1] = py * inv_dy
        coords[2] = px * inv_dx
        slice_hu = sample_oblique_slice(vol, coords, spline_coeffs=spline_coeffs)

        ds = read_dicom_dataset(in_fp)
        slope = float(getattr(ds, "RescaleSlope", 1.0) or 1.0)
        intercept = float(getattr(ds, "RescaleIntercept", 0.0) or 0.0)

        raw_pixels = np.round((slice_hu - intercept) / slope)
        bit_depth = int(getattr(ds, "BitsAllocated", 16))
        pixel_rep = int(getattr(ds, "PixelRepresentation", 0))

        if pixel_rep == 0:
            raw_pixels = np.clip(raw_pixels, 0, (1 << bit_depth) - 1).astype(np.uint16)
        else:
            min_val = -(1 << (bit_depth - 1))
            max_val = (1 << (bit_depth - 1)) - 1
            raw_pixels = np.clip(raw_pixels, min_val, max_val).astype(np.int16)

        ds.PixelData = raw_pixels.tobytes()
        ds.Rows = rows
        ds.Columns = cols
        ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
        ds.InstanceNumber = k + 1

        if series_desc:
            ds.SeriesDescription = series_desc
        else:
            orig_desc = str(getattr(ds, "SeriesDescription", "CT"))
            if "(Aligned)" not in orig_desc:
                ds.SeriesDescription = f"{orig_desc} (Aligned)"
        final_series_desc = str(ds.SeriesDescription)

        ds.SeriesInstanceUID = new_series_uid
        ds.FrameOfReferenceUID = new_for_uid
        ds.DerivationDescription = format_align_description(rot_x, rot_y, rot_z, origin_arr)
        new_sop_uid = generate_uid()
        ds.SOPInstanceUID = new_sop_uid
        if hasattr(ds, "file_meta") and ds.file_meta is not None:
            ds.file_meta.MediaStorageSOPInstanceUID = new_sop_uid

        if window_center is not None and window_width is not None:
            ds.WindowCenter = int(round(window_center))
            ds.WindowWidth = int(round(window_width))

        if mode == "new":
            try:
                snum = int(getattr(ds, "SeriesNumber", 1))
                ds.SeriesNumber = snum + 100
            except Exception:
                ds.SeriesNumber = 101
            ds.ImageType = ["DERIVED", "SECONDARY", "AXIAL"]
            orig_fname = os.path.basename(in_fp)
            if orig_fname.upper().startswith("DERIVED_"):
                out_fname = f"{file_prefix}{orig_fname.split('_', 2)[-1]}"
            else:
                out_fname = f"{file_prefix}{orig_fname}"
            out_fp = os.path.join(output_dir, out_fname)
        else:
            out_fp = in_fp

        ds.save_as(out_fp)
        out_files.append(out_fp)

    return {
        "mode": mode,
        "output_dir": output_dir,
        "files": out_files,
        "count": len(out_files),
        "series_uid": new_series_uid,
        "frame_of_reference_uid": new_for_uid,
        "series_desc": final_series_desc,
        "align_angles": (float(rot_x), float(rot_y), float(rot_z)),
        "align_origin_mm": [float(origin_arr[0]), float(origin_arr[1]), float(origin_arr[2])],
    }

