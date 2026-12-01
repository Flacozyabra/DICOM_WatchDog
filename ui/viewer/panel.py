from __future__ import annotations

import os
import io
import gc
from contextlib import contextmanager
from collections import OrderedDict
import numpy as np
import pydicom

from PyQt6.QtCore import Qt, pyqtSignal, QSize, QPoint, QPointF, QCoreApplication
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFrame, QLabel,
    QPushButton, QComboBox, QSlider, QListWidget, QListWidgetItem,
    QStackedWidget, QButtonGroup, QSizePolicy, QLineEdit,
    QCheckBox, QDialog, QMenu, QMessageBox
)
from PyQt6.QtGui import (
    QIcon, QPixmap, QPixmapCache, QBrush, QColor, QImage, QPainter
)

from ui.toggle_switch import ToggleSwitch
from ui.table_widgets import CollapsibleDividerHandle
from ui.settings_tabs.settings_utils import apply_dark_title_bar
from .mode_switcher import LiquidModeBar
from themes.theme_manager import button_qss
from core.config_utils import get_resource_path, get_temp_dir
from core.dicom_utils import parse_derived_prefix
from core.locale_utils import tr_ui
from core.logger import log_error

from .parsers import safe_dcmread, load_rtplan
from .workers import (
    PatientSeriesLoaderWorker, StructureLoaderWorker,
    DoseLoaderWorker, DRRPrecomputeWorker, BEVStructurePrecomputeWorker
)
from .controls import HUVerticalSlider, DRRProgressDialog
from .canvas import DicomViewerWidget
from .mpr_widget import (
    MprPanelWidget, MprVolumeLoaderWorker, detect_applicator_orientation
)
from core.postprocessing import (
    PostprocessingRunner, ALGORITHM_ALIGNED, ALGORITHM_MAR_V9,
    resolve_soft_tissue_algorithm, clean_series_desc
)
from core.postprocessing.aligned import (
    compute_rotation_matrix_deg, parse_align_transform_from_dicom
)


class DicomViewerPanel(QWidget):
    """Панель управления просмотром DICOM серий с поддержкой RTSTRUCT и RTDOSE/RTPLAN."""
    close_requested = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.parent_app = parent
        self.sorted_files = []
        self.derived_files = []
        self.all_derived_series = {}
        self.current_derived_uid = ""
        self._target_derived_prefix = None
        self._target_derived_uid = None
        self._is_syncing_zoom_pan = False
        self.has_derived = False
        self.derived_series_desc = ""
        self.view_mode = "original"
        self.postprocessing_enabled = str(getattr(self.parent_app, 'config', {}).get('image_postprocessing_enabled', 'False')).lower() == 'true'
        self._temp_derived_dirs = []
        self.postprocess_runner = None
        self._target_view_mode_after_load = None
        self.mpr_active = False
        self._mpr_did_maximize_window = False
        self.mpr_vol_orig = None
        self.mpr_ipp0_orig = None
        self.mpr_spacing_orig = None
        self.mpr_spline_orig = None
        self.mpr_vol_derived = None
        self.mpr_ipp0_derived = None
        self.mpr_spacing_derived = None
        self.mpr_spline_derived = None
        self._derived_initial_cursor = None
        self._last_mpr_orig_xy = None
        self._last_mpr_der_xy = None
        self._syncing_mpr = False
        self.struct_files = []
        self.dose_files = []
        self.plan_files = []
        self.plans_info = []
        self.current_index = -1
        self.is_loading = False
        self.loader_worker = None
        self.struct_worker = None
        self.dose_worker = None
        self.drr_worker = None
        self.bev_struct_worker = None
        self.drr_dialog = None
        self.progress_dialog = None
        self.pixmap_cache = OrderedDict()

        self.window_width = 400.0
        self.window_center = 40.0
        self.default_wc = 40.0
        self.default_ww = 400.0

        self.setup_ui()
        default_zoom = self._get_default_zoom()
        self.viewer.zoom_factor = default_zoom
        if hasattr(self, "viewer_derived"):
            self.viewer_derived.zoom_factor = default_zoom
        cfg = getattr(self.parent_app, "config", {}) or {}
        smooth_on = str(cfg.get("viewer_smooth_rendering", "True")).lower() == "true"
        mpr_iso_on = str(cfg.get("mpr_isotropic_sampling", "True")).lower() == "true"
        mpr_adaptive_on = str(cfg.get("mpr_adaptive_quality", "True")).lower() == "true"
        self.set_render_settings(smooth_on, mpr_iso_on, mpr_adaptive_on)

    def _get_default_zoom(self) -> float:
        cfg = getattr(self.parent_app, "config", {}) or {}
        try:
            pct = float(cfg.get("viewer_default_zoom", 150))
        except (TypeError, ValueError):
            pct = 150.0
        return max(0.5, min(4.0, pct / 100.0))

    def _apply_mpr_window_maximize(self, enter: bool) -> None:
        app_win = getattr(self, "parent_app", None)
        if app_win is None or not hasattr(app_win, "isMaximized"):
            return
        if enter:
            cfg = getattr(app_win, "config", {}) or {}
            enabled = str(cfg.get("mpr_fullscreen_on_open", "True")).lower() == "true"
            if enabled and not app_win.isMaximized():
                self._mpr_did_maximize_window = True
                app_win.showMaximized()
        elif getattr(self, "_mpr_did_maximize_window", False):
            self._mpr_did_maximize_window = False
            if app_win.isMaximized():
                app_win.showNormal()

    @contextmanager
    def _suspended_window_updates(self):
        """Suppress intermediate repaints during viewport and window state transitions."""
        host_win = getattr(self, "parent_app", None) or self
        prev_enabled = host_win.updatesEnabled()
        host_win.setUpdatesEnabled(False)
        try:
            yield host_win
        finally:
            host_win.setUpdatesEnabled(prev_enabled)
            if prev_enabled:
                host_win.update()

    def setup_ui(self) -> None:
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(10, 10, 10, 10)
        root_layout.setSpacing(6)

        # 1. Панель структур и изодоз слева (растянута на всю высоту) + сворачивающий разделитель
        self.setup_left_panel()
        root_layout.addWidget(self.structures_panel)

        self.left_panel_collapsed = False
        self.left_divider = CollapsibleDividerHandle(Qt.Orientation.Horizontal, self)
        self.left_divider.clicked.connect(self.toggle_left_panel)
        root_layout.addWidget(self.left_divider)

        # 2. Правая область (Верхняя панель + Холст со шкалой HU + Слайдер)
        right_layout = QVBoxLayout()
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)

        # Верхняя панель управления
        top_layout = QHBoxLayout()
        top_layout.setSpacing(6)
        
        self.lbl_info = QLabel(self)
        self.lbl_info.setStyleSheet("font-size: 13px; font-weight: bold; color: #FFFFFF;")
        self.lbl_info.hide()
        top_layout.addWidget(self.lbl_info)

        # Метка и выпадающий список для выбора набора структур RTSTRUCT (самый левый блок)
        self.lbl_structures = QLabel("STR", self)
        self.lbl_structures.setStyleSheet("font-size: 11px; font-weight: bold; color: #9CA3AF;")
        top_layout.addWidget(self.lbl_structures)

        self.cb_structures = QComboBox(self)
        self.cb_structures.setFixedWidth(160)
        self.cb_structures.setStyleSheet("""
            QComboBox {
                background-color: #2A2A2A;
                border: 1px solid #374151;
                border-radius: 4px;
                color: #FFFFFF;
                padding: 0px 8px;
                font-size: 12px;
                min-height: 28px;
                max-height: 28px;
            }
            QComboBox QAbstractItemView {
                background-color: #1A1A1A;
                border: 1px solid #374151;
                color: #FFFFFF;
                selection-background-color: #3B82F6;
            }
        """)
        self.cb_structures.addItem(tr_ui("viewer_no_structures_available"), None)
        self.cb_structures.setEnabled(False)
        top_layout.addWidget(self.cb_structures)

        # Метка и выпадающий список для выбора плана RTPLAN (и связанной дозы RTDOSE)
        self.lbl_plan = QLabel("PLAN", self)
        self.lbl_plan.setStyleSheet("font-size: 11px; font-weight: bold; color: #9CA3AF;")
        top_layout.addWidget(self.lbl_plan)

        self.cb_plan = QComboBox(self)
        self.cb_plan.setFixedWidth(120)
        self.cb_plan.setStyleSheet("""
            QComboBox {
                background-color: #2A2A2A;
                border: 1px solid #374151;
                border-radius: 4px;
                color: #FFFFFF;
                padding: 0px 8px;
                font-size: 12px;
                min-height: 28px;
                max-height: 28px;
            }
            QComboBox QAbstractItemView {
                background-color: #1A1A1A;
                border: 1px solid #374151;
                color: #FFFFFF;
                selection-background-color: #3B82F6;
            }
        """)
        self.cb_plan.addItem(tr_ui("viewer_no_plan_available"), None)
        self.cb_plan.setEnabled(False)
        top_layout.addWidget(self.cb_plan)

        # Индикатор наличия связанного файла RTDOSE
        self.lbl_rtd = QLabel("RTD", self)
        self.lbl_rtd.setFixedSize(34, 28)
        self.lbl_rtd.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top_layout.addWidget(self.lbl_rtd)
        self._update_rtd_badge(None)

        # Кнопка отображения пучков на срезах КТ
        self.btn_beams = QPushButton(tr_ui("viewer_beams_btn"), self)
        self.btn_beams.setFixedSize(50, 28)
        self.btn_beams.setToolTip(tr_ui("viewer_beams_tooltip"))
        self.btn_beams.setEnabled(False)
        self.btn_beams.clicked.connect(self.toggle_beams)
        top_layout.addWidget(self.btn_beams)

        # Кнопка "Вид из пучка" (BEV)
        self.btn_bev = QPushButton(tr_ui("viewer_bev_btn"), self)
        self.btn_bev.setFixedSize(36, 28)
        self.btn_bev.setToolTip(tr_ui("viewer_bev_tooltip"))
        self.btn_bev.setEnabled(False)
        self.btn_bev.clicked.connect(self.toggle_bev)
        top_layout.addWidget(self.btn_bev)

        # Кнопка "Доза в точке" (в левом блоке инструментов плана/дозы)
        self.img_dose_point = QIcon(get_resource_path("themes/target.png"))
        mode_disabled = QIcon.Mode.Disabled if hasattr(QIcon, "Mode") else QIcon.Disabled
        for _sz in (20, 40):
            _pm = self.img_dose_point.pixmap(QSize(_sz, _sz))
            if not _pm.isNull():
                _dim = QPixmap(_pm.size())
                _dim.setDevicePixelRatio(_pm.devicePixelRatio())
                _dim.fill(QColor(0, 0, 0, 0))
                _painter = QPainter(_dim)
                _painter.setOpacity(0.25)
                _painter.drawPixmap(0, 0, _pm)
                _painter.end()
                self.img_dose_point.addPixmap(_dim, mode_disabled)
        self.btn_dose_point = QPushButton(self)
        self.btn_dose_point.setIcon(self.img_dose_point)
        self.btn_dose_point.setIconSize(QSize(20, 20))
        self.btn_dose_point.setFixedSize(28, 28)
        self.btn_dose_point.setToolTip(tr_ui("viewer_point_dose"))
        self.btn_dose_point.setEnabled(False)
        self.btn_dose_point.clicked.connect(self.toggle_dose_point)
        top_layout.addWidget(self.btn_dose_point)

        top_layout.addStretch()

        # Метка и выпадающий список пресетов HU
        self.lbl_presets = QLabel("HU", self)
        self.lbl_presets.setStyleSheet("font-size: 11px; font-weight: bold; color: #9CA3AF;")
        top_layout.addWidget(self.lbl_presets)

        self.cb_presets = QComboBox(self)
        self.cb_presets.setFixedWidth(160)
        self.cb_presets.setStyleSheet("""
            QComboBox {
                background-color: #2A2A2A;
                border: 1px solid #374151;
                border-radius: 4px;
                color: #FFFFFF;
                padding: 0px 8px;
                font-size: 12px;
                min-height: 28px;
                max-height: 28px;
            }
            QComboBox QAbstractItemView {
                background-color: #1A1A1A;
                border: 1px solid #374151;
                color: #FFFFFF;
                selection-background-color: #3B82F6;
            }
        """)
        top_layout.addWidget(self.cb_presets)

        # Загружаем иконки правой панели инструментов
        self.img_hu = QIcon(get_resource_path("themes/hu.png"))
        self.img_ruler = QIcon(get_resource_path("themes/ruler.png"))
        self.img_osd = QIcon(get_resource_path("themes/eye.png"))
        self.img_close = QIcon(get_resource_path("themes/close.png"))

        # Кнопка настройки HU
        self.btn_hu = QPushButton(self)
        self.btn_hu.setIcon(self.img_hu)
        self.btn_hu.setIconSize(QSize(20, 20))
        self.btn_hu.setFixedSize(28, 28)
        self.btn_hu.setToolTip("Настройка окна HU")
        self.btn_hu.clicked.connect(self.toggle_hu)
        top_layout.addWidget(self.btn_hu)

        # Кнопка линейки
        self.btn_ruler = QPushButton(self)
        self.btn_ruler.setIcon(self.img_ruler)
        self.btn_ruler.setIconSize(QSize(20, 20))
        self.btn_ruler.setFixedSize(28, 28)
        self.btn_ruler.setToolTip("Линейка")
        self.btn_ruler.clicked.connect(self.toggle_ruler)
        top_layout.addWidget(self.btn_ruler)

        # Кнопка мультипланарной реконструкции (MPR)
        self.img_mpr = QIcon(get_resource_path("themes/mpr.png"))
        self.btn_mpr = QPushButton(self)
        self.btn_mpr.setIcon(self.img_mpr)
        self.btn_mpr.setIconSize(QSize(20, 20))
        self.btn_mpr.setFixedSize(28, 28)
        self.btn_mpr.setCheckable(True)
        self.btn_mpr.setToolTip(tr_ui("viewer_mpr_tooltip"))
        self.btn_mpr.clicked.connect(self.toggle_mpr)
        top_layout.addWidget(self.btn_mpr)

        # Кнопка скрытия надписей OSD
        self.btn_osd = QPushButton(self)
        self.btn_osd.setIcon(self.img_osd)
        self.btn_osd.setIconSize(QSize(20, 20))
        self.btn_osd.setFixedSize(28, 28)
        self.btn_osd.setToolTip("Показать/скрыть надписи")
        self.btn_osd.clicked.connect(self.toggle_osd)
        top_layout.addWidget(self.btn_osd)

        # Кнопка закрытия
        self.btn_close = QPushButton(self)
        self.btn_close.setIcon(self.img_close)
        self.btn_close.setIconSize(QSize(20, 20))
        self.btn_close.setFixedSize(28, 28)
        self.btn_close.setToolTip("Закрыть просмотр")
        self.btn_close.clicked.connect(self.close_requested.emit)
        top_layout.addWidget(self.btn_close)
        
        right_layout.addLayout(top_layout)

        # Центральная область (Холст просмотра + шкала HU справа)
        center_layout = QHBoxLayout()
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(10)

        self.viewer = DicomViewerWidget(self)
        self.viewer.slice_scrolled.connect(self.on_slice_scrolled)
        self.viewer.window_changed.connect(self.on_window_changed)
        self.viewer.zoom_pan_changed.connect(self._on_viewer_zoom_pan)
        self.viewer.bev_beam_changed.connect(self._on_bev_beam_changed)
        self.viewer.bev_control_point_changed.connect(self._on_bev_cp_changed)
        self.viewer.drr_precompute_requested.connect(self.start_drr_precompute)
        center_layout.addWidget(self.viewer, stretch=1)

        # Второй виджет просмотра для режима "Рядом" (Side-by-side)
        self.viewer_derived = DicomViewerWidget(self)
        self.viewer_derived.slice_scrolled.connect(self.on_slice_scrolled)
        self.viewer_derived.window_changed.connect(self.on_window_changed)
        self.viewer_derived.zoom_pan_changed.connect(self._on_derived_zoom_pan)
        self.viewer_derived.hide()
        center_layout.addWidget(self.viewer_derived, stretch=1)

        # Контейнеры мультипланарной реконструкции (MPR)
        self.mpr_container = MprPanelWidget(self)
        self.mpr_container.cursor_changed.connect(self._on_mpr_orig_cursor_changed)
        self.mpr_container.zoom_changed.connect(self._on_mpr_orig_zoom_changed)
        self.mpr_container.pan_changed.connect(self._on_mpr_orig_pan_changed)
        self.mpr_container.plane_pan_changed.connect(self._on_mpr_orig_plane_pan_changed)
        self.mpr_container.rotation_changed.connect(self._on_mpr_orig_plane_rotated)
        self.mpr_container.plane_maximized.connect(self._on_mpr_orig_plane_maximized)
        self.mpr_container.window_changed.connect(self.on_window_changed)
        self.mpr_container.navigation_refined.connect(lambda: self._on_mpr_nav_refined(True))
        self.mpr_container.alignment_applied.connect(lambda res: self._on_mpr_alignment_applied(True, res))
        self.mpr_container.hide()
        center_layout.addWidget(self.mpr_container, stretch=1)

        self.mpr_container_derived = MprPanelWidget(self)
        self.mpr_container_derived.cursor_changed.connect(self._on_mpr_der_cursor_changed)
        self.mpr_container_derived.zoom_changed.connect(self._on_mpr_der_zoom_changed)
        self.mpr_container_derived.pan_changed.connect(self._on_mpr_der_pan_changed)
        self.mpr_container_derived.plane_pan_changed.connect(self._on_mpr_der_plane_pan_changed)
        self.mpr_container_derived.rotation_changed.connect(self._on_mpr_der_plane_rotated)
        self.mpr_container_derived.plane_maximized.connect(self._on_mpr_der_plane_maximized)
        self.mpr_container_derived.window_changed.connect(self.on_window_changed)
        self.mpr_container_derived.navigation_refined.connect(lambda: self._on_mpr_nav_refined(False))
        self.mpr_container_derived.alignment_applied.connect(lambda res: self._on_mpr_alignment_applied(False, res))
        self.mpr_container_derived.set_contour_donor_panel(self.mpr_container)
        self.mpr_container_derived.hide()
        center_layout.addWidget(self.mpr_container_derived, stretch=1)

        # Создаем и добавляем шкалу HU справа
        self.setup_hu_panel()
        center_layout.addWidget(self.hu_panel)

        right_layout.addLayout(center_layout, stretch=1)

        # Информационная подпись над слайдером (для BEV режима)
        self.lbl_slider_info = QLabel("", self)
        self.lbl_slider_info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_slider_info.setStyleSheet("font-size: 11px; font-weight: bold; color: #93C5FD; padding: 2px 0px;")
        self.lbl_slider_info.hide()
        right_layout.addWidget(self.lbl_slider_info)

        # Тогл режима просмотра снизу по центру над полосой прокрутки: [ Оригинал ] [ ◫ Рядом ] [ Обработанное ]
        self.mode_container = QWidget(self)
        mode_layout = QHBoxLayout(self.mode_container)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(6)
        mode_layout.addStretch()

        self.btn_mode_orig = QPushButton(tr_ui("viewer_mode_orig"), self.mode_container)
        self.btn_mode_orig.setCheckable(True)
        self.btn_mode_orig.setChecked(True)
        self.btn_mode_orig.clicked.connect(lambda: self.set_view_mode("original"))

        self.btn_mode_side = QPushButton(tr_ui("viewer_mode_side"), self.mode_container)
        self.btn_mode_side.setCheckable(True)
        self.btn_mode_side.clicked.connect(lambda: self.set_view_mode("side_by_side"))
        self.btn_mode_side.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_mode_side.customContextMenuRequested.connect(self.show_postprocess_menu)

        self.btn_mode_proc = QPushButton(tr_ui("viewer_mode_proc"), self.mode_container)
        self.btn_mode_proc.setCheckable(True)
        self.btn_mode_proc.clicked.connect(lambda: self.set_view_mode("processed"))
        self.btn_mode_proc.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_mode_proc.customContextMenuRequested.connect(self.show_postprocess_menu)

        for b in (self.btn_mode_orig, self.btn_mode_side, self.btn_mode_proc):
            b.setCursor(Qt.CursorShape.PointingHandCursor)

        self.mode_bar = LiquidModeBar(
            [self.btn_mode_orig, self.btn_mode_side, self.btn_mode_proc],
            self.mode_container,
        )
        mode_layout.addWidget(self.mode_bar)

        mode_layout.addStretch()
        self.mode_container.setVisible(self.postprocessing_enabled)
        right_layout.addWidget(self.mode_container)

        # Горизонтальный слайдер срезов снизу
        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setInvertedAppearance(True)
        self.slider.valueChanged.connect(self.on_slider_changed)
        self.slider.setStyleSheet("""
            QSlider:horizontal {
                height: 12px;
            }
            QSlider::groove:horizontal {
                background: #1F2937;
                height: 2px;
                border-radius: 1px;
            }
            QSlider::handle:horizontal {
                background: #3B82F6;
                width: 4px;
                height: 8px;
                margin-top: -3px;
                margin-bottom: -3px;
                border-radius: 1px;
            }
            QSlider::handle:horizontal:hover {
                background: #60A5FA;
            }
        """)
        right_layout.addWidget(self.slider)

        root_layout.addLayout(right_layout, stretch=1)

        self.retranslate_ui()
        self.cb_plan.currentIndexChanged.connect(self.on_plan_file_changed)
        self.cb_structures.currentIndexChanged.connect(self.on_structure_file_changed)
        self.cb_presets.currentIndexChanged.connect(self.apply_preset)
        self.update_buttons_style()

    def set_left_panel_collapsed(self, collapsed: bool) -> None:
        self.left_panel_collapsed = bool(collapsed)
        if hasattr(self, "structures_panel"):
            self.structures_panel.setVisible(not self.left_panel_collapsed)
        if hasattr(self, "left_divider"):
            self.left_divider.set_collapsed(self.left_panel_collapsed)

    def toggle_left_panel(self) -> None:
        self.set_left_panel_collapsed(not getattr(self, "left_panel_collapsed", False))

    def setup_left_panel(self) -> None:
        self.structures_panel = QFrame(self)
        self.structures_panel.setFixedWidth(225)
        
        eye_path = get_resource_path("themes/eye.png").replace(os.sep, "/")
        self.structures_panel.setStyleSheet("""
            QFrame {
                background-color: #141414;
                border: 1px solid #282828;
                border-radius: 6px;
            }
        """)
        panel_layout = QVBoxLayout(self.structures_panel)
        panel_layout.setContentsMargins(6, 6, 6, 6)
        panel_layout.setSpacing(8)

        # 1. Сегментированный переключатель вкладок
        self.segmented_frame = QFrame(self.structures_panel)
        self.segmented_frame.setStyleSheet("QFrame { background: transparent; border: none; }")
        seg_layout = QHBoxLayout(self.segmented_frame)
        seg_layout.setContentsMargins(0, 0, 0, 0)
        seg_layout.setSpacing(0)

        self.btn_tab_structs = QPushButton(tr_ui("viewer_tab_structures"), self.segmented_frame)
        self.btn_tab_structs.setCheckable(True)
        self.btn_tab_structs.setChecked(True)
        self.btn_tab_structs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.btn_tab_structs.setFixedHeight(28)
        seg_layout.addWidget(self.btn_tab_structs)

        self.btn_tab_isodoses = QPushButton(tr_ui("viewer_tab_isodoses"), self.segmented_frame)
        self.btn_tab_isodoses.setCheckable(True)
        self.btn_tab_isodoses.setChecked(False)
        self.btn_tab_isodoses.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.btn_tab_isodoses.setFixedHeight(28)
        seg_layout.addWidget(self.btn_tab_isodoses)

        self.tab_btn_group = QButtonGroup(self.structures_panel)
        self.tab_btn_group.setExclusive(True)
        self.tab_btn_group.addButton(self.btn_tab_structs, 0)
        self.tab_btn_group.addButton(self.btn_tab_isodoses, 1)
        self.tab_btn_group.idClicked.connect(self.on_tab_button_clicked)

        panel_layout.addWidget(self.segmented_frame)

        # 2. Стек содержимого вкладок
        self.stack_panel = QStackedWidget(self.structures_panel)
        self.stack_panel.setStyleSheet("QStackedWidget { background: transparent; border: none; }")

        list_style = f"""
            QListWidget {{
                background-color: #0f0f0f;
                border: 1px solid #282828;
                border-radius: 6px;
                color: #FFFFFF;
                outline: 0;
                font-family: "Segoe UI", -apple-system, Roboto, sans-serif;
                font-size: 12px;
            }}
            QListWidget::item {{
                padding: 5px 8px;
                border-radius: 4px;
                margin: 2px 2px;
            }}
            QListWidget::item:hover {{
                background-color: #222222;
            }}
            QListWidget::item:selected {{
                background-color: #1f538d;
                color: #FFFFFF;
            }}
            QListWidget::indicator {{
                width: 14px;
                height: 14px;
                border: 1px solid #3d3d3d;
                border-radius: 3px;
                background-color: #0f0f0f;
            }}
            QListWidget::indicator:hover {{
                border-color: #1f538d;
                background-color: #151515;
            }}
            QListWidget::indicator:checked {{
                image: url({eye_path});
                border: 1px solid #1f538d;
                border-radius: 3px;
                background-color: #1f538d;
            }}
        """

        # 2.1 Страница "Структуры"
        page_structs = QWidget()
        page_structs.setStyleSheet("background: transparent; border: none;")
        struct_layout = QVBoxLayout(page_structs)
        struct_layout.setContentsMargins(0, 2, 0, 0)
        struct_layout.setSpacing(8)

        self.cb_show_structures = ToggleSwitch(tr_ui("viewer_show_structures"), page_structs)
        self.cb_show_structures.setChecked(True)
        self.cb_show_structures.stateChanged.connect(self.on_global_structures_changed)
        struct_layout.addWidget(self.cb_show_structures)

        self.list_structures = QListWidget(page_structs)
        self.list_structures.setStyleSheet(list_style)
        self.list_structures.itemChanged.connect(self.on_structure_item_changed)
        struct_layout.addWidget(self.list_structures)

        self.stack_panel.addWidget(page_structs)

        # 2.2 Страница "Изодозы"
        page_isodoses = QWidget()
        page_isodoses.setStyleSheet("background: transparent; border: none;")
        dose_layout = QVBoxLayout(page_isodoses)
        dose_layout.setContentsMargins(0, 2, 0, 0)
        dose_layout.setSpacing(8)

        self.cb_show_isodoses = ToggleSwitch(tr_ui("viewer_show_isodoses"), page_isodoses)
        self.cb_show_isodoses.setChecked(False)
        self.cb_show_isodoses.stateChanged.connect(self.on_global_isodoses_changed)
        dose_layout.addWidget(self.cb_show_isodoses)

        self.cb_dose_gradient = ToggleSwitch(tr_ui("viewer_show_dose_gradient"), page_isodoses)
        self.cb_dose_gradient.setChecked(True)
        self.cb_dose_gradient.stateChanged.connect(self.on_dose_gradient_changed)
        dose_layout.addWidget(self.cb_dose_gradient)

        # Блок настройки 100% предписанной дозы (клавиатурный ввод)
        self.rx_container = QWidget(page_isodoses)
        self.rx_container.setStyleSheet("background: transparent; border: none;")
        rx_layout = QHBoxLayout(self.rx_container)
        rx_layout.setContentsMargins(2, 2, 2, 2)
        rx_layout.setSpacing(6)

        self.lbl_rx_title = QLabel(tr_ui("viewer_100_dose"), self.rx_container)
        self.lbl_rx_title.setStyleSheet("color: #E5E7EB; font-size: 11px; font-weight: bold; background: transparent; border: none;")
        rx_layout.addWidget(self.lbl_rx_title)

        self.edit_rx_dose = QLineEdit(self.rx_container)
        self.edit_rx_dose.setPlaceholderText("—")
        self.edit_rx_dose.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.edit_rx_dose.setStyleSheet("""
            QLineEdit {
                background-color: #1F2937;
                color: #F9FAFB;
                border: 1px solid #374151;
                border-radius: 4px;
                padding: 3px 6px;
                font-size: 11px;
                font-weight: bold;
            }
            QLineEdit:focus {
                border: 1px solid #3B82F6;
                background-color: #111827;
            }
            QLineEdit:disabled {
                background-color: #111827;
                color: #6B7280;
                border: 1px solid #1F2937;
            }
        """)
        self.edit_rx_dose.setFixedWidth(65)
        self.edit_rx_dose.setEnabled(False)
        self.edit_rx_dose.editingFinished.connect(self.on_rx_dose_edited)
        self.edit_rx_dose.returnPressed.connect(self.on_rx_dose_edited)
        rx_layout.addWidget(self.edit_rx_dose)

        self.lbl_rx_unit = QLabel(tr_ui("viewer_unit_gy"), self.rx_container)
        self.lbl_rx_unit.setStyleSheet("color: #9CA3AF; font-size: 11px; font-weight: bold; background: transparent; border: none;")
        rx_layout.addWidget(self.lbl_rx_unit)
        rx_layout.addStretch()

        dose_layout.addWidget(self.rx_container)

        self.lbl_dose_info = QLabel(page_isodoses)
        self.lbl_dose_info.setStyleSheet("color: #9CA3AF; font-size: 10px; font-weight: bold; padding: 0px 2px; border: none;")
        self.lbl_dose_info.setWordWrap(True)
        dose_layout.addWidget(self.lbl_dose_info)

        self.list_isodoses = QListWidget(page_isodoses)
        self.list_isodoses.setStyleSheet(list_style)
        self.list_isodoses.itemChanged.connect(self.on_isodose_item_changed)
        dose_layout.addWidget(self.list_isodoses)

        self.stack_panel.addWidget(page_isodoses)

        panel_layout.addWidget(self.stack_panel)
        self.update_tab_buttons_style()

    def on_tab_button_clicked(self, tab_id: int) -> None:
        self.stack_panel.setCurrentIndex(tab_id)
        self.update_tab_buttons_style()

    def on_dose_gradient_changed(self, state: int) -> None:
        self.viewer.show_dose_gradient = (state == 2)
        self.viewer.update()

    def update_tab_buttons_style(self) -> None:
        structs_on = self.btn_tab_structs.isChecked()
        left_corners = "border-radius: 0px; border-top-left-radius: 6px; border-bottom-left-radius: 6px;"
        right_corners = "border-radius: 0px; border-top-right-radius: 6px; border-bottom-right-radius: 6px;"

        self.btn_tab_structs.setStyleSheet(
            button_qss(
                "primary" if structs_on else "neutral",
                radius=6,
                padding="4px 0px",
                font_size=11,
                font_weight="bold",
                extra_rules=left_corners + ("" if structs_on else " border-right: none;"),
            )
        )
        self.btn_tab_isodoses.setStyleSheet(
            button_qss(
                "neutral" if structs_on else "primary",
                radius=6,
                padding="4px 0px",
                font_size=11,
                font_weight="bold",
                extra_rules=right_corners + (" border-left: none;" if structs_on else ""),
            )
        )

    def on_global_structures_changed(self, state: int) -> None:
        is_on = (state == 2)
        self.viewer.show_structures_globally = is_on

        self.list_structures.blockSignals(True)
        if not is_on:
            if self.viewer.enabled_structures:
                self.saved_enabled_structures = set(self.viewer.enabled_structures)
            self.viewer.enabled_structures.clear()
            for i in range(self.list_structures.count()):
                item = self.list_structures.item(i)
                if item:
                    item.setCheckState(Qt.CheckState.Unchecked)
        else:
            to_restore = getattr(self, "saved_enabled_structures", None)
            all_names = {self.list_structures.item(i).text() for i in range(self.list_structures.count()) if self.list_structures.item(i)}
            if not to_restore:
                to_restore = all_names

            self.viewer.enabled_structures.clear()
            for i in range(self.list_structures.count()):
                item = self.list_structures.item(i)
                if item:
                    if item.text() in to_restore:
                        item.setCheckState(Qt.CheckState.Checked)
                        self.viewer.enabled_structures.add(item.text())
                    else:
                        item.setCheckState(Qt.CheckState.Unchecked)
        self.list_structures.blockSignals(False)

        self.viewer.rebuild_contour_index()
        self.viewer.update()
        self._sync_mpr_structures()

    def on_structure_item_changed(self, item: QListWidgetItem) -> None:
        name = item.text()
        checked = (item.checkState() == Qt.CheckState.Checked)
        if checked:
            self.viewer.enabled_structures.add(name)
        else:
            self.viewer.enabled_structures.discard(name)

        has_any = len(self.viewer.enabled_structures) > 0
        if has_any != self.cb_show_structures.isChecked():
            self.cb_show_structures.blockSignals(True)
            self.cb_show_structures.setChecked(has_any)
            self.viewer.show_structures_globally = has_any
            self.cb_show_structures.blockSignals(False)

        self.viewer.rebuild_contour_index()
        self.viewer.update()
        self._sync_mpr_structures()

    def apply_structures(self, parsed: dict) -> None:
        self.viewer.structures.clear()
        self.viewer.enabled_structures.clear()
        self.viewer.bev_struct_cache.clear()
        
        self.list_structures.blockSignals(True)
        self.list_structures.clear()
        
        for num, data in parsed.items():
            self.viewer.structures[num] = data
            self.viewer.enabled_structures.add(data["name"])
            
        for num, data in self.viewer.structures.items():
            item = QListWidgetItem(data["name"])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            
            color = data["color"]
            item.setForeground(QBrush(color))
            self.list_structures.addItem(item)
            
        self.list_structures.blockSignals(False)
        self.viewer.rebuild_contour_index()
        self.viewer.update()
        self._sync_mpr_structures()

    def on_structure_file_changed(self, index: int) -> None:
        if self.struct_worker is not None and self.struct_worker.isRunning():
            self.struct_worker.quit()
            self.struct_worker.wait()

        self.viewer.structures.clear()
        self.viewer.enabled_structures.clear()
        self.viewer.bev_struct_cache.clear()
        self.viewer.rebuild_contour_index()
        
        self.list_structures.blockSignals(True)
        self.list_structures.clear()
        self.list_structures.blockSignals(False)
        self.viewer.update()
        self._sync_mpr_structures()
        
        if index >= 0:
            sf_path = self.cb_structures.itemData(index)
            if sf_path and os.path.exists(sf_path):
                self.struct_worker = StructureLoaderWorker(sf_path)
                self.struct_worker.finished_signal.connect(self._on_structure_loaded)
                self.struct_worker.start()

    def _on_structure_loaded(self, sf_path: str, parsed: dict) -> None:
        current_sf = self.cb_structures.currentData()
        if current_sf == sf_path:
            self.apply_structures(parsed)
        self._release_worker("struct_worker")

    def on_global_isodoses_changed(self, state: int) -> None:
        self.viewer.show_isodoses_globally = (state == 2)
        self.viewer.update()

    def on_isodose_item_changed(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        checked = (item.checkState() == Qt.CheckState.Checked)
        if checked:
            self.viewer.enabled_isodose_levels.add(name)
        else:
            self.viewer.enabled_isodose_levels.discard(name)
        self.viewer.update()

    def apply_dose_data(self, dose_data: dict) -> None:
        self.current_dose_data = dose_data
        self.viewer.set_dose_data(dose_data)
        
        self.list_isodoses.blockSignals(True)
        self.list_isodoses.clear()

        has_dose = bool(dose_data and dose_data.get("dose_grid") is not None)
        if hasattr(self, "btn_dose_point"):
            self.btn_dose_point.setEnabled(has_dose)
            if not has_dose and self.viewer.dose_point_active:
                self.viewer.dose_point_active = False
                self.update_buttons_style()

        if hasattr(self, "edit_rx_dose"):
            self.edit_rx_dose.blockSignals(True)
            if has_dose and dose_data.get("rx_dose", 0.0) > 0:
                self.edit_rx_dose.setText(f"{dose_data['rx_dose']:.2f}")
                self.edit_rx_dose.setEnabled(True)
            else:
                self.edit_rx_dose.clear()
                self.edit_rx_dose.setEnabled(False)
            self.edit_rx_dose.blockSignals(False)
        
        if not dose_data or "levels" not in dose_data:
            self.lbl_dose_info.setText("")
            self.list_isodoses.blockSignals(False)
            return

        rx = dose_data.get("rx_dose", 0.0)
        mx = dose_data.get("max_dose", 0.0)
        raw_units = dose_data.get("dose_units", "Gy")
        units = tr_ui("viewer_unit_gy") if raw_units.upper() in ("GY", "ГР") else raw_units
        self.lbl_dose_info.setText(f"{tr_ui('viewer_rx_dose')}: {rx:.2f} {units} | {tr_ui('viewer_max_dose')}: {mx:.2f} {units}")
        if hasattr(self, "lbl_rx_unit"):
            self.lbl_rx_unit.setText(units)

        for lvl in dose_data.get("levels", []):
            name = lvl["name"]
            val = lvl["val"]
            col = lvl["color"]

            item_text = f"{name} — {val:.2f} {units}"
            item = QListWidgetItem(item_text)
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if lvl.get("enabled", True) else Qt.CheckState.Unchecked)
            item.setForeground(QBrush(col))
            self.list_isodoses.addItem(item)

        self.list_isodoses.blockSignals(False)

    def on_rx_dose_edited(self) -> None:
        if not getattr(self, "current_dose_data", None):
            return
        text = self.edit_rx_dose.text().strip().replace(",", ".")
        if not text:
            return
        try:
            new_rx = float(text)
            if new_rx <= 0:
                return
        except ValueError:
            rx_cur = self.current_dose_data.get("rx_dose", 0.0)
            self.edit_rx_dose.setText(f"{rx_cur:.2f}" if rx_cur > 0 else "")
            return

        self.current_dose_data["rx_dose"] = new_rx
        raw_units = self.current_dose_data.get("dose_units", "Gy")
        units = tr_ui("viewer_unit_gy") if raw_units.upper() in ("GY", "ГР") else raw_units
        mx = self.current_dose_data.get("max_dose", 0.0)
        self.lbl_dose_info.setText(f"{tr_ui('viewer_rx_dose')}: {new_rx:.2f} {units} | {tr_ui('viewer_max_dose')}: {mx:.2f} {units}")
        if hasattr(self, "lbl_rx_unit"):
            self.lbl_rx_unit.setText(units)

        self.edit_rx_dose.blockSignals(True)
        self.edit_rx_dose.setText(f"{new_rx:.2f}")
        self.edit_rx_dose.clearFocus()
        self.edit_rx_dose.blockSignals(False)

        # Пересчет значений изодозных уровней
        levels = self.current_dose_data.get("levels", [])
        for lvl in levels:
            pct = lvl["pct"]
            lvl["val"] = round(new_rx * (pct / 100.0), 2)

        # Обновление текста элементов в списке
        self.list_isodoses.blockSignals(True)
        for i in range(self.list_isodoses.count()):
            item = self.list_isodoses.item(i)
            if item and i < len(levels):
                lvl = levels[i]
                item.setText(f"{lvl['name']} — {lvl['val']:.2f} {units}")
        self.list_isodoses.blockSignals(False)

        self.viewer.set_dose_data(self.current_dose_data)
        self.viewer.update()

    def on_plan_file_changed(self, index: int) -> None:
        if self.dose_worker is not None and self.dose_worker.isRunning():
            self.dose_worker.quit()
            self.dose_worker.wait()

        self.viewer.drr_cache.clear()

        if index <= 0:
            self._update_rtd_badge(None)
            self.viewer.set_plan_data({})
            self.apply_dose_data({})
            if hasattr(self, "btn_bev"):
                self.btn_bev.setEnabled(False)
            if hasattr(self, "btn_beams"):
                self.btn_beams.setEnabled(False)
            if self.viewer.bev_active:
                self.toggle_bev()
            self.update_buttons_style()
            self.viewer.update()
            return

        plan_item = self.cb_plan.itemData(index)
        self._update_rtd_badge(plan_item)
        if not plan_item or not isinstance(plan_item, dict):
            return

        pf = plan_item.get("path")
        df = plan_item.get("dose_path")

        # 1. Загрузка параметров плана RTPLAN
        parsed_plan = {}
        if pf and os.path.exists(pf):
            try:
                parsed_plan = load_rtplan(pf)
            except Exception as e:
                log_error(f"Error loading RTPLAN {pf}:", exc=e)

        self.viewer.set_plan_data(parsed_plan)
        has_beams = bool(parsed_plan and parsed_plan.get("beams"))
        if hasattr(self, "btn_bev"):
            self.btn_bev.setEnabled(has_beams)
        if hasattr(self, "btn_beams"):
            self.btn_beams.setEnabled(has_beams)

        if self.viewer.bev_active:
            if not has_beams:
                self.toggle_bev()
            else:
                self.viewer.bev_selected_beam_idx = 0
                self.viewer.bev_control_point_idx = 0
                self.start_bev_struct_precompute()
                self._sync_bev_slider()

        self.update_buttons_style()

        # 2. Загрузка связанной дозы RTDOSE
        if df and os.path.exists(df):
            self.dose_worker = DoseLoaderWorker(df, [pf] if pf else self.plan_files)
            self.dose_worker.finished_signal.connect(self._on_dose_loaded)
            self.dose_worker.start()
        else:
            self.apply_dose_data({})
            self.viewer.update()

    def _on_dose_loaded(self, dose_path: str, parsed: dict) -> None:
        current_plan_item = self.cb_plan.currentData()
        if isinstance(current_plan_item, dict) and current_plan_item.get("dose_path") == dose_path:
            self.apply_dose_data(parsed)
        self._release_worker("dose_worker")

    def _update_rtd_badge(self, plan_item: dict | None = None) -> None:
        """Обновляет визуальный стиль и всплывающую подсказку для индикатора RTD."""
        if not hasattr(self, "lbl_rtd"):
            return

        if not plan_item or not isinstance(plan_item, dict):
            self.lbl_rtd.setStyleSheet("""
                QLabel {
                    background-color: #22252A;
                    border: 1px solid #374151;
                    border-radius: 4px;
                    color: #4B5563;
                    font-size: 11px;
                    font-weight: bold;
                }
            """)
            self.lbl_rtd.setToolTip(tr_ui("viewer_rtd_tooltip_none"))
            return

        has_dose = bool(plan_item.get("dose_path"))
        if has_dose:
            self.lbl_rtd.setStyleSheet("""
                QLabel {
                    background-color: #064E3B;
                    border: 1px solid #059669;
                    border-radius: 4px;
                    color: #34D399;
                    font-size: 11px;
                    font-weight: bold;
                }
            """)
            self.lbl_rtd.setToolTip(tr_ui("viewer_rtd_tooltip_active"))
        else:
            self.lbl_rtd.setStyleSheet("""
                QLabel {
                    background-color: #262626;
                    border: 1px solid #374151;
                    border-radius: 4px;
                    color: #6B7280;
                    font-size: 11px;
                    font-weight: bold;
                }
            """)
            self.lbl_rtd.setToolTip(tr_ui("viewer_rtd_tooltip_missing"))

    def setup_hu_panel(self) -> None:
        self.hu_panel = QFrame(self)
        self.hu_panel.setFixedWidth(70)
        self.hu_panel.setStyleSheet("""
            QFrame {
                background-color: #1F2937;
                border: 1px solid #374151;
                border-radius: 6px;
            }
            QLabel {
                border: none;
                background: transparent;
                color: #EF4444;
                font-size: 11px;
                font-weight: bold;
            }
        """)
        panel_layout = QVBoxLayout(self.hu_panel)
        panel_layout.setContentsMargins(4, 10, 4, 10)
        panel_layout.setSpacing(6)

        self.lbl_upper_hu = QLabel("240 HU", self.hu_panel)
        self.lbl_upper_hu.setAlignment(Qt.AlignmentFlag.AlignCenter)
        panel_layout.addWidget(self.lbl_upper_hu)

        self.hu_slider = HUVerticalSlider(self.hu_panel)
        self.hu_slider.values_changed.connect(self.on_vertical_slider_changed)
        panel_layout.addWidget(self.hu_slider, stretch=1)

        self.lbl_lower_hu = QLabel("-160 HU", self.hu_panel)
        self.lbl_lower_hu.setAlignment(Qt.AlignmentFlag.AlignCenter)
        panel_layout.addWidget(self.lbl_lower_hu)

        self.hu_panel.hide()

    def on_vertical_slider_changed(self, lower: float, upper: float) -> None:
        self.window_width = upper - lower
        self.window_center = (upper + lower) / 2.0
        
        self.cb_presets.blockSignals(True)
        self.cb_presets.setCurrentIndex(-1)
        self.cb_presets.blockSignals(False)
        
        self.lbl_upper_hu.setText(f"{int(upper)} HU")
        self.lbl_lower_hu.setText(f"{int(lower)} HU")
        self.update_current_slice_pixels()

    def retranslate_ui(self) -> None:
        self.cb_presets.blockSignals(True)
        cur_idx = self.cb_presets.currentIndex()
        self.cb_presets.clear()
        self.cb_presets.addItem(tr_ui("viewer_preset_default"), "dicom")
        self.cb_presets.addItem(tr_ui("viewer_preset_soft"), "soft")
        self.cb_presets.addItem(tr_ui("viewer_preset_bone"), "bone")
        self.cb_presets.addItem(tr_ui("viewer_preset_lung"), "lung")
        self.cb_presets.addItem(tr_ui("viewer_preset_brain"), "brain")
        self.cb_presets.addItem(tr_ui("viewer_preset_iron"), "iron")
        if cur_idx >= 0:
            self.cb_presets.setCurrentIndex(cur_idx)
        self.cb_presets.blockSignals(False)

        if hasattr(self, "lbl_plan"):
            self.lbl_plan.setText("PLAN")
        if hasattr(self, "cb_plan"):
            self.cb_plan.blockSignals(True)
            if not getattr(self, "plans_info", []):
                self.cb_plan.clear()
                self.cb_plan.addItem(tr_ui("viewer_no_plan_available"), None)
            else:
                self.cb_plan.setItemText(0, tr_ui("viewer_no_plan"))
            self.cb_plan.blockSignals(False)
        self._update_rtd_badge(self.cb_plan.currentData() if hasattr(self, "cb_plan") else None)

        self.cb_structures.blockSignals(True)
        if not getattr(self, "struct_files", []):
            self.cb_structures.clear()
            self.cb_structures.addItem(tr_ui("viewer_no_structures_available"), None)
        else:
            self.cb_structures.setItemText(0, tr_ui("viewer_no_structures"))
        self.cb_structures.blockSignals(False)

        if hasattr(self, "btn_tab_structs"):
            self.btn_tab_structs.setText(tr_ui("viewer_tab_structures"))
        if hasattr(self, "btn_tab_isodoses"):
            self.btn_tab_isodoses.setText(tr_ui("viewer_tab_isodoses"))

        if hasattr(self, "cb_show_structures"):
            self.cb_show_structures.setText(tr_ui("viewer_show_structures"))
        if hasattr(self, "cb_show_isodoses"):
            self.cb_show_isodoses.setText(tr_ui("viewer_show_isodoses"))
        if hasattr(self, "cb_dose_gradient"):
            self.cb_dose_gradient.setText(tr_ui("viewer_show_dose_gradient"))

        if hasattr(self, "lbl_rx_title"):
            self.lbl_rx_title.setText(tr_ui("viewer_100_dose"))
        if hasattr(self, "lbl_rx_unit"):
            raw_units = self.current_dose_data.get("dose_units", "Gy") if getattr(self, "current_dose_data", None) else "Gy"
            units = tr_ui("viewer_unit_gy") if raw_units.upper() in ("GY", "ГР") else raw_units
            self.lbl_rx_unit.setText(units)
            if getattr(self, "current_dose_data", None) and hasattr(self, "lbl_dose_info") and self.lbl_dose_info.text():
                rx = self.current_dose_data.get("rx_dose", 0.0)
                mx = self.current_dose_data.get("max_dose", 0.0)
                if rx > 0 or mx > 0:
                    self.lbl_dose_info.setText(f"{tr_ui('viewer_rx_dose')}: {rx:.2f} {units} | {tr_ui('viewer_max_dose')}: {mx:.2f} {units}")

        if hasattr(self, "btn_dose_point"):
            self.btn_dose_point.setToolTip(tr_ui("viewer_point_dose"))
        if hasattr(self, "btn_beams"):
            self.btn_beams.setText(tr_ui("viewer_beams_btn"))
            self.btn_beams.setToolTip(tr_ui("viewer_beams_tooltip"))
        if hasattr(self, "btn_bev"):
            self.btn_bev.setText(tr_ui("viewer_bev_btn"))
            self.btn_bev.setToolTip(tr_ui("viewer_bev_tooltip"))
        self.btn_ruler.setToolTip("Линейка")
        self.btn_hu.setToolTip("Настройка окна HU")
        if hasattr(self, "btn_mpr"):
            self.btn_mpr.setToolTip(tr_ui("viewer_mpr_tooltip"))
        self.btn_osd.setToolTip("Показать/скрыть надписи")
        self.btn_close.setToolTip("Закрыть просмотр")
        if hasattr(self, "btn_mode_orig"):
            self.btn_mode_orig.setText(tr_ui("viewer_mode_orig"))
        if hasattr(self, "btn_mode_side"):
            self.btn_mode_side.setText(tr_ui("viewer_mode_side"))
        if hasattr(self, "btn_mode_proc"):
            self.btn_mode_proc.setText(tr_ui("viewer_mode_proc"))

    def apply_theme(self) -> None:
        if not hasattr(self.parent_app, "current_theme") or not hasattr(self.parent_app, "THEMES"):
            return
        palette = self.parent_app.THEMES[self.parent_app.current_theme]
        
        self.lbl_info.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {palette['TEXT_LIGHT']};")
        
        style_combo = f"""
            QComboBox {{
                background-color: {palette['PANEL_BG']};
                border: 1px solid {palette['BORDER_COLOR_ALT']};
                color: {palette['TEXT_COLOR']};
                selection-background-color: {palette['ACCENT_COLOR']};
                selection-color: #FFFFFF;
            }}
            QComboBox QAbstractItemView {{
                background-color: {palette['PANEL_BG']};
                border: 1px solid {palette['BORDER_COLOR']};
                selection-background-color: {palette['ACCENT_COLOR']};
                selection-color: #FFFFFF;
                outline: none;
            }}
        """
        self.cb_presets.setStyleSheet(style_combo)
        if hasattr(self, "cb_plan"):
            self.cb_plan.setStyleSheet(style_combo)
        self.cb_structures.setStyleSheet(style_combo)
        if hasattr(self, "cb_beam"):
            self.cb_beam.setStyleSheet(style_combo)

        lbl_style = f"font-size: 11px; font-weight: bold; color: {palette.get('TEXT_MUTED', '#9CA3AF')}; background: transparent; border: none;"
        if hasattr(self, "lbl_plan"):
            self.lbl_plan.setStyleSheet(lbl_style)
        if hasattr(self, "lbl_structures"):
            self.lbl_structures.setStyleSheet(lbl_style)
        if hasattr(self, "lbl_presets"):
            self.lbl_presets.setStyleSheet(lbl_style)
        if hasattr(self, "lbl_beam"):
            self.lbl_beam.setStyleSheet(lbl_style)
        if hasattr(self, "lbl_rtd") and hasattr(self, "cb_plan"):
            self._update_rtd_badge(self.cb_plan.currentData())
        
        self.hu_panel.setStyleSheet(f"""
            QFrame {{
                background-color: {palette['PANEL_BG']};
                border: 1px solid {palette['BORDER_COLOR']};
                border-radius: 6px;
            }}
            QLabel {{
                border: none;
                background: transparent;
                color: {palette['TEXT_COLOR']};
            }}
        """)

        self.structures_panel.setStyleSheet(f"""
            QFrame {{
                background-color: {palette['PANEL_BG']};
                border: 1px solid {palette['BORDER_COLOR']};
                border-radius: 6px;
            }}
            QLabel {{
                border: none;
                background: transparent;
                color: {palette['TEXT_COLOR']};
            }}
        """)

        if hasattr(self, "segmented_frame"):
            self.segmented_frame.setStyleSheet("QFrame { background: transparent; border: none; }")

        eye_path = get_resource_path("themes/eye.png").replace(os.sep, "/")
        list_style = f"""
            QListWidget {{
                background-color: {palette.get('WINDOW_BG', '#111827')};
                border: 1px solid {palette['BORDER_COLOR']};
                border-radius: 6px;
                color: {palette['TEXT_COLOR']};
                outline: 0;
                font-family: "Segoe UI", -apple-system, Roboto, sans-serif;
                font-size: 12px;
            }}
            QListWidget::item {{
                padding: 5px 8px;
                border-radius: 4px;
                margin: 2px 2px;
            }}
            QListWidget::item:hover {{
                background-color: {palette.get('HOVER_BG', '#222222')};
            }}
            QListWidget::item:selected {{
                background-color: {palette['ACCENT_COLOR']};
                color: #FFFFFF;
            }}
            QListWidget::indicator {{
                width: 14px;
                height: 14px;
                border: 1px solid {palette.get('BORDER_COLOR_ALT', '#3d3d3d')};
                border-radius: 3px;
                background-color: {palette.get('WINDOW_BG', '#0f0f0f')};
            }}
            QListWidget::indicator:hover {{
                border-color: {palette['ACCENT_COLOR']};
                background-color: {palette.get('PANEL_BG', '#151515')};
            }}
            QListWidget::indicator:checked {{
                image: url({eye_path});
                border: 1px solid {palette['ACCENT_COLOR']};
                border-radius: 3px;
                background-color: {palette['ACCENT_COLOR']};
            }}
        """
        if hasattr(self, "list_structures"):
            self.list_structures.setStyleSheet(list_style)
        if hasattr(self, "list_isodoses"):
            self.list_isodoses.setStyleSheet(list_style)
        self.update_tab_buttons_style()

        self.slider.setStyleSheet(f"""
            QSlider:horizontal {{
                height: 12px;
            }}
            QSlider::groove:horizontal {{
                background: {palette['BORDER_COLOR_ALT']};
                height: 2px;
                border-radius: 1px;
            }}
            QSlider::handle:horizontal {{
                background: {palette['ACCENT_COLOR']};
                width: 4px;
                height: 8px;
                margin-top: -3px;
                margin-bottom: -3px;
                border-radius: 1px;
            }}
            QSlider::handle:horizontal:hover {{
                background: {palette['ACCENT_COLOR_DARK']};
            }}
        """)
        
        self.update_buttons_style()

    def update_buttons_style(self) -> None:
        palette = self.parent_app.THEMES[self.parent_app.current_theme] if hasattr(self.parent_app, "current_theme") and hasattr(self.parent_app, "THEMES") else {
            "ACCENT_COLOR": "#3B82F6",
            "ACCENT_COLOR_DARK": "#2563EB",
        }

        icon_box_css = "min-width: 26px; max-width: 26px; min-height: 26px; max-height: 26px;"
        bev_box_css = "min-width: 34px; max-width: 34px; min-height: 26px; max-height: 26px;"
        beams_box_css = "min-width: 46px; max-width: 53px; min-height: 26px; max-height: 26px;"
        tb_disabled = dict(disabled_bg="#18191c", disabled_fg="#4c5058", disabled_border="#26282c")

        style_icon_active = button_qss("primary", padding="0px", font_size=None, extra_rules=icon_box_css, **tb_disabled)
        style_icon_inactive = button_qss("neutral", padding="0px", font_size=None, extra_rules=icon_box_css, **tb_disabled)
        style_close = button_qss("danger", padding="0px", font_size=None, extra_rules=icon_box_css)

        style_bev_active = button_qss("primary", padding="0px", font_size=None, font_weight="bold", extra_rules=bev_box_css, **tb_disabled)
        style_bev_inactive = button_qss("neutral", padding="0px", font_size=None, font_weight="bold", extra_rules=bev_box_css, **tb_disabled)

        style_beams_active = button_qss("primary", padding="0px 4px", font_size=11, font_weight="bold", extra_rules=beams_box_css, **tb_disabled)
        style_beams_inactive = button_qss("neutral", padding="0px 4px", font_size=11, font_weight="bold", extra_rules=beams_box_css, **tb_disabled)

        has_beams = bool(getattr(self.viewer, "plan_data", None) and self.viewer.plan_data.get("beams"))
        has_dose = bool(getattr(self.viewer, "dose_data", None) or getattr(self, "dose_files", None))

        if hasattr(self, "btn_beams"):
            self.btn_beams.setEnabled(has_beams)
            self.btn_beams.setStyleSheet(style_beams_active if (getattr(self.viewer, "show_beams", False) and has_beams) else style_beams_inactive)
        if hasattr(self, "btn_bev"):
            self.btn_bev.setEnabled(has_beams)
            self.btn_bev.setStyleSheet(style_bev_active if (getattr(self.viewer, "bev_active", False) and has_beams) else style_bev_inactive)
        if hasattr(self, "btn_dose_point"):
            self.btn_dose_point.setEnabled(has_dose)
            self.btn_dose_point.setStyleSheet(style_icon_active if (getattr(self.viewer, "dose_point_active", False) and has_dose) else style_icon_inactive)
        if hasattr(self, "btn_ruler"):
            self.btn_ruler.setStyleSheet(style_icon_active if getattr(self.viewer, "ruler_active", False) else style_icon_inactive)
        if hasattr(self, "btn_hu"):
            self.btn_hu.setStyleSheet(style_icon_active if getattr(self.viewer, "hu_active", False) else style_icon_inactive)
        if hasattr(self, "btn_mpr"):
            self.btn_mpr.setStyleSheet(style_icon_active if getattr(self, "mpr_active", False) else style_icon_inactive)
        if hasattr(self, "btn_osd"):
            self.btn_osd.setStyleSheet(style_icon_active if getattr(self.viewer, "osd_visible", False) else style_icon_inactive)
        if hasattr(self, "btn_close"):
            self.btn_close.setStyleSheet(style_close)

        if hasattr(self, "mode_bar"):
            self.mode_bar.set_theme_colors(
                palette.get("ACCENT_COLOR", "#3B82F6"),
                palette.get("ACCENT_COLOR_DARK", "#2563EB"),
                palette.get("TEXT_MUTED", "#9CA3AF"),
            )

    def toggle_beams(self) -> None:
        if not self.viewer.plan_data or not self.viewer.plan_data.get("beams"):
            return
        val = not self.viewer.show_beams
        self.viewer.set_show_beams(val)
        self.update_buttons_style()

    def _on_bev_beam_changed(self, index: int) -> None:
        self._sync_bev_slider()
        self._update_bev_slider_label()
        self.viewer.update()

    def _sync_bev_slider(self) -> None:
        if not self.viewer.bev_active:
            self._update_bev_slider_label()
            return
        beams = self.viewer.plan_data.get("beams", [])
        if not beams:
            self.slider.setEnabled(False)
            self._update_bev_slider_label()
            return
        idx = max(0, min(len(beams) - 1, self.viewer.bev_selected_beam_idx))
        beam = beams[idx]
        cps = beam.get("control_points", [])
        if beam.get("is_dynamic", False) and len(cps) > 1:
            self.slider.blockSignals(True)
            self.slider.setEnabled(True)
            self.slider.setRange(0, len(cps) - 1)
            self.slider.setValue(self.viewer.bev_control_point_idx)
            self.slider.blockSignals(False)
        else:
            self.slider.setEnabled(False)
        self._update_bev_slider_label()

    def _on_bev_cp_changed(self, cp_idx: int) -> None:
        if self.viewer.bev_active:
            self.slider.blockSignals(True)
            self.slider.setValue(cp_idx)
            self.slider.blockSignals(False)
            self._update_bev_slider_label()

    def _update_bev_slider_label(self) -> None:
        if not self.viewer.bev_active:
            self.lbl_slider_info.hide()
            return
        beams = self.viewer.plan_data.get("beams", [])
        if not beams:
            self.lbl_slider_info.hide()
            return
        idx = max(0, min(len(beams) - 1, self.viewer.bev_selected_beam_idx))
        beam = beams[idx]
        cps = beam.get("control_points", [])
        cp_idx = max(0, min(len(cps) - 1, self.viewer.bev_control_point_idx)) if cps else 0
        cp = cps[cp_idx] if cps else {}
        g_angle = float(cp.get("gantry_angle", beam.get("gantry_angle", 0.0)) or 0.0)

        if beam.get("is_dynamic", False) and len(cps) > 1:
            self.lbl_slider_info.setText(f"Control Point {cp_idx + 1} / {len(cps)}   •   Гантри {g_angle:.1f}°")
            self.lbl_slider_info.show()
        else:
            c_angle = float(cp.get("beam_limiting_device_angle", beam.get("collimator_angle", 0.0)) or 0.0)
            self.lbl_slider_info.setText(f"Гантри {g_angle:.1f}°   •   Коллиматор {c_angle:.1f}°")
            self.lbl_slider_info.show()

    def start_bev_struct_precompute(self) -> None:
        beams = self.viewer.plan_data.get("beams", [])
        if not beams or not self.viewer.structures:
            return

        if hasattr(self, "bev_struct_worker") and self.bev_struct_worker is not None and self.bev_struct_worker.isRunning():
            return

        self.viewer.bev_precomputing_status = "BEV: подготовка 3D-проекций..."
        self.bev_struct_worker = BEVStructurePrecomputeWorker(
            self.viewer.structures,
            self.viewer.enabled_structures,
            beams,
            1000.0,
            active_beam_idx=self.viewer.bev_selected_beam_idx
        )
        self.bev_struct_worker.progress_signal.connect(self._on_bev_struct_progress)
        self.bev_struct_worker.item_computed_signal.connect(self._on_bev_struct_item_computed)
        self.bev_struct_worker.finished_signal.connect(self._on_bev_struct_finished)
        self.bev_struct_worker.start()

    def _on_bev_struct_progress(self, cur: int, total: int, b_name: str) -> None:
        self.viewer.bev_precomputing_status = f"BEV: подготовка 3D ({cur}/{total})"
        if self.viewer.bev_active:
            self.viewer.update()

    def _on_bev_struct_item_computed(self, ck: tuple, path, pois: list) -> None:
        self.viewer.bev_struct_cache[ck] = (path, pois)

    def _on_bev_struct_finished(self) -> None:
        self._release_worker("bev_struct_worker")
        self.viewer.bev_precomputing_status = ""
        if self.viewer.bev_active:
            self.viewer.update()

    def toggle_bev(self) -> None:
        if not self.viewer.plan_data or not self.viewer.plan_data.get("beams"):
            return
        active = not self.viewer.bev_active
        self.viewer.bev_active = active
        if active:
            self.viewer.dose_point_active = False
            self.viewer.ruler_active = False
            self.viewer.hu_active = False
            self.hu_panel.hide()

            # Сохраняем текущий набор включенных пользователем структур
            self._pre_bev_enabled_structures = set(self.viewer.enabled_structures)

            # В BEV по умолчанию оставляем включенными только Body, PTV и ICRU / ориентиры
            def is_essential_bev_struct(name: str) -> bool:
                n = name.lower()
                for k in ("body", "тело", "боди", "external", "skin", "ptv", "птв", "icru", "ориентир", "marker", "poi"):
                    if k in n:
                        return True
                return False

            self.list_structures.blockSignals(True)
            self.viewer.enabled_structures.clear()
            for i in range(self.list_structures.count()):
                item = self.list_structures.item(i)
                if item:
                    s_name = item.text()
                    if is_essential_bev_struct(s_name) and s_name in self._pre_bev_enabled_structures:
                        item.setCheckState(Qt.CheckState.Checked)
                        self.viewer.enabled_structures.add(s_name)
                    else:
                        item.setCheckState(Qt.CheckState.Unchecked)
            self.list_structures.blockSignals(False)
            self.viewer.rebuild_contour_index()

            self.start_bev_struct_precompute()
            self._sync_bev_slider()

            if hasattr(self, "lbl_plan"):
                self.lbl_plan.show()
            if hasattr(self, "cb_plan"):
                self.cb_plan.show()
            if hasattr(self, "lbl_rtd"):
                self.lbl_rtd.show()
            if hasattr(self, "lbl_structures"):
                self.lbl_structures.hide()
            self.cb_structures.hide()
            if hasattr(self, "lbl_presets"):
                self.lbl_presets.hide()
            self.cb_presets.hide()
        else:
            if hasattr(self, "bev_struct_worker") and self.bev_struct_worker is not None and self.bev_struct_worker.isRunning():
                self.bev_struct_worker.cancel()
                self.bev_struct_worker.quit()
                self.bev_struct_worker.wait(1000)
            self.viewer.bev_precomputing_status = ""
            self.viewer.show_drr = False
            self.lbl_slider_info.hide()
            
            # Восстанавливаем слайдер срезов
            self.slider.blockSignals(True)
            self.slider.setEnabled(True)
            self.slider.setRange(0, max(0, len(self.sorted_files) - 1))
            self.slider.setValue(max(0, self.current_index))
            self.slider.blockSignals(False)

            # Восстанавливаем состояние включенных структур, которое было до входа в BEV
            to_restore = getattr(self, "_pre_bev_enabled_structures", None)
            if to_restore is not None:
                self.list_structures.blockSignals(True)
                self.viewer.enabled_structures.clear()
                for i in range(self.list_structures.count()):
                    item = self.list_structures.item(i)
                    if item:
                        s_name = item.text()
                        if s_name in to_restore:
                            item.setCheckState(Qt.CheckState.Checked)
                            self.viewer.enabled_structures.add(s_name)
                        else:
                            item.setCheckState(Qt.CheckState.Unchecked)
                self.list_structures.blockSignals(False)
                self.viewer.rebuild_contour_index()

            if hasattr(self, "lbl_plan"):
                self.lbl_plan.show()
            if hasattr(self, "cb_plan"):
                self.cb_plan.show()
            if hasattr(self, "lbl_rtd"):
                self.lbl_rtd.show()
            if hasattr(self, "lbl_structures"):
                self.lbl_structures.show()
            self.cb_structures.show()
            if hasattr(self, "lbl_presets"):
                self.lbl_presets.show()
            self.cb_presets.show()

        self._sync_mpr_tool_states()
        self.update_buttons_style()
        self.viewer.update()

    def start_drr_precompute(self) -> None:
        beams = self.viewer.plan_data.get("beams", [])
        if not beams:
            self.viewer.show_drr = True
            self.viewer.update()
            return

        cached_keys = set(self.viewer.drr_cache.keys())
        needs_calc = False
        for b in beams:
            sad = float(b.get("sad", 1000.0) or 1000.0)
            cps = b.get("control_points", [])
            if not cps:
                g_angle = float(b.get("gantry_angle", 0.0))
                iso = b.get("isocenter")
                if iso and len(iso) >= 3:
                    ck = (round(g_angle, 1), round(iso[0], 2), round(iso[1], 2), round(iso[2], 2), round(sad, 1))
                    if ck not in cached_keys:
                        needs_calc = True
                        break
            else:
                step_deg = 3.0 if len(cps) > 30 else 0.5
                last_g = None
                for cp in cps:
                    g_angle = float(cp.get("gantry_angle", b.get("gantry_angle", 0.0)))
                    iso = cp.get("isocenter", b.get("isocenter"))
                    if not iso or len(iso) < 3:
                        continue
                    if last_g is not None and abs(g_angle - last_g) < (step_deg - 0.1):
                        continue
                    ck = (round(g_angle, 1), round(iso[0], 2), round(iso[1], 2), round(iso[2], 2), round(sad, 1))
                    if ck not in cached_keys:
                        needs_calc = True
                        break
                    last_g = g_angle
            if needs_calc:
                break

        if not needs_calc:
            self.viewer.show_drr = True
            self.viewer.update()
            return

        if self.drr_worker is not None and self.drr_worker.isRunning():
            self.drr_worker.cancel()
            self.drr_worker.quit()
            self.drr_worker.wait()

        self.drr_dialog = DRRProgressDialog(self)
        self.drr_worker = DRRPrecomputeWorker(
            self.viewer.sorted_files,
            self.viewer.ct_volume,
            self.viewer.ct_ipp0,
            self.viewer.ct_spacing,
            beams,
            cached_keys
        )
        self.drr_dialog.cancelled.connect(self.drr_worker.cancel)
        self.drr_worker.progress_signal.connect(self.drr_dialog.set_progress)
        self.drr_worker.item_computed_signal.connect(self._on_drr_item_computed)
        self.drr_worker.finished_signal.connect(self._on_drr_worker_finished)
        self.drr_worker.start()
        self.drr_dialog.show()

    def _on_drr_item_computed(self, ck: tuple, q_img: QImage) -> None:
        self.viewer.drr_cache[ck] = q_img

    def _on_drr_worker_finished(self, is_cancelled: bool) -> None:
        if hasattr(self, "drr_dialog") and self.drr_dialog:
            if self.drr_dialog.isVisible():
                self.drr_dialog.close()
            self._dispose_qt_child(self.drr_dialog)
            self.drr_dialog = None
        self._release_worker("drr_worker")
        if not is_cancelled:
            self.viewer.show_drr = True
        else:
            self.viewer.show_drr = False
        self.viewer.update()

    def _resolve_derived_align_transform(self) -> tuple[np.ndarray | None, np.ndarray | None]:
        if not self._is_derived_aligned_series():
            return None, None

        uid = getattr(self, "current_derived_uid", "")
        s_info = (getattr(self, "all_derived_series", None) or {}).get(uid)
        if isinstance(s_info, dict):
            cached = s_info.get("align_transform")
            if cached is not None:
                return cached
            angles = s_info.get("align_angles")
            origin_mm = s_info.get("align_origin_mm")
            if angles is not None and len(angles) >= 3 and origin_mm is not None and len(origin_mm) >= 3:
                res = (
                    compute_rotation_matrix_deg(angles[0], angles[1], angles[2]),
                    np.array(origin_mm, dtype=np.float64),
                )
                s_info["align_transform"] = res
                return res

        if getattr(self, "derived_files", None):
            first_fp = self.derived_files[0][0] if isinstance(self.derived_files[0], tuple) else self.derived_files[0]
            parsed_tf = parse_align_transform_from_dicom(first_fp)
            if parsed_tf is not None:
                if isinstance(s_info, dict):
                    s_info["align_transform"] = parsed_tf
                return parsed_tf

        if getattr(self, "mpr_vol_orig", None) is not None and getattr(self, "mpr_spacing_orig", None) is not None:
            det = detect_applicator_orientation(self.mpr_vol_orig, self.mpr_spacing_orig)
            if det and "float_cur" in det:
                dy, dx, dz = self.mpr_spacing_orig
                fc = det["float_cur"]
                pivot_mm = np.array([float(fc[0]) * dx, float(fc[1]) * dy, float(fc[2]) * dz], dtype=np.float64)
                R = compute_rotation_matrix_deg(det["rot_x"], det["rot_y"], det["rot_z"])
                origin = pivot_mm - R @ pivot_mm
                res = (R, origin)
                if isinstance(s_info, dict):
                    s_info["align_transform"] = res
                return res

        return None, None

    def _sync_mpr_structures(self) -> None:
        if not hasattr(self, "viewer") or self.viewer is None:
            return
        structures = getattr(self.viewer, "structures", {}) or {}
        enabled = getattr(self.viewer, "enabled_structures", set()) or set()
        show_globally = bool(getattr(self.viewer, "show_structures_globally", True))

        shared_cache = None
        mpr_orig = getattr(self, "mpr_container", None)
        if mpr_orig is not None:
            shared_cache = mpr_orig.set_structures(structures, enabled, show_globally)

        mpr_der = getattr(self, "mpr_container_derived", None)
        if mpr_der is not None:
            is_aligned = self._is_derived_aligned_series()
            R_align, origin_align = self._resolve_derived_align_transform()
            mpr_der.set_align_transform(R_align, origin_align)
            if is_aligned and R_align is None:
                mpr_der.set_structures({}, set(), False)
            else:
                mpr_der.set_structures(structures, enabled, show_globally, shared_cache=shared_cache)

    def _sync_mpr_tool_states(self) -> None:
        osd_vis = bool(getattr(self.viewer, "osd_visible", True))
        ruler_on = bool(getattr(self.viewer, "ruler_active", False))
        hu_on = bool(getattr(self.viewer, "hu_active", False))
        for attr in ("mpr_container", "mpr_container_derived"):
            ctr = getattr(self, attr, None)
            if ctr is not None:
                ctr.set_osd_visible(osd_vis)
                ctr.set_ruler_active(ruler_on)
                ctr.set_hu_active(hu_on)
                ctr.set_window_params(self.window_width, self.window_center)
        self._sync_mpr_structures()

    def toggle_osd(self) -> None:
        new_visible = not self.viewer.osd_visible
        self.viewer.set_osd_visible(new_visible)
        if hasattr(self, "viewer_derived"):
            self.viewer_derived.set_osd_visible(new_visible)
        self._sync_mpr_tool_states()
        self.update_buttons_style()

    def toggle_dose_point(self) -> None:
        active = not self.viewer.dose_point_active
        self.viewer.dose_point_active = active
        if active:
            self.viewer.bev_active = False
            self.slider.setEnabled(True)
            self.viewer.ruler_active = False
            self.viewer.hu_active = False
            self.hu_panel.hide()
        self._sync_mpr_tool_states()
        self.update_buttons_style()
        self.viewer.update()

    def toggle_ruler(self) -> None:
        active = not self.viewer.ruler_active
        self.viewer.ruler_active = active
        if active:
            self.viewer.bev_active = False
            self.slider.setEnabled(True)
            self.viewer.dose_point_active = False
            self.viewer.hu_active = False
            self.hu_panel.hide()
        self._sync_mpr_tool_states()
        self.update_buttons_style()
        self.viewer.update()

    def toggle_hu(self) -> None:
        active = not self.viewer.hu_active
        self.viewer.hu_active = active
        if active:
            self.viewer.bev_active = False
            self.slider.setEnabled(True)
            self.viewer.dose_point_active = False
            self.viewer.ruler_active = False
            self.hu_panel.show()
        else:
            self.hu_panel.hide()
        self._sync_mpr_tool_states()
        self.update_buttons_style()
        self.viewer.update()

    def mousePressEvent(self, event) -> None:
        if hasattr(self, "edit_rx_dose") and self.edit_rx_dose.hasFocus():
            self.edit_rx_dose.clearFocus()
        super().mousePressEvent(event)

    def _cleanup_temp_derived(self) -> None:
        import shutil
        while getattr(self, "_temp_derived_dirs", []):
            d = self._temp_derived_dirs.pop()
            if os.path.exists(d):
                try:
                    shutil.rmtree(d, ignore_errors=True)
                except Exception:
                    pass

    @staticmethod
    def _dispose_qt_child(obj) -> None:
        if obj is None:
            return
        for sig_name in ("progress_signal", "finished_signal", "error_signal", "item_computed_signal", "cancelled"):
            sig = getattr(obj, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except Exception:
                    pass
        for buf_attr in ("spline_orig", "spline_derived", "ct_volume", "sorted_files", "structures", "files", "slice_paths", "beams"):
            if hasattr(obj, buf_attr):
                try:
                    setattr(obj, buf_attr, None)
                except Exception:
                    pass
        try:
            obj.setParent(None)
        except Exception:
            pass
        try:
            obj.deleteLater()
        except Exception:
            pass

    def _release_worker(self, attr_name: str, cancel: bool = False) -> None:
        worker = getattr(self, attr_name, None)
        if worker is None:
            return
        setattr(self, attr_name, None)
        try:
            if cancel and hasattr(worker, "cancel"):
                worker.cancel()
            if hasattr(worker, "isRunning") and worker.isRunning():
                if hasattr(worker, "quit"):
                    worker.quit()
                if hasattr(worker, "wait"):
                    worker.wait(1000)
        except Exception:
            pass
        self._dispose_qt_child(worker)

    def _release_progress_dialog(self, accept: bool | None = None) -> None:
        dlg = getattr(self, "progress_dialog", None)
        if dlg is None:
            return
        self.progress_dialog = None
        try:
            if accept is True:
                dlg.accept()
            elif accept is False:
                dlg.reject()
        except Exception:
            pass
        self._dispose_qt_child(dlg)

    def clear_panel(self) -> None:
        self._cleanup_temp_derived()
        self._release_worker("loader_worker", cancel=True)
        self._release_worker("struct_worker")
        self._release_worker("dose_worker")
        self._release_worker("drr_worker", cancel=True)
        self._release_worker("bev_struct_worker", cancel=True)
        self._release_worker("postprocess_runner", cancel=True)
        self._release_progress_dialog()
        if hasattr(self, "drr_dialog") and self.drr_dialog is not None:
            dlg = self.drr_dialog
            self.drr_dialog = None
            try:
                dlg.close()
            except Exception:
                pass
            self._dispose_qt_child(dlg)

        # Free any orphaned worker/progress children left from synchronous modal loaders
        for ch in list(self.children()):
            if "Worker" in type(ch).__name__ or "Dialog" in type(ch).__name__ or "Runner" in type(ch).__name__:
                self._dispose_qt_child(ch)

        self.viewer.clear_viewer()
        if hasattr(self, "viewer_derived"):
            self.viewer_derived.clear_viewer()
            self.viewer_derived.hide()
        self.viewer.bev_active = False
        self.viewer.show_drr = False
        if hasattr(self, "lbl_slider_info"):
            self.lbl_slider_info.hide()
        if hasattr(self, "hu_panel"):
            self.hu_panel.hide()

        self.mpr_vol_orig = None
        self.mpr_ipp0_orig = None
        self.mpr_spacing_orig = None
        self.mpr_spline_orig = None
        self.mpr_vol_derived = None
        self.mpr_ipp0_derived = None
        self.mpr_spacing_derived = None
        self.mpr_spline_derived = None
        self._derived_initial_cursor = None
        self._last_mpr_orig_xy = None
        self._last_mpr_der_xy = None
        self.mpr_active = False
        with self._suspended_window_updates() as host_win:
            if hasattr(self, "btn_mpr"):
                self.btn_mpr.setChecked(False)
            if hasattr(self, "mpr_container"):
                self.mpr_container.clear_volume()
                self.mpr_container.hide()
            if hasattr(self, "mpr_container_derived"):
                self.mpr_container_derived.clear_volume()
                self.mpr_container_derived.hide()
            if hasattr(self, "slider"):
                self.slider.show()
            self._apply_mpr_window_maximize(False)
            if host_win.layout() is not None:
                host_win.layout().activate()

        self.derived_files = []
        self.all_derived_series = {}
        self.current_derived_uid = ""
        self._target_derived_prefix = None
        self._target_derived_uid = None
        self.has_derived = False
        self.derived_series_desc = ""
        self.view_mode = "original"
        if hasattr(self, "btn_mode_orig"):
            self.btn_mode_orig.setChecked(True)
            self.btn_mode_side.setChecked(False)
            self.btn_mode_proc.setChecked(False)
        if hasattr(self, "mode_bar"):
            self.mode_bar.snap_to_checked()

        if hasattr(self, "lbl_plan"):
            self.lbl_plan.show()
        if hasattr(self, "cb_plan"):
            self.cb_plan.show()
        if hasattr(self, "lbl_rtd"):
            self.lbl_rtd.show()
        if hasattr(self, "lbl_structures"):
            self.lbl_structures.show()
        if hasattr(self, "cb_structures"):
            self.cb_structures.show()
        if hasattr(self, "lbl_presets"):
            self.lbl_presets.show()
        if hasattr(self, "cb_presets"):
            self.cb_presets.show()

        self.pixmap_cache.clear()
        self.sorted_files.clear()
        self.struct_files.clear()
        self.dose_files.clear()
        self.plan_files.clear()
        self.plans_info = []
        self.current_dose_data = {}
        self._pre_bev_enabled_structures = set()

        self.cb_plan.blockSignals(True)
        self.cb_plan.clear()
        self.cb_plan.addItem(tr_ui("viewer_no_plan_available"), None)
        self.cb_plan.setEnabled(False)
        self.cb_plan.blockSignals(False)
        self._update_rtd_badge(None)

        self.cb_structures.blockSignals(True)
        self.cb_structures.clear()
        self.cb_structures.blockSignals(False)

        self.list_structures.blockSignals(True)
        self.list_structures.clear()
        self.list_structures.blockSignals(False)

        self.list_isodoses.blockSignals(True)
        self.list_isodoses.clear()
        self.list_isodoses.blockSignals(False)

        if hasattr(self, "edit_rx_dose"):
            self.edit_rx_dose.blockSignals(True)
            self.edit_rx_dose.clear()
            self.edit_rx_dose.setEnabled(False)
            self.edit_rx_dose.blockSignals(False)

        self.lbl_dose_info.setText("")
        self.lbl_info.setText("")
        if hasattr(self, "btn_dose_point"):
            self.btn_dose_point.setEnabled(False)
        if hasattr(self, "btn_bev"):
            self.btn_bev.setEnabled(False)
        if hasattr(self, "btn_beams"):
            self.btn_beams.setEnabled(False)
        self.current_index = -1
        self.is_loading = False
        self.update_buttons_style()
        QPixmapCache.clear()
        gc.collect()

    def load_series(self, files: list[str]) -> None:
        self.is_loading = True
        self.sorted_files = []
        self.current_index = -1
        self.mpr_vol_orig = None
        self.mpr_ipp0_orig = None
        self.mpr_spacing_orig = None
        self.mpr_spline_orig = None
        self.mpr_vol_derived = None
        self.mpr_ipp0_derived = None
        self.mpr_spacing_derived = None
        self.mpr_spline_derived = None
        if hasattr(self, "mpr_container"):
            self.mpr_container.clear_volume()
        if hasattr(self, "mpr_container_derived"):
            self.mpr_container_derived.clear_volume()
        self._derived_initial_cursor = None
        self._last_mpr_orig_xy = None
        self._last_mpr_der_xy = None
        self._need_initial_window = True
        self.pixmap_cache.clear()
        self.viewer.clear_viewer()
        default_zoom = self._get_default_zoom()
        self.viewer.set_zoom_pan(default_zoom, QPointF(0, 0))
        if hasattr(self, "viewer_derived"):
            self.viewer_derived.set_zoom_pan(default_zoom, QPointF(0, 0))
        self.hu_panel.hide()
        self.update_buttons_style()

        self.cb_presets.blockSignals(True)
        self.cb_presets.setCurrentIndex(0)
        self.cb_presets.blockSignals(False)

        self.cb_plan.blockSignals(True)
        self.cb_plan.clear()
        self.cb_plan.addItem(tr_ui("viewer_no_plan_available"), None)
        self.cb_plan.setEnabled(False)
        self.cb_plan.blockSignals(False)
        self._update_rtd_badge(None)
        self.dose_files = []
        self.plan_files = []
        self.plans_info = []

        self.cb_structures.blockSignals(True)
        self.cb_structures.clear()
        self.struct_files = []

        if self.loader_worker is not None and self.loader_worker.isRunning():
            self.loader_worker.quit()
            self.loader_worker.wait()

        from ui.loading_dialog import LoadingProgressDialog
        self.progress_dialog = LoadingProgressDialog(
            self,
            title=tr_ui("loading_viewer_title"),
            show_cancel=True,
            on_cancel=self._on_cancel_load_series
        )
        total_count = len(files) if files else 0
        self.progress_dialog.set_custom_progress(0, 100, tr_ui("loading_dicom_files", 0, total_count))

        self.loader_worker = PatientSeriesLoaderWorker(files)
        self.loader_worker.progress_signal.connect(self._on_load_progress)
        self.loader_worker.finished_signal.connect(self._on_series_loaded)
        self.loader_worker.error_signal.connect(self._on_series_load_error)
        self.loader_worker.start()

        self.progress_dialog.exec()

    def _on_cancel_load_series(self) -> None:
        if self.loader_worker is not None:
            self.loader_worker.cancel()
        self.is_loading = False
        self.lbl_info.setText("Загрузка отменена.")

    def _on_load_progress(self, current: int, total: int, text: str) -> None:
        if self.progress_dialog:
            self.progress_dialog.set_custom_progress(current, total, text)

    def _on_series_loaded(self, result: dict) -> None:
        if self.loader_worker and getattr(self.loader_worker, '_is_cancelled', False):
            return

        self.struct_files = result.get("struct_files", [])
        self.dose_files = result.get("dose_files", [])
        self.plan_files = result.get("plan_files", [])
        self.plans_info = result.get("plans_info", [])
        
        selected_struct_idx = result.get("selected_struct_idx", -1)
        parsed_structures = result.get("parsed_structures", {})
        selected_plan_idx = result.get("selected_plan_idx", -1)
        parsed_dose = result.get("parsed_dose", {})
        
        self.sorted_files = result.get("sorted_files", [])
        self.all_derived_series = result.get("all_derived_series", {})
        self.derived_files = result.get("derived_files", [])
        self.has_derived = result.get("has_derived", False)
        self.derived_series_desc = result.get("derived_series_desc", "")
        self.current_derived_uid = ""

        if self.all_derived_series:
            target_uid = getattr(self, "_target_derived_uid", None)
            target_pref = getattr(self, "_target_derived_prefix", None)
            chosen_uid = None
            if target_uid and target_uid in self.all_derived_series:
                chosen_uid = target_uid
            elif target_pref:
                target_pref_up = str(target_pref).upper()
                for u, s_info in self.all_derived_series.items():
                    files = s_info.get("files", [])
                    if files and any(parse_derived_prefix(os.path.basename(f[0]))[0] == target_pref_up for f in files):
                        chosen_uid = u
                        break
            if not chosen_uid:
                chosen_uid = max(self.all_derived_series.keys(), key=lambda s: len(self.all_derived_series[s]["files"]))

            self.current_derived_uid = chosen_uid
            self.derived_files = self.all_derived_series[chosen_uid]["files"]
            self.derived_series_desc = self.all_derived_series[chosen_uid]["desc"]
            self.has_derived = bool(self.derived_files)
        self._target_derived_prefix = None
        self._target_derived_uid = None

        # Настройка выпадающего списка PLAN (RTPLAN + привязанный RTDOSE)
        self.cb_plan.blockSignals(True)
        self.cb_plan.clear()
        if self.plans_info:
            self.cb_plan.addItem(tr_ui("viewer_no_plan"), None)
            for pi in self.plans_info:
                label = pi.get("label") or os.path.basename(pi.get("path") or pi.get("dose_path") or "")
                has_dose = bool(pi.get("dose_path"))
                display = f"{label} ✓" if has_dose else label
                self.cb_plan.addItem(display, pi)

            target_idx = selected_plan_idx if selected_plan_idx > 0 else 1
            self.cb_plan.setCurrentIndex(target_idx)
            self.cb_plan.setEnabled(True)
        else:
            self.cb_plan.addItem(tr_ui("viewer_no_plan_available"), None)
            self.cb_plan.setCurrentIndex(0)
            self.cb_plan.setEnabled(False)
        self.cb_plan.show()
        if hasattr(self, "lbl_rtd"):
            self.lbl_rtd.show()
        self._update_rtd_badge(self.cb_plan.currentData())
        self.cb_plan.blockSignals(False)

        # Настройка выпадающего списка RTSTRUCT
        self.cb_structures.blockSignals(True)
        self.cb_structures.clear()
        if self.struct_files:
            self.cb_structures.addItem(tr_ui("viewer_no_structures"), None)
            for sf in self.struct_files:
                self.cb_structures.addItem(os.path.basename(sf), sf)

            if selected_struct_idx > 0:
                self.cb_structures.setCurrentIndex(selected_struct_idx)
            else:
                self.cb_structures.setCurrentIndex(0)

            self.cb_structures.setEnabled(True)
        else:
            self.cb_structures.addItem(tr_ui("viewer_no_structures_available"), None)
            self.cb_structures.setCurrentIndex(0)
            self.cb_structures.setEnabled(False)
        self.cb_structures.show()
        self.cb_structures.blockSignals(False)

        if hasattr(self, "lbl_plan"):
            self.lbl_plan.show()
        if hasattr(self, "lbl_structures"):
            self.lbl_structures.show()
        if hasattr(self, "lbl_presets"):
            self.lbl_presets.show()
        if hasattr(self, "cb_presets"):
            self.cb_presets.show()
        if hasattr(self, "lbl_slider_info"):
            self.lbl_slider_info.hide()

        self.apply_structures(parsed_structures)
        self.viewer.show_structures_globally = self.cb_show_structures.isChecked()

        self.apply_dose_data(parsed_dose)
        self.viewer.show_isodoses_globally = self.cb_show_isodoses.isChecked()
        self.viewer.show_dose_gradient = self.cb_dose_gradient.isChecked()

        self.viewer.drr_cache.clear()
        self.viewer.ct_volume = None
        self.viewer.ct_ipp0 = None
        self.viewer.ct_spacing = None
        self.viewer.sorted_files = self.sorted_files
        parsed_plan = result.get("parsed_plan", {})
        self.viewer.set_plan_data(parsed_plan)
        has_beams = bool(parsed_plan and parsed_plan.get("beams"))
        if hasattr(self, "btn_bev"):
            self.btn_bev.setEnabled(has_beams)
        if hasattr(self, "btn_beams"):
            self.btn_beams.setEnabled(has_beams)
        self.update_buttons_style()

        has_rt = bool(self.struct_files or self.dose_files or self.plan_files or self.plans_info)
        self.set_left_panel_collapsed(not has_rt)

        if not self.sorted_files:
            self._release_progress_dialog(accept=True)
            self._release_worker("loader_worker")
            self.lbl_info.setText(tr_ui("viewer_err_no_valid_dicom"))
            self.viewer.set_slice_info(0, 0)
            self.is_loading = False
            return

        self.slider.setRange(0, len(self.sorted_files) - 1)
        self.is_loading = False

        target_mode = getattr(self, "_target_view_mode_after_load", None)
        self._target_view_mode_after_load = None
        if not getattr(self, "postprocessing_enabled", True):
            self.set_view_mode("original")
        elif target_mode and (self.has_derived or target_mode == "original"):
            self.set_view_mode(target_mode)
        else:
            self.set_view_mode("original")

        mid_idx = max(0, min(len(self.sorted_files) - 1, len(self.sorted_files) // 2))
        self.set_current_slice(mid_idx)

        if getattr(self, "mpr_active", False):
            ok = self._ensure_mpr_volumes()
            if not ok:
                self.mpr_active = False
                if hasattr(self, "btn_mpr"):
                    self.btn_mpr.setChecked(False)
                self._apply_mpr_window_maximize(False)
            self._update_viewports_visibility()
            self.update_buttons_style()

        if self.progress_dialog:
            self._release_progress_dialog(accept=True)
        self._release_worker("loader_worker")

    def _on_series_load_error(self, error_msg: str) -> None:
        if self.loader_worker and getattr(self.loader_worker, '_is_cancelled', False):
            self._release_worker("loader_worker")
            return

        self._release_progress_dialog(accept=False)
        self._release_worker("loader_worker")
        self.lbl_info.setText(error_msg)
        self.viewer.set_slice_info(0, 0)
        self.is_loading = False

    def read_truncated_dicom(self, filepath: str):
        ds_meta = safe_dcmread(filepath, stop_before_pixels=True)
        transfer_syntax = ds_meta.file_meta.TransferSyntaxUID
        
        with open(filepath, "rb") as f:
            file_bytes = bytearray(f.read())
            
        is_compressed = transfer_syntax.startswith("1.2.840.10008.1.2.4.") or "rle" in getattr(ds_meta.file_meta, "TransferSyntaxUID_name", "").lower()
        
        if is_compressed:
            has_eoi = file_bytes.endswith(b"\xff\xd9") or b"\xff\xd9" in file_bytes[-20:]
            if not has_eoi:
                file_bytes.extend(b"\xff\xd9")
                
            has_delim = b"\xfe\xff\xdd\xe0" in file_bytes[-20:]
            if not has_delim:
                file_bytes.extend(b"\xfe\xff\xdd\xe0\x00\x00\x00\x00")
        else:
            rows = getattr(ds_meta, "Rows", 512)
            cols = getattr(ds_meta, "Columns", 512)
            bits = getattr(ds_meta, "BitsAllocated", 16)
            expected_pixels = rows * cols * (bits // 8)
            if len(file_bytes) < expected_pixels:
                file_bytes.extend(b"\x00" * (expected_pixels * 2))
                
        bio = io.BytesIO(file_bytes)
        ds = safe_dcmread(bio)
        
        try:
            _ = ds.pixel_array
        except Exception:
            rows = getattr(ds, "Rows", 512)
            cols = getattr(ds, "Columns", 512)
            bits = getattr(ds, "BitsAllocated", 16)
            pixel_repr = getattr(ds, "PixelRepresentation", 0)
            if bits == 16:
                dtype = np.int16 if pixel_repr == 1 else np.uint16
            else:
                dtype = np.int8 if pixel_repr == 1 else np.uint8
            arr = np.zeros((rows, cols), dtype=dtype)
            
            class TruncatedDataset(type(ds)):
                @property
                def pixel_array(self):
                    return getattr(self, "_pixel_array", None)
            
            ds._pixel_array = arr
            ds.__class__ = TruncatedDataset
            
        return ds

    def _load_slice_data(self, filepath: str, frame_idx: int):
        cache_key = (filepath, frame_idx, round(self.window_width, 1), round(self.window_center, 1))
        if cache_key in self.pixmap_cache:
            if isinstance(self.pixmap_cache, OrderedDict):
                self.pixmap_cache.move_to_end(cache_key)
            return self.pixmap_cache[cache_key]

        try:
            ds = safe_dcmread(filepath)
            if not hasattr(ds, "pixel_array") or len(ds) == 0:
                raise ValueError("Empty dataset or missing pixel array")
        except Exception:
            ds = self.read_truncated_dicom(filepath)

        ds.current_frame_idx = frame_idx
        pixmap = self.dicom_to_pixmap(ds, self.window_width, self.window_center)
        if pixmap:
            if len(self.pixmap_cache) >= 300:
                self.pixmap_cache.popitem(last=False)
            self.pixmap_cache[cache_key] = (pixmap, ds)
            return pixmap, ds
        return None, ds

    def set_postprocessing_enabled(self, enabled: bool) -> None:
        self.postprocessing_enabled = bool(enabled)
        if hasattr(self, "mode_container"):
            self.mode_container.setVisible(self.postprocessing_enabled)
        if not self.postprocessing_enabled and getattr(self, "view_mode", "original") != "original":
            self.set_view_mode("original")

    def set_render_settings(
        self,
        smooth_rendering: bool,
        mpr_isotropic: bool,
        mpr_adaptive_quality: bool = True,
    ) -> None:
        """Apply smooth pixmap scaling, isotropic MPR resampling, and adaptive draft quality."""
        smooth_on = bool(smooth_rendering)
        iso_on = bool(mpr_isotropic)
        adaptive_on = bool(mpr_adaptive_quality)
        for widget in (getattr(self, "viewer", None), getattr(self, "viewer_derived", None)):
            if widget is not None and hasattr(widget, "set_smooth_rendering"):
                widget.set_smooth_rendering(smooth_on)
        for mpr_panel in (getattr(self, "mpr_container", None), getattr(self, "mpr_container_derived", None)):
            if mpr_panel is not None:
                if hasattr(mpr_panel, "set_smooth_rendering"):
                    mpr_panel.set_smooth_rendering(smooth_on)
                if hasattr(mpr_panel, "set_isotropic_sampling"):
                    mpr_panel.set_isotropic_sampling(iso_on)
                if hasattr(mpr_panel, "set_adaptive_quality"):
                    mpr_panel.set_adaptive_quality(adaptive_on)

    def set_view_mode(self, mode: str) -> None:
        if mode in ("side_by_side", "processed") and not self.has_derived:
            res = self.prompt_postprocess_dialog()
            if not res:
                if hasattr(self, "btn_mode_orig"):
                    self.btn_mode_orig.setChecked(self.view_mode == "original")
                    self.btn_mode_side.setChecked(self.view_mode == "side_by_side")
                    self.btn_mode_proc.setChecked(self.view_mode == "processed")
                return
            chosen_algo, params = res
            self.start_postprocessing(chosen_algo, target_view_mode=mode, params=params)
            return

        self.view_mode = mode
        if hasattr(self, "btn_mode_orig"):
            self.btn_mode_orig.setChecked(mode == "original")
            self.btn_mode_side.setChecked(mode == "side_by_side")
            self.btn_mode_proc.setChecked(mode == "processed")

        if (
            mode == "side_by_side"
            and getattr(self, "mpr_active", False)
            and hasattr(self, "mpr_container")
            and self.mpr_container.vol is not None
        ):
            has_rot = (
                abs(self.mpr_container.rot_x) > 0.05
                or abs(self.mpr_container.rot_y) > 0.05
                or abs(self.mpr_container.rot_z) > 0.05
            )
            if has_rot:
                self._syncing_mpr = True
                try:
                    self.mpr_container.reset_rotation()
                finally:
                    self._syncing_mpr = False
            self._last_mpr_orig_xy = (self.mpr_container.cur_x, self.mpr_container.cur_y)

        self._update_viewports_visibility()

        if self.current_index >= 0:
            self.set_current_slice(self.current_index)

    def register_derived_series(
        self,
        files: list[str],
        series_uid: str = "",
        desc: str = "Aligned CT",
        target_mode: str = "original",
        initial_cursor: list[float] | tuple[float, float, float] | None = None,
        reset_orig_rotation: bool = False,
        align_angles: tuple[float, float, float] | list[float] | None = None,
        align_origin_mm: list[float] | tuple[float, float, float] | None = None,
    ) -> None:
        """Register a newly generated derived series and switch view mode without altering MPR state."""
        if not files:
            return
        der_tuples = [(fp[0] if isinstance(fp, tuple) else fp, 0) for fp in files]
        cleaned_desc = clean_series_desc(desc or "Aligned CT")
        if not hasattr(self, "all_derived_series") or self.all_derived_series is None:
            self.all_derived_series = {}
        uid_key = series_uid or f"aligned_{len(self.all_derived_series) + 1}"
        entry_info = {
            "files": der_tuples,
            "desc": cleaned_desc
        }
        if align_angles is not None and align_origin_mm is not None:
            entry_info["align_angles"] = tuple(float(x) for x in align_angles[:3])
            entry_info["align_origin_mm"] = [float(x) for x in align_origin_mm[:3]]
        self.all_derived_series[uid_key] = entry_info
        self.current_derived_uid = uid_key
        self.derived_files = der_tuples
        self.derived_series_desc = cleaned_desc
        self.has_derived = True

        self.mpr_vol_derived = None
        self.mpr_ipp0_derived = None
        self.mpr_spacing_derived = None
        self.mpr_spline_derived = None
        if hasattr(self, "mpr_container_derived"):
            self.mpr_container_derived.clear_volume()
        self._derived_initial_cursor = list(initial_cursor) if initial_cursor is not None else None
        self._last_mpr_der_xy = None
        self.pixmap_cache.clear()

        if target_mode not in ("original", "side_by_side", "processed"):
            target_mode = "original"

        if (
            reset_orig_rotation
            and target_mode in ("original", "side_by_side")
            and hasattr(self, "mpr_container")
            and self.mpr_container.vol is not None
        ):
            self._syncing_mpr = True
            try:
                self.mpr_container.reset_rotation()
            finally:
                self._syncing_mpr = False
            self._last_mpr_orig_xy = (self.mpr_container.cur_x, self.mpr_container.cur_y)

        self.set_view_mode(target_mode)

    def toggle_mpr(self) -> None:
        self.mpr_active = self.btn_mpr.isChecked()
        if self.mpr_active and not self._ensure_mpr_volumes():
            self.mpr_active = False
            self.btn_mpr.setChecked(False)
            self._update_viewports_visibility()
            self.update_buttons_style()
            return

        with self._suspended_window_updates() as host_win:
            self._update_viewports_visibility()
            if not self.mpr_active and self.current_index >= 0:
                self.set_current_slice(self.current_index)
            self.update_buttons_style()
            self._apply_mpr_window_maximize(self.mpr_active)
            if host_win.layout() is not None:
                host_win.layout().activate()

    def _ensure_mpr_volumes(self) -> bool:
        need_orig = (self.mpr_vol_orig is None and bool(self.sorted_files))
        need_derived = (
            self.view_mode in ("side_by_side", "processed")
            and self.mpr_vol_derived is None
            and bool(self.derived_files)
        )

        if not need_orig and not need_derived:
            return True

        from ui.loading_dialog import LoadingProgressDialog

        total_slices = (len(self.sorted_files) if need_orig else 0) + (len(self.derived_files) if need_derived else 0)
        progress_dialog = LoadingProgressDialog(
            self,
            title=tr_ui("viewer_mpr_tooltip") or "MPR",
            show_cancel=False
        )
        progress_dialog.set_custom_progress(0, 100, tr_ui("loading_dicom_files", 0, total_slices))

        worker = MprVolumeLoaderWorker(
            files_orig=self.sorted_files if need_orig else [],
            files_derived=self.derived_files if need_derived else [],
            need_orig=need_orig,
            need_derived=need_derived,
            structures=getattr(self.viewer, "structures", None),
            enabled_structures=getattr(self.viewer, "enabled_structures", None),
            show_structures=bool(getattr(self.viewer, "show_structures_globally", True)),
            parent=self
        )

        def on_prog(cur: int, tot: int, text: str) -> None:
            progress_dialog.set_custom_progress(cur, tot, text)

        def on_fin(res_orig, res_der) -> None:
            default_zoom = self._get_default_zoom()
            if res_orig is not None:
                self.mpr_vol_orig, self.mpr_ipp0_orig, self.mpr_spacing_orig = res_orig
                self.mpr_spline_orig = getattr(worker, "spline_orig", None)
                self.mpr_container.set_volume_data(
                    self.mpr_vol_orig,
                    self.mpr_ipp0_orig,
                    self.mpr_spacing_orig,
                    self.window_width,
                    self.window_center,
                    initial_z=max(0, self.current_index),
                    slice_files=self.sorted_files,
                    initial_zoom=default_zoom,
                    spline_coeffs=self.mpr_spline_orig
                )
                if getattr(worker, "structure_cache", None) is not None:
                    self.mpr_container.set_structures(
                        getattr(self.viewer, "structures", {}) or {},
                        getattr(self.viewer, "enabled_structures", set()) or set(),
                        bool(getattr(self.viewer, "show_structures_globally", True)),
                        shared_cache=worker.structure_cache,
                    )
                self._last_mpr_orig_xy = (self.mpr_container.cur_x, self.mpr_container.cur_y)
            if res_der is not None:
                self.mpr_vol_derived, self.mpr_ipp0_derived, self.mpr_spacing_derived = res_der
                self.mpr_spline_derived = getattr(worker, "spline_derived", None)
                has_orig_mpr = (self.mpr_vol_orig is not None and self.mpr_container.vol is not None)
                der_init_z = self.mpr_container.cur_z if has_orig_mpr else max(0, self.current_index)
                der_init_zoom = self.mpr_container.zoom_factor if has_orig_mpr else default_zoom

                der_init_cursor = None
                if self._derived_initial_cursor is not None and len(self._derived_initial_cursor) >= 3:
                    der_init_cursor = list(self._derived_initial_cursor)
                    if has_orig_mpr and int(round(der_init_cursor[2])) != der_init_z:
                        der_init_cursor[2] = float(der_init_z)
                else:
                    if self._is_derived_aligned_series():
                        det = detect_applicator_orientation(self.mpr_vol_derived, self.mpr_spacing_derived)
                        if det and "float_cur" in det:
                            der_init_cursor = list(det["float_cur"])
                            if has_orig_mpr:
                                der_init_cursor[2] = float(der_init_z)

                self.mpr_container_derived.set_volume_data(
                    self.mpr_vol_derived,
                    self.mpr_ipp0_derived,
                    self.mpr_spacing_derived,
                    self.window_width,
                    self.window_center,
                    initial_z=der_init_z,
                    slice_files=self.derived_files,
                    initial_zoom=der_init_zoom,
                    spline_coeffs=self.mpr_spline_derived,
                    initial_cursor=der_init_cursor
                )
                self._last_mpr_der_xy = (self.mpr_container_derived.cur_x, self.mpr_container_derived.cur_y)
            progress_dialog.accept()

        def on_err(err_msg: str) -> None:
            log_error(f"Failed to build MPR volumes: {err_msg}")
            progress_dialog.reject()

        worker.progress_signal.connect(on_prog)
        worker.finished_signal.connect(on_fin)
        worker.error_signal.connect(on_err)
        worker.start()

        progress_dialog.exec()
        worker.wait()
        try:
            progress_dialog.hide()
        except Exception:
            pass
        self._dispose_qt_child(worker)
        self._dispose_qt_child(progress_dialog)
        QCoreApplication.processEvents()

        if need_orig and self.mpr_vol_orig is None:
            return False
        return True

    def _update_viewports_visibility(self) -> None:
        if getattr(self, "mpr_active", False):
            ok = self._ensure_mpr_volumes()
            if not ok:
                self.mpr_active = False
                self.btn_mpr.setChecked(False)
                self.update_buttons_style()
                self._update_viewports_visibility()
                return

            self.viewer.hide()
            self.viewer_derived.hide()
            if hasattr(self, "lbl_slider_info"):
                self.lbl_slider_info.hide()
            if hasattr(self, "slider"):
                self.slider.hide()
            self._sync_mpr_tool_states()
            if self.view_mode == "side_by_side":
                self.mpr_container.show()
                self.mpr_container_derived.show()
            elif self.view_mode == "processed" and self.has_derived:
                self.mpr_container.hide()
                self.mpr_container_derived.show()
            else:
                self.mpr_container.show()
                self.mpr_container_derived.hide()
        else:
            if hasattr(self, "mpr_container"):
                self.mpr_container.hide()
            if hasattr(self, "mpr_container_derived"):
                self.mpr_container_derived.hide()
            if hasattr(self, "slider"):
                self.slider.show()
            if getattr(self.viewer, "bev_active", False):
                self._update_bev_slider_label()

            if self.view_mode == "side_by_side":
                self.viewer.show()
                self.viewer_derived.show()
                self.viewer_derived.set_osd_visible(self.viewer.osd_visible)
                self.viewer_derived.set_zoom_pan(self.viewer.zoom_factor, self.viewer.pan_offset)
            else:
                self.viewer.show()
                self.viewer_derived.hide()

    def _on_mpr_orig_cursor_changed(self, x: int, y: int, z: int) -> None:
        if getattr(self, "_syncing_mpr", False):
            return
        self._syncing_mpr = True
        try:
            z_only_scroll = (self._last_mpr_orig_xy is not None and (x, y) == self._last_mpr_orig_xy)
            self._last_mpr_orig_xy = (x, y)
            if hasattr(self, "mpr_container_derived") and (self.mpr_container_derived.isVisible() or not self.mpr_container_derived.isHidden()):
                is_draft = bool(getattr(self.mpr_container, "_interactive_draft", False))
                if hasattr(self.mpr_container_derived, "set_axis_mm_3d"):
                    self.mpr_container_derived.set_axis_mm_3d(*self.mpr_container.get_axis_mm_3d())
                if z_only_scroll:
                    self.mpr_container_derived.scroll_axial_to(z, draft=is_draft)
                else:
                    float_cur = getattr(self.mpr_container, "_float_cur", None)
                    self.mpr_container_derived.set_cursor(x, y, z, float_cur=float_cur, draft=is_draft)
                    self._last_mpr_der_xy = (x, y)
            if self.current_index != z:
                self.current_index = z
                self.slider.blockSignals(True)
                self.slider.setValue(z)
                self.slider.blockSignals(False)
        finally:
            self._syncing_mpr = False

    def _on_mpr_der_cursor_changed(self, x: int, y: int, z: int) -> None:
        if getattr(self, "_syncing_mpr", False):
            return
        self._syncing_mpr = True
        try:
            z_only_scroll = (self._last_mpr_der_xy is not None and (x, y) == self._last_mpr_der_xy)
            self._last_mpr_der_xy = (x, y)
            if hasattr(self, "mpr_container") and (self.mpr_container.isVisible() or not self.mpr_container.isHidden()):
                is_draft = bool(getattr(self.mpr_container_derived, "_interactive_draft", False))
                if hasattr(self.mpr_container, "set_axis_mm_3d"):
                    self.mpr_container.set_axis_mm_3d(*self.mpr_container_derived.get_axis_mm_3d())
                if z_only_scroll:
                    self.mpr_container.scroll_axial_to(z, draft=is_draft)
                else:
                    float_cur = getattr(self.mpr_container_derived, "_float_cur", None)
                    self.mpr_container.set_cursor(x, y, z, float_cur=float_cur, draft=is_draft)
                    self._last_mpr_orig_xy = (x, y)
            if self.current_index != z:
                self.current_index = z
                self.slider.blockSignals(True)
                self.slider.setValue(z)
                self.slider.blockSignals(False)
        finally:
            self._syncing_mpr = False

    def _on_mpr_nav_refined(self, from_orig: bool) -> None:
        if getattr(self, "_syncing_mpr", False):
            return
        target = getattr(self, "mpr_container_derived" if from_orig else "mpr_container", None)
        if target is not None and (target.isVisible() or not target.isHidden()) and hasattr(target, "refine_draft_views"):
            target.refine_draft_views()

    def _on_mpr_orig_zoom_changed(self, zoom: float) -> None:
        if getattr(self, "_syncing_mpr_zoom", False):
            return
        self._syncing_mpr_zoom = True
        try:
            if hasattr(self, "mpr_container_derived") and (self.mpr_container_derived.isVisible() or not self.mpr_container_derived.isHidden()):
                self.mpr_container_derived.set_zoom(zoom)
        finally:
            self._syncing_mpr_zoom = False

    def _on_mpr_der_zoom_changed(self, zoom: float) -> None:
        if getattr(self, "_syncing_mpr_zoom", False):
            return
        self._syncing_mpr_zoom = True
        try:
            if hasattr(self, "mpr_container") and (self.mpr_container.isVisible() or not self.mpr_container.isHidden()):
                self.mpr_container.set_zoom(zoom)
        finally:
            self._syncing_mpr_zoom = False

    def _on_mpr_orig_pan_changed(self, pan: QPointF) -> None:
        if getattr(self, "_syncing_mpr_pan", False):
            return
        self._syncing_mpr_pan = True
        try:
            if hasattr(self, "mpr_container_derived") and (self.mpr_container_derived.isVisible() or not self.mpr_container_derived.isHidden()):
                self.mpr_container_derived.set_pan(pan)
        finally:
            self._syncing_mpr_pan = False

    def _on_mpr_der_pan_changed(self, pan: QPointF) -> None:
        if getattr(self, "_syncing_mpr_pan", False):
            return
        self._syncing_mpr_pan = True
        try:
            if hasattr(self, "mpr_container") and (self.mpr_container.isVisible() or not self.mpr_container.isHidden()):
                self.mpr_container.set_pan(pan)
        finally:
            self._syncing_mpr_pan = False

    def _is_derived_aligned_series(self) -> bool:
        return (
            "aligned" in (self.derived_series_desc or "").lower()
            or (
                bool(self.derived_files)
                and "ALIGNED_" in os.path.basename(self.derived_files[0][0]).upper()
            )
        )

    def _on_mpr_alignment_applied(self, from_orig: bool, res: dict) -> None:
        if getattr(self, "_syncing_mpr", False) or getattr(self, "_syncing_mpr_rot", False):
            return
        src = self.mpr_container if from_orig else self.mpr_container_derived
        other = self.mpr_container_derived if from_orig else self.mpr_container
        self._syncing_mpr = True
        self._syncing_mpr_rot = True
        try:
            if from_orig:
                self._last_mpr_orig_xy = (src.cur_x, src.cur_y)
            else:
                self._last_mpr_der_xy = (src.cur_x, src.cur_y)

            if other is not None and (other.isVisible() or not other.isHidden()) and other.vol is not None:
                if self._is_derived_aligned_series():
                    other.auto_align_applicator(emit_signal=False, silent=True)
                else:
                    other.apply_alignment(res, emit_signal=False)
                if from_orig:
                    self._last_mpr_der_xy = (other.cur_x, other.cur_y)
                else:
                    self._last_mpr_orig_xy = (other.cur_x, other.cur_y)

            z = int(src.cur_z)
            if self.current_index != z:
                self.current_index = z
                self.slider.blockSignals(True)
                self.slider.setValue(z)
                self.slider.blockSignals(False)
        finally:
            self._syncing_mpr = False
            self._syncing_mpr_rot = False

    def _on_mpr_orig_plane_rotated(self, plane_type: str, angle: float) -> None:
        if getattr(self, "_syncing_mpr_rot", False):
            return
        self._syncing_mpr_rot = True
        try:
            if hasattr(self, "mpr_container_derived") and (self.mpr_container_derived.isVisible() or not self.mpr_container_derived.isHidden()):
                is_draft = bool(getattr(self.mpr_container, "_interactive_draft", False))
                self.mpr_container_derived.set_plane_rotation(plane_type, angle, draft=is_draft)
        finally:
            self._syncing_mpr_rot = False

    def _on_mpr_der_plane_rotated(self, plane_type: str, angle: float) -> None:
        if getattr(self, "_syncing_mpr_rot", False):
            return
        self._syncing_mpr_rot = True
        try:
            if hasattr(self, "mpr_container") and (self.mpr_container.isVisible() or not self.mpr_container.isHidden()):
                is_draft = bool(getattr(self.mpr_container_derived, "_interactive_draft", False))
                self.mpr_container.set_plane_rotation(plane_type, angle, draft=is_draft)
        finally:
            self._syncing_mpr_rot = False

    def _on_mpr_orig_plane_pan_changed(self, plane_type: str, pan: QPointF) -> None:
        if getattr(self, "_syncing_mpr_pan", False):
            return
        self._syncing_mpr_pan = True
        try:
            if hasattr(self, "mpr_container_derived") and (self.mpr_container_derived.isVisible() or not self.mpr_container_derived.isHidden()):
                self.mpr_container_derived.set_plane_pan(plane_type, pan)
        finally:
            self._syncing_mpr_pan = False

    def _on_mpr_der_plane_pan_changed(self, plane_type: str, pan: QPointF) -> None:
        if getattr(self, "_syncing_mpr_pan", False):
            return
        self._syncing_mpr_pan = True
        try:
            if hasattr(self, "mpr_container") and (self.mpr_container.isVisible() or not self.mpr_container.isHidden()):
                self.mpr_container.set_plane_pan(plane_type, pan)
        finally:
            self._syncing_mpr_pan = False

    def _on_mpr_orig_plane_maximized(self, plane_type: str) -> None:
        if getattr(self, "_syncing_mpr_max", False):
            return
        self._syncing_mpr_max = True
        try:
            if hasattr(self, "mpr_container_derived") and (self.mpr_container_derived.isVisible() or not self.mpr_container_derived.isHidden()):
                self.mpr_container_derived._set_maximized_plane(plane_type or None)
        finally:
            self._syncing_mpr_max = False

    def _on_mpr_der_plane_maximized(self, plane_type: str) -> None:
        if getattr(self, "_syncing_mpr_max", False):
            return
        self._syncing_mpr_max = True
        try:
            if hasattr(self, "mpr_container") and (self.mpr_container.isVisible() or not self.mpr_container.isHidden()):
                self.mpr_container._set_maximized_plane(plane_type or None)
        finally:
            self._syncing_mpr_max = False

    def _on_viewer_zoom_pan(self, zoom: float, pan: QPointF) -> None:
        if self._is_syncing_zoom_pan:
            return
        if self.view_mode == "side_by_side" and hasattr(self, "viewer_derived"):
            self._is_syncing_zoom_pan = True
            try:
                self.viewer_derived.set_zoom_pan(zoom, pan)
            finally:
                self._is_syncing_zoom_pan = False

    def _on_derived_zoom_pan(self, zoom: float, pan: QPointF) -> None:
        if self._is_syncing_zoom_pan:
            return
        if self.view_mode == "side_by_side" and hasattr(self, "viewer"):
            self._is_syncing_zoom_pan = True
            try:
                self.viewer.set_zoom_pan(zoom, pan)
            finally:
                self._is_syncing_zoom_pan = False

    def show_postprocess_menu(self, pos: QPoint = None) -> None:
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1E1E22;
                border: 1px solid #323236;
                color: #FFFFFF;
                font-size: 12px;
                padding: 4px;
                border-radius: 6px;
            }
            QMenu::item {
                padding: 6px 20px 6px 10px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #1D64F2;
                color: #FFFFFF;
            }
        """)

        if getattr(self, "all_derived_series", None):
            for uid, s_info in self.all_derived_series.items():
                desc = clean_series_desc(s_info.get("desc") or "Derived CT")
                is_active = (uid == getattr(self, "current_derived_uid", ""))
                title = f"✓  {desc}" if is_active else f"    {desc}"
                act_series = menu.addAction(title)
                act_series.triggered.connect(lambda checked=False, u=uid: self.select_derived_series(u))

            menu.addSeparator()

        act_new = menu.addAction(tr_ui("viewer_new_postprocessing"))
        act_new.triggered.connect(self._on_request_new_postprocessing)

        target_btn = self.btn_mode_proc if hasattr(self, "btn_mode_proc") else self
        if pos is not None and isinstance(pos, QPoint):
            sender_btn = self.sender() if isinstance(self.sender(), QWidget) else target_btn
            global_pos = sender_btn.mapToGlobal(pos)
        else:
            global_pos = target_btn.mapToGlobal(QPoint(0, target_btn.height()))
        menu.exec(global_pos)

    def select_derived_series(self, uid: str) -> None:
        if not getattr(self, "all_derived_series", None) or uid not in self.all_derived_series:
            return
        self.current_derived_uid = uid
        self.derived_files = self.all_derived_series[uid]["files"]
        self.derived_series_desc = clean_series_desc(self.all_derived_series[uid]["desc"])
        self.has_derived = bool(self.derived_files)
        self.mpr_vol_derived = None
        self.mpr_ipp0_derived = None
        self.mpr_spacing_derived = None
        self.mpr_spline_derived = None
        if hasattr(self, "mpr_container_derived"):
            self.mpr_container_derived.clear_volume()
        self._derived_initial_cursor = None
        self._last_mpr_der_xy = None
        self.pixmap_cache.clear()
        if getattr(self, "mpr_active", False):
            self._update_viewports_visibility()
        if self.view_mode in ("side_by_side", "processed") and self.current_index >= 0:
            self.set_current_slice(self.current_index)

    def _on_request_new_postprocessing(self) -> None:
        res = self.prompt_postprocess_dialog()
        if res:
            chosen_algo, params = res
            mode = self.view_mode if self.view_mode in ("side_by_side", "processed") else "processed"
            self.start_postprocessing(chosen_algo, target_view_mode=mode, params=params)

    def _build_postprocess_dialog(self) -> tuple[QDialog, dict]:
        dlg = QDialog(self)
        dlg.setWindowTitle(tr_ui("viewer_postprocessing_title"))
        dlg.setFixedWidth(520)
        apply_dark_title_bar(dlg)
        dlg.setStyleSheet("""
            QDialog {
                background-color: #121215;
                color: #FFFFFF;
                border: 1px solid #27272A;
                border-radius: 8px;
            }
            QLabel {
                color: #F4F4F5;
            }
            QFrame.ppCard {
                background-color: #1A1A1F;
                border: 1px solid #2E2E36;
                border-radius: 8px;
            }
            QFrame.ppCard:hover {
                border-color: #464652;
            }
            QFrame.ppCard[active="true"] {
                background-color: #172338;
                border: 1px solid #2563EB;
            }
            QCheckBox {
                color: #F4F4F5;
                font-size: 13px;
                font-weight: 600;
                spacing: 8px;
                background: transparent;
            }
            QCheckBox:disabled {
                color: #52525B;
            }
            QCheckBox::indicator {
                width: 17px;
                height: 17px;
                border-radius: 4px;
                border: 1px solid #6B7280;
                background-color: #121215;
            }
            QCheckBox::indicator:checked {
                background-color: #1D64F2;
                border-color: #3B82F6;
            }
            QCheckBox::indicator:disabled {
                border-color: #333338;
                background-color: #18181B;
            }
            QComboBox#cb_pp_st_algo {
                background-color: #27282c;
                color: #F4F4F5;
                border: 1px solid #4A4D57;
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 11px;
                font-weight: 600;
                min-height: 20px;
            }
            QComboBox#cb_pp_st_algo:hover:enabled {
                background-color: #323338;
                border-color: #606470;
            }
            QComboBox#cb_pp_st_algo:focus:enabled, QComboBox#cb_pp_st_algo:on {
                border: 1px solid #3878c0;
            }
            QComboBox#cb_pp_st_algo:disabled {
                background-color: #222327;
                color: #70747c;
                border-color: #34363c;
            }
            QComboBox#cb_pp_st_algo QAbstractItemView {
                background-color: #1A1A1F;
                color: #F4F4F5;
                border: 1px solid #3B3E48;
                border-radius: 4px;
                padding: 3px;
                selection-background-color: #2562a6;
                selection-color: #FFFFFF;
                outline: 0;
            }
            QPushButton#btn_pp_mar_adv {
                background: transparent;
                border: none;
                color: #8E8E98;
                font-size: 11px;
                font-weight: 500;
                text-align: left;
                padding: 2px 0px;
            }
            QPushButton#btn_pp_mar_adv:hover:enabled {
                color: #93C5FD;
            }
            QPushButton#btn_pp_mar_adv:disabled {
                color: #52525B;
            }
            QWidget#mar_opts_container {
                border: none;
                background: transparent;
            }
            QCheckBox#cb_pp_save_disk {
                font-size: 12px;
                font-weight: 500;
                color: #D4D4D8;
            }
        """)

        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(10)

        header_lbl = QLabel(tr_ui("viewer_postprocess_prompt"), dlg)
        header_lbl.setStyleSheet("font-size: 12px; color: #9CA3AF; margin-bottom: 2px;")
        header_lbl.setWordWrap(True)
        layout.addWidget(header_lbl)

        def _make_card(obj_name: str, title: str, hint: str, right_widget: QWidget | None = None):
            card = QFrame(dlg)
            card.setObjectName(obj_name)
            card.setProperty("class", "ppCard")
            card.setProperty("active", False)
            c_layout = QVBoxLayout(card)
            c_layout.setContentsMargins(12, 10, 12, 10)
            c_layout.setSpacing(3)

            top_row = QHBoxLayout()
            top_row.setContentsMargins(0, 0, 0, 0)
            top_row.setSpacing(8)
            cb = QCheckBox(title, card)
            cb.setChecked(False)
            top_row.addWidget(cb, stretch=1)
            if right_widget is not None:
                top_row.addWidget(right_widget)
            c_layout.addLayout(top_row)

            hint_lbl = QLabel(hint, card)
            hint_lbl.setStyleSheet("color: #8E8E93; font-size: 11px; margin-left: 25px; border: none; background: transparent;")
            hint_lbl.setWordWrap(True)
            c_layout.addWidget(hint_lbl)

            def _sync_active(checked: bool) -> None:
                card.setProperty("active", bool(checked))
                card.style().unpolish(card)
                card.style().polish(card)

            cb.toggled.connect(_sync_active)

            def _on_card_press(ev) -> None:
                if ev.button() == Qt.MouseButton.LeftButton:
                    cb.toggle()
                    ev.accept()
                    return
                QFrame.mousePressEvent(card, ev)

            card.mousePressEvent = _on_card_press
            card.setCursor(Qt.CursorShape.PointingHandCursor)
            return card, c_layout, cb

        # Card 1: Applicator Alignment (Aligned)
        card_align, _, cb_align = _make_card(
            "card_align",
            tr_ui("viewer_algo_align_title"),
            tr_ui("viewer_algo_align_hint"),
        )
        cb_align.setObjectName("cb_pp_align")
        layout.addWidget(card_align)

        # Card 2: MAR v9 + collapsible advanced options
        card_mar, card_mar_layout, cb_mar = _make_card(
            "card_mar",
            tr_ui("viewer_algo_mar_title"),
            tr_ui("viewer_algo_mar_hint"),
        )
        cb_mar.setObjectName("cb_pp_mar")

        adv_row = QHBoxLayout()
        adv_row.setContentsMargins(25, 2, 0, 0)
        btn_adv_mar = QPushButton(f"▸ {tr_ui('viewer_algo_mar_adv_toggle')}", card_mar)
        btn_adv_mar.setObjectName("btn_pp_mar_adv")
        btn_adv_mar.setCheckable(True)
        btn_adv_mar.setChecked(False)
        btn_adv_mar.setCursor(Qt.CursorShape.PointingHandCursor)
        adv_row.addWidget(btn_adv_mar)
        adv_row.addStretch()
        card_mar_layout.addLayout(adv_row)

        mar_opts_container = QWidget(card_mar)
        mar_opts_container.setObjectName("mar_opts_container")
        mar_opts_layout = QVBoxLayout(mar_opts_container)
        mar_opts_layout.setContentsMargins(25, 2, 0, 0)
        mar_opts_layout.setSpacing(4)

        sub_cb_style = "font-size: 11px; font-weight: normal; color: #D1D5DB;"
        cb_mar_polar = QCheckBox(tr_ui("viewer_algo_mar_polar"), mar_opts_container)
        cb_mar_polar.setChecked(True)
        cb_mar_polar.setStyleSheet(sub_cb_style)

        cb_mar_limit_r = QCheckBox(tr_ui("viewer_algo_mar_limit_r"), mar_opts_container)
        cb_mar_limit_r.setChecked(True)
        cb_mar_limit_r.setStyleSheet("font-size: 11px; font-weight: normal; color: #9CA3AF; margin-left: 16px;")

        cb_mar_protect_fat = QCheckBox(tr_ui("viewer_algo_mar_protect_fat"), mar_opts_container)
        cb_mar_protect_fat.setChecked(True)
        cb_mar_protect_fat.setStyleSheet("font-size: 11px; font-weight: normal; color: #9CA3AF; margin-left: 16px;")

        cb_mar_starv = QCheckBox(tr_ui("viewer_algo_mar_starvation"), mar_opts_container)
        cb_mar_starv.setChecked(True)
        cb_mar_starv.setStyleSheet(sub_cb_style)

        cb_mar_edge = QCheckBox(tr_ui("viewer_algo_mar_edge"), mar_opts_container)
        cb_mar_edge.setChecked(True)
        cb_mar_edge.setStyleSheet(sub_cb_style)

        for w_sub in (cb_mar_polar, cb_mar_limit_r, cb_mar_protect_fat, cb_mar_starv, cb_mar_edge):
            mar_opts_layout.addWidget(w_sub)

        mar_opts_container.setVisible(False)
        mar_opts_container.setEnabled(False)
        btn_adv_mar.setEnabled(False)

        def _toggle_mar_adv(expanded: bool) -> None:
            arrow = "▾" if expanded else "▸"
            btn_adv_mar.setText(f"{arrow} {tr_ui('viewer_algo_mar_adv_toggle')}")
            mar_opts_container.setVisible(expanded)
            dlg.adjustSize()

        def _on_mar_toggled(on: bool) -> None:
            btn_adv_mar.setEnabled(on)
            mar_opts_container.setEnabled(on)
            if not on and btn_adv_mar.isChecked():
                btn_adv_mar.setChecked(False)

        btn_adv_mar.toggled.connect(_toggle_mar_adv)
        cb_mar.toggled.connect(_on_mar_toggled)
        cb_mar_polar.toggled.connect(lambda on: (cb_mar_limit_r.setEnabled(on), cb_mar_protect_fat.setEnabled(on)))

        card_mar_layout.addWidget(mar_opts_container)
        layout.addWidget(card_mar)

        # Card 3: Soft Tissue Contrast + algorithm selector dropdown
        cb_st_algo = QComboBox(dlg)
        cb_st_algo.setObjectName("cb_pp_st_algo")
        cb_st_algo.setFixedWidth(215)
        cb_st_algo.setCursor(Qt.CursorShape.PointingHandCursor)

        st_options = (
            ("normal", "viewer_algo_st_opt_normal", "viewer_algo_st_tip_normal"),
            ("hard", "viewer_algo_st_opt_hard", "viewer_algo_st_tip_hard"),
            ("clamped_v2", "viewer_algo_st_opt_clamped_v2", "viewer_algo_st_tip_clamped_v2"),
            ("musica_normal", "viewer_algo_st_opt_musica_normal", "viewer_algo_st_tip_musica_normal"),
            ("musica_hard", "viewer_algo_st_opt_musica_hard", "viewer_algo_st_tip_musica_hard"),
            ("patch_nlm", "viewer_algo_st_opt_patch_nlm", "viewer_algo_st_tip_patch_nlm"),
        )
        for idx_opt, (mode_key, label_key, tip_key) in enumerate(st_options):
            cb_st_algo.addItem(tr_ui(label_key), mode_key)
            cb_st_algo.setItemData(idx_opt, tr_ui(tip_key), Qt.ItemDataRole.ToolTipRole)
        default_st_idx = cb_st_algo.findData("hard")
        if default_st_idx >= 0:
            cb_st_algo.setCurrentIndex(default_st_idx)
        cb_st_algo.setEnabled(False)

        card_st, _, cb_st = _make_card(
            "card_st",
            tr_ui("viewer_algo_st_title"),
            tr_ui("viewer_algo_st_hint"),
            right_widget=cb_st_algo,
        )
        cb_st.setObjectName("cb_pp_st")
        cb_st.toggled.connect(cb_st_algo.setEnabled)
        layout.addWidget(card_st)

        # Compact Save-to-disk toggle
        save_disk_layout = QVBoxLayout()
        save_disk_layout.setContentsMargins(2, 4, 2, 0)
        save_disk_layout.setSpacing(2)

        cb_save_disk = QCheckBox(tr_ui("viewer_algo_save_disk"), dlg)
        cb_save_disk.setObjectName("cb_pp_save_disk")
        cb_save_disk.setChecked(False)
        cb_save_disk.setToolTip(tr_ui("viewer_algo_save_disk_hint"))

        hint_save_disk = QLabel(tr_ui("viewer_algo_save_disk_hint"), dlg)
        hint_save_disk.setStyleSheet("color: #71717A; font-size: 11px; margin-left: 25px;")
        hint_save_disk.setWordWrap(True)

        save_disk_layout.addWidget(cb_save_disk)
        save_disk_layout.addWidget(hint_save_disk)
        layout.addLayout(save_disk_layout)

        # Bottom action buttons
        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 6, 0, 0)
        btn_layout.setSpacing(8)
        btn_layout.addStretch()

        btn_cancel = QPushButton(tr_ui("btn_cancel"), dlg)
        btn_cancel.setObjectName("btn_pp_cancel")
        btn_cancel.setStyleSheet(
            button_qss("neutral", padding="7px 16px", font_size=12, font_weight="600")
        )
        btn_cancel.clicked.connect(dlg.reject)

        btn_run = QPushButton(tr_ui("viewer_postprocess_run_btn"), dlg)
        btn_run.setObjectName("btn_pp_run")
        btn_run.setStyleSheet(
            button_qss("primary", padding="7px 16px", font_size=12, font_weight="600")
        )

        def update_run_btn_state() -> None:
            is_valid = cb_align.isChecked() or cb_mar.isChecked() or cb_st.isChecked()
            btn_run.setEnabled(is_valid)

        btn_run.clicked.connect(dlg.accept)
        cb_align.toggled.connect(lambda: update_run_btn_state())
        cb_mar.toggled.connect(lambda: update_run_btn_state())
        cb_st.toggled.connect(lambda: update_run_btn_state())
        update_run_btn_state()

        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(btn_run)
        layout.addLayout(btn_layout)

        controls = {
            "cb_align": cb_align,
            "cb_mar": cb_mar,
            "cb_st": cb_st,
            "btn_adv_mar": btn_adv_mar,
            "mar_opts_container": mar_opts_container,
            "cb_mar_polar": cb_mar_polar,
            "cb_mar_limit_r": cb_mar_limit_r,
            "cb_mar_protect_fat": cb_mar_protect_fat,
            "cb_mar_starv": cb_mar_starv,
            "cb_mar_edge": cb_mar_edge,
            "cb_st_algo": cb_st_algo,
            "cb_save_disk": cb_save_disk,
            "btn_run": btn_run,
            "btn_cancel": btn_cancel,
        }
        return dlg, controls

    def _extract_postprocess_choice(self, controls: dict) -> tuple[str, dict] | None:
        align_selected = controls["cb_align"].isChecked()
        mar_selected = controls["cb_mar"].isChecked()
        st_selected = controls["cb_st"].isChecked()
        if not (align_selected or mar_selected or st_selected):
            return None

        st_mode = str(controls["cb_st_algo"].currentData() or "hard")
        params = {
            "align_to_applicator": align_selected,
            "mar_enable_polar": controls["cb_mar_polar"].isChecked(),
            "mar_polar_limit_radius": controls["cb_mar_limit_r"].isChecked(),
            "mar_protect_fat": controls["cb_mar_protect_fat"].isChecked(),
            "mar_enable_starvation_fill": controls["cb_mar_starv"].isChecked(),
            "mar_enable_micro_edge": controls["cb_mar_edge"].isChecked(),
            "st_mode": st_mode,
            "save_to_disk": controls["cb_save_disk"].isChecked(),
        }
        if st_selected:
            algo = resolve_soft_tissue_algorithm(st_mode, use_mar=mar_selected)
        elif mar_selected:
            algo = ALGORITHM_MAR_V9
        else:
            algo = ALGORITHM_ALIGNED
        return algo, params

    def prompt_postprocess_dialog(self) -> tuple[str, dict] | None:
        dlg, controls = self._build_postprocess_dialog()
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return self._extract_postprocess_choice(controls)
        return None

    def start_postprocessing(self, algo_type: str, target_view_mode: str = "processed", params: dict | None = None) -> None:
        if not self.sorted_files:
            return

        slice_paths = [f for f, frame in self.sorted_files]
        study_dir = os.path.dirname(slice_paths[0])
        save_to_disk = bool(params.get("save_to_disk", False)) if params else False
        if save_to_disk:
            effective_output_dir = study_dir
        else:
            from uuid import uuid4
            temp_dir = os.path.join(get_temp_dir(), f"dwd_derived_{uuid4().hex[:8]}")
            os.makedirs(temp_dir, exist_ok=True)
            self._temp_derived_dirs.append(temp_dir)
            effective_output_dir = temp_dir

        from ui.loading_dialog import LoadingProgressDialog
        self.progress_dialog = LoadingProgressDialog(
            self,
            title=tr_ui("viewer_postprocessing_title"),
            show_cancel=True,
            on_cancel=self._on_cancel_postprocess
        )
        self.progress_dialog.set_custom_progress(0, len(slice_paths), f"{tr_ui('viewer_postprocessing_running')} 0 / {len(slice_paths)}")

        self.postprocess_runner = PostprocessingRunner(
            slice_paths=slice_paths,
            algo_type=algo_type,
            output_dir=effective_output_dir,
            params=params
        )
        self.postprocess_runner.progress_signal.connect(self._on_postprocess_progress)
        self.postprocess_runner.finished_signal.connect(lambda res: self._on_postprocess_finished(res, target_view_mode))
        self.postprocess_runner.error_signal.connect(self._on_postprocess_error)
        self.postprocess_runner.start()

        self.progress_dialog.exec()

    def _on_cancel_postprocess(self) -> None:
        self._release_worker("postprocess_runner", cancel=True)
        self._release_progress_dialog(accept=False)

    def _on_postprocess_progress(self, current: int, total: int, text: str) -> None:
        if self.progress_dialog:
            self.progress_dialog.set_custom_progress(current, total, f"{tr_ui('viewer_postprocessing_running')} {text}")

    def _on_postprocess_finished(self, result: dict, target_view_mode: str) -> None:
        self._release_progress_dialog(accept=True)
        self._release_worker("postprocess_runner")

        success_count = result.get("success", 0)
        errors = result.get("errors", [])
        if success_count == 0 and errors:
            first_err = errors[0][1] if len(errors[0]) > 1 else str(errors[0])
            log_error(f"[Postprocessing] Failed to generate series: {first_err}")
            dlg = QMessageBox(self)
            dlg.setIcon(QMessageBox.Icon.Warning)
            dlg.setWindowTitle(tr_ui("viewer_postprocessing_error"))
            dlg.setText(f"{tr_ui('viewer_postprocessing_error')}:\n{first_err}")
            apply_dark_title_bar(dlg)
            dlg.exec()
            return

        out_files = result.get("files")
        new_uid = result.get("series_uid") or ""
        series_desc = result.get("series_desc") or "Derived CT"
        if out_files and self.sorted_files and hasattr(self, "register_derived_series"):
            is_aligned = bool(result.get("aligned", False))
            self.register_derived_series(
                files=out_files,
                series_uid=new_uid,
                desc=series_desc,
                target_mode=target_view_mode,
                initial_cursor=result.get("initial_cursor"),
                reset_orig_rotation=(is_aligned and target_view_mode in ("original", "side_by_side")),
                align_angles=result.get("align_angles"),
                align_origin_mm=result.get("align_origin_mm"),
            )
            return

        output_dir = result.get("output_dir")
        if output_dir and os.path.exists(output_dir):
            study_dir = os.path.dirname(self.sorted_files[0][0]) if self.sorted_files else ""
            if output_dir == study_dir:
                all_files = [os.path.join(output_dir, f) for f in os.listdir(output_dir) if os.path.isfile(os.path.join(output_dir, f))]
            else:
                orig_files = [f for f, frame in self.sorted_files]
                temp_files = [os.path.join(output_dir, f) for f in os.listdir(output_dir) if os.path.isfile(os.path.join(output_dir, f))]
                all_files = orig_files + temp_files
            self._target_view_mode_after_load = target_view_mode
            self._target_derived_uid = new_uid
            self.load_series(all_files)

    def _on_postprocess_error(self, err_msg: str) -> None:
        self._release_progress_dialog(accept=False)
        self._release_worker("postprocess_runner")
        log_error(f"[Postprocessing] Error: {err_msg}")
        dlg = QMessageBox(self)
        dlg.setIcon(QMessageBox.Icon.Warning)
        dlg.setWindowTitle(tr_ui("viewer_postprocessing_error"))
        dlg.setText(f"{tr_ui('viewer_postprocessing_error')}:\n{err_msg}")
        apply_dark_title_bar(dlg)
        dlg.exec()

    def set_current_slice(self, index: int) -> None:
        if index < 0 or index >= len(self.sorted_files):
            return

        self.current_index = index
        self.slider.setValue(index)

        if getattr(self, "mpr_active", False):
            if hasattr(self, "mpr_container") and self.mpr_container.isVisible():
                self.mpr_container.scroll_axial_to(index)
            if hasattr(self, "mpr_container_derived") and self.mpr_container_derived.isVisible():
                self.mpr_container_derived.scroll_axial_to(index)

        orig_fp, orig_frame = self.sorted_files[index]

        if getattr(self, "_need_initial_window", False):
            self._need_initial_window = False
            self.default_wc = 40.0
            self.default_ww = 400.0
            try:
                ds_tmp = safe_dcmread(orig_fp, stop_before_pixels=True)
                wc = getattr(ds_tmp, "WindowCenter", None)
                ww = getattr(ds_tmp, "WindowWidth", None)
                if wc is not None and ww is not None:
                    c_val = wc[0] if hasattr(wc, "__iter__") else wc
                    w_val = ww[0] if hasattr(ww, "__iter__") else ww
                    self.default_wc = float(c_val)
                    self.default_ww = float(w_val)
            except Exception:
                pass
            preset_data = self.cb_presets.currentData()
            if preset_data == "dicom":
                self.window_center = self.default_wc
                self.window_width = self.default_ww

        try:
            if self.view_mode == "side_by_side":
                orig_pixmap, orig_ds = self._load_slice_data(orig_fp, orig_frame)
                if orig_pixmap:
                    self.viewer.set_slice_info(index + 1, len(self.sorted_files))
                    self.viewer.set_dicom_image(orig_pixmap, orig_ds)
                    self.viewer.set_window_params(self.window_width, self.window_center)

                if self.derived_files:
                    der_idx = min(index, len(self.derived_files) - 1)
                    der_fp, der_frame = self.derived_files[der_idx]
                    der_pixmap, der_ds = self._load_slice_data(der_fp, der_frame)
                    if der_pixmap:
                        self.viewer_derived.set_slice_info(der_idx + 1, len(self.derived_files))
                        self.viewer_derived.set_dicom_image(der_pixmap, der_ds)
                        self.viewer_derived.set_window_params(self.window_width, self.window_center)

                pat_name = getattr(orig_ds, "PatientName", "Unknown") if 'orig_ds' in locals() and orig_ds else "Unknown"
                pat_id = getattr(orig_ds, "PatientID", "Unknown") if 'orig_ds' in locals() and orig_ds else "Unknown"
                study_desc = getattr(orig_ds, "StudyDescription", "") if 'orig_ds' in locals() and orig_ds else ""
                self.lbl_info.setText(f"{pat_name} [{pat_id}] | {study_desc} | [Original / Derived]")

            elif self.view_mode == "processed" and self.derived_files:
                der_idx = min(index, len(self.derived_files) - 1)
                der_fp, der_frame = self.derived_files[der_idx]
                der_pixmap, der_ds = self._load_slice_data(der_fp, der_frame)
                if der_pixmap:
                    self.viewer.set_slice_info(der_idx + 1, len(self.derived_files))
                    self.viewer.set_dicom_image(der_pixmap, der_ds)
                    self.viewer.set_window_params(self.window_width, self.window_center)
                pat_name = getattr(der_ds, "PatientName", "Unknown") if 'der_ds' in locals() and der_ds else "Unknown"
                pat_id = getattr(der_ds, "PatientID", "Unknown") if 'der_ds' in locals() and der_ds else "Unknown"
                study_desc = getattr(der_ds, "StudyDescription", "") if 'der_ds' in locals() and der_ds else ""
                series_desc = getattr(der_ds, "SeriesDescription", "") if 'der_ds' in locals() and der_ds else ""
                self.lbl_info.setText(f"{pat_name} [{pat_id}] | {study_desc} | {series_desc}")

            else:
                orig_pixmap, orig_ds = self._load_slice_data(orig_fp, orig_frame)
                if orig_pixmap:
                    self.viewer.set_slice_info(index + 1, len(self.sorted_files))
                    self.viewer.set_dicom_image(orig_pixmap, orig_ds)
                    self.viewer.set_window_params(self.window_width, self.window_center)
                pat_name = getattr(orig_ds, "PatientName", "Unknown") if 'orig_ds' in locals() and orig_ds else "Unknown"
                pat_id = getattr(orig_ds, "PatientID", "Unknown") if 'orig_ds' in locals() and orig_ds else "Unknown"
                study_desc = getattr(orig_ds, "StudyDescription", "") if 'orig_ds' in locals() and orig_ds else ""
                series_desc = getattr(orig_ds, "SeriesDescription", "") if 'orig_ds' in locals() and orig_ds else ""
                self.lbl_info.setText(f"{pat_name} [{pat_id}] | {study_desc} | {series_desc}")

        except Exception as e:
            log_error(f"[Viewer] Skipping corrupted file {orig_fp}:", exc=e)

    def on_slider_changed(self, value: int) -> None:
        if self.viewer.bev_active:
            beams = self.viewer.plan_data.get("beams", [])
            if beams:
                beam = beams[self.viewer.bev_selected_beam_idx]
                cps = beam.get("control_points", [])
                if beam.get("is_dynamic", False) and len(cps) > 1:
                    self.viewer.bev_control_point_idx = max(0, min(len(cps) - 1, value))
                    self._update_bev_slider_label()
                    self.viewer.update()
            return

        if not self.is_loading and value != self.current_index:
            if getattr(self, "mpr_active", False):
                self.current_index = value
                if hasattr(self, "mpr_container") and self.mpr_container.isVisible():
                    self.mpr_container.scroll_axial_to(value)
                if hasattr(self, "mpr_container_derived") and self.mpr_container_derived.isVisible():
                    self.mpr_container_derived.scroll_axial_to(value)
                return
            self.set_current_slice(value)

    def on_slice_scrolled(self, step: int) -> None:
        if not self.sorted_files:
            return
        new_index = (self.current_index + step) % len(self.sorted_files)
        self.set_current_slice(new_index)

    def on_window_changed(self, width: float, center: float) -> None:
        self.window_width = width
        self.window_center = center

        if self.sender() in (
            self.viewer,
            getattr(self, "viewer_derived", None),
            getattr(self, "mpr_container", None),
            getattr(self, "mpr_container_derived", None),
        ):
            self.cb_presets.blockSignals(True)
            self.cb_presets.setCurrentIndex(-1)
            self.cb_presets.blockSignals(False)

        if hasattr(self, "hu_panel") and hasattr(self, "hu_slider"):
            lower = center - width / 2.0
            upper = center + width / 2.0

            self.hu_slider.blockSignals(True)
            self.hu_slider.set_values(lower, upper)
            self.hu_slider.blockSignals(False)

            self.lbl_upper_hu.setText(f"{int(upper)} HU")
            self.lbl_lower_hu.setText(f"{int(lower)} HU")

        self.update_current_slice_pixels()

    def update_current_slice_pixels(self) -> None:
        if getattr(self, "mpr_active", False):
            self.viewer.set_window_params(self.window_width, self.window_center)
            if hasattr(self, "viewer_derived"):
                self.viewer_derived.set_window_params(self.window_width, self.window_center)
        else:
            ds = self.viewer.current_dataset
            if ds is not None:
                pixmap = self.dicom_to_pixmap(ds, self.window_width, self.window_center)
                if pixmap:
                    self.viewer.set_dicom_image(pixmap, ds)
                    self.viewer.set_window_params(self.window_width, self.window_center)

            if self.view_mode == "side_by_side" and hasattr(self, "viewer_derived"):
                ds_der = self.viewer_derived.current_dataset
                if ds_der is not None:
                    pixmap_der = self.dicom_to_pixmap(ds_der, self.window_width, self.window_center)
                    if pixmap_der:
                        self.viewer_derived.set_dicom_image(pixmap_der, ds_der)
                        self.viewer_derived.set_window_params(self.window_width, self.window_center)

        if getattr(self, "mpr_active", False):
            for attr in ("mpr_container", "mpr_container_derived"):
                ctr = getattr(self, attr, None)
                if ctr is not None:
                    ctr.set_window_params(self.window_width, self.window_center)

    def apply_preset(self, index: int) -> None:
        preset_type = self.cb_presets.itemData(index)
        preset_map = {
            "soft": (400.0, 40.0),
            "bone": (1500.0, 300.0),
            "lung": (1500.0, -600.0),
            "brain": (80.0, 40.0),
            "iron": (500.0, 2750.0),
        }
        if preset_type == "dicom":
            self.window_width = self.default_ww
            self.window_center = self.default_wc
        elif preset_type in preset_map:
            self.window_width, self.window_center = preset_map[preset_type]

        self.on_window_changed(self.window_width, self.window_center)

    def dicom_to_pixmap(self, ds, window_width: float, window_center: float) -> QPixmap | None:
        try:
            if not hasattr(ds, "pixel_array"):
                return None

            original_ts = getattr(ds.file_meta, "TransferSyntaxUID", None)
            if original_ts and not hasattr(ds, "original_transfer_syntax"):
                ds.original_transfer_syntax = original_ts

            try:
                ds.decompress()
            except Exception as e:
                if "already uncompressed" in str(e).lower():
                    ds.file_meta.TransferSyntaxUID = pydicom.uid.ImplicitVRLittleEndian

            pixel_array = ds.pixel_array
            frame_idx = getattr(ds, "current_frame_idx", 0)

            # Определяем размерность массива и извлекаем нужный кадр
            if pixel_array.ndim == 3:
                # Если третья ось имеет размер 3 или 4, это RGB/RGBA изображение (один кадр)
                if pixel_array.shape[2] in (3, 4):
                    if pixel_array.shape[2] == 3:
                        arr = (0.299 * pixel_array[..., 0] + 
                               0.587 * pixel_array[..., 1] + 
                               0.114 * pixel_array[..., 2]).astype(float)
                    else:
                        arr = (0.299 * pixel_array[..., 0] + 
                               0.587 * pixel_array[..., 1] + 
                               0.114 * pixel_array[..., 2]).astype(float)
                else:
                    # Иначе это многокадровое монохромное изображение (Frames, Rows, Columns)
                    f_idx = min(max(0, frame_idx), pixel_array.shape[0] - 1)
                    arr = pixel_array[f_idx].astype(float)
            elif pixel_array.ndim == 4:
                # Многокадровое цветное изображение (Frames, Rows, Columns, Channels)
                f_idx = min(max(0, frame_idx), pixel_array.shape[0] - 1)
                frame_data = pixel_array[f_idx]
                if frame_data.shape[2] in (3, 4):
                    arr = (0.299 * frame_data[..., 0] + 
                           0.587 * frame_data[..., 1] + 
                           0.114 * frame_data[..., 2]).astype(float)
                else:
                    arr = frame_data.astype(float)
            else:
                arr = pixel_array.astype(float)

            slope = float(getattr(ds, "RescaleSlope", 1.0))
            intercept = float(getattr(ds, "RescaleIntercept", 0.0))
            arr = arr * slope + intercept

            min_val = window_center - window_width / 2.0
            max_val = window_center + window_width / 2.0

            arr = np.clip(arr, min_val, max_val)
            arr = ((arr - min_val) / (max_val - min_val) * 255.0).astype(np.uint8)

            height, width = arr.shape
            bytes_per_line = width

            c_arr = np.ascontiguousarray(arr)
            qimg = QImage(c_arr.data, width, height, bytes_per_line, QImage.Format.Format_Grayscale8)
            return QPixmap.fromImage(qimg)
        except Exception:
            return None
