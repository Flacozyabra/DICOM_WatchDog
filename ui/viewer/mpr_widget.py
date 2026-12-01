from __future__ import annotations

import os
import math
import time
import atexit
import threading
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from scipy.ndimage import distance_transform_edt, map_coordinates

from PyQt6.QtCore import Qt, pyqtSignal, QPoint, QPointF, QRect, QRectF, QLineF, QThread, QEvent, QTimer
from PyQt6.QtWidgets import (
    QWidget, QGridLayout, QFrame, QSizePolicy, QMenu, QMessageBox,
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton
)
from PyQt6.QtGui import (
    QPainter, QPen, QColor, QFont, QPixmap, QImage,
    QBrush, QPolygonF, QPainterPath
)

from core.locale_utils import tr_ui
from core.postprocessing.aligned import (
    compute_cubic_spline_coeffs,
    compute_rotation_matrix_deg,
    compute_world_cursor_mm as _compute_world_cursor_mm,
    detect_applicator_orientation,
    export_aligned_volume_slices,
    load_ct_volume_data,
    resample_slice_z_isotropic,
    sample_oblique_slice,
    validate_aligned_export_geometry,
)
from ui.settings_tabs.settings_utils import apply_dark_title_bar
from themes.theme_manager import button_qss
from .canvas import draw_ruler_overlay
from .parsers import marching_squares_2d_segments


# Safe Qt constants for both PyQt6 and PyQt5
ALIGN_CENTER = Qt.AlignmentFlag.AlignCenter if hasattr(Qt, "AlignmentFlag") else Qt.AlignCenter
ALIGN_LEFT = Qt.AlignmentFlag.AlignLeft if hasattr(Qt, "AlignmentFlag") else Qt.AlignLeft
ALIGN_RIGHT = Qt.AlignmentFlag.AlignRight if hasattr(Qt, "AlignmentFlag") else Qt.AlignRight
CURSOR_CROSS = Qt.CursorShape.CrossCursor if hasattr(Qt, "CursorShape") else Qt.CrossCursor
CURSOR_HAND = Qt.CursorShape.PointingHandCursor if hasattr(Qt, "CursorShape") else Qt.PointingHandCursor
CURSOR_SIZEALL = Qt.CursorShape.SizeAllCursor if hasattr(Qt, "CursorShape") else Qt.SizeAllCursor
CURSOR_SIZEVER = Qt.CursorShape.SizeVerCursor if hasattr(Qt, "CursorShape") else Qt.SizeVerCursor
CURSOR_SIZEHOR = Qt.CursorShape.SizeHorCursor if hasattr(Qt, "CursorShape") else Qt.SizeHorCursor
BTN_LEFT = Qt.MouseButton.LeftButton if hasattr(Qt, "MouseButton") else Qt.LeftButton
BTN_MIDDLE = Qt.MouseButton.MiddleButton if hasattr(Qt, "MouseButton") else Qt.MiddleButton
BTN_RIGHT = Qt.MouseButton.RightButton if hasattr(Qt, "MouseButton") else Qt.RightButton
PEN_SOLID = Qt.PenStyle.SolidLine if hasattr(Qt, "PenStyle") else Qt.SolidLine
PEN_DASH = Qt.PenStyle.DashLine if hasattr(Qt, "PenStyle") else Qt.DashLine
NO_BRUSH = Qt.BrushStyle.NoBrush if hasattr(Qt, "BrushStyle") else Qt.NoBrush
CAP_SQUARE = Qt.PenCapStyle.SquareCap if hasattr(Qt, "PenCapStyle") else Qt.SquareCap
JOIN_ROUND = Qt.PenJoinStyle.RoundJoin if hasattr(Qt, "PenJoinStyle") else Qt.RoundJoin
RENDER_SMOOTH = (
    QPainter.RenderHint.SmoothPixmapTransform
    if hasattr(QPainter, "RenderHint")
    else QPainter.SmoothPixmapTransform
)
RENDER_AA = (
    QPainter.RenderHint.Antialiasing
    if hasattr(QPainter, "RenderHint")
    else QPainter.Antialiasing
)

# Projection Plane Constants
PLANE_AXIAL = "axial"       # XY plane (indexed by Z)
PLANE_CORONAL = "coronal"   # XZ plane (indexed by Y)
PLANE_SAGITTAL = "sagittal" # YZ plane (indexed by X)

# Color Scheme for MPR Orthogonal Crosshairs
COLOR_AXIAL = QColor("#38BDF8")     # Cyan/Blue (Z plane)
COLOR_CORONAL = QColor("#4ADE80")   # Green (Y plane)
COLOR_SAGITTAL = QColor("#FB923C")  # Orange/Coral (X plane)


_MPR_EXEC_LOCK = threading.Lock()
_MPR_EXEC: ThreadPoolExecutor | None = None


def _get_mpr_executor() -> ThreadPoolExecutor:
    """Return shared lazy thread pool for pure NumPy/SciPy MPR slice and contour math."""
    global _MPR_EXEC
    with _MPR_EXEC_LOCK:
        if _MPR_EXEC is None:
            workers = min(4, max(2, os.cpu_count() or 4))
            _MPR_EXEC = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mpr_render")
        return _MPR_EXEC


@atexit.register
def _shutdown_mpr_executor() -> None:
    global _MPR_EXEC
    with _MPR_EXEC_LOCK:
        ex = _MPR_EXEC
        _MPR_EXEC = None
    if ex is not None:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            ex.shutdown(wait=False)


class MprVolumeLoaderWorker(QThread):
    """
    Background worker that builds 3D CT volume(s) from DICOM slice files
    with progress reporting.
    Emits progress_signal(int, int, str), finished_signal(object, object), error_signal(str).
    """
    progress_signal = pyqtSignal(int, int, str)
    finished_signal = pyqtSignal(object, object)
    error_signal = pyqtSignal(str)

    def __init__(
        self,
        files_orig: list,
        files_derived: list = None,
        need_orig: bool = True,
        need_derived: bool = False,
        structures: dict = None,
        enabled_structures: set = None,
        show_structures: bool = True,
        parent=None
    ) -> None:
        super().__init__(parent)
        self.files_orig = list(files_orig) if files_orig else []
        self.files_derived = list(files_derived) if files_derived else []
        self.need_orig = need_orig
        self.need_derived = need_derived
        self.structures = structures or {}
        self.enabled_structures = set(enabled_structures) if enabled_structures else set()
        self.show_structures = bool(show_structures)
        self.spline_orig = None
        self.spline_derived = None
        self.structure_cache = None
        self._is_cancelled = False

    def cancel(self) -> None:
        self._is_cancelled = True

    def run(self) -> None:
        try:
            res_orig = None
            res_derived = None

            total_stages = (1 if self.need_orig else 0) + (1 if self.need_derived else 0)
            if total_stages == 0:
                self.finished_signal.emit(None, None)
                return

            if self.need_orig:
                def on_p_orig(cur: int, tot: int) -> None:
                    if total_stages == 2:
                        pct = int((cur / tot) * 40)
                    else:
                        pct = int((cur / tot) * 75)
                    msg = tr_ui("loading_dicom_files", cur, tot)
                    self.progress_signal.emit(pct, 100, msg)

                res_orig = load_ct_volume_data(
                    self.files_orig,
                    on_progress=on_p_orig,
                    is_cancelled=lambda: self._is_cancelled
                )
                if self._is_cancelled:
                    return
                if res_orig is not None:
                    self.progress_signal.emit(42 if total_stages == 2 else 80, 100, tr_ui("main_progress_launch") or "Preparing MPR...")
                    self.spline_orig = compute_cubic_spline_coeffs(res_orig[0])
                    if self._is_cancelled:
                        return
                    if self.structures and self.show_structures and self.enabled_structures:
                        self.structure_cache = MprStructureCache(
                            self.structures, res_orig[0].shape, res_orig[1], res_orig[2]
                        )
                        base_s = 45 if total_stages == 2 else 85
                        span_s = 5 if total_stages == 2 else 14
                        self.structure_cache.prebuild(
                            self.enabled_structures,
                            on_progress=lambda idx, tot: self.progress_signal.emit(
                                base_s + int((idx / max(1, tot)) * span_s),
                                100,
                                tr_ui("loading_rtstruct_data") or "Preparing structures...",
                            ),
                            is_cancelled=lambda: self._is_cancelled,
                        )
                        if self._is_cancelled:
                            return

            if self.need_derived:
                def on_p_der(cur: int, tot: int) -> None:
                    if total_stages == 2:
                        pct = 50 + int((cur / tot) * 42)
                    else:
                        pct = int((cur / tot) * 85)
                    msg = tr_ui("loading_dicom_files", cur, tot)
                    self.progress_signal.emit(pct, 100, msg)

                res_derived = load_ct_volume_data(
                    self.files_derived,
                    on_progress=on_p_der,
                    is_cancelled=lambda: self._is_cancelled
                )
                if self._is_cancelled:
                    return
                if res_derived is not None:
                    self.progress_signal.emit(95, 100, tr_ui("main_progress_launch") or "Preparing MPR...")
                    self.spline_derived = compute_cubic_spline_coeffs(res_derived[0])
                    if self._is_cancelled:
                        return

            self.progress_signal.emit(100, 100, tr_ui("main_progress_launch") if tr_ui("main_progress_launch") else "Ready")
            self.finished_signal.emit(res_orig, res_derived)
        except Exception as e:
            self.error_signal.emit(str(e))


def show_dark_message_box(
    parent: QWidget | None,
    title: str,
    text: str,
    icon: QMessageBox.Icon = QMessageBox.Icon.Information,
    buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok
) -> QMessageBox.StandardButton:
    """
    Shows a dark-themed modal message box with Windows DWM dark title bar.
    """
    dlg = QMessageBox(parent)
    dlg.setIcon(icon)
    dlg.setWindowTitle(title)
    dlg.setText(text)
    dlg.setStandardButtons(buttons)
    apply_dark_title_bar(dlg)
    dlg.setStyleSheet(
        """
        QMessageBox {
            background-color: #202020;
            font-family: 'Segoe UI', -apple-system, Roboto, sans-serif;
        }
        QLabel {
            background-color: transparent;
            border: none;
            color: #ffffff;
            font-size: 13px;
        }
        """
        + button_qss("primary", padding="6px 18px", font_size=13, extra_rules="min-width: 72px;")
    )
    return dlg.exec()


_DARK_MPR_DIALOG_QSS = """
    QDialog {
        background-color: #202020;
        color: #ffffff;
        font-family: 'Segoe UI', -apple-system, Roboto, sans-serif;
    }
    QLabel {
        background-color: transparent;
        border: none;
        color: #ffffff;
    }
    QFrame#mprSaveInfoCard {
        background-color: #161616;
        border: 1px solid #2d2d2d;
        border-radius: 8px;
    }
"""

_BTN_PRIMARY_QSS = button_qss("primary", padding="10px 14px", font_size=13, font_weight="600")

_BTN_SECONDARY_QSS = button_qss("neutral", padding="10px 14px", font_size=13, font_weight="600")


class MprExportChoiceDialog(QDialog):
    """
    Dark-themed modal dialog prompting user whether to replace original CT
    or save aligned series as a new DICOM series.
    """
    def __init__(
        self,
        parent: QWidget | None,
        rot_x: float,
        rot_y: float,
        rot_z: float,
        n_slices: int
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr_ui("viewer_mpr_save_title"))
        self.setMinimumWidth(440)
        self.selected_action = None  # "replace", "new", or None

        apply_dark_title_bar(self)
        self.setStyleSheet(_DARK_MPR_DIALOG_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title_lbl = QLabel(tr_ui("viewer_mpr_save_header"), self)
        title_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title_lbl)

        info_card = QFrame(self)
        info_card.setObjectName("mprSaveInfoCard")
        info_layout = QVBoxLayout(info_card)
        info_layout.setContentsMargins(14, 12, 14, 12)
        info_lbl = QLabel(
            tr_ui("viewer_mpr_save_info", rot_z, rot_y, rot_x, n_slices),
            info_card
        )
        info_lbl.setStyleSheet("font-size: 13px; color: #d4d4d8;")
        info_lbl.setWordWrap(True)
        info_layout.addWidget(info_lbl)
        layout.addWidget(info_card)

        btn_new = QPushButton(tr_ui("viewer_mpr_save_new"), self)
        btn_new.setCursor(CURSOR_HAND)
        btn_new.setStyleSheet(
            button_qss("primary", padding="10px 14px", font_size=13, font_weight="600", extra_rules="text-align: left;")
        )
        btn_new.setToolTip(tr_ui("viewer_mpr_save_new_tip"))
        btn_new.clicked.connect(self._on_new)
        layout.addWidget(btn_new)

        btn_replace = QPushButton(tr_ui("viewer_mpr_save_replace"), self)
        btn_replace.setCursor(CURSOR_HAND)
        btn_replace.setStyleSheet(
            button_qss("danger_subtle", padding="10px 14px", font_size=13, font_weight="600", extra_rules="text-align: left;")
        )
        btn_replace.setToolTip(tr_ui("viewer_mpr_save_replace_tip"))
        btn_replace.clicked.connect(self._on_replace)
        layout.addWidget(btn_replace)

        bottom_row = QHBoxLayout()
        bottom_row.addStretch()
        btn_cancel = QPushButton(tr_ui("btn_cancel"), self)
        btn_cancel.setCursor(CURSOR_HAND)
        btn_cancel.setFixedHeight(32)
        btn_cancel.setMinimumWidth(96)
        btn_cancel.setStyleSheet(
            button_qss("neutral", padding="4px 16px", font_size=13)
        )
        btn_cancel.clicked.connect(self.reject)
        bottom_row.addWidget(btn_cancel)
        layout.addLayout(bottom_row)

    def _on_replace(self) -> None:
        self.selected_action = "replace"
        self.accept()

    def _on_new(self) -> None:
        self.selected_action = "new"
        self.accept()


class MprAfterSaveDialog(QDialog):
    """
    Dark-themed modal dialog allowing the user to pick how to display the study
    after saving a new aligned CT series: Original, Split, or Aligned.
    """
    def __init__(
        self,
        parent: QWidget | None,
        n_slices: int,
        out_dir: str
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr_ui("viewer_mpr_save_done_title"))
        self.setMinimumWidth(460)
        self.selected_mode = None

        apply_dark_title_bar(self)
        self.setStyleSheet(_DARK_MPR_DIALOG_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title_lbl = QLabel(tr_ui("viewer_mpr_save_done_header"), self)
        title_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title_lbl)

        info_card = QFrame(self)
        info_card.setObjectName("mprSaveInfoCard")
        info_layout = QVBoxLayout(info_card)
        info_layout.setContentsMargins(14, 12, 14, 12)
        info_lbl = QLabel(tr_ui("viewer_mpr_save_done_new", n_slices, out_dir), info_card)
        info_lbl.setStyleSheet("font-size: 13px; color: #d4d4d8;")
        info_lbl.setWordWrap(True)
        info_layout.addWidget(info_lbl)
        layout.addWidget(info_card)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        choices = (
            (tr_ui("viewer_mode_orig") or "Original", "original", _BTN_SECONDARY_QSS),
            (tr_ui("viewer_mode_side") or "Split", "side_by_side", _BTN_PRIMARY_QSS),
            (tr_ui("viewer_mpr_mode_aligned") or "Aligned", "processed", _BTN_PRIMARY_QSS),
        )
        for label, mode_val, qss in choices:
            btn = QPushButton(label, self)
            btn.setCursor(CURSOR_HAND)
            btn.setMinimumHeight(36)
            btn.setStyleSheet(qss)
            btn.clicked.connect(lambda _checked=False, m=mode_val: self._choose(m))
            btn_row.addWidget(btn, 1)
        layout.addLayout(btn_row)

    def _choose(self, mode_val: str) -> None:
        self.selected_mode = mode_val
        self.accept()


class MprExportAlignedWorker(QThread):
    """
    Background worker that resamples 3D CT volume along aligned MPR axes
    and writes standard axial DICOM slices for Varian Eclipse TPS.
    """
    progress_signal = pyqtSignal(int, int, str)
    finished_signal = pyqtSignal(dict)
    error_signal = pyqtSignal(str)

    def __init__(
        self,
        slice_paths: list[str],
        vol: np.ndarray,
        spacing: tuple[float, float, float],
        rot_x: float,
        rot_y: float,
        rot_z: float,
        cur_x: int,
        cur_y: int,
        cur_z: int,
        mode: str,
        parent=None,
        origin_mm: np.ndarray | list[float] | None = None,
        float_cur: list[float] | tuple[float, float, float] | None = None,
        spline_coeffs: np.ndarray | None = None
    ) -> None:
        super().__init__(parent)
        self.slice_paths = list(slice_paths)
        self.vol = vol
        self.spacing = tuple(spacing)
        self.rot_x = float(rot_x)
        self.rot_y = float(rot_y)
        self.rot_z = float(rot_z)
        self.cur_x = int(cur_x)
        self.cur_y = int(cur_y)
        self.cur_z = int(cur_z)
        self.mode = mode
        self.origin_mm = np.array(origin_mm, dtype=np.float64) if origin_mm is not None else np.zeros(3, dtype=np.float64)
        self.float_cur = list(float_cur) if float_cur is not None else [float(self.cur_x), float(self.cur_y), float(self.cur_z)]
        self.spline_coeffs = spline_coeffs
        self._is_cancelled = False

    def cancel(self) -> None:
        self._is_cancelled = True

    def run(self) -> None:
        try:
            n_slices = len(self.slice_paths)
            if n_slices == 0 or self.vol is None:
                self.error_signal.emit(tr_ui("viewer_mpr_no_export_data"))
                return

            geom_ok, geom_err = validate_aligned_export_geometry(self.slice_paths, self.vol)
            if not geom_ok:
                self.error_signal.emit(geom_err)
                return

            spline_coeffs = self.spline_coeffs
            if spline_coeffs is None or spline_coeffs.shape != self.vol.shape:
                self.progress_signal.emit(0, n_slices, tr_ui("main_progress_launch") or "Preparing...")
                spline_coeffs = compute_cubic_spline_coeffs(self.vol)

            study_dir = os.path.dirname(self.slice_paths[0])
            res = export_aligned_volume_slices(
                slice_paths=self.slice_paths,
                vol=self.vol,
                spacing=self.spacing,
                rot_x=self.rot_x,
                rot_y=self.rot_y,
                rot_z=self.rot_z,
                float_cur=self.float_cur,
                origin_mm=self.origin_mm,
                output_dir=study_dir,
                mode=self.mode,
                spline_coeffs=spline_coeffs,
                on_progress=lambda cur, tot: self.progress_signal.emit(cur, tot, f"{cur} / {tot}"),
                is_cancelled=lambda: self._is_cancelled,
            )
            if res is not None:
                self.finished_signal.emit(res)

        except Exception as e:
            self.error_signal.emit(str(e))


def build_ct_volume(sorted_files: list) -> tuple[np.ndarray, list[float], tuple[float, float, float]] | None:
    """
    Synchronous fallback for building 3D HU volume from CT DICOM files.
    Returns (vol, ipp0, (dy, dx, dz)) or None.
    """
    return load_ct_volume_data(sorted_files)


def _rasterize_polygons_centered(
    polys_vox: list[np.ndarray],
    bh: int,
    bw: int,
    x_start: int,
    y_start: int,
) -> np.ndarray:
    """
    Rasterize 2D voxel-space polygons onto a (bh, bw) boolean mask sampled at
    pixel-box centers (c + 0.5, r + 0.5) using odd-even scanline parity.
    """
    mask = np.zeros((bh, bw), dtype=bool)
    if not polys_vox or bh <= 0 or bw <= 0:
        return mask

    for arr in polys_vox:
        if len(arr) < 3:
            continue
        x0 = arr[:, 0]
        y0 = arr[:, 1]
        r_min = max(0, int(math.floor(float(y0.min()) - float(y_start) - 0.5)))
        r_max = min(bh, int(math.ceil(float(y0.max()) - float(y_start) - 0.5)) + 1)
        if r_max <= r_min:
            continue
        x1 = np.roll(x0, -1)
        y1 = np.roll(y0, -1)
        dy = y1 - y0
        valid = np.abs(dy) > 1e-9
        if not np.any(valid):
            continue
        x0, y0, x1, y1, dy = x0[valid], y0[valid], x1[valid], y1[valid], dy[valid]
        ys_sub = np.arange(r_min, r_max, dtype=np.float64)[:, None] + 0.5 + float(y_start)
        cond = ((y0[None, :] <= ys_sub) & (ys_sub < y1[None, :])) | ((y1[None, :] <= ys_sub) & (ys_sub < y0[None, :]))
        for local_r in range(r_max - r_min):
            idx = np.where(cond[local_r])[0]
            if idx.size == 0:
                continue
            r = r_min + local_r
            xs = x0[idx] + (r + 0.5 + float(y_start) - y0[idx]) * (x1[idx] - x0[idx]) / dy[idx]
            xs.sort()
            for k in range(0, len(xs) - 1, 2):
                c0 = max(0, int(math.ceil(xs[k] - float(x_start) - 0.5)))
                c1 = min(bw, int(math.ceil(xs[k + 1] - float(x_start) - 0.5)))
                if c1 > c0:
                    mask[r, c0:c1] ^= True

    if not np.any(mask):
        for arr in polys_vox:
            for pt in arr:
                cx = max(0, min(bw - 1, int(round(float(pt[0]) - float(x_start) - 0.5))))
                cy = max(0, min(bh - 1, int(round(float(pt[1]) - float(y_start) - 0.5))))
                mask[cy, cx] = True
    return mask


class MprStructureCache:
    """
    Lazy 3D Signed Distance Field (SDF) cache for RTSTRUCT ROIs in the original CT frame.
    Shared across MPR viewports and Split/Aligned views to avoid duplicate rasterization.
    """

    def __init__(
        self,
        structures: dict,
        vol_shape: tuple[int, int, int],
        ipp0: list[float],
        spacing: tuple[float, float, float],
    ) -> None:
        self.structures = structures or {}
        self.vol_shape = tuple(int(v) for v in vol_shape)
        self.ipp0 = [float(ipp0[0]), float(ipp0[1]), float(ipp0[2])]
        self.spacing = (float(spacing[0]), float(spacing[1]), float(spacing[2]))
        self._entries: dict[int, dict] = {}
        self._lock = threading.Lock()

    def matches(
        self,
        structures: dict,
        vol_shape: tuple[int, int, int],
        ipp0: list[float],
        spacing: tuple[float, float, float],
    ) -> bool:
        return (
            self.structures is structures
            and self.vol_shape == tuple(int(v) for v in vol_shape)
            and self.ipp0 == [float(ipp0[0]), float(ipp0[1]), float(ipp0[2])]
            and self.spacing == (float(spacing[0]), float(spacing[1]), float(spacing[2]))
        )

    def has_roi_entry(self, roi_num: int) -> bool:
        with self._lock:
            return roi_num in self._entries

    def get_roi_entry(self, roi_num: int) -> dict | None:
        with self._lock:
            if roi_num in self._entries:
                return self._entries[roi_num]
        roi_data = self.structures.get(roi_num)
        if not roi_data:
            return None
        entry = self._build_roi_entry(roi_data)
        with self._lock:
            return self._entries.setdefault(roi_num, entry)

    def prebuild(self, enabled_names: set | None = None, on_progress=None, is_cancelled=None) -> None:
        """Precompute 3D SDF cache entries for enabled ROIs (safe to call on worker thread)."""
        target_nums = [
            roi_num for roi_num, roi_data in self.structures.items()
            if enabled_names is None or roi_data.get("name", "") in enabled_names
        ]
        total = len(target_nums)
        for idx, roi_num in enumerate(target_nums):
            if is_cancelled and is_cancelled():
                return
            self.get_roi_entry(roi_num)
            if on_progress:
                on_progress(idx + 1, total)

    def _build_roi_entry(self, roi_data: dict) -> dict:
        dy, dx, dz = self.spacing
        ipp0_x, ipp0_y, ipp0_z = self.ipp0
        contours = roi_data.get("contours", [])

        slice_polys: dict[int, list[np.ndarray]] = {}
        pois_mm: list[np.ndarray] = []
        min_vx = float("inf")
        max_vx = float("-inf")
        min_vy = float("inf")
        max_vy = float("-inf")

        for contour in contours:
            pts = contour.get("points")
            if not pts:
                continue
            arr = np.asarray(pts, dtype=np.float64)
            if arr.ndim != 2 or arr.shape[1] < 3:
                continue
            if len(arr) == 1:
                pois_mm.append(np.array([
                    arr[0, 0] - ipp0_x,
                    arr[0, 1] - ipp0_y,
                    arr[0, 2] - ipp0_z,
                ], dtype=np.float64))
                continue
            if len(arr) < 3:
                continue

            z_val = float(contour.get("z", arr[0, 2]))
            iz = int(round((z_val - ipp0_z) / dz))
            vx = (arr[:, 0] - ipp0_x) / dx
            vy = (arr[:, 1] - ipp0_y) / dy

            min_vx = min(min_vx, float(vx.min()))
            max_vx = max(max_vx, float(vx.max()))
            min_vy = min(min_vy, float(vy.min()))
            max_vy = max(max_vy, float(vy.max()))

            poly_vox = np.column_stack((vx, vy))
            slice_polys.setdefault(iz, []).append(poly_vox)

        if not slice_polys:
            return {
                "has_sdf": False,
                "pois_mm": pois_mm,
            }

        x_start = int(math.floor(min_vx)) - 2
        x_end = int(math.ceil(max_vx)) + 2
        y_start = int(math.floor(min_vy)) - 2
        y_end = int(math.ceil(max_vy)) + 2
        min_iz = min(slice_polys.keys())
        max_iz = max(slice_polys.keys())
        z_start = min_iz - 1
        z_end = max_iz + 1

        bw = max(4, x_end - x_start + 1)
        bh = max(4, y_end - y_start + 1)
        bz = max(3, z_end - z_start + 1)

        sdf_vol = np.empty((bz, bh, bw), dtype=np.float32)
        filled_flags = [False] * bz

        def _compute_slice_sdf(item: tuple[int, list[np.ndarray]]) -> tuple[int, np.ndarray]:
            iz, polys = item
            mask_2d = _rasterize_polygons_centered(polys, bh, bw, x_start, y_start)
            d_out = distance_transform_edt(~mask_2d, sampling=(dy, dx))
            d_in = distance_transform_edt(mask_2d, sampling=(dy, dx))
            return iz - z_start, (d_out - d_in).astype(np.float32)

        items = list(slice_polys.items())
        if len(items) >= 12 and (bh * bw) >= 16000:
            workers = min(4, max(2, os.cpu_count() or 2))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for kz, slice_sdf in pool.map(_compute_slice_sdf, items):
                    sdf_vol[kz] = slice_sdf
                    filled_flags[kz] = True
        else:
            for item in items:
                kz, slice_sdf = _compute_slice_sdf(item)
                sdf_vol[kz] = slice_sdf
                filled_flags[kz] = True

        # Cap boundary / skipped slices so zero-crossing closes at +/- 0.5*dz from contoured slices
        fallback_pos = np.float32(max(dz * 2.0, 4.0))
        for kz in range(bz):
            if filled_flags[kz]:
                continue
            neighbors = []
            if kz > 0 and filled_flags[kz - 1]:
                neighbors.append(sdf_vol[kz - 1])
            if kz + 1 < bz and filled_flags[kz + 1]:
                neighbors.append(sdf_vol[kz + 1])
            if neighbors:
                ref = neighbors[0] if len(neighbors) == 1 else np.minimum(neighbors[0], neighbors[1])
                sdf_vol[kz] = np.where(ref < 0.0, -ref, np.maximum(ref, np.float32(dz))).astype(np.float32)
            else:
                sdf_vol[kz].fill(fallback_pos)

        bx0 = float(x_start) * dx
        bx1 = float(x_end + 1) * dx
        by0 = float(y_start) * dy
        by1 = float(y_end + 1) * dy
        bz0 = float(z_start) * dz
        bz1 = float(z_end) * dz
        bbox_corners_mm = np.array([
            [bx0, by0, bz0],
            [bx1, by0, bz0],
            [bx0, by1, bz0],
            [bx1, by1, bz0],
            [bx0, by0, bz1],
            [bx1, by0, bz1],
            [bx0, by1, bz1],
            [bx1, by1, bz1],
        ], dtype=np.float64)

        return {
            "has_sdf": True,
            "sdf_vol": sdf_vol,
            "x_start": x_start,
            "y_start": y_start,
            "z_start": z_start,
            "bbox_corners_mm": bbox_corners_mm,
            "pois_mm": pois_mm,
        }


class MprSliceWidget(QWidget):
    """
    Individual viewport for rendering one orthogonal plane (Axial, Coronal, or Sagittal).
    Maintains physical pixel aspect ratio, crosshair overlay, synchronous zoom/pan,
    and interactive cyclic navigation.
    """
    cursor_moved = pyqtSignal(int, int, int) # (cur_x, cur_y, cur_z)
    slice_scrolled = pyqtSignal(int, int, int)
    zoom_changed = pyqtSignal(float)
    pan_changed = pyqtSignal(QPointF)
    pan_delta_requested = pyqtSignal(str, float, float) # (plane_type, dx, dy)
    rotation_changed = pyqtSignal(str, float) # (plane_type, angle)
    rotation_finished = pyqtSignal(str) # (plane_type)
    double_clicked = pyqtSignal(str) # plane_type
    cycle_plane_requested = pyqtSignal()
    window_changed = pyqtSignal(float, float) # (window_width, window_center)

    def __init__(self, plane_type: str, parent: QWidget = None) -> None:
        super().__init__(parent)
        self.plane_type = plane_type
        self.vol = None
        self.spline_coeffs = None
        self.ipp0 = [0.0, 0.0, 0.0]
        self.spacing = (1.0, 1.0, 1.0) # (dy, dx, dz)

        self.cur_x = 0
        self.cur_y = 0
        self.cur_z = 0

        self.window_width = 400.0
        self.window_center = 40.0

        self.zoom_factor = 1.0
        self.pan_mm = QPointF(0, 0)
        self.pan_offset = QPointF(0, 0)
        self.axis_mm = [0.0, 0.0, 0.0]
        self.rotation_angle = 0.0
        self.rot_matrix = np.eye(3, dtype=np.float64)
        self.frame_origin_mm = np.zeros(3, dtype=np.float64)
        self._float_cur = [0.0, 0.0, 0.0]

        self.current_pixmap = None
        self._target_rect = QRectF()
        self._is_panning = False
        self._pan_start = None
        self._is_rotating = False
        self._is_wheel_rotating = False
        self._is_wheel_scrolling = False
        self._slice_is_draft = False
        self._rendered_axis_float: float | None = None
        self._rendered_axis_int: int | None = None
        self._rot_start_angle = 0.0
        self._mouse_start_rad = 0.0
        self._coord_buf: np.ndarray | None = None
        self._idx_cache: dict = {}
        self._lin_cache: dict = {}
        self._dragging_axis = None  # None, "horizontal", "vertical", "both"
        self._handle_h_left = QRectF()
        self._handle_h_right = QRectF()
        self._handle_v_top = QRectF()
        self._handle_v_bottom = QRectF()
        self._last_pivot = QPointF(0, 0)
        self._rot_pill_rect = QRectF()
        self._context_menu_shown = False
        self.osd_visible: bool = True
        self.ruler_active: bool = False
        self.hu_active: bool = False
        self._windowing_active: bool = False
        self._win_last_pos: QPointF | None = None
        self._cached_slice_hu: np.ndarray | None = None
        self.smooth_rendering: bool = True
        self.isotropic_sampling: bool = True
        self.adaptive_quality: bool = True
        self.draft_scale: float = 1.0
        self.draft_grid_cap: int = 128
        self.draft_aa: bool = True
        self._iso_z_cache: dict = {}
        self._ruler_drawing: bool = False
        self._ruler_norm_pts: tuple[tuple[float, float], tuple[float, float]] | None = None
        self._ruler_close_rect: QRect | None = None

        self.structures: dict = {}
        self.enabled_structures: set = set()
        self.show_structures_globally: bool = True
        self.structure_cache: MprStructureCache | None = None
        self.align_rot_matrix: np.ndarray | None = None
        self.align_origin_mm: np.ndarray | None = None
        self._contours_dirty: bool = True
        self._cached_contour_drawables: list = []
        self._contour_donor: MprSliceWidget | None = None
        self._contour_ready_peer: MprSliceWidget | None = None

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus if hasattr(Qt, "FocusPolicy") else Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setCursor(CURSOR_CROSS)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("MprSliceWidget { background-color: #000000; border: none; }")

    def set_osd_visible(self, visible: bool) -> None:
        self.osd_visible = bool(visible)
        self.update()

    def set_ruler_active(self, active: bool) -> None:
        self.ruler_active = bool(active)
        if not self.ruler_active:
            self._ruler_drawing = False
            self._ruler_close_rect = None
        else:
            self._dragging_axis = None
            self.setCursor(CURSOR_CROSS)
        self.update()

    def set_hu_active(self, active: bool) -> None:
        """Enable or disable left-drag window/level (HU contrast) adjustment."""
        self.hu_active = bool(active)
        if not self.hu_active:
            self._windowing_active = False
            self._win_last_pos = None
        else:
            self._dragging_axis = None
            self.setCursor(CURSOR_CROSS)
        self.update()

    def set_smooth_rendering(self, enabled: bool) -> None:
        """Enable or disable smooth pixmap scaling on slice paint."""
        self.smooth_rendering = bool(enabled)
        self.update()

    def set_isotropic_sampling(self, enabled: bool) -> None:
        """Enable or disable cubic B-spline Z-resampling for thick-slice MPR planes."""
        enabled = bool(enabled)
        if self.isotropic_sampling == enabled:
            return
        self.isotropic_sampling = enabled
        if self.vol is not None and self.plane_type in (PLANE_CORONAL, PLANE_SAGITTAL):
            self.refresh_slice(draft=False)

    def set_adaptive_quality(self, enabled: bool) -> None:
        """Enable or disable adaptive draft quality during interactive rotation/pan."""
        enabled = bool(enabled)
        if self.adaptive_quality == enabled:
            return
        self.adaptive_quality = enabled
        if not self.adaptive_quality and getattr(self, "_slice_is_draft", False) and self.vol is not None:
            self.refresh_slice(draft=False)

    def set_draft_profile(self, draft_scale: float, grid_cap: int, use_aa: bool) -> None:
        self.draft_scale = max(0.25, min(1.0, float(draft_scale)))
        self.draft_grid_cap = max(32, min(192, int(grid_cap)))
        self.draft_aa = bool(use_aa)

    def _screen_to_target_norm(self, pt: QPointF) -> tuple[float, float]:
        rect = self._target_rect
        fx = (pt.x() - rect.left()) / max(1.0, rect.width())
        fy = (pt.y() - rect.top()) / max(1.0, rect.height())
        return float(fx), float(fy)

    def _target_norm_to_screen(self, fx: float, fy: float) -> QPointF:
        rect = self._target_rect
        return QPointF(rect.left() + fx * rect.width(), rect.top() + fy * rect.height())

    def set_rotation_matrix(
        self,
        rot_matrix: np.ndarray,
        angle: float,
        frame_origin_mm: np.ndarray | None = None,
        draft: bool = False,
        refresh: bool = True,
    ) -> None:
        self.rot_matrix = rot_matrix
        if frame_origin_mm is not None:
            self.frame_origin_mm = np.array(frame_origin_mm, dtype=np.float64)
        norm_angle = angle % 360.0
        if norm_angle > 180.0:
            norm_angle -= 360.0
        elif norm_angle < -180.0:
            norm_angle += 360.0
        if abs(norm_angle) < 0.05:
            norm_angle = 0.0
        else:
            norm_angle = round(norm_angle, 1)
        self.rotation_angle = norm_angle
        self._contours_dirty = True
        if refresh:
            self.refresh_slice(draft=draft)

    def set_rotation(self, angle: float) -> None:
        norm_angle = angle % 360.0
        if norm_angle > 180.0:
            norm_angle -= 360.0
        elif norm_angle < -180.0:
            norm_angle += 360.0
        if abs(norm_angle) < 0.05:
            norm_angle = 0.0
        else:
            norm_angle = round(norm_angle, 1)
        if abs(self.rotation_angle - norm_angle) > 1e-4:
            self.rotation_angle = norm_angle
            self.rotation_changed.emit(self.plane_type, self.rotation_angle)

    def event(self, event: QEvent) -> bool:
        event_type = event.type()
        key_press_type = getattr(QEvent.Type, "KeyPress", getattr(QEvent, "KeyPress", None))
        if event_type == key_press_type:
            modifiers = event.modifiers()
            is_ctrl = bool(
                (modifiers & Qt.KeyboardModifier.ControlModifier) if hasattr(Qt, "KeyboardModifier")
                else (modifiers & Qt.ControlModifier)
            )
            key_tab = getattr(Qt.Key, "Key_Tab", getattr(Qt, "Key_Tab", 0x01000001))
            key_backtab = getattr(Qt.Key, "Key_Backtab", getattr(Qt, "Key_Backtab", 0x01000002))
            if is_ctrl and event.key() in (key_tab, key_backtab):
                self.cycle_plane_requested.emit()
                return True
        return super().event(event)

    def _map_screen_to_unrotated(self, pt: QPoint | QPointF) -> QPointF:
        if abs(self.rotation_angle) < 1e-4 or self._last_pivot is None:
            return QPointF(pt)
        rad = math.radians(-self.rotation_angle)
        dx = pt.x() - self._last_pivot.x()
        dy = pt.y() - self._last_pivot.y()
        rx = self._last_pivot.x() + dx * math.cos(rad) - dy * math.sin(rad)
        ry = self._last_pivot.y() + dx * math.sin(rad) + dy * math.cos(rad)
        return QPointF(rx, ry)

    def _is_rotated(self) -> bool:
        return not (
            not hasattr(self, "rot_matrix")
            or self.rot_matrix is None
            or np.allclose(self.rot_matrix, np.eye(3), atol=1e-3)
        )

    def _get_float_cursor(self) -> list[float]:
        if getattr(self, "_float_cur", None) is not None:
            return [float(self._float_cur[0]), float(self._float_cur[1]), float(self._float_cur[2])]
        return [float(self.cur_x), float(self.cur_y), float(self.cur_z)]

    def _get_plane_axes_spec(self) -> tuple[int, int, bool, int, int, bool, int, int]:
        """Return (h_idx, h_dim, h_flip, v_idx, v_dim, v_flip, n_idx, n_dim) for the active plane."""
        n_z, rows, cols = self.vol.shape
        if self.plane_type == PLANE_AXIAL:
            return 0, cols, False, 1, rows, False, 2, n_z
        if self.plane_type == PLANE_CORONAL:
            return 0, cols, False, 2, n_z, True, 1, rows
        return 1, rows, True, 2, n_z, True, 0, cols

    def get_crosshair_screen_pos(
        self,
        w_width: float | None = None,
        w_height: float | None = None,
        scale: float | None = None,
    ) -> tuple[float, float]:
        """Return fixed screen coordinates (cx_px, cy_px) of the crosshair independent of image pan."""
        ww = float(self.width()) if w_width is None else float(w_width)
        wh = float(self.height()) if w_height is None else float(w_height)
        sc = self._compute_scale() if scale is None else float(scale)
        ax, ay, az = self.axis_mm
        if self.plane_type == PLANE_AXIAL:
            return ww / 2.0 + ax * sc, wh / 2.0 + ay * sc
        if self.plane_type == PLANE_CORONAL:
            return ww / 2.0 + ax * sc, wh / 2.0 - az * sc
        return ww / 2.0 - ay * sc, wh / 2.0 - az * sc

    def _update_axis_pos(self, horizontal_y: float = None, vertical_x: float = None) -> None:
        if self.vol is None or self._target_rect.isEmpty():
            return

        draw_x = self._target_rect.left()
        draw_y = self._target_rect.top()
        draw_w = self._target_rect.width()
        draw_h = self._target_rect.height()

        new_float = self._get_float_cursor()
        h_idx, h_dim, h_flip, v_idx, v_dim, v_flip, _, _ = self._get_plane_axes_spec()
        moved_axes = []

        if vertical_x is not None:
            fx = max(0.0, min(1.0, (vertical_x - draw_x) / max(1.0, draw_w)))
            new_float[h_idx] = ((1.0 - fx) if h_flip else fx) * float(h_dim - 1)
            moved_axes.append(h_idx)
        if horizontal_y is not None:
            fy = max(0.0, min(1.0, (horizontal_y - draw_y) / max(1.0, draw_h)))
            new_float[v_idx] = ((1.0 - fy) if v_flip else fy) * float(v_dim - 1)
            moved_axes.append(v_idx)

        new_x = int(round(new_float[0]))
        new_y = int(round(new_float[1]))
        new_z = int(round(new_float[2]))
        parent_panel = self.parent()
        if moved_axes and hasattr(parent_panel, "_sync_axis_mm_from_cursor_axes"):
            parent_panel._sync_axis_mm_from_cursor_axes(moved_axes, float_cur=new_float)
        elif moved_axes:
            sc = max(1e-6, self._compute_scale())
            ww = float(self.width())
            wh = float(self.height())
            if vertical_x is not None:
                vx = max(draw_x, min(draw_x + draw_w, float(vertical_x)))
                if h_idx == 0:
                    self.axis_mm[0] = (vx - ww / 2.0) / sc
                elif h_idx == 1:
                    self.axis_mm[1] = (ww / 2.0 - vx) / sc
            if horizontal_y is not None:
                hy = max(draw_y, min(draw_y + draw_h, float(horizontal_y)))
                if v_idx == 1:
                    self.axis_mm[1] = (hy - wh / 2.0) / sc
                elif v_idx == 2:
                    self.axis_mm[2] = (wh / 2.0 - hy) / sc
        self.set_cursor(new_x, new_y, new_z, float_cur=new_float)
        self.cursor_moved.emit(new_x, new_y, new_z)

    def set_structures(
        self,
        structures: dict,
        enabled_structures: set,
        show_globally: bool,
        structure_cache: MprStructureCache | None = None,
    ) -> None:
        self.structures = structures or {}
        self.enabled_structures = set(enabled_structures) if enabled_structures else set()
        self.show_structures_globally = bool(show_globally)
        self.structure_cache = structure_cache
        self._contours_dirty = True
        self.update()

    def set_align_transform(
        self,
        rot_matrix: np.ndarray | None = None,
        origin_mm: np.ndarray | list[float] | None = None,
    ) -> None:
        if rot_matrix is None:
            self.align_rot_matrix = None
            self.align_origin_mm = None
        else:
            self.align_rot_matrix = np.array(rot_matrix, dtype=np.float64)
            self.align_origin_mm = (
                np.array(origin_mm, dtype=np.float64)
                if origin_mm is not None
                else np.zeros(3, dtype=np.float64)
            )
        self._contours_dirty = True
        self.update()

    def _has_align_transform(self) -> bool:
        return self.align_rot_matrix is not None

    def _get_plane_screen_mapping(self) -> tuple[int, int, int, float, float, float, float]:
        """
        Return (col_a, col_b, col_n, u0_mm, du_dnx, v0_mm, dv_dny) mapping
        normalized [0, 1] x [0, 1] viewport coords to (u_mm, v_mm) in the active plane.
        """
        n_z, rows, cols = self.vol.shape
        dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])
        fx_val, fy_val, fz_val = self._get_float_cursor()

        if self.plane_type == PLANE_AXIAL:
            return (
                0, 1, 2,
                -fx_val * dx, max(1.0, float(cols - 1)) * dx,
                -fy_val * dy, max(1.0, float(rows - 1)) * dy,
            )
        if self.plane_type == PLANE_CORONAL:
            return (
                0, 2, 1,
                -fx_val * dx, max(1.0, float(cols - 1)) * dx,
                (float(n_z - 1) - fz_val) * dz, -max(1.0, float(n_z - 1)) * dz,
            )
        return (
            1, 2, 0,
            (float(rows - 1) - fy_val) * dy, -max(1.0, float(rows - 1)) * dy,
            (float(n_z - 1) - fz_val) * dz, -max(1.0, float(n_z - 1)) * dz,
        )

    def _can_reuse_donor_contours(
        self,
        donor: "MprSliceWidget | None",
        target_draft: bool | None = None,
    ) -> bool:
        if donor is None or donor is self or self.vol is None or donor.vol is None:
            return False
        if self.align_rot_matrix is not None or donor.align_rot_matrix is not None:
            return False
        if self.plane_type != donor.plane_type or self.vol.shape != donor.vol.shape:
            return False
        if not np.allclose(self.spacing, donor.spacing, atol=1e-4):
            return False
        if not self.show_structures_globally or not donor.show_structures_globally:
            return False
        if self.enabled_structures != donor.enabled_structures:
            return False
        if self.structures is not donor.structures and self.structure_cache is not donor.structure_cache:
            return False
        my_draft = bool(getattr(self, "_slice_is_draft", False)) if target_draft is None else bool(target_draft)
        if my_draft != bool(getattr(donor, "_slice_is_draft", False)):
            return False
        if my_draft and int(getattr(self, "draft_grid_cap", 128)) != int(getattr(donor, "draft_grid_cap", 128)):
            return False
        if not np.allclose(self.rot_matrix, donor.rot_matrix, atol=1e-5):
            return False
        if not np.allclose(self.frame_origin_mm, donor.frame_origin_mm, atol=1e-3):
            return False
        return bool(np.allclose(self._get_float_cursor(), donor._get_float_cursor(), atol=1e-4))

    def _resolve_donor_contours(self) -> bool:
        donor = getattr(self, "_contour_donor", None)
        if self._can_reuse_donor_contours(donor):
            if donor._contours_dirty:
                donor._rebuild_slice_contours()
            self._cached_contour_drawables = donor._cached_contour_drawables
            self._contours_dirty = False
            return True

        peer = getattr(self, "_contour_ready_peer", None)
        if peer is not None and not peer._contours_dirty and self._can_reuse_donor_contours(peer):
            self._cached_contour_drawables = peer._cached_contour_drawables
            self._contours_dirty = False
            return True

        return False

    def _compute_sdf_contour_segments(
        self,
        is_draft_contours: bool,
    ) -> list[tuple[int, np.ndarray | None, list[tuple[float, float]]]]:
        cache = self.structure_cache
        if (
            self.vol is None
            or cache is None
            or not self.show_structures_globally
            or not self.structures
            or not self.enabled_structures
        ):
            return []

        c_dy, c_dx, c_dz = cache.spacing
        col_a, col_b, col_n, u0_mm, du_dnx, v0_mm, dv_dny = self._get_plane_screen_mapping()

        R_der = getattr(self, "rot_matrix", np.eye(3, dtype=np.float64))
        O_der = getattr(self, "frame_origin_mm", np.zeros(3, dtype=np.float64))
        fc = self._get_float_cursor()
        c_world_der = _compute_world_cursor_mm(R_der, O_der, fc, self.spacing)

        if self.align_rot_matrix is not None:
            R_align = self.align_rot_matrix
            O_align = self.align_origin_mm if self.align_origin_mm is not None else np.zeros(3, dtype=np.float64)
            R_eff = R_align @ R_der
            c_eff = O_align + R_align @ c_world_der
        else:
            R_eff = R_der
            c_eff = c_world_der

        step_n = (
            abs(R_eff[0, col_n]) * c_dx
            + abs(R_eff[1, col_n]) * c_dy
            + abs(R_eff[2, col_n]) * c_dz
        )
        poi_tol = 0.5 * step_n + 0.05

        span_x_full_mm = max(1e-3, abs(du_dnx))
        span_y_full_mm = max(1e-3, abs(dv_dny))
        use_draft_grid = bool(is_draft_contours and getattr(self, "adaptive_quality", True))
        grid_cap = max(32, min(192, int(getattr(self, "draft_grid_cap", 128)))) if use_draft_grid else 192
        base_step_mm = max(1.0, min(c_dx, c_dy, c_dz))
        step_mm = base_step_mm * (192.0 / grid_cap) if use_draft_grid else base_step_mm

        raw_items: list[tuple[int, np.ndarray | None, list[tuple[float, float]]]] = []
        for roi_num, roi_data in self.structures.items():
            if roi_data.get("name", "") not in self.enabled_structures:
                continue
            entry = cache.get_roi_entry(roi_num)
            if entry is None:
                continue

            poi_norm_pts: list[tuple[float, float]] = []
            for poi_mm in entry.get("pois_mm", []):
                q_mm = R_eff.T @ (poi_mm - c_eff)
                if abs(float(q_mm[col_n])) <= poi_tol:
                    nx = (float(q_mm[col_a]) - u0_mm) / du_dnx
                    ny = (float(q_mm[col_b]) - v0_mm) / dv_dny
                    if -0.05 <= nx <= 1.05 and -0.05 <= ny <= 1.05:
                        poi_norm_pts.append((nx, ny))

            segs = None
            if entry.get("has_sdf"):
                bbox_corners = entry["bbox_corners_mm"]
                Q = (bbox_corners - c_eff) @ R_eff
                w_vals = Q[:, col_n]
                if float(w_vals.min()) <= 0.0 <= float(w_vals.max()):
                    nx_vals = (Q[:, col_a] - u0_mm) / du_dnx
                    ny_vals = (Q[:, col_b] - v0_mm) / dv_dny
                    nx0 = max(0.0, float(nx_vals.min()))
                    nx1 = min(1.0, float(nx_vals.max()))
                    ny0 = max(0.0, float(ny_vals.min()))
                    ny1 = min(1.0, float(ny_vals.max()))

                    if nx1 > nx0 and ny1 > ny0:
                        gw = max(16, min(grid_cap, int(math.ceil(span_x_full_mm * (nx1 - nx0) / step_mm)) + 2))
                        gh = max(16, min(grid_cap, int(math.ceil(span_y_full_mm * (ny1 - ny0) / step_mm)) + 2))

                        nx_vec = np.linspace(nx0, nx1, gw, dtype=np.float32)
                        ny_vec = np.linspace(ny0, ny1, gh, dtype=np.float32)
                        u_1d = (np.float32(u0_mm) + nx_vec * np.float32(du_dnx))[None, :]
                        v_1d = (np.float32(v0_mm) + ny_vec * np.float32(dv_dny))[:, None]

                        coords = np.empty((3, gh, gw), dtype=np.float32)
                        coords[0] = (
                            np.float32(c_eff[2])
                            + u_1d * np.float32(R_eff[2, col_a])
                            + v_1d * np.float32(R_eff[2, col_b])
                        ) * np.float32(1.0 / c_dz) - np.float32(entry["z_start"])
                        coords[1] = (
                            np.float32(c_eff[1])
                            + u_1d * np.float32(R_eff[1, col_a])
                            + v_1d * np.float32(R_eff[1, col_b])
                        ) * np.float32(1.0 / c_dy) - np.float32(entry["y_start"] + 0.5)
                        coords[2] = (
                            np.float32(c_eff[0])
                            + u_1d * np.float32(R_eff[0, col_a])
                            + v_1d * np.float32(R_eff[0, col_b])
                        ) * np.float32(1.0 / c_dx) - np.float32(entry["x_start"] + 0.5)

                        sdf_patch = map_coordinates(
                            entry["sdf_vol"],
                            coords,
                            order=1,
                            mode="constant",
                            cval=10.0,
                            prefilter=False,
                        )
                        if float(sdf_patch.min()) <= 0.0 <= float(sdf_patch.max()):
                            segs = marching_squares_2d_segments(sdf_patch, 0.0)
                            if segs is not None and len(segs) > 0:
                                sx = np.float32((nx1 - nx0) / max(1, gw - 1))
                                sy = np.float32((ny1 - ny0) / max(1, gh - 1))
                                segs[:, 0] = np.float32(nx0) + segs[:, 0] * sx
                                segs[:, 2] = np.float32(nx0) + segs[:, 2] * sx
                                segs[:, 1] = np.float32(ny0) + segs[:, 1] * sy
                                segs[:, 3] = np.float32(ny0) + segs[:, 3] * sy

            if (segs is not None and len(segs) > 0) or poi_norm_pts:
                raw_items.append((roi_num, segs, poi_norm_pts))
        return raw_items

    def _apply_sdf_contour_segments(
        self,
        raw_items: list[tuple[int, np.ndarray | None, list[tuple[float, float]]]],
    ) -> None:
        drawables = []
        for roi_num, segs, poi_norm_pts in raw_items:
            roi_data = self.structures.get(roi_num)
            if not roi_data:
                continue
            color = roi_data.get("color", QColor(0, 255, 0))
            lines = (
                [QLineF(x1, y1, x2, y2) for x1, y1, x2, y2 in segs.tolist()]
                if (segs is not None and len(segs) > 0)
                else []
            )
            if lines or poi_norm_pts:
                drawables.append((color, lines, QPainterPath(), poi_norm_pts))
        self._cached_contour_drawables = drawables
        self._contours_dirty = False

    def _rebuild_slice_contours(self) -> None:
        self._contours_dirty = False
        self._cached_contour_drawables = []
        if (
            self.vol is None
            or not self.show_structures_globally
            or not self.structures
            or not self.enabled_structures
        ):
            return

        cache = self.structure_cache
        if cache is None:
            return

        if self._resolve_donor_contours():
            return

        n_z, rows, cols = self.vol.shape
        dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])
        c_dy, c_dx, c_dz = cache.spacing
        c_ipp0_x, c_ipp0_y, c_ipp0_z = cache.ipp0
        fc = self._get_float_cursor()

        use_direct_axial = (
            self.plane_type == PLANE_AXIAL
            and not self._is_rotated()
            and not self._has_align_transform()
        )

        if use_direct_axial:
            slice_z_mm = c_ipp0_z + float(fc[2]) * c_dz
            z_tol = 0.5 * c_dz + 0.05
            denom_x = max(1.0, float(cols - 1)) * dx
            denom_y = max(1.0, float(rows - 1)) * dy

            for roi_data in self.structures.values():
                if roi_data.get("name", "") not in self.enabled_structures:
                    continue
                color = roi_data.get("color", QColor(0, 255, 0))
                path = QPainterPath()
                poi_norm_pts: list[tuple[float, float]] = []

                for contour in roi_data.get("contours", []):
                    pts = contour.get("points")
                    if not pts:
                        continue
                    if len(pts) == 1:
                        pt = pts[0]
                        if abs(float(pt[2]) - slice_z_mm) <= z_tol:
                            poi_norm_pts.append((
                                (float(pt[0]) - c_ipp0_x) / denom_x,
                                (float(pt[1]) - c_ipp0_y) / denom_y,
                            ))
                        continue
                    z_coord = float(contour.get("z", pts[0][2]))
                    if abs(z_coord - slice_z_mm) <= z_tol:
                        poly = QPolygonF()
                        for pt in pts:
                            poly.append(QPointF(
                                (float(pt[0]) - c_ipp0_x) / denom_x,
                                (float(pt[1]) - c_ipp0_y) / denom_y,
                            ))
                        if not poly.isEmpty():
                            path.addPolygon(poly)
                            path.closeSubpath()

                if not path.isEmpty() or poi_norm_pts:
                    self._cached_contour_drawables.append((color, [], path, poi_norm_pts))
            return

        is_draft_contours = bool(getattr(self, "_slice_is_draft", False)) and bool(getattr(self, "adaptive_quality", True))
        raw_items = self._compute_sdf_contour_segments(is_draft_contours)
        self._apply_sdf_contour_segments(raw_items)

    def _paint_structures(
        self,
        painter: QPainter,
        draw_x: float,
        draw_y: float,
        draw_w: float,
        draw_h: float,
    ) -> None:
        if not self._cached_contour_drawables or draw_w <= 0.0 or draw_h <= 0.0:
            return

        painter.save()
        painter.setClipRect(self._target_rect)
        is_draft = bool(getattr(self, "_slice_is_draft", False))
        use_aa = (not is_draft) or (not getattr(self, "adaptive_quality", True)) or bool(getattr(self, "draft_aa", True))
        painter.setRenderHint(RENDER_AA, use_aa)

        painter.save()
        painter.translate(draw_x, draw_y)
        painter.scale(draw_w, draw_h)
        for color, lines, path, _ in self._cached_contour_drawables:
            if not lines and path.isEmpty():
                continue
            pen = QPen(color, 2.0, PEN_SOLID, CAP_SQUARE, JOIN_ROUND)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(NO_BRUSH)
            if lines:
                painter.drawLines(lines)
            if not path.isEmpty():
                painter.drawPath(path)
        painter.restore()

        for color, _, _, pois in self._cached_contour_drawables:
            if not pois:
                continue
            pen = QPen(color, 2.0, PEN_SOLID)
            painter.setPen(pen)
            painter.setBrush(NO_BRUSH)
            for nx, ny in pois:
                px = draw_x + nx * draw_w
                py = draw_y + ny * draw_h
                painter.drawEllipse(QPointF(px, py), 4.0, 4.0)
                painter.drawLine(QPointF(px - 6.0, py), QPointF(px + 6.0, py))
                painter.drawLine(QPointF(px, py - 6.0), QPointF(px, py + 6.0))

        painter.restore()

    def set_volume_data(
        self,
        vol: np.ndarray,
        ipp0: list[float],
        spacing: tuple[float, float, float],
        cur_x: int,
        cur_y: int,
        cur_z: int,
        window_width: float,
        window_center: float,
        spline_coeffs: np.ndarray | None = None
    ) -> None:
        self.vol = vol
        self.spline_coeffs = spline_coeffs
        self.ipp0 = list(ipp0)
        self.spacing = tuple(spacing)
        self.cur_x = cur_x
        self.cur_y = cur_y
        self.cur_z = cur_z
        if not getattr(self, "_is_panning", False):
            self._float_cur = [float(cur_x), float(cur_y), float(cur_z)]
        self.rot_matrix = np.eye(3, dtype=np.float64)
        self.frame_origin_mm = np.zeros(3, dtype=np.float64)
        self.window_width = window_width
        self.window_center = window_center
        self._cached_slice_hu = None
        self._windowing_active = False
        self._win_last_pos = None
        self._slice_is_draft = False
        self._rendered_axis_float = None
        self._rendered_axis_int = None
        self._contours_dirty = True
        self.refresh_slice()

    def clear_volume(self) -> None:
        """Release references to large 3D/2D NumPy buffers, caches, and active slice pixmap."""
        self.vol = None
        self.spline_coeffs = None
        self.current_pixmap = None
        self._cached_slice_hu = None
        self._coord_buf = None
        self._idx_cache.clear()
        self._iso_z_cache.clear()
        self._lin_cache.clear()
        self._rendered_axis_float = None
        self._rendered_axis_int = None
        self._slice_is_draft = False
        self._windowing_active = False
        self._win_last_pos = None
        self._ruler_drawing = False
        self._ruler_norm_pts = None
        self._ruler_close_rect = None
        self.structure_cache = None
        self.align_rot_matrix = None
        self.align_origin_mm = None
        self._cached_contour_drawables = []
        self._contours_dirty = True
        self.update()

    def set_cursor(
        self,
        cur_x: int,
        cur_y: int,
        cur_z: int,
        float_cur: list[float] | tuple[float, float, float] | None = None,
        draft: bool = False,
        refresh: bool = True,
    ) -> bool:
        if float_cur is not None:
            new_float = [float(float_cur[0]), float(float_cur[1]), float(float_cur[2])]
        elif getattr(self, "_is_panning", False) and getattr(self, "_float_cur", None) is not None:
            new_float = list(self._float_cur)
        else:
            new_float = [float(cur_x), float(cur_y), float(cur_z)]

        need_slice_refresh = False
        if self.vol is not None:
            _, _, _, _, _, _, n_idx, _ = self._get_plane_axes_spec()
            new_int_val = int((cur_x, cur_y, cur_z)[n_idx])
            if self._is_rotated():
                need_slice_refresh = (
                    self._rendered_axis_float is None
                    or abs(new_float[n_idx] - self._rendered_axis_float) > 1e-5
                )
            else:
                need_slice_refresh = (
                    self._rendered_axis_int is None
                    or new_int_val != self._rendered_axis_int
                )
            if not draft and getattr(self, "_slice_is_draft", False):
                need_slice_refresh = True

        self.cur_x = cur_x
        self.cur_y = cur_y
        self.cur_z = cur_z
        self._float_cur = new_float

        eff_draft = bool(draft and getattr(self, "adaptive_quality", True))
        if not need_slice_refresh:
            self.update()
        elif refresh:
            self.refresh_slice(draft=eff_draft)
        return need_slice_refresh

    def _update_pixmap_from_hu(self, slice_hu: np.ndarray) -> None:
        ww = max(1.0, float(self.window_width))
        wc = float(self.window_center)
        v_min = wc - ww / 2.0
        scaled = np.clip((slice_hu - v_min) / ww * 255.0, 0, 255).astype(np.uint8)
        h, w = scaled.shape
        fmt = getattr(QImage.Format, "Format_Grayscale8", getattr(QImage, "Format_Grayscale8", 24))
        c_data = np.ascontiguousarray(scaled).data
        qimg = QImage(c_data, w, h, w, fmt)
        self.current_pixmap = QPixmap.fromImage(qimg)

    def set_window_params(self, width: float, center: float) -> None:
        if self.window_width != width or self.window_center != center:
            self.window_width = width
            self.window_center = center
            if getattr(self, "_cached_slice_hu", None) is not None:
                self._update_pixmap_from_hu(self._cached_slice_hu)
                self.update()
            else:
                self.refresh_slice()

    def set_zoom(self, zoom: float) -> None:
        self.zoom_factor = max(0.05, min(30.0, float(zoom)))
        sc = self._compute_scale()
        self.pan_offset = QPointF(self.pan_mm.x() * sc, self.pan_mm.y() * sc)
        self.update()

    def set_pan_mm(self, pan_mm: QPointF) -> None:
        self.pan_mm = QPointF(pan_mm)
        sc = self._compute_scale()
        self.pan_offset = QPointF(self.pan_mm.x() * sc, self.pan_mm.y() * sc)
        self.update()

    def set_pan(self, pan: QPointF) -> None:
        self.pan_offset = QPointF(pan)
        sc = self._compute_scale()
        if sc > 1e-6:
            self.pan_mm = QPointF(pan.x() / sc, pan.y() / sc)
        else:
            self.pan_mm = QPointF(0, 0)
        self.update()

    def _compute_scale(self) -> float:
        parent_panel = self.parent()
        if hasattr(parent_panel, "get_unified_scale"):
            s = parent_panel.get_unified_scale()
            if s > 0:
                return s
        w_width = float(self.width())
        w_height = float(self.height())
        max_w, max_h = self._get_volume_max_dims()
        return min(w_width / max_w, w_height / max_h) * self.zoom_factor

    def _get_index_vector(self, length: int) -> np.ndarray:
        vec = self._idx_cache.get(length)
        if vec is None:
            vec = np.arange(length, dtype=np.float32)
            self._idx_cache[length] = vec
        return vec

    def _draft_dim(self, full_dim: int, draft: bool) -> int:
        if draft and getattr(self, "adaptive_quality", True) and full_dim > 32:
            scale = float(getattr(self, "draft_scale", 1.0))
            if scale < 0.999:
                return max(32, int(round(full_dim * scale)))
        return full_dim

    def _get_sampled_vector(self, length: int, count: int) -> np.ndarray:
        if count == length:
            return self._get_index_vector(length)
        key = (int(length), int(count))
        vec = self._lin_cache.get(key)
        if vec is None:
            vec = np.linspace(0.0, float(length - 1), int(count), dtype=np.float32)
            self._lin_cache[key] = vec
        return vec

    def _get_isotropic_z_count(self) -> int:
        if self.vol is None:
            return 1
        n_z = int(self.vol.shape[0])
        if n_z <= 1 or self.plane_type == PLANE_AXIAL:
            return n_z
        dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])
        min_xy = max(1e-3, min(dy, dx))
        if dz <= min_xy * 1.15:
            return n_z
        target_h = int(round((n_z - 1) * dz / min_xy)) + 1
        return max(n_z, min(1024, target_h))

    def _get_isotropic_z_vector(self, n_z: int, target_h: int) -> np.ndarray:
        key = (int(n_z), int(target_h))
        vec = self._iso_z_cache.get(key)
        if vec is None:
            vec = np.linspace(float(n_z - 1), 0.0, int(target_h), dtype=np.float32)
            self._iso_z_cache[key] = vec
        return vec

    def _build_vertical_z_offsets(
        self, n_z: int, cur_z_val: float, dz: float, draft: bool
    ) -> tuple[int, np.ndarray]:
        target_h = (
            self._get_isotropic_z_count()
            if getattr(self, "isotropic_sampling", True)
            else n_z
        )
        target_h = self._draft_dim(target_h, draft)
        if target_h != n_z:
            z_vec = self._get_isotropic_z_vector(n_z, target_h)
            v_1d = ((z_vec - np.float32(cur_z_val)) * np.float32(dz))[:, None]
        else:
            v_1d = ((np.float32(n_z - 1.0 - cur_z_val) - self._get_index_vector(n_z)) * np.float32(dz))[:, None]
        return target_h, v_1d

    def _extract_oblique_slice(self, draft: bool = False) -> np.ndarray:
        n_z, rows, cols = self.vol.shape
        dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])

        cur_x_val, cur_y_val, cur_z_val = self._get_float_cursor()

        R = getattr(self, "rot_matrix", np.eye(3, dtype=np.float64))
        origin_mm = getattr(self, "frame_origin_mm", np.zeros(3, dtype=np.float64))
        c_world = _compute_world_cursor_mm(R, origin_mm, (cur_x_val, cur_y_val, cur_z_val), self.spacing)
        cx_rot = np.float32(c_world[0])
        cy_rot = np.float32(c_world[1])
        cz_rot = np.float32(c_world[2])

        if self.plane_type == PLANE_AXIAL:
            h = self._draft_dim(rows, draft)
            w = self._draft_dim(cols, draft)
            x_vec = self._get_sampled_vector(cols, w)
            y_vec = self._get_sampled_vector(rows, h)
            u_1d = ((x_vec - np.float32(cur_x_val)) * np.float32(dx))[None, :]
            v_1d = ((y_vec - np.float32(cur_y_val)) * np.float32(dy))[:, None]
            col_a, col_b = 0, 1
        elif self.plane_type == PLANE_CORONAL:
            h, v_1d = self._build_vertical_z_offsets(n_z, cur_z_val, dz, draft)
            w = self._draft_dim(cols, draft)
            x_vec = self._get_sampled_vector(cols, w)
            u_1d = ((x_vec - np.float32(cur_x_val)) * np.float32(dx))[None, :]
            col_a, col_b = 0, 2
        else:  # PLANE_SAGITTAL (Eclipse convention: Posterior left, Anterior right)
            h, v_1d = self._build_vertical_z_offsets(n_z, cur_z_val, dz, draft)
            w = self._draft_dim(rows, draft)
            y_vec = self._get_sampled_vector(rows, w)
            u_1d = ((np.float32(rows - 1.0 - cur_y_val) - y_vec) * np.float32(dy))[None, :]
            col_a, col_b = 1, 2

        if self._coord_buf is None or self._coord_buf.shape != (3, h, w):
            self._coord_buf = np.empty((3, h, w), dtype=np.float32)
        coords = self._coord_buf

        inv_dz = np.float32(1.0 / dz)
        inv_dy = np.float32(1.0 / dy)
        inv_dx = np.float32(1.0 / dx)

        np.add(
            cz_rot + u_1d * np.float32(R[2, col_a]),
            v_1d * np.float32(R[2, col_b]),
            out=coords[0],
        )
        coords[0] *= inv_dz

        np.add(
            cy_rot + u_1d * np.float32(R[1, col_a]),
            v_1d * np.float32(R[1, col_b]),
            out=coords[1],
        )
        coords[1] *= inv_dy

        np.add(
            cx_rot + u_1d * np.float32(R[0, col_a]),
            v_1d * np.float32(R[0, col_b]),
            out=coords[2],
        )
        coords[2] *= inv_dx

        if draft:
            return sample_oblique_slice(self.vol, coords, order=1, clamp_neighbors=False)

        coeffs = self.spline_coeffs
        if coeffs is None or coeffs.shape != self.vol.shape:
            parent_panel = self.parent()
            if hasattr(parent_panel, "ensure_spline_coeffs"):
                coeffs = parent_panel.ensure_spline_coeffs()
            else:
                coeffs = compute_cubic_spline_coeffs(self.vol)
                self.spline_coeffs = coeffs
        return sample_oblique_slice(self.vol, coords, spline_coeffs=coeffs, order=3, clamp_neighbors=True)

    def _clamp_cursor_to_volume(self) -> None:
        if self.vol is None:
            return
        n_z, rows, cols = self.vol.shape
        self.cur_z = max(0, min(n_z - 1, self.cur_z))
        self.cur_y = max(0, min(rows - 1, self.cur_y))
        self.cur_x = max(0, min(cols - 1, self.cur_x))

    def _compute_slice_hu(
        self, draft: bool = False
    ) -> tuple[np.ndarray, bool, float, int] | None:
        """Pure NumPy/SciPy slice extraction safe to run in worker threads."""
        if self.vol is None:
            return None
        draft = bool(draft and getattr(self, "adaptive_quality", True))
        n_z = int(self.vol.shape[0])
        try:
            is_rot = self._is_rotated()
            iso_h = self._get_isotropic_z_count() if (
                getattr(self, "isotropic_sampling", True)
                and self.plane_type in (PLANE_CORONAL, PLANE_SAGITTAL)
            ) else n_z
            use_iso = iso_h > n_z

            if not is_rot:
                if self.plane_type == PLANE_AXIAL:
                    slice_hu = self.vol[self.cur_z, :, :]
                elif self.plane_type == PLANE_CORONAL:
                    slice_hu = self.vol[::-1, self.cur_y, :]
                    if use_iso:
                        slice_hu = resample_slice_z_isotropic(slice_hu, iso_h)
                elif self.plane_type == PLANE_SAGITTAL:
                    slice_hu = self.vol[::-1, ::-1, self.cur_x]
                    if use_iso:
                        slice_hu = resample_slice_z_isotropic(slice_hu, iso_h)
                else:
                    return None
            else:
                slice_hu = self._extract_oblique_slice(draft=draft)

            _, _, _, _, _, _, n_idx, _ = self._get_plane_axes_spec()
            fc = self._get_float_cursor()
            axis_float = float(fc[n_idx])
            axis_int = int((self.cur_x, self.cur_y, self.cur_z)[n_idx])
            return slice_hu, bool(draft and is_rot), axis_float, axis_int
        except Exception:
            return None

    def _apply_computed_slice(
        self, computed: tuple[np.ndarray, bool, float, int] | None
    ) -> None:
        """Apply computed slice array to widget pixmap/state on the GUI thread."""
        if computed is None:
            self._cached_slice_hu = None
            self._slice_is_draft = False
            self._rendered_axis_float = None
            self._rendered_axis_int = None
            self._cached_contour_drawables = []
            self._contours_dirty = True
            self.current_pixmap = None
            self.update()
            return

        slice_hu, is_draft_flag, axis_float, axis_int = computed
        self._slice_is_draft = is_draft_flag
        self._cached_slice_hu = slice_hu
        self._rendered_axis_float = axis_float
        self._rendered_axis_int = axis_int
        self._contours_dirty = True
        self._update_pixmap_from_hu(slice_hu)
        self.update()

    def refresh_slice(self, draft: bool = False) -> None:
        if self.vol is None:
            self._cached_slice_hu = None
            self._slice_is_draft = False
            self._rendered_axis_float = None
            self._rendered_axis_int = None
            self.current_pixmap = None
            self.update()
            return

        self._clamp_cursor_to_volume()
        self._apply_computed_slice(self._compute_slice_hu(draft=draft))

    def _get_physical_dims(self) -> tuple[float, float, int, int]:
        """Returns (phys_w_mm, phys_h_mm, img_w, img_h)."""
        if self.vol is None:
            return 1.0, 1.0, 1, 1
        n_z, rows, cols = self.vol.shape
        dy, dx, dz = self.spacing

        if self.plane_type == PLANE_AXIAL:
            return cols * dx, rows * dy, cols, rows
        elif self.plane_type == PLANE_CORONAL:
            return cols * dx, n_z * dz, cols, n_z
        else: # PLANE_SAGITTAL
            return rows * dy, n_z * dz, rows, n_z

    def _get_volume_max_dims(self) -> tuple[float, float]:
        """Returns (max_phys_w_mm, max_phys_h_mm) across volume to unify MPR scale and positioning."""
        if self.vol is None:
            return 1.0, 1.0
        n_z, rows, cols = self.vol.shape
        dy, dx, dz = self.spacing
        max_w = max(float(cols * dx), float(rows * dy))
        max_h = max(float(rows * dy), float(n_z * dz))
        return max_w, max_h

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#000000"))

        if self.vol is None or self.current_pixmap is None:
            painter.setPen(QColor("#6B7280"))
            painter.setFont(QFont("Segoe UI", 11))
            painter.drawText(self.rect(), ALIGN_CENTER, "No Volume Data")
            return

        w_width = float(self.width())
        w_height = float(self.height())
        phys_w, phys_h, img_w, img_h = self._get_physical_dims()

        # Compute aspect-preserving fit rectangle with unified volume scale and scale-invariant pan
        scale = self._compute_scale()
        self.pan_offset = QPointF(self.pan_mm.x() * scale, self.pan_mm.y() * scale)
        draw_w = phys_w * scale
        draw_h = phys_h * scale
        draw_x = (w_width - draw_w) / 2.0 + self.pan_offset.x()
        draw_y = (w_height - draw_h) / 2.0 + self.pan_offset.y()
        self._target_rect = QRectF(draw_x, draw_y, draw_w, draw_h)

        # Crosshair calculations (screen-fixed axes; pan shifts the volume underneath them)
        n_z, rows, cols = self.vol.shape
        pen_horiz = QPen()
        pen_horiz.setWidth(1)
        pen_horiz.setStyle(PEN_DASH)

        pen_vert = QPen()
        pen_vert.setWidth(1)
        pen_vert.setStyle(PEN_DASH)

        if self.plane_type == PLANE_AXIAL:
            pen_horiz.setColor(COLOR_CORONAL)
            pen_vert.setColor(COLOR_SAGITTAL)
        elif self.plane_type == PLANE_CORONAL:
            pen_horiz.setColor(COLOR_AXIAL)
            pen_vert.setColor(COLOR_SAGITTAL)
        else: # PLANE_SAGITTAL
            pen_horiz.setColor(COLOR_AXIAL)
            pen_vert.setColor(COLOR_CORONAL)

        cx_px, cy_px = self.get_crosshair_screen_pos(w_width, w_height, scale)

        self._last_pivot = QPointF(cx_px, cy_px)

        # Render CT slice (already reconstructed in 3D along rotated plane)
        smooth = bool(getattr(self, "smooth_rendering", True))
        if smooth:
            painter.setRenderHint(RENDER_SMOOTH, True)
        painter.drawPixmap(self._target_rect.toRect(), self.current_pixmap)
        if smooth:
            painter.setRenderHint(RENDER_SMOOTH, False)

        # Render RTSTRUCT contours and POI markers
        if self._contours_dirty:
            self._rebuild_slice_contours()
        self._paint_structures(painter, draw_x, draw_y, draw_w, draw_h)

        # Draw cross lines across the FULL viewport continuously (no gap)
        painter.setPen(pen_horiz)
        painter.drawLine(QPointF(0, cy_px), QPointF(w_width, cy_px))

        painter.setPen(pen_vert)
        painter.drawLine(QPointF(cx_px, 0), QPointF(cx_px, w_height))

        # Handle dimensions: 14x8 for horiz, 8x14 for vert
        self._handle_h_left = QRectF(2, cy_px - 4, 14, 8)
        self._handle_h_right = QRectF(w_width - 16, cy_px - 4, 14, 8)
        self._handle_v_top = QRectF(cx_px - 4, 2, 8, 14)
        self._handle_v_bottom = QRectF(cx_px - 4, w_height - 16, 8, 14)

        # Draw handles with white border and axis color fill
        h_color = pen_horiz.color()
        v_color = pen_vert.color()

        painter.setPen(QPen(QColor("#FFFFFF"), 1))
        painter.setBrush(QBrush(h_color))
        painter.drawRoundedRect(self._handle_h_left, 2, 2)
        painter.drawRoundedRect(self._handle_h_right, 2, 2)

        painter.setBrush(QBrush(v_color))
        painter.drawRoundedRect(self._handle_v_top, 2, 2)
        painter.drawRoundedRect(self._handle_v_bottom, 2, 2)

        # OSD Header Tag (Plane Name + Index + Rotation Angle)
        if self.osd_visible:
            self._paint_osd(painter, n_z, rows, cols)
        else:
            self._rot_pill_rect = QRectF()

        # Distance ruler measurement overlay (anchored to slice normalized coordinates)
        if self.ruler_active and self._ruler_norm_pts is not None:
            (fx1, fy1), (fx2, fy2) = self._ruler_norm_pts
            p1_px = self._target_norm_to_screen(fx1, fy1)
            p2_px = self._target_norm_to_screen(fx2, fy2)
            dist_mm = math.hypot((fx2 - fx1) * phys_w, (fy2 - fy1) * phys_h)
            self._ruler_close_rect = draw_ruler_overlay(painter, p1_px, p2_px, dist_mm)
        else:
            self._ruler_close_rect = None

    def _paint_osd(self, painter: QPainter, n_z: int, rows: int, cols: int) -> None:
        font = QFont("Segoe UI", 9, QFont.Weight.Bold if hasattr(QFont, "Weight") else 75)
        painter.setFont(font)

        if self.plane_type == PLANE_AXIAL:
            title = tr_ui("viewer_mpr_axial") or "Axial"
            badge_color = COLOR_AXIAL
            slice_text = f"{self.cur_z + 1} / {n_z}"
            mm_val = self.ipp0[2] + self.cur_z * self.spacing[2]
            coord_text = f"Z: {mm_val:.1f} mm"
        elif self.plane_type == PLANE_CORONAL:
            title = tr_ui("viewer_mpr_coronal") or "Coronal"
            badge_color = COLOR_CORONAL
            slice_text = ""
            mm_val = self.ipp0[1] + self.cur_y * self.spacing[0]
            coord_text = f"Y: {mm_val:.1f} mm"
        else:
            title = tr_ui("viewer_mpr_sagittal") or "Sagittal"
            badge_color = COLOR_SAGITTAL
            slice_text = ""
            mm_val = self.ipp0[0] + self.cur_x * self.spacing[1]
            coord_text = f"X: {mm_val:.1f} mm"

        # Plane title at top-left (transparent background)
        painter.setPen(badge_color)
        painter.drawText(QRectF(10, 8, 140, 20), ALIGN_LEFT | Qt.AlignmentFlag.AlignVCenter, title)

        # Rotation angle indicator right below plane title (transparent background, keep click hit-box)
        rot_val = self.rotation_angle
        parent_panel = self.parent()
        has_any_rot = False
        if hasattr(parent_panel, "rot_x") and hasattr(parent_panel, "rot_y") and hasattr(parent_panel, "rot_z"):
            has_any_rot = (abs(parent_panel.rot_x) > 0.05 or abs(parent_panel.rot_y) > 0.05 or abs(parent_panel.rot_z) > 0.05)
        is_rotated = abs(rot_val) > 0.05
        pill_color = QColor("#F59E0B") if (is_rotated or has_any_rot) else QColor("#9CA3AF")

        self._rot_pill_rect = QRectF(10, 28, 80, 20)
        painter.setPen(pill_color)
        rot_str = f"∠ {rot_val:+.1f}°" if is_rotated else "∠ 0.0°"
        painter.drawText(self._rot_pill_rect, ALIGN_LEFT | Qt.AlignmentFlag.AlignVCenter, rot_str)

        # Slice info at bottom-left: only show slice count for Axial
        if slice_text:
            painter.setPen(QColor("#D1D5DB"))
            painter.drawText(QRectF(10, self.height() - 40, 160, 16), ALIGN_LEFT, slice_text)
        painter.setPen(QColor("#9CA3AF"))
        painter.drawText(QRectF(10, self.height() - 22, 160, 16), ALIGN_LEFT, coord_text)

    def mousePressEvent(self, event) -> None:
        self.setFocus()
        self._context_menu_shown = False
        pos_f = QPointF(event.pos())
        if hasattr(self, "_rot_pill_rect") and self._rot_pill_rect.contains(pos_f):
            parent_panel = self.parent()
            if hasattr(parent_panel, "reset_rotation"):
                parent_panel.reset_rotation()
            else:
                self.set_rotation(0.0)
                self.rotation_changed.emit(self.plane_type, 0.0)
            return

        if event.button() == BTN_LEFT:
            if self.ruler_active:
                if self._ruler_close_rect is not None and self._ruler_close_rect.contains(event.pos()):
                    self._ruler_norm_pts = None
                    self._ruler_drawing = False
                    self._ruler_close_rect = None
                    self.update()
                    return
                if not self._target_rect.isEmpty():
                    norm_pt = self._screen_to_target_norm(pos_f)
                    self._ruler_norm_pts = (norm_pt, norm_pt)
                    self._ruler_drawing = True
                    self._dragging_axis = None
                    self.update()
                    return
            elif self.hu_active:
                self._windowing_active = True
                self._win_last_pos = pos_f
                self._dragging_axis = None
                return

            cx = self._last_pivot.x()
            cy = self._last_pivot.y()

            # Check handles or lines
            is_h = (
                (hasattr(self, "_handle_h_left") and (self._handle_h_left.contains(pos_f) or self._handle_h_right.contains(pos_f)))
                or abs(pos_f.y() - cy) <= 6
            )
            is_v = (
                (hasattr(self, "_handle_v_top") and (self._handle_v_top.contains(pos_f) or self._handle_v_bottom.contains(pos_f)))
                or abs(pos_f.x() - cx) <= 6
            )

            dist_center = math.hypot(pos_f.x() - cx, pos_f.y() - cy)
            if dist_center <= 10:
                self._dragging_axis = "both"
            elif is_h:
                self._dragging_axis = "horizontal"
                self._update_axis_pos(horizontal_y=pos_f.y())
            elif is_v:
                self._dragging_axis = "vertical"
                self._update_axis_pos(vertical_x=pos_f.x())
            else:
                self._dragging_axis = None
                # Clicking free space does NOT move crosshairs

        elif event.button() == BTN_MIDDLE:
            is_shift = bool(
                (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) if hasattr(Qt, "KeyboardModifier")
                else (event.modifiers() & Qt.ShiftModifier)
            )
            if is_shift:
                # Shift + MMB: Interactive rotation around crosshair pivot (never panning)
                self._is_rotating = True
                self._is_panning = False
                self._rot_start_angle = self.rotation_angle
                cx = self._last_pivot.x()
                cy = self._last_pivot.y()
                dx = pos_f.x() - cx
                dy = pos_f.y() - cy
                self._mouse_start_rad = math.atan2(dy, dx)
                self.setCursor(CURSOR_SIZEALL)
            else:
                # MMB: Panning
                self._is_panning = True
                self._is_rotating = False
                self._pan_start = event.pos()

    def mouseMoveEvent(self, event) -> None:
        pos_f = QPointF(event.pos())

        # Handle Shift + MMB rotation around crosshair pivot (follows hand movement)
        if getattr(self, "_is_rotating", False):
            cx = self._last_pivot.x()
            cy = self._last_pivot.y()
            dx = pos_f.x() - cx
            dy = pos_f.y() - cy
            dist = math.hypot(dx, dy)
            if dist < 8.0:
                # Deadzone right at pivot to avoid wild angle spin
                return
            curr_rad = math.atan2(dy, dx)
            delta_deg = math.degrees(curr_rad - self._mouse_start_rad)
            # Normalize delta to [-180, 180] to prevent sudden branch-cut jumps
            delta_deg = (delta_deg + 180.0) % 360.0 - 180.0
            if self.plane_type in (PLANE_CORONAL, PLANE_SAGITTAL):
                delta_deg = -delta_deg
            new_angle = round(self._rot_start_angle + delta_deg, 1)
            self.set_rotation(new_angle)
            return

        # Handle active ruler drawing
        if self.ruler_active and getattr(self, "_ruler_drawing", False) and self._ruler_norm_pts is not None:
            if not self._target_rect.isEmpty():
                self._ruler_norm_pts = (self._ruler_norm_pts[0], self._screen_to_target_norm(pos_f))
                self.update()
            return

        # Handle active HU window/level drag (left button)
        if self.hu_active and getattr(self, "_windowing_active", False) and self._win_last_pos is not None:
            delta = pos_f - self._win_last_pos
            self._win_last_pos = pos_f
            new_ww = max(1.0, float(self.window_width) + delta.x() * 2.0)
            new_wc = float(self.window_center) + delta.y() * 2.0
            self.set_window_params(new_ww, new_wc)
            self.window_changed.emit(new_ww, new_wc)
            return

        # Handle axis dragging
        if getattr(self, "_dragging_axis", None) is not None:
            if self._dragging_axis == "horizontal":
                self._update_axis_pos(horizontal_y=pos_f.y())
            elif self._dragging_axis == "vertical":
                self._update_axis_pos(vertical_x=pos_f.x())
            elif self._dragging_axis == "both":
                self._update_axis_pos(horizontal_y=pos_f.y(), vertical_x=pos_f.x())
            return

        # Handle panning (Middle button only)
        if getattr(self, "_is_panning", False) and self._pan_start is not None:
            modifiers = event.modifiers()
            is_shift = bool(
                (modifiers & Qt.KeyboardModifier.ShiftModifier) if hasattr(Qt, "KeyboardModifier")
                else (modifiers & Qt.ShiftModifier)
            )
            if is_shift:
                self._is_panning = False
                self._is_rotating = True
                self._rot_start_angle = self.rotation_angle
                cx = self._last_pivot.x()
                cy = self._last_pivot.y()
                dx = pos_f.x() - cx
                dy = pos_f.y() - cy
                self._mouse_start_rad = math.atan2(dy, dx)
                self.setCursor(CURSOR_SIZEALL)
                return
            delta = event.pos() - self._pan_start
            self._pan_start = event.pos()

            dx_pan = float(delta.x())
            dy_pan = float(delta.y())

            # Keep visual crosshairs fixed on screen while linked pan shifts CT slices underneath;
            # MprPanelWidget._on_subview_pan_delta recomputes orthogonal slices from crosshair pos.
            sc = max(1e-6, float(self._compute_scale()))
            self.pan_mm = self.pan_mm + QPointF(dx_pan / sc, dy_pan / sc)
            self.pan_offset = QPointF(self.pan_mm.x() * sc, self.pan_mm.y() * sc)
            self.pan_changed.emit(self.pan_mm)
            self.pan_delta_requested.emit(self.plane_type, dx_pan, dy_pan)
            self.update()
            return

        # Hover cursor update
        if self.ruler_active or self.hu_active:
            self.setCursor(CURSOR_CROSS)
        elif hasattr(self, "_last_pivot"):
            cx = self._last_pivot.x()
            cy = self._last_pivot.y()
            dist_c = math.hypot(pos_f.x() - cx, pos_f.y() - cy)
            if dist_c <= 10:
                self.setCursor(CURSOR_SIZEALL)
            elif (hasattr(self, "_handle_h_left") and (self._handle_h_left.contains(pos_f) or self._handle_h_right.contains(pos_f))) or abs(pos_f.y() - cy) <= 6:
                self.setCursor(CURSOR_SIZEVER)
            elif (hasattr(self, "_handle_v_top") and (self._handle_v_top.contains(pos_f) or self._handle_v_bottom.contains(pos_f))) or abs(pos_f.x() - cx) <= 6:
                self.setCursor(CURSOR_SIZEHOR)
            else:
                self.setCursor(CURSOR_CROSS)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == BTN_LEFT:
            if getattr(self, "_windowing_active", False):
                self._windowing_active = False
                self._win_last_pos = None
            if getattr(self, "_ruler_drawing", False):
                if self._ruler_norm_pts is not None and not self._target_rect.isEmpty():
                    self._ruler_norm_pts = (self._ruler_norm_pts[0], self._screen_to_target_norm(QPointF(event.pos())))
                self._ruler_drawing = False
                self.update()
            self._dragging_axis = None
        elif event.button() == BTN_MIDDLE:
            if getattr(self, "_is_rotating", False):
                self._is_rotating = False
                self.setCursor(CURSOR_CROSS)
                self.rotation_finished.emit(self.plane_type)
            elif getattr(self, "_is_panning", False):
                self._is_panning = False
                self._pan_start = None
                parent_panel = self.parent()
                if hasattr(parent_panel, "on_subview_pan_ended"):
                    parent_panel.on_subview_pan_ended()

    def contextMenuEvent(self, event) -> None:
        g_pos = event.globalPos()
        self._show_context_menu(g_pos)

    def _show_context_menu(self, global_pos: QPoint) -> None:
        parent_panel = self.parent()
        if parent_panel is None:
            return

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #0f0f0f;
                color: #ffffff;
                border: 1px solid #3d3d3d;
                border-radius: 6px;
                padding: 4px;
                font-family: 'Segoe UI';
                font-size: 12px;
            }
            QMenu::item {
                padding: 6px 20px 6px 12px;
                background-color: transparent;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #1f538d;
                color: #ffffff;
            }
            QMenu::item:disabled {
                color: #666666;
            }
            QMenu::separator {
                height: 1px;
                background: #2d2d2d;
                margin: 4px 8px;
            }
        """)

        action_align = menu.addAction(tr_ui("viewer_mpr_ctx_align"))
        menu.addSeparator()
        action_export = menu.addAction(tr_ui("viewer_mpr_ctx_save"))

        if hasattr(parent_panel, "auto_align_applicator"):
            action_align.triggered.connect(parent_panel.auto_align_applicator)
        else:
            action_align.setEnabled(False)

        parent_viewer = parent_panel.parent() if parent_panel is not None else None
        postproc_enabled = getattr(parent_viewer, "postprocessing_enabled", True) if parent_viewer is not None else True
        if hasattr(parent_panel, "export_aligned_dicom_series") and postproc_enabled:
            action_export.triggered.connect(parent_panel.export_aligned_dicom_series)
        else:
            action_export.setEnabled(False)

        menu.exec(global_pos)

    def mouseDoubleClickEvent(self, event) -> None:
        is_shift = bool(
            (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) if hasattr(Qt, "KeyboardModifier")
            else (event.modifiers() & Qt.ShiftModifier)
        )
        if event.button() == BTN_LEFT:
            if is_shift:
                parent_panel = self.parent()
                if hasattr(parent_panel, "reset_rotation"):
                    parent_panel.reset_rotation()
                else:
                    self.set_rotation(0.0)
                    self.rotation_changed.emit(self.plane_type, 0.0)
                return
            self.double_clicked.emit(self.plane_type)

    def wheelEvent(self, event) -> None:
        modifiers = event.modifiers()
        is_ctrl = bool(
            (modifiers & Qt.KeyboardModifier.ControlModifier) if hasattr(Qt, "KeyboardModifier")
            else (modifiers & Qt.ControlModifier)
        )
        is_shift = bool(
            (modifiers & Qt.KeyboardModifier.ShiftModifier) if hasattr(Qt, "KeyboardModifier")
            else (modifiers & Qt.ShiftModifier)
        )
        delta = event.angleDelta().y()
        if delta == 0:
            return

        # Shift + Wheel: Rotate active plane by +/- 0.1 degree (with Alt: +/- 1.0 degree)
        if is_shift:
            is_alt = bool(
                (modifiers & Qt.KeyboardModifier.AltModifier) if hasattr(Qt, "KeyboardModifier")
                else (modifiers & Qt.AltModifier)
            )
            step = (1.0 if is_alt else 0.1) if delta > 0 else (-1.0 if is_alt else -0.1)
            if self.plane_type in (PLANE_CORONAL, PLANE_SAGITTAL):
                step = -step
            new_angle = round(self.rotation_angle + step, 1)
            self._is_wheel_rotating = True
            try:
                self.set_rotation(new_angle)
            finally:
                self._is_wheel_rotating = False
            return

        # Ctrl + Wheel: Zoom all planes synchronously (inverted to match 2D viewer)
        if is_ctrl:
            factor = 0.9 if delta > 0 else 1.1
            new_zoom = max(0.05, min(30.0, self.zoom_factor * factor))
            self.zoom_changed.emit(new_zoom)
            return

        # Standard Wheel: Cyclic Slice Navigation along active plane normal
        step = 1 if delta > 0 else -1

        if self.vol is None:
            return

        _, _, _, _, _, _, n_idx, n_dim = self._get_plane_axes_spec()
        new_float = self._get_float_cursor()
        curr_val = new_float[n_idx]
        if step > 0:
            new_val = 0.0 if curr_val >= float(n_dim - 1) - 1e-4 else min(float(n_dim - 1), curr_val + float(step))
        else:
            new_val = float(n_dim - 1) if curr_val <= 1e-4 else max(0.0, curr_val + float(step))
        new_float[n_idx] = new_val
        new_x = int(round(new_float[0]))
        new_y = int(round(new_float[1]))
        new_z = int(round(new_float[2]))

        parent_panel = self.parent()
        if hasattr(parent_panel, "_sync_axis_mm_from_cursor_axes"):
            parent_panel._sync_axis_mm_from_cursor_axes((n_idx,), float_cur=new_float)
        if hasattr(parent_panel, "_schedule_nav_update"):
            parent_panel._schedule_nav_update("wheel", self, new_x, new_y, new_z, new_float)
            self.slice_scrolled.emit(new_x, new_y, new_z)
        else:
            self.set_cursor(new_x, new_y, new_z, float_cur=new_float)
            self.cursor_moved.emit(new_x, new_y, new_z)
            self.slice_scrolled.emit(new_x, new_y, new_z)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        key_r = Qt.Key.Key_R if hasattr(Qt.Key, "Key_R") else Qt.Key_R

        # Key R: Reset rotation across all planes (Eclipse TPS standard)
        if key == key_r:
            parent_panel = self.parent()
            if hasattr(parent_panel, "reset_rotation"):
                parent_panel.reset_rotation()
            else:
                self.set_rotation(0.0)
                self.rotation_changed.emit(self.plane_type, 0.0)
            return

        super().keyPressEvent(event)

    def _update_cursor_from_pos(self, pt) -> None:
        if self.vol is None or self._target_rect.isEmpty():
            return
        m_pt = self._map_screen_to_unrotated(pt)
        n_z, rows, cols = self.vol.shape

        fx = (m_pt.x() - self._target_rect.left()) / max(1.0, self._target_rect.width())
        fy = (m_pt.y() - self._target_rect.top()) / max(1.0, self._target_rect.height())

        fx = max(0.0, min(1.0, fx))
        fy = max(0.0, min(1.0, fy))

        new_x = self.cur_x
        new_y = self.cur_y
        new_z = self.cur_z

        if self.plane_type == PLANE_AXIAL:
            new_x = int(round(fx * (cols - 1)))
            new_y = int(round(fy * (rows - 1)))
        elif self.plane_type == PLANE_CORONAL:
            new_x = int(round(fx * (cols - 1)))
            new_z = int(round((1.0 - fy) * (n_z - 1)))
        else: # PLANE_SAGITTAL
            new_y = int(round((1.0 - fx) * (rows - 1)))
            new_z = int(round((1.0 - fy) * (n_z - 1)))

        self.set_cursor(new_x, new_y, new_z)
        self.cursor_moved.emit(new_x, new_y, new_z)


class MprPanelWidget(QWidget):
    """
    2x2 MPR Container widget:
    - (0, 0): Axial View (XY)
    - (0, 1): Empty Frame (clean placeholder for future 3D view)
    - (1, 0): Coronal View (XZ)
    - (1, 1): Sagittal View (YZ)
    Coordinates, slices, zoom, pan, and W/L parameters are coordinated across views.
    """
    cursor_changed = pyqtSignal(int, int, int) # (x, y, z)
    zoom_changed = pyqtSignal(float)
    pan_changed = pyqtSignal(QPointF)
    plane_pan_changed = pyqtSignal(str, QPointF) # (plane_type, pan)
    rotation_changed = pyqtSignal(str, float) # (plane_type, angle)
    plane_maximized = pyqtSignal(str) # plane_type or "" if restored
    window_changed = pyqtSignal(float, float) # (window_width, window_center)
    navigation_refined = pyqtSignal()
    alignment_applied = pyqtSignal(object) # alignment result dict

    def __init__(self, parent: QWidget = None) -> None:
        super().__init__(parent)
        self.vol = None
        self.spline_coeffs = None
        self.ipp0 = [0.0, 0.0, 0.0]
        self.spacing = (1.0, 1.0, 1.0)
        self.cur_x = 0
        self.cur_y = 0
        self.cur_z = 0
        self._float_cur = [0.0, 0.0, 0.0]
        self.window_width = 400.0
        self.window_center = 40.0
        self.zoom_factor = 1.0
        self.pan_offset = QPointF(0, 0)
        self.pan_mm_x = 0.0
        self.pan_mm_y = 0.0
        self.pan_mm_z = 0.0
        self.axis_mm = [0.0, 0.0, 0.0]
        self.rot_x = 0.0
        self.rot_y = 0.0
        self.rot_z = 0.0
        self._rot_matrix = np.eye(3, dtype=np.float64)
        self._frame_origin_mm = np.zeros(3, dtype=np.float64)
        self.structures: dict = {}
        self.enabled_structures: set = set()
        self.show_structures_globally: bool = True
        self.structure_cache: MprStructureCache | None = None
        self.align_rot_matrix: np.ndarray | None = None
        self.align_origin_mm: np.ndarray | None = None
        self._maximized_plane = None
        self.osd_visible = True
        self.ruler_active = False
        self.hu_active = False
        self.smooth_rendering = True
        self.isotropic_sampling = True
        self.adaptive_quality = True
        self._adaptive_tier = 2  # 0=(0.5x,80,no-AA), 1=(0.75x,96,no-AA), 2=(1.0x,128,AA)
        self._adaptive_ema_ms = 0.0
        self._adaptive_slow_streak = 0
        self._adaptive_fast_streak = 0
        self._fast_motion_active = False
        self._rot_precision_mode = True
        self._rot_speed_ema = 0.0
        self._pan_speed_ema = 0.0
        self._last_rot_event_ts = 0.0
        self._last_rot_event_angle: float | None = None
        self._last_rot_event_plane: str | None = None
        self._last_pan_event_ts = 0.0
        self._interactive_draft = False
        self._pending_rot: tuple[str, float] | None = None
        self._last_rot_render_ts = 0.0

        self._rot_coalesce_timer = QTimer(self)
        self._rot_coalesce_timer.setSingleShot(True)
        self._rot_coalesce_timer.setInterval(16)
        self._rot_coalesce_timer.timeout.connect(self._flush_coalesced_rotation)

        self._rot_refine_timer = QTimer(self)
        self._rot_refine_timer.setSingleShot(True)
        self._rot_refine_timer.setInterval(140)
        self._rot_refine_timer.timeout.connect(self._refine_rotation)

        self._pending_nav: tuple | None = None
        self._last_nav_render_ts = 0.0

        self._nav_coalesce_timer = QTimer(self)
        self._nav_coalesce_timer.setSingleShot(True)
        self._nav_coalesce_timer.setInterval(16)
        self._nav_coalesce_timer.timeout.connect(self._flush_coalesced_nav)

        self._nav_refine_timer = QTimer(self)
        self._nav_refine_timer.setSingleShot(True)
        self._nav_refine_timer.setInterval(140)
        self._nav_refine_timer.timeout.connect(self._refine_navigation)

        self._setup_ui()

    def _stop_nav_timers(self) -> None:
        self._nav_coalesce_timer.stop()
        self._nav_refine_timer.stop()
        self._pending_nav = None

    def _compute_rotation_matrix(self) -> np.ndarray:
        return compute_rotation_matrix_deg(self.rot_x, self.rot_y, self.rot_z)

    def _setup_ui(self) -> None:
        self.setStyleSheet("MprPanelWidget { background-color: #000000; }")
        self.grid_layout = QGridLayout(self)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(1)
        self.grid_layout.setRowStretch(0, 1)
        self.grid_layout.setRowStretch(1, 1)
        self.grid_layout.setColumnStretch(0, 1)
        self.grid_layout.setColumnStretch(1, 1)

        # 3 Orthogonal viewports
        self.view_axial = MprSliceWidget(PLANE_AXIAL, self)
        self.view_coronal = MprSliceWidget(PLANE_CORONAL, self)
        self.view_sagittal = MprSliceWidget(PLANE_SAGITTAL, self)

        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.cursor_moved.connect(self._on_subview_cursor_moved)
            v.zoom_changed.connect(self._on_subview_zoom_changed)
            v.pan_delta_requested.connect(self._on_subview_pan_delta)
            v.rotation_changed.connect(self._on_subview_rotation_changed)
            v.rotation_finished.connect(self._on_subview_rotation_finished)
            v.double_clicked.connect(self._toggle_maximize_plane)
            v.cycle_plane_requested.connect(self._cycle_maximized_plane)
            v.window_changed.connect(self._on_subview_window_changed)

        # Empty Frame in Top-Right (0, 1) as requested (pure black)
        self.view_empty = QFrame(self)
        self.view_empty.setStyleSheet("background-color: #000000; border: none;")
        self.view_empty.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        # Exact layout requested by user:
        # Верх-лево (0, 0): Аксиальная
        # Верх-право (0, 1): Пустое окно
        # Низ-лево (1, 0): Фронтальная / Коронарная
        # Низ-право (1, 1): Сагиттальная
        self.grid_layout.addWidget(self.view_axial, 0, 0)
        self.grid_layout.addWidget(self.view_empty, 0, 1)
        self.grid_layout.addWidget(self.view_coronal, 1, 0)
        self.grid_layout.addWidget(self.view_sagittal, 1, 1)

    def ensure_spline_coeffs(self) -> np.ndarray | None:
        """Return cached float32 cubic B-spline coefficients for the loaded volume."""
        if self.vol is None:
            return None
        if self.spline_coeffs is None or self.spline_coeffs.shape != self.vol.shape:
            self.spline_coeffs = compute_cubic_spline_coeffs(self.vol)
            for v in (self.view_axial, self.view_coronal, self.view_sagittal):
                v.spline_coeffs = self.spline_coeffs
        return self.spline_coeffs

    def set_volume_data(
        self,
        vol: np.ndarray,
        ipp0: list[float],
        spacing: tuple[float, float, float],
        window_width: float,
        window_center: float,
        initial_z: int = None,
        slice_files: list = None,
        initial_zoom: float = 1.0,
        spline_coeffs: np.ndarray | None = None,
        initial_cursor: list[float] | tuple[float, float, float] | None = None
    ) -> None:
        self.vol = vol
        self.spline_coeffs = spline_coeffs if (spline_coeffs is not None and spline_coeffs.shape == vol.shape) else None
        self.ipp0 = list(ipp0)
        self.spacing = tuple(spacing)
        self.window_width = window_width
        self.window_center = window_center
        self.slice_files = [item[0] if isinstance(item, tuple) else item for item in (slice_files or [])]
        self.zoom_factor = max(0.05, min(30.0, float(initial_zoom)))
        self.pan_offset = QPointF(0, 0)
        self.pan_mm_x = 0.0
        self.pan_mm_y = 0.0
        self.pan_mm_z = 0.0
        self.axis_mm = [0.0, 0.0, 0.0]
        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        self._pending_rot = None
        self._stop_nav_timers()
        self._interactive_draft = False
        self._reset_adaptive_motion_state()
        self.rot_x = 0.0
        self.rot_y = 0.0
        self.rot_z = 0.0
        R = np.eye(3, dtype=np.float64)
        self._rot_matrix = R
        self._frame_origin_mm = np.zeros(3, dtype=np.float64)

        n_z, rows, cols = vol.shape
        if initial_cursor is not None and len(initial_cursor) >= 3:
            fx = max(0.0, min(float(cols - 1), float(initial_cursor[0])))
            fy = max(0.0, min(float(rows - 1), float(initial_cursor[1])))
            fz = max(0.0, min(float(n_z - 1), float(initial_cursor[2])))
            self.cur_x = int(round(fx))
            self.cur_y = int(round(fy))
            self.cur_z = int(round(fz))
            self._float_cur = [fx, fy, fz]
        else:
            self.cur_x = cols // 2
            self.cur_y = rows // 2
            self.cur_z = (n_z // 2) if initial_z is None else max(0, min(n_z - 1, initial_z))
            self._float_cur = [float(self.cur_x), float(self.cur_y), float(self.cur_z)]

        self._sync_axis_mm_from_cursor_axes((0, 1, 2), float_cur=self._float_cur)

        self._adaptive_tier = 2
        self._adaptive_ema_ms = 0.0
        self._adaptive_slow_streak = 0
        self._adaptive_fast_streak = 0
        self._fast_motion_active = False
        self._last_rot_event_ts = 0.0
        self._last_rot_event_angle = None
        self._last_pan_event_ts = 0.0
        self._apply_adaptive_profile()

        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v._ruler_norm_pts = None
            v._ruler_drawing = False
            v._ruler_close_rect = None
            v.set_osd_visible(self.osd_visible)
            v.set_ruler_active(self.ruler_active)
            v.set_hu_active(self.hu_active)
            v.smooth_rendering = self.smooth_rendering
            v.isotropic_sampling = self.isotropic_sampling
            v.adaptive_quality = self.adaptive_quality
            v.set_zoom(self.zoom_factor)
            v.set_pan(QPointF(0, 0))
            v.set_rotation_matrix(R, 0.0, frame_origin_mm=self._frame_origin_mm)
            v.set_volume_data(
                vol=self.vol,
                ipp0=self.ipp0,
                spacing=self.spacing,
                cur_x=self.cur_x,
                cur_y=self.cur_y,
                cur_z=self.cur_z,
                window_width=self.window_width,
                window_center=self.window_center,
                spline_coeffs=self.spline_coeffs
            )
            v.set_align_transform(self.align_rot_matrix, self.align_origin_mm)
            v.set_structures(
                self.structures,
                self.enabled_structures,
                self.show_structures_globally,
                structure_cache=self.structure_cache,
            )
            v.set_cursor(self.cur_x, self.cur_y, self.cur_z, float_cur=self._float_cur)

    def set_structures(
        self,
        structures: dict,
        enabled_structures: set,
        show_globally: bool,
        shared_cache: MprStructureCache | None = None,
    ) -> MprStructureCache | None:
        self.structures = structures or {}
        self.enabled_structures = set(enabled_structures) if enabled_structures else set()
        self.show_structures_globally = bool(show_globally)

        if not self.structures:
            self.structure_cache = None
        elif shared_cache is not None:
            self.structure_cache = shared_cache
        elif self.vol is not None and (
            self.structure_cache is None
            or not self.structure_cache.matches(self.structures, self.vol.shape, self.ipp0, self.spacing)
        ):
            self.structure_cache = MprStructureCache(self.structures, self.vol.shape, self.ipp0, self.spacing)

        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_structures(
                self.structures,
                self.enabled_structures,
                self.show_structures_globally,
                structure_cache=self.structure_cache,
            )
        return self.structure_cache

    def set_align_transform(
        self,
        rot_matrix: np.ndarray | None = None,
        origin_mm: np.ndarray | list[float] | None = None,
    ) -> None:
        if rot_matrix is None:
            self.align_rot_matrix = None
            self.align_origin_mm = None
        else:
            self.align_rot_matrix = np.array(rot_matrix, dtype=np.float64)
            self.align_origin_mm = (
                np.array(origin_mm, dtype=np.float64)
                if origin_mm is not None
                else np.zeros(3, dtype=np.float64)
            )
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_align_transform(self.align_rot_matrix, self.align_origin_mm)

    def clear_volume(self) -> None:
        """Stop pending MPR timers and release 3D volumes across container and all 3 viewports."""
        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        self._pending_rot = None
        self._stop_nav_timers()
        self._interactive_draft = False
        self._reset_adaptive_motion_state()
        self.vol = None
        self.spline_coeffs = None
        self.slice_files = []
        self.structure_cache = None
        self.align_rot_matrix = None
        self.align_origin_mm = None
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.clear_volume()

    def set_contour_donor_panel(self, donor_panel: "MprPanelWidget | None") -> None:
        """Link derived MPR views to reuse identical contours from original MPR views."""
        pairs = (
            (self.view_axial, donor_panel.view_axial if donor_panel else None),
            (self.view_coronal, donor_panel.view_coronal if donor_panel else None),
            (self.view_sagittal, donor_panel.view_sagittal if donor_panel else None),
        )
        for v, donor in pairs:
            v._contour_donor = donor
            if donor is not None:
                donor._contour_ready_peer = v

    def _refresh_views_batch(self, views: list[MprSliceWidget], draft: bool) -> None:
        """Compute slice HU (and SDF contours when needed) across views in parallel."""
        active = [v for v in views if v.vol is not None]
        for v in views:
            if v.vol is None:
                v.refresh_slice(draft=draft)
        if not active:
            return
        if len(active) == 1:
            active[0].refresh_slice(draft=draft)
            return

        for v in active:
            v._clamp_cursor_to_volume()
        if not draft and any(v._is_rotated() for v in active):
            self.ensure_spline_coeffs()

        work_items: list[tuple[MprSliceWidget, bool, bool]] = []
        donor_views: list[MprSliceWidget] = []
        for v in active:
            is_rot = v._is_rotated()
            target_draft = bool(draft and is_rot)
            want_contours = False
            if (
                v.show_structures_globally
                and v.structures
                and v.enabled_structures
                and v.structure_cache is not None
            ):
                direct_axial = (v.plane_type == PLANE_AXIAL and not is_rot and not v._has_align_transform())
                peer = getattr(v, "_contour_ready_peer", None)
                can_reuse_donor = (
                    v._can_reuse_donor_contours(getattr(v, "_contour_donor", None), target_draft=target_draft)
                    or (
                        peer is not None
                        and not peer._contours_dirty
                        and v._can_reuse_donor_contours(peer, target_draft=target_draft)
                    )
                )
                if can_reuse_donor:
                    donor_views.append(v)
                elif not direct_axial:
                    want_contours = True
                    cache = v.structure_cache
                    for roi_num, roi_data in v.structures.items():
                        if roi_data.get("name", "") in v.enabled_structures and not cache.has_roi_entry(roi_num):
                            cache.get_roi_entry(roi_num)

            work_items.append((v, target_draft, want_contours))

        def _compute_one(item: tuple[MprSliceWidget, bool, bool]):
            v_item, is_dr, calc_ct = item
            slice_res = v_item._compute_slice_hu(draft=draft)
            ct_res = (
                v_item._compute_sdf_contour_segments(is_dr)
                if (slice_res is not None and calc_ct)
                else None
            )
            return slice_res, ct_res

        results = list(_get_mpr_executor().map(_compute_one, work_items))
        for (v_item, _, _), (slice_res, ct_res) in zip(work_items, results):
            v_item._apply_computed_slice(slice_res)
            if ct_res is not None:
                v_item._apply_sdf_contour_segments(ct_res)

        for v_donor in donor_views:
            if v_donor._contours_dirty:
                v_donor._resolve_donor_contours()

    def set_cursor(
        self,
        cur_x: int,
        cur_y: int,
        cur_z: int,
        float_cur: list[float] | tuple[float, float, float] | None = None,
        draft: bool = False
    ) -> None:
        eff_draft = bool(draft and self.adaptive_quality)
        self.cur_x = cur_x
        self.cur_y = cur_y
        self.cur_z = cur_z
        self._float_cur = (
            [float(float_cur[0]), float(float_cur[1]), float(float_cur[2])]
            if float_cur is not None
            else [float(cur_x), float(cur_y), float(cur_z)]
        )

        to_refresh = [
            v for v in (self.view_axial, self.view_coronal, self.view_sagittal)
            if v.set_cursor(cur_x, cur_y, cur_z, float_cur=self._float_cur, draft=eff_draft, refresh=False)
        ]
        if to_refresh:
            self._refresh_views_batch(to_refresh, draft=eff_draft)

    def scroll_axial_to(self, target_z: int, draft: bool = False) -> None:
        """Scroll axial plane along rotated axis R[:, 2] while keeping Coronal and Sagittal fixed."""
        if self.vol is None:
            return
        n_z = self.vol.shape[0]
        target_z = max(0, min(n_z - 1, int(target_z)))
        curr = list(getattr(self, "_float_cur", [float(self.cur_x), float(self.cur_y), float(self.cur_z)]))
        new_float = [float(curr[0]), float(curr[1]), float(target_z)]
        self.set_cursor(int(round(new_float[0])), int(round(new_float[1])), target_z, float_cur=new_float, draft=draft)

    def refine_draft_views(self) -> None:
        """Re-render only slices currently showing draft preview at full quality."""
        to_refine = [
            v for v in (self.view_axial, self.view_coronal, self.view_sagittal)
            if getattr(v, "_slice_is_draft", False)
        ]
        if to_refine:
            self._refresh_views_batch(to_refine, draft=False)

    def _on_subview_window_changed(self, width: float, center: float) -> None:
        self.set_window_params(width, center)
        self.window_changed.emit(float(width), float(center))

    def set_window_params(self, width: float, center: float) -> None:
        self.window_width = width
        self.window_center = center
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_window_params(width, center)

    def set_osd_visible(self, visible: bool) -> None:
        self.osd_visible = bool(visible)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_osd_visible(self.osd_visible)

    def set_ruler_active(self, active: bool) -> None:
        self.ruler_active = bool(active)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_ruler_active(self.ruler_active)

    def set_hu_active(self, active: bool) -> None:
        """Enable or disable left-drag HU window/level across all MPR views."""
        self.hu_active = bool(active)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_hu_active(self.hu_active)

    _ADAPTIVE_TIERS = (
        (0.50, 80, False),   # Tier 0: maximum responsiveness (256px equiv, fast contours)
        (0.75, 96, False),   # Tier 1: balanced sharpness and framerate
        (1.00, 128, True),   # Tier 2: native CT resolution with order=1 + AA contours
    )

    @staticmethod
    def _update_motion_ema(
        prev_ema: float,
        inst_rate: float,
        dt: float,
        spike_active: bool,
    ) -> float:
        if prev_ema <= 0.0:
            return inst_rate if spike_active else inst_rate * 0.35
        alpha = min(0.55, max(0.15, dt / 0.12))
        ema = (1.0 - alpha) * prev_ema + alpha * inst_rate
        return max(ema, inst_rate) if spike_active else ema

    def _reset_adaptive_motion_state(self) -> None:
        self._fast_motion_active = False
        self._rot_precision_mode = True
        self._rot_speed_ema = 0.0
        self._pan_speed_ema = 0.0
        self._last_rot_event_ts = 0.0
        self._last_rot_event_angle = None
        self._last_rot_event_plane = None
        self._last_pan_event_ts = 0.0

    def set_adaptive_quality(self, enabled: bool) -> None:
        """Enable or disable adaptive draft quality during interactive rotation and panning."""
        enabled = bool(enabled)
        if getattr(self, "adaptive_quality", True) == enabled:
            return
        self.adaptive_quality = enabled
        self._adaptive_tier = 2
        self._adaptive_ema_ms = 0.0
        self._adaptive_slow_streak = 0
        self._adaptive_fast_streak = 0
        self._reset_adaptive_motion_state()
        self._apply_adaptive_profile()
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_adaptive_quality(enabled)
        if not enabled:
            self._rot_refine_timer.stop()
            self._nav_refine_timer.stop()
            self.refine_draft_views()

    def _apply_adaptive_profile(self) -> None:
        tier = max(0, min(len(self._ADAPTIVE_TIERS) - 1, int(self._adaptive_tier)))
        if self._fast_motion_active and tier > 0:
            tier -= 1
        draft_scale, grid_cap, use_aa = self._ADAPTIVE_TIERS[tier]
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_draft_profile(draft_scale, grid_cap, use_aa)

    def _record_draft_frame_timing(self, elapsed_ms: float) -> None:
        if not self.adaptive_quality:
            return
        parent_viewer = self.parent()
        is_split = getattr(parent_viewer, "view_mode", "original") == "side_by_side"
        budget_ms = 26.0 if is_split else 48.0

        self._adaptive_ema_ms = (
            elapsed_ms if self._adaptive_ema_ms <= 0.0
            else (0.7 * self._adaptive_ema_ms + 0.3 * elapsed_ms)
        )
        if elapsed_ms > budget_ms * 1.15:
            self._adaptive_fast_streak = 0
            self._adaptive_slow_streak += 1
            if (elapsed_ms > budget_ms * 1.8 or self._adaptive_slow_streak >= 2) and self._adaptive_tier > 0:
                self._adaptive_tier -= 1
                self._adaptive_slow_streak = 0
        elif self._adaptive_ema_ms < budget_ms * 0.65 and not self._fast_motion_active:
            self._adaptive_slow_streak = 0
            self._adaptive_fast_streak += 1
            if self._adaptive_fast_streak >= 6 and self._adaptive_tier < len(self._ADAPTIVE_TIERS) - 1:
                self._adaptive_tier += 1
                self._adaptive_fast_streak = 0
        else:
            self._adaptive_slow_streak = 0
        self._apply_adaptive_profile()

    def set_smooth_rendering(self, enabled: bool) -> None:
        """Enable or disable smooth pixmap scaling across all MPR views."""
        self.smooth_rendering = bool(enabled)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_smooth_rendering(self.smooth_rendering)

    def set_isotropic_sampling(self, enabled: bool) -> None:
        """Enable or disable isotropic Z resampling across MPR views."""
        self.isotropic_sampling = bool(enabled)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_isotropic_sampling(self.isotropic_sampling)

    def set_zoom(self, zoom: float) -> None:
        self.zoom_factor = max(0.05, min(30.0, float(zoom)))
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_zoom(self.zoom_factor)

    def get_unified_scale(self) -> float:
        if getattr(self, "_maximized_plane", None) is not None:
            return 0.0
        if self.vol is None:
            return 0.0
        spacing = float(self.grid_layout.spacing())
        cell_w = max(1.0, (float(self.width()) - spacing) / 2.0)
        cell_h = max(1.0, (float(self.height()) - spacing) / 2.0)
        n_z, rows, cols = self.vol.shape
        dy, dx, dz = self.spacing
        max_w = max(float(cols * dx), float(rows * dy))
        max_h = max(float(rows * dy), float(n_z * dz))
        return min(cell_w / max_w, cell_h / max_h) * self.zoom_factor

    def _apply_pan_to_views(self) -> None:
        self.pan_offset = QPointF(self.pan_mm_x, self.pan_mm_y)
        self.view_axial.set_pan_mm(QPointF(self.pan_mm_x, self.pan_mm_y))
        self.view_coronal.set_pan_mm(QPointF(self.pan_mm_x, self.pan_mm_z))
        # Sagittal horizontal axis maps Posterior-left / Anterior-right (inverted relative to Axial Y)
        self.view_sagittal.set_pan_mm(QPointF(-self.pan_mm_y, self.pan_mm_z))

    def _apply_axis_mm_to_views(self) -> None:
        coords = list(self.axis_mm)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.axis_mm = list(coords)

    def _sync_axis_mm_from_cursor_axes(self, axis_indices, float_cur=None) -> None:
        if self.vol is None:
            return
        n_z, rows, cols = self.vol.shape
        dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])
        fc = list(self._float_cur if float_cur is None else float_cur)
        for idx in axis_indices:
            if idx == 0:
                fx = fc[0] / max(1.0, float(cols - 1))
                self.axis_mm[0] = (fx - 0.5) * float(cols) * dx + self.pan_mm_x
            elif idx == 1:
                fy = fc[1] / max(1.0, float(rows - 1))
                self.axis_mm[1] = (fy - 0.5) * float(rows) * dy + self.pan_mm_y
            elif idx == 2:
                fz = fc[2] / max(1.0, float(n_z - 1))
                self.axis_mm[2] = (fz - 0.5) * float(n_z) * dz - self.pan_mm_z
        self._apply_axis_mm_to_views()

    def get_axis_mm_3d(self) -> tuple[float, float, float]:
        return (self.axis_mm[0], self.axis_mm[1], self.axis_mm[2])

    def set_axis_mm_3d(self, ax: float, ay: float, az: float) -> None:
        self.axis_mm = [float(ax), float(ay), float(az)]
        self._apply_axis_mm_to_views()
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.update()

    def _recompute_cursor_from_view(self, source_view: MprSliceWidget) -> None:
        if self.vol is None:
            return
        ww = float(source_view.width())
        wh = float(source_view.height())
        if ww <= 1.0 or wh <= 1.0:
            return
        sc = max(1e-6, float(source_view._compute_scale()))
        phys_w, phys_h, _, _ = source_view._get_physical_dims()
        draw_w = phys_w * sc
        draw_h = phys_h * sc
        draw_x = (ww - draw_w) / 2.0 + source_view.pan_mm.x() * sc
        draw_y = (wh - draw_h) / 2.0 + source_view.pan_mm.y() * sc
        cx_px, cy_px = source_view.get_crosshair_screen_pos(ww, wh, sc)

        fx = max(0.0, min(1.0, (cx_px - draw_x) / max(1.0, draw_w)))
        fy = max(0.0, min(1.0, (cy_px - draw_y) / max(1.0, draw_h)))

        h_idx, h_dim, h_flip, v_idx, v_dim, v_flip, _, _ = source_view._get_plane_axes_spec()
        new_float = list(getattr(self, "_float_cur", [float(self.cur_x), float(self.cur_y), float(self.cur_z)]))
        new_float[h_idx] = ((1.0 - fx) if h_flip else fx) * float(h_dim - 1)
        new_float[v_idx] = ((1.0 - fy) if v_flip else fy) * float(v_dim - 1)

        new_x = int(round(new_float[0]))
        new_y = int(round(new_float[1]))
        new_z = int(round(new_float[2]))
        source_view.cur_x = new_x
        source_view.cur_y = new_y
        source_view.cur_z = new_z
        source_view._float_cur = list(new_float)
        self._schedule_nav_update("pan", source_view, new_x, new_y, new_z, new_float)

    def set_pan(self, pan: QPointF) -> None:
        self.pan_mm_x = pan.x()
        self.pan_mm_y = pan.y()
        self._apply_pan_to_views()

    def set_plane_pan(self, plane_type: str, pan: QPointF) -> None:
        if plane_type == PLANE_AXIAL:
            self.pan_mm_x = pan.x()
            self.pan_mm_y = pan.y()
        elif plane_type == PLANE_CORONAL:
            self.pan_mm_x = pan.x()
            self.pan_mm_z = pan.y()
        elif plane_type == PLANE_SAGITTAL:
            self.pan_mm_y = -pan.x()
            self.pan_mm_z = pan.y()
        self._apply_pan_to_views()

    def _apply_rotation_around_cursor(self, R_new: np.ndarray, is_reset: bool = False, draft: bool = False) -> None:
        """Update rotation matrix while keeping the 3D world point under the crosshair stationary."""
        R_old = self._rot_matrix
        O_old = self._frame_origin_mm
        curr = list(getattr(self, "_float_cur", [float(self.cur_x), float(self.cur_y), float(self.cur_z)]))
        is_identity = is_reset or np.allclose(R_new, np.eye(3), atol=1e-3)
        cursor_changed = False

        if self.vol is not None:
            n_z, rows, cols = self.vol.shape
            dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])
            c_world = _compute_world_cursor_mm(R_old, O_old, curr, self.spacing)
            if is_identity:
                O_new = np.zeros(3, dtype=np.float64)
                new_float = [
                    float(np.clip(c_world[0] / dx, 0.0, float(cols - 1))),
                    float(np.clip(c_world[1] / dy, 0.0, float(rows - 1))),
                    float(np.clip(c_world[2] / dz, 0.0, float(n_z - 1))),
                ]
                new_x, new_y, new_z = int(round(new_float[0])), int(round(new_float[1])), int(round(new_float[2]))
                cursor_changed = (new_x, new_y, new_z) != (self.cur_x, self.cur_y, self.cur_z)
                self._float_cur = new_float
                self.cur_x, self.cur_y, self.cur_z = new_x, new_y, new_z
                for v in (self.view_axial, self.view_coronal, self.view_sagittal):
                    v.cur_x, v.cur_y, v.cur_z = new_x, new_y, new_z
                    v._float_cur = list(new_float)
            else:
                s_mm = np.array([curr[0] * dx, curr[1] * dy, curr[2] * dz], dtype=np.float64)
                O_new = c_world - R_new @ s_mm
        else:
            O_new = np.zeros(3, dtype=np.float64)

        self._rot_matrix = np.eye(3, dtype=np.float64) if is_identity else R_new
        self._frame_origin_mm = O_new

        views = [self.view_axial, self.view_coronal, self.view_sagittal]
        for v in views:
            a = (
                0.0 if is_reset else
                (self.rot_z if v.plane_type == PLANE_AXIAL else (self.rot_y if v.plane_type == PLANE_CORONAL else self.rot_x))
            )
            v.set_rotation_matrix(
                self._rot_matrix,
                a,
                frame_origin_mm=self._frame_origin_mm,
                draft=draft,
                refresh=False,
            )
        self._refresh_views_batch(views, draft=draft)

        if cursor_changed:
            self.cursor_changed.emit(self.cur_x, self.cur_y, self.cur_z)

    def set_plane_rotation(self, plane_type: str, angle: float, draft: bool = False) -> None:
        if plane_type == "all":
            self.reset_rotation()
            return
        eff_draft = bool(draft and self.adaptive_quality)
        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        self._pending_rot = None
        self._stop_nav_timers()
        if plane_type == PLANE_AXIAL:
            self.rot_z = angle
        elif plane_type == PLANE_CORONAL:
            self.rot_y = angle
        elif plane_type == PLANE_SAGITTAL:
            self.rot_x = angle

        self._apply_rotation_around_cursor(self._compute_rotation_matrix(), draft=eff_draft)

    def reset_rotation(self) -> None:
        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        self._pending_rot = None
        self._stop_nav_timers()
        self._interactive_draft = False
        self._reset_adaptive_motion_state()
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v._is_rotating = False
            v._is_wheel_rotating = False
        self.rot_x = 0.0
        self.rot_y = 0.0
        self.rot_z = 0.0
        self._apply_rotation_around_cursor(np.eye(3, dtype=np.float64), is_reset=True, draft=False)
        self.rotation_changed.emit("all", 0.0)

    def reset_to_center(self) -> None:
        if self.vol is None:
            return
        self.reset_rotation()
        self.pan_mm_x = 0.0
        self.pan_mm_y = 0.0
        self.pan_mm_z = 0.0
        self.pan_offset = QPointF(0, 0)
        self._apply_pan_to_views()
        n_z, rows, cols = self.vol.shape
        cx = cols // 2
        cy = rows // 2
        cz = n_z // 2
        center_fc = [float(cx), float(cy), float(cz)]
        self._sync_axis_mm_from_cursor_axes((0, 1, 2), float_cur=center_fc)
        self.set_cursor(cx, cy, cz, float_cur=center_fc)
        self.cursor_changed.emit(cx, cy, cz)

    def apply_alignment(self, res: dict, *, emit_signal: bool = False) -> bool:
        """Apply applicator alignment (angles, world pivot, cursor) to all 3 viewports."""
        if self.vol is None or not res:
            return False

        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        self._pending_rot = None
        self._stop_nav_timers()
        self._interactive_draft = False
        self._reset_adaptive_motion_state()

        self.rot_x = float(res["rot_x"])
        self.rot_y = float(res["rot_y"])
        self.rot_z = float(res["rot_z"])
        n_z, rows, cols = self.vol.shape
        raw_fc = res.get("float_cur")
        if raw_fc is not None and len(raw_fc) >= 3:
            float_cur = [
                max(0.0, min(float(cols - 1), float(raw_fc[0]))),
                max(0.0, min(float(rows - 1), float(raw_fc[1]))),
                max(0.0, min(float(n_z - 1), float(raw_fc[2]))),
            ]
        else:
            float_cur = [
                max(0.0, min(float(cols - 1), float(res["cur_x"]))),
                max(0.0, min(float(rows - 1), float(res["cur_y"]))),
                max(0.0, min(float(n_z - 1), float(res["cur_z"]))),
            ]
        self._float_cur = float_cur
        self.cur_x = int(round(float_cur[0]))
        self.cur_y = int(round(float_cur[1]))
        self.cur_z = int(round(float_cur[2]))

        dy, dx, dz = float(self.spacing[0]), float(self.spacing[1]), float(self.spacing[2])
        pivot_mm = np.array([float_cur[0] * dx, float_cur[1] * dy, float_cur[2] * dz], dtype=np.float64)
        R = self._compute_rotation_matrix()
        self._rot_matrix = R
        self._frame_origin_mm = pivot_mm - R @ pivot_mm
        self._sync_axis_mm_from_cursor_axes((0, 1, 2), float_cur=float_cur)

        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            a = self.rot_z if v.plane_type == PLANE_AXIAL else (self.rot_y if v.plane_type == PLANE_CORONAL else self.rot_x)
            v.cur_x = self.cur_x
            v.cur_y = self.cur_y
            v.cur_z = self.cur_z
            v._float_cur = list(float_cur)
            v.set_rotation_matrix(R, a, frame_origin_mm=self._frame_origin_mm)

        if emit_signal:
            self.alignment_applied.emit(dict(res))
            self.cursor_changed.emit(self.cur_x, self.cur_y, self.cur_z)
        return True

    def auto_align_applicator(self, _checked: bool = False, *, emit_signal: bool = True, silent: bool = False) -> bool:
        if self.vol is None:
            return False

        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        self._pending_rot = None
        self._stop_nav_timers()
        self._interactive_draft = False

        res = detect_applicator_orientation(self.vol, self.spacing)
        if res is None:
            if not silent:
                show_dark_message_box(
                    self,
                    tr_ui("viewer_mpr_auto_align_title"),
                    tr_ui("viewer_mpr_not_detected")
                )
            return False

        return self.apply_alignment(res, emit_signal=emit_signal)

    def export_aligned_dicom_series(self) -> None:
        parent_viewer = self.parent()
        if parent_viewer is not None and not getattr(parent_viewer, "postprocessing_enabled", True):
            return

        if self.vol is None:
            show_dark_message_box(
                self,
                tr_ui("viewer_mpr_save_title"),
                tr_ui("viewer_mpr_no_volume")
            )
            return

        slice_paths = getattr(self, "slice_files", None)
        if not slice_paths:
            parent_viewer = self.parent()
            if hasattr(parent_viewer, "sorted_files") and parent_viewer.sorted_files:
                slice_paths = [item[0] if isinstance(item, tuple) else item for item in parent_viewer.sorted_files]
            elif hasattr(parent_viewer, "derived_files") and parent_viewer.derived_files:
                slice_paths = [item[0] if isinstance(item, tuple) else item for item in parent_viewer.derived_files]

        if not slice_paths:
            show_dark_message_box(
                self,
                tr_ui("viewer_mpr_save_title"),
                tr_ui("viewer_mpr_no_source_files")
            )
            return

        geom_ok, geom_err = validate_aligned_export_geometry(slice_paths, self.vol)
        if not geom_ok:
            show_dark_message_box(
                self,
                tr_ui("viewer_mpr_save_title"),
                geom_err,
                icon=QMessageBox.Icon.Warning
            )
            return

        choice_dlg = MprExportChoiceDialog(
            parent=self,
            rot_x=self.rot_x,
            rot_y=self.rot_y,
            rot_z=self.rot_z,
            n_slices=len(slice_paths)
        )
        if choice_dlg.exec() != QDialog.DialogCode.Accepted or not choice_dlg.selected_action:
            return

        action = choice_dlg.selected_action

        from ui.loading_dialog import LoadingProgressDialog
        progress_dialog = LoadingProgressDialog(
            self,
            title=tr_ui("viewer_mpr_save_title"),
            show_cancel=True
        )
        progress_dialog.set_custom_progress(0, len(slice_paths), f"0 / {len(slice_paths)}")

        export_float_cur = list(getattr(self, "_float_cur", [float(self.cur_x), float(self.cur_y), float(self.cur_z)]))

        worker = MprExportAlignedWorker(
            slice_paths=slice_paths,
            vol=self.vol,
            spacing=self.spacing,
            rot_x=self.rot_x,
            rot_y=self.rot_y,
            rot_z=self.rot_z,
            cur_x=self.cur_x,
            cur_y=self.cur_y,
            cur_z=self.cur_z,
            mode=action,
            parent=self,
            origin_mm=self._frame_origin_mm,
            float_cur=export_float_cur,
            spline_coeffs=self.spline_coeffs
        )
        progress_dialog.on_cancel_cb = worker.cancel

        def on_prog(cur: int, tot: int, text: str) -> None:
            progress_dialog.set_custom_progress(cur, tot, tr_ui("viewer_mpr_saving_progress", text))

        def on_fin(res: dict) -> None:
            progress_dialog.accept()
            out_files = res.get("files", [])
            out_dir = res.get("output_dir", "")
            mode = res.get("mode", "new")
            cnt = res.get("count", len(out_files))
            series_uid = res.get("series_uid", "")
            series_desc = res.get("series_desc", "CT (Aligned)")

            parent_viewer = self.parent()
            if mode == "replace":
                show_dark_message_box(
                    self,
                    tr_ui("viewer_mpr_save_done_title"),
                    tr_ui("viewer_mpr_save_done_replace", cnt)
                )
                if hasattr(parent_viewer, "load_series"):
                    parent_viewer.load_series(out_files)
            else:
                after_dlg = MprAfterSaveDialog(self, n_slices=cnt, out_dir=out_dir)
                accepted = (after_dlg.exec() == QDialog.DialogCode.Accepted)
                chosen_mode = after_dlg.selected_mode if (accepted and after_dlg.selected_mode) else None

                if hasattr(parent_viewer, "register_derived_series"):
                    target = chosen_mode or getattr(parent_viewer, "view_mode", "original")
                    parent_viewer.register_derived_series(
                        files=out_files,
                        series_uid=series_uid,
                        desc=series_desc,
                        target_mode=target,
                        initial_cursor=export_float_cur,
                        reset_orig_rotation=(chosen_mode in ("original", "side_by_side")),
                        align_angles=res.get("align_angles"),
                        align_origin_mm=res.get("align_origin_mm"),
                    )
                elif chosen_mode == "processed" and hasattr(parent_viewer, "load_series"):
                    parent_viewer.load_series(out_files)

        def on_err(err_msg: str) -> None:
            progress_dialog.reject()
            show_dark_message_box(
                self,
                tr_ui("viewer_mpr_save_error_title"),
                tr_ui("viewer_mpr_save_error_msg", err_msg),
                icon=QMessageBox.Icon.Critical
            )

        worker.progress_signal.connect(on_prog)
        worker.finished_signal.connect(on_fin)
        worker.error_signal.connect(on_err)
        worker.start()

        progress_dialog.exec()
        worker.wait()

    def _on_subview_cursor_moved(self, x: int, y: int, z: int) -> None:
        self.cur_x = x
        self.cur_y = y
        self.cur_z = z
        sender_view = self.sender()
        float_cur = getattr(sender_view, "_float_cur", None)
        self._float_cur = list(float_cur) if float_cur is not None else [float(x), float(y), float(z)]
        is_panning = getattr(sender_view, "_is_panning", False)
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            if v != sender_view:
                v._is_panning = is_panning
                v.set_cursor(x, y, z, float_cur=self._float_cur)
        self.cursor_changed.emit(x, y, z)

    def _schedule_nav_update(
        self,
        kind: str,
        source_view: MprSliceWidget,
        x: int,
        y: int,
        z: int,
        float_cur: list[float]
    ) -> None:
        fc = [float(float_cur[0]), float(float_cur[1]), float(float_cur[2])]
        self.cur_x = int(x)
        self.cur_y = int(y)
        self.cur_z = int(z)
        self._float_cur = fc
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            if v != source_view:
                v.cur_x = self.cur_x
                v.cur_y = self.cur_y
                v.cur_z = self.cur_z
                v._float_cur = list(fc)
                v.update()

        self._pending_nav = (kind, source_view, self.cur_x, self.cur_y, self.cur_z, fc)
        need_refine = bool(self.adaptive_quality and source_view._is_rotated())
        if need_refine:
            self._nav_refine_timer.start()
        else:
            self._nav_refine_timer.stop()

        now = time.perf_counter()
        if (now - self._last_nav_render_ts) >= 0.016 and not self._nav_coalesce_timer.isActive():
            self._flush_coalesced_nav()
        elif not self._nav_coalesce_timer.isActive():
            self._nav_coalesce_timer.start()

    def _apply_nav_payload(self, payload: tuple, draft: bool) -> None:
        kind, source_view, x, y, z, fc = payload
        if kind == "wheel":
            source_view.set_cursor(x, y, z, float_cur=fc, draft=draft)
        else:
            for v in (self.view_axial, self.view_coronal, self.view_sagittal):
                if v != source_view:
                    if draft:
                        v._is_panning = True
                    v.set_cursor(x, y, z, float_cur=fc, draft=draft)
        self.cursor_changed.emit(x, y, z)

    def _flush_coalesced_nav(self) -> None:
        pending = self._pending_nav
        self._pending_nav = None
        if pending is None:
            return
        source_view = pending[1]
        use_draft = bool(self.adaptive_quality and (pending[0] == "pan" or source_view._is_rotated()))
        self._interactive_draft = use_draft
        t0 = time.perf_counter()
        try:
            self._apply_nav_payload(pending, draft=use_draft)
            now = time.perf_counter()
            self._last_nav_render_ts = now
            if use_draft and source_view._is_rotated():
                self._record_draft_frame_timing((now - t0) * 1000.0)
        finally:
            self._interactive_draft = False

    def _refine_navigation(self) -> None:
        pending = self._pending_nav
        self._stop_nav_timers()
        self._interactive_draft = False
        self._fast_motion_active = False
        self._pan_speed_ema = 0.0
        self._last_pan_event_ts = 0.0
        self._apply_adaptive_profile()
        if pending is not None:
            self._apply_nav_payload(pending, draft=False)
        self.refine_draft_views()
        self._last_nav_render_ts = time.perf_counter()
        self.navigation_refined.emit()

    def on_subview_pan_ended(self) -> None:
        self._fast_motion_active = False
        self._pan_speed_ema = 0.0
        self._last_pan_event_ts = 0.0
        self._apply_adaptive_profile()
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v._is_panning = False
            v.update()
        if self._pending_nav is not None or any(
            getattr(v, "_slice_is_draft", False)
            for v in (self.view_axial, self.view_coronal, self.view_sagittal)
        ):
            self._refine_navigation()

    def _on_subview_zoom_changed(self, zoom: float) -> None:
        self.zoom_factor = max(0.05, min(30.0, float(zoom)))
        for v in (self.view_axial, self.view_coronal, self.view_sagittal):
            v.set_zoom(self.zoom_factor)
        self.zoom_changed.emit(self.zoom_factor)

    def _on_subview_pan_delta(self, plane_type: str, dx: float, dy: float) -> None:
        if plane_type == PLANE_AXIAL:
            source_view = self.view_axial
        elif plane_type == PLANE_CORONAL:
            source_view = self.view_coronal
        else:
            source_view = self.view_sagittal

        if self.adaptive_quality:
            now = time.perf_counter()
            raw_dt = (now - self._last_pan_event_ts) if self._last_pan_event_ts > 0.0 else 0.08
            if raw_dt > 0.35:
                self._pan_speed_ema = 0.0
            dt = max(0.025, min(0.35, raw_dt))
            dist_px = math.hypot(dx, dy)
            inst_px_s = dist_px / dt
            self._pan_speed_ema = self._update_motion_ema(
                self._pan_speed_ema,
                inst_px_s,
                dt,
                spike_active=(dist_px >= 18.0),
            )
            if self._pan_speed_ema >= 320.0 or dist_px >= 18.0:
                self._fast_motion_active = True
            elif self._pan_speed_ema < 180.0 and dist_px < 10.0:
                self._fast_motion_active = False
            self._last_pan_event_ts = now
            self._apply_adaptive_profile()

        sc = max(1e-6, float(source_view._compute_scale()))
        dx_mm = dx / sc
        dy_mm = dy / sc

        if plane_type == PLANE_AXIAL:
            self.pan_mm_x += dx_mm
            self.pan_mm_y += dy_mm
            plane_pan = QPointF(self.pan_mm_x, self.pan_mm_y)
        elif plane_type == PLANE_CORONAL:
            self.pan_mm_x += dx_mm
            self.pan_mm_z += dy_mm
            plane_pan = QPointF(self.pan_mm_x, self.pan_mm_z)
        else:  # PLANE_SAGITTAL
            self.pan_mm_y -= dx_mm
            self.pan_mm_z += dy_mm
            plane_pan = QPointF(-self.pan_mm_y, self.pan_mm_z)

        self._apply_pan_to_views()
        self._recompute_cursor_from_view(source_view)
        if plane_type:
            self.plane_pan_changed.emit(plane_type, plane_pan)
        self.pan_changed.emit(QPointF(self.pan_mm_x, self.pan_mm_y))

    def _flush_coalesced_rotation(self) -> None:
        pending = self._pending_rot
        self._pending_rot = None
        if pending is None:
            return
        plane_type, angle = pending
        use_draft = bool(self.adaptive_quality and not self._rot_precision_mode)
        self._interactive_draft = use_draft
        t0 = time.perf_counter()
        try:
            self._apply_rotation_around_cursor(self._compute_rotation_matrix(), draft=use_draft)
            now = time.perf_counter()
            self._last_rot_render_ts = now
            if use_draft:
                self._record_draft_frame_timing((now - t0) * 1000.0)
            self.rotation_changed.emit(plane_type, angle)
        finally:
            self._interactive_draft = False

    def _refine_rotation(self, plane_type: str | None = None) -> None:
        self._rot_coalesce_timer.stop()
        self._rot_refine_timer.stop()
        pending = self._pending_rot
        self._pending_rot = None
        has_draft = any(
            getattr(v, "_slice_is_draft", False)
            for v in (self.view_axial, self.view_coronal, self.view_sagittal)
        )
        self._interactive_draft = False
        self._reset_adaptive_motion_state()
        self._apply_adaptive_profile()
        if pending is None and not has_draft:
            return
        if plane_type is None and pending is not None:
            plane_type = pending[0]
        plane_type = plane_type or PLANE_AXIAL
        angle = (
            self.rot_z if plane_type == PLANE_AXIAL
            else (self.rot_y if plane_type == PLANE_CORONAL else self.rot_x)
        )
        self._apply_rotation_around_cursor(self._compute_rotation_matrix(), draft=False)
        self._last_rot_render_ts = time.perf_counter()
        self.rotation_changed.emit(plane_type, angle)

    def _on_subview_rotation_finished(self, plane_type: str) -> None:
        if self._pending_rot is not None or any(
            getattr(v, "_slice_is_draft", False)
            for v in (self.view_axial, self.view_coronal, self.view_sagittal)
        ):
            self._refine_rotation(plane_type)
        else:
            self._rot_coalesce_timer.stop()
            self._rot_refine_timer.stop()
            self._reset_adaptive_motion_state()
            self._apply_adaptive_profile()

    def _on_subview_rotation_changed(self, plane_type: str, angle: float) -> None:
        sender_view = self.sender()
        is_drag = bool(getattr(sender_view, "_is_rotating", False))
        is_wheel = bool(getattr(sender_view, "_is_wheel_rotating", False))

        prev_plane_angle = (
            self.rot_z if plane_type == PLANE_AXIAL
            else (self.rot_y if plane_type == PLANE_CORONAL else self.rot_x)
        )
        if plane_type == PLANE_AXIAL:
            self.rot_z = angle
        elif plane_type == PLANE_CORONAL:
            self.rot_y = angle
        elif plane_type == PLANE_SAGITTAL:
            self.rot_x = angle

        if is_drag or is_wheel:
            now = time.perf_counter()
            if self.adaptive_quality:
                if (
                    self._last_rot_event_plane == plane_type
                    and self._last_rot_event_angle is not None
                ):
                    prev_ang = self._last_rot_event_angle
                    raw_dt = (now - self._last_rot_event_ts) if self._last_rot_event_ts > 0.0 else 0.08
                else:
                    prev_ang = prev_plane_angle
                    raw_dt = 0.08
                    self._rot_speed_ema = 0.0
                if raw_dt > 0.35:
                    self._rot_speed_ema = 0.0
                dt = max(0.025, min(0.35, raw_dt))
                d_ang = ((angle - prev_ang + 180.0) % 360.0 - 180.0)
                inst_deg_s = abs(d_ang) / dt
                self._rot_speed_ema = self._update_motion_ema(
                    self._rot_speed_ema,
                    inst_deg_s,
                    dt,
                    spike_active=(abs(d_ang) >= 2.0),
                )
                self._last_rot_event_ts = now
                self._last_rot_event_angle = angle
                self._last_rot_event_plane = plane_type

                if self._rot_speed_ema >= 14.0 or abs(d_ang) >= 1.2:
                    self._rot_precision_mode = False
                elif self._rot_speed_ema <= 7.0 and abs(d_ang) <= 0.4:
                    self._rot_precision_mode = True

                if self._rot_speed_ema >= 55.0 or abs(d_ang) >= 3.0:
                    self._fast_motion_active = True
                elif self._rot_speed_ema < 30.0 and abs(d_ang) < 1.5:
                    self._fast_motion_active = False

                self._apply_adaptive_profile()
                if self._rot_precision_mode:
                    self._rot_refine_timer.stop()
                else:
                    self._rot_refine_timer.start()
            else:
                self._rot_refine_timer.stop()

            self._pending_rot = (plane_type, angle)
            if (now - self._last_rot_render_ts) >= 0.016 and not self._rot_coalesce_timer.isActive():
                self._flush_coalesced_rotation()
            elif not self._rot_coalesce_timer.isActive():
                self._rot_coalesce_timer.start()
            return

        self._interactive_draft = False
        self._apply_rotation_around_cursor(self._compute_rotation_matrix(), draft=False)
        self.rotation_changed.emit(plane_type, angle)

    def _cycle_maximized_plane(self) -> None:
        if self._maximized_plane is None:
            return
        order = [PLANE_AXIAL, PLANE_CORONAL, PLANE_SAGITTAL]
        try:
            curr_idx = order.index(self._maximized_plane)
            next_plane = order[(curr_idx + 1) % len(order)]
        except ValueError:
            next_plane = PLANE_AXIAL
        self._set_maximized_plane(next_plane)

    def _set_maximized_plane(self, plane_type: str | None) -> None:
        self._maximized_plane = plane_type
        if plane_type is None:
            # Restore 2x2 layout
            self.grid_layout.setRowStretch(0, 1)
            self.grid_layout.setRowStretch(1, 1)
            self.grid_layout.setColumnStretch(0, 1)
            self.grid_layout.setColumnStretch(1, 1)
            self.view_axial.show()
            self.view_empty.show()
            self.view_coronal.show()
            self.view_sagittal.show()
        else:
            # Maximize clicked plane: assign 100% stretch to its row and column
            active_row = 0 if plane_type == PLANE_AXIAL else 1
            active_col = 1 if plane_type == PLANE_SAGITTAL else 0
            self.grid_layout.setRowStretch(0, 1 if active_row == 0 else 0)
            self.grid_layout.setRowStretch(1, 1 if active_row == 1 else 0)
            self.grid_layout.setColumnStretch(0, 1 if active_col == 0 else 0)
            self.grid_layout.setColumnStretch(1, 1 if active_col == 1 else 0)
            for p, v in [
                (PLANE_AXIAL, self.view_axial),
                (PLANE_CORONAL, self.view_coronal),
                (PLANE_SAGITTAL, self.view_sagittal),
            ]:
                if p == plane_type:
                    v.show()
                    v.setFocus()
                else:
                    v.hide()
            self.view_empty.hide()
        self._apply_pan_to_views()
        self.plane_maximized.emit(self._maximized_plane or "")

    def _toggle_maximize_plane(self, plane_type: str) -> None:
        if self._maximized_plane == plane_type:
            self._set_maximized_plane(None)
        else:
            self._set_maximized_plane(plane_type)
