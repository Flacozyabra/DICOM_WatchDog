import os
import sys
import json
import urllib.request
import urllib.error
try:
    from PyQt6.QtCore import QThread, pyqtSignal, Qt, QCoreApplication
    from PyQt6.QtWidgets import (
        QDialog, QVBoxLayout, QHBoxLayout, QLabel, QProgressBar, QPushButton,
        QMessageBox, QApplication
    )
except ImportError:
    from PyQt5.QtCore import QThread, pyqtSignal, Qt, QCoreApplication
    from PyQt5.QtWidgets import (
        QDialog, QVBoxLayout, QHBoxLayout, QLabel, QProgressBar, QPushButton,
        QMessageBox, QApplication
    )

from themes.theme_manager import button_qss

DEFAULT_REPO = "Flacozyabra/DICOM_WatchDog"
PYINSTALLER_COOKIE = b"MEI\x0c\x0b\x0a\x0b\x0e"
MIN_EXE_SIZE_BYTES = 1024 * 1024
_active_workers = set()
_ASSET_SIZES = {}
_update_in_progress = False


def tr(ru_text, en_text):
    """Локализация сообщений с безопасным фолбэком."""
    try:
        from core.locale_utils import get_current_langs
        lang, _ = get_current_langs()
        return ru_text if lang == 'ru' else en_text
    except Exception:
        return ru_text


def apply_dark_title_bar_safe(widget):
    """Применяет темную полосу заголовка окна с фолбэком."""
    try:
        from ui.settings_dialog import apply_dark_title_bar
        apply_dark_title_bar(widget)
    except Exception:
        pass


def cleanup_old_exe():
    """
    Очищает остаточные бинарники вида _old_*.exe, оставшиеся после бесшовного обновления.
    Вызывается при старте приложения.
    """
    try:
        current_exe_path = sys.executable
        dest_dir = os.path.dirname(current_exe_path)
        for filename in os.listdir(dest_dir):
            if filename.startswith("_old_") and filename.endswith(".exe"):
                old_path = os.path.join(dest_dir, filename)
                try:
                    os.remove(old_path)
                except Exception:
                    pass
    except Exception:
        pass


def check_github_updates(repo_name=DEFAULT_REPO):
    """
    Проверяет репозиторий GitHub на наличие последнего стабильного релиза.
    Возвращает (latest_tag_name, html_url, assets_dict) или (None, None, None).
    """
    import ssl
    url = f"https://api.github.com/repos/{repo_name}/releases/latest"
    req = urllib.request.Request(url, headers={'User-Agent': 'PyQt-App-Updater'})
    
    ctx = None
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    except Exception:
        pass

    try:
        open_kwargs = {'context': ctx} if ctx else {}
        with urllib.request.urlopen(req, timeout=10, **open_kwargs) as response:
            data = json.loads(response.read().decode('utf-8'))
            tag_name = data.get('tag_name', '')
            html_url = data.get('html_url', f'https://github.com/{repo_name}/releases')
            
            assets_dict = {}
            for asset in data.get('assets', []):
                name = asset.get('name', '')
                download_url = asset.get('browser_download_url', '')
                if name and download_url:
                    assets_dict[name] = download_url
                    try:
                        size_val = int(asset.get('size') or 0)
                        if size_val > 0:
                            _ASSET_SIZES[download_url] = size_val
                    except (TypeError, ValueError):
                        pass
                    
            return tag_name, html_url, assets_dict
    except Exception as e:
        print(f"Error checking for updates: {e}")
        return None, None, None


def is_newer_version(current_version, latest_version):
    """Сравнивает две строки версий (например '1.4.3' и '1.4.4')."""
    if not latest_version:
        return False
    curr = current_version.lower().lstrip('v')
    late = latest_version.lower().lstrip('v')
    try:
        curr_parts = [int(p) for p in curr.split('.')]
        late_parts = [int(p) for p in late.split('.')]
        max_len = max(len(curr_parts), len(late_parts))
        curr_parts += [0] * (max_len - len(curr_parts))
        late_parts += [0] * (max_len - len(late_parts))
        return late_parts > curr_parts
    except ValueError:
        return late > curr


class UpdateCheckWorker(QThread):
    """Фоновый поток для проверки обновлений на GitHub."""
    finished = pyqtSignal(str, str, object)

    def __init__(self, repo_name=DEFAULT_REPO, parent=None):
        super().__init__(parent)
        self.repo_name = repo_name

    def run(self):
        tag, url, assets = check_github_updates(self.repo_name)
        self.finished.emit(tag or "", url or "", assets or {})


def get_clean_env():
    """Возвращает очищенный словарь переменных окружения без служебных путей PyInstaller."""
    env = os.environ.copy()
    meipass = getattr(sys, '_MEIPASS', None)

    for key in list(env.keys()):
        key_upper = key.upper()
        if 'MEI' in key_upper or 'PYI' in key_upper or key_upper in ('PYTHONPATH', 'PYTHONHOME'):
            env.pop(key, None)

    if 'PATH' in env:
        path_list = env['PATH'].split(os.pathsep)
        cleaned_paths = [
            p for p in path_list
            if '_mei' not in p.lower() and (not meipass or os.path.normpath(p) != os.path.normpath(meipass))
        ]
        env['PATH'] = os.path.sep.join(cleaned_paths)

    return env


class DownloadProgressDialog(QDialog):
    """Стилизованный диалог скачивания обновления в темном дизайне приложения."""
    canceled = pyqtSignal()

    def __init__(self, parent=None, title=None):
        super().__init__(parent)
        if title is None:
            title = tr("Обновление программы", "Software Update")
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        self.setModal(True)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowCloseButtonHint)

        if sys.platform == "win32":
            import ctypes
            try:
                hwnd = int(self.winId())
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, 20, ctypes.byref(ctypes.c_int(1)), ctypes.sizeof(ctypes.c_int)
                )
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, 35, ctypes.byref(ctypes.c_int(0x002b2b2b)), ctypes.sizeof(ctypes.c_int)
                )
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, 36, ctypes.byref(ctypes.c_int(0x00ffffff)), ctypes.sizeof(ctypes.c_int)
                )
            except Exception:
                pass

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(15)

        self.label = QLabel(tr("Скачивание обновления...", "Downloading update..."))
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("color: #ffffff; font-size: 13px; font-family: 'Segoe UI'; margin-bottom: 5px;")
        layout.addWidget(self.label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(22)
        self.progress.setStyleSheet("""
            QProgressBar {
                border: 1px solid #3d3d3d;
                border-radius: 6px;
                background-color: #0f0f0f;
                text-align: center;
                color: #ffffff;
                font-weight: bold;
                font-size: 11px;
            }
            QProgressBar::chunk {
                background-color: #1f538d;
                border-radius: 5px;
            }
        """)
        layout.addWidget(self.progress)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        self.cancel_btn = QPushButton(tr("Отмена", "Cancel"))
        self.cancel_btn.setStyleSheet(
            button_qss(
                "neutral",
                padding="6px 18px",
                font_size=13,
                extra_rules="font-family: 'Segoe UI'; min-width: 80px;",
            )
        )
        self.cancel_btn.clicked.connect(self.on_cancel_clicked)
        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addStretch()

        layout.addLayout(btn_layout)
        self.setStyleSheet("QDialog { background-color: #202020; }")

    def on_cancel_clicked(self):
        self.canceled.emit()
        self.reject()

    def set_progress(self, percent, label_text):
        self.progress.setValue(percent)
        self.label.setText(label_text)


def show_update_error(parent, title, text, icon=None):
    """Отображает диалог ошибки обновления в едином тёмном стиле."""
    msg = QMessageBox(parent)
    msg.setIcon(QMessageBox.Icon.Warning if icon is None else icon)
    msg.setWindowTitle(title)
    msg.setText(text)
    apply_dark_title_bar_safe(msg)
    msg.exec()


def _parse_content_range(header_val):
    """Parses HTTP Content-Range header ('bytes start-end/total') into (start, end, total) or None."""
    if not header_val:
        return None
    val = header_val.strip()
    if not val.lower().startswith("bytes "):
        return None
    try:
        span_part, total_part = val[6:].split("/", 1)
        start_s, end_s = span_part.split("-", 1)
        total = int(total_part) if total_part.isdigit() else 0
        return int(start_s), int(end_s), total
    except (ValueError, IndexError):
        return None


def validate_downloaded_executable(file_path, expected_size=0):
    """Verifies that the downloaded update file is a complete PyInstaller Windows executable."""
    if not file_path or not os.path.exists(file_path):
        return False, tr("Файл обновления не найден.", "Update file not found.")

    actual_size = os.path.getsize(file_path)
    if expected_size > 0 and actual_size != expected_size:
        return False, tr(
            f"Файл скачан не полностью ({actual_size} из {expected_size} байт).",
            f"Incomplete download ({actual_size} of {expected_size} bytes).",
        )

    if actual_size < MIN_EXE_SIZE_BYTES:
        return False, tr(
            f"Подозрительно маленький размер файла обновления ({actual_size} байт).",
            f"Downloaded update file is unexpectedly small ({actual_size} bytes).",
        )

    try:
        with open(file_path, "rb") as f:
            if f.read(2) != b"MZ":
                return False, tr(
                    "Скачанный файл не является корректным исполняемым файлом Windows.",
                    "Downloaded file is not a valid Windows executable (missing MZ header).",
                )
            tail_len = min(actual_size, 4096)
            f.seek(actual_size - tail_len)
            tail = f.read(tail_len)
            if PYINSTALLER_COOKIE not in tail:
                return False, tr(
                    "Файл обновления повреждён или недокачан (отсутствует архив PyInstaller).",
                    "Downloaded update is corrupted or truncated (missing PyInstaller archive).",
                )
    except OSError as e:
        return False, str(e)

    return True, ""


class FileDownloadWorker(QThread):
    """Фоновый поток для скачивания файла обновления с проверкой целостности и докачкой."""
    progress = pyqtSignal(int, str, int, int)
    finished = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, url, dest_path, expected_size=0):
        super().__init__()
        self.url = url
        self.dest_path = dest_path
        self.expected_size = int(expected_size or 0)
        self.is_cancelled = False

    def cancel(self):
        self.is_cancelled = True

    def _cleanup_partial(self):
        try:
            if os.path.exists(self.dest_path):
                os.remove(self.dest_path)
        except OSError:
            pass

    def run(self):
        import time
        import ssl
        max_retries = 5
        block_size = 64 * 1024

        ctx = None
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        except Exception:
            pass

        # Always start a fresh download session cleanly; Range resume only applies across retries within this run.
        self._cleanup_partial()
        expected_total = self.expected_size
        etag = ""

        for attempt in range(max_retries):
            if self.is_cancelled:
                self._cleanup_partial()
                return
            try:
                resume_offset = 0
                if attempt > 0 and os.path.exists(self.dest_path):
                    resume_offset = os.path.getsize(self.dest_path)

                if expected_total > 0 and resume_offset == expected_total:
                    ok, reason = validate_downloaded_executable(self.dest_path, expected_size=expected_total)
                    if ok:
                        self.progress.emit(100, tr("готово", "done"), resume_offset, expected_total)
                        self.finished.emit(self.dest_path)
                        return
                    self._cleanup_partial()
                    resume_offset = 0

                headers = {'User-Agent': 'PyQt-App-Updater'}
                if resume_offset > 0:
                    headers['Range'] = f'bytes={resume_offset}-'
                    if etag:
                        headers['If-Range'] = etag

                req = urllib.request.Request(self.url, headers=headers)
                open_kwargs = {'context': ctx} if ctx else {}
                with urllib.request.urlopen(req, timeout=45, **open_kwargs) as response:
                    status = getattr(response, 'status', response.getcode())
                    resp_len = int(response.info().get('Content-Length') or 0)
                    resp_etag = (response.info().get('ETag') or '').strip()

                    file_mode = 'wb'
                    bytes_downloaded = 0
                    total_size = resp_len

                    if resume_offset > 0 and status == 206:
                        cr = _parse_content_range(response.info().get('Content-Range'))
                        if cr and cr[0] == resume_offset and (expected_total == 0 or cr[2] == expected_total):
                            file_mode = 'ab'
                            bytes_downloaded = resume_offset
                            total_size = cr[2] if cr[2] > 0 else (resume_offset + resp_len)
                            if total_size > 0:
                                expected_total = total_size
                        else:
                            raise IOError("Server returned mismatched Content-Range on resume.")
                    else:
                        if self.expected_size > 0 and total_size > 0 and total_size != self.expected_size:
                            raise IOError(f"Unexpected Content-Length: {total_size} != {self.expected_size}")
                        if total_size > 0:
                            expected_total = total_size
                        if resp_etag:
                            etag = resp_etag

                    start_time = time.time()
                    last_speed_time = start_time
                    last_emit_time = 0.0
                    last_bytes = bytes_downloaded
                    speed_str = tr("вычисляется...", "calculating...")

                    with open(self.dest_path, file_mode) as f:
                        while True:
                            if self.is_cancelled:
                                f.close()
                                self._cleanup_partial()
                                return

                            buffer = response.read(block_size)
                            if not buffer:
                                break
                            bytes_downloaded += len(buffer)
                            f.write(buffer)

                            current_time = time.time()
                            if current_time - last_speed_time >= 0.5:
                                duration = current_time - last_speed_time
                                bytes_diff = bytes_downloaded - last_bytes
                                speed_bytes_sec = bytes_diff / duration if duration > 0 else 0

                                if speed_bytes_sec < 1024:
                                    speed_str = f"{speed_bytes_sec:.1f} B/s"
                                elif speed_bytes_sec < 1024 * 1024:
                                    speed_str = f"{speed_bytes_sec / 1024:.1f} KB/s"
                                else:
                                    speed_str = f"{speed_bytes_sec / (1024 * 1024):.1f} MB/s"

                                last_speed_time = current_time
                                last_bytes = bytes_downloaded

                            if current_time - last_emit_time >= 0.15:
                                target_total = expected_total or total_size
                                percent = int((bytes_downloaded / target_total) * 100) if target_total > 0 else 0
                                self.progress.emit(min(percent, 99), speed_str, bytes_downloaded, target_total)
                                last_emit_time = current_time

                check_expected = expected_total or total_size
                if check_expected > 0 and bytes_downloaded < check_expected:
                    raise IOError(
                        tr(
                            f"Загрузка прервана на {bytes_downloaded} из {check_expected} байт.",
                            f"Download interrupted at {bytes_downloaded} of {check_expected} bytes.",
                        )
                    )

                ok, reason = validate_downloaded_executable(self.dest_path, expected_size=check_expected)
                if not ok:
                    self._cleanup_partial()
                    raise IOError(reason)

                if not self.is_cancelled:
                    final_total = check_expected or bytes_downloaded
                    self.progress.emit(100, speed_str, bytes_downloaded, final_total)
                    self.finished.emit(self.dest_path)
                return
            except Exception as e:
                if isinstance(e, urllib.error.HTTPError) and e.code == 416:
                    self._cleanup_partial()
                if self.is_cancelled:
                    self._cleanup_partial()
                    return
                if attempt < max_retries - 1:
                    time.sleep(min(2 * (attempt + 1), 6))
                    continue
                self._cleanup_partial()
                self.error.emit(str(e))
                self.finished.emit("")


def get_build_type():
    """Определяет тип текущей скомпилированной сборки (legacy, pyqt5, pyqt6, source)."""
    if not hasattr(sys, "frozen"):
        return "source"
    
    if sys.version_info.major == 3 and sys.version_info.minor == 8:
        return "legacy"
        
    try:
        from PyQt6.QtWidgets import QApplication
        module_name = QApplication.__module__
        if "PyQt5" in module_name:
            return "pyqt5"
        else:
            return "pyqt6"
    except Exception:
        pass

    exe_name = os.path.basename(sys.executable).lower()
    if "legacy" in exe_name:
        return "legacy"
    elif "pyqt5" in exe_name:
        return "pyqt5"
    
    return "pyqt6"


def find_matching_asset(assets, build_type, latest_version=""):
    """Находит подходящий ассет для загрузки по типу сборки."""
    for name, url in assets.items():
        name_lower = name.lower()
        if build_type == "legacy":
            if "legacy" in name_lower:
                return name, url
        elif build_type == "pyqt5":
            if "pyqt5" in name_lower and "legacy" not in name_lower:
                return name, url
        elif build_type in ("pyqt6", "main"):
            if "legacy" not in name_lower and "pyqt5" not in name_lower and any(k in name_lower for k in ("pyqt6", "dicom_watchdog", "dicom watchdog", "dicom.watchdog")):
                return name, url
    return None, None


def run_auto_update(parent, latest_version, assets, silent_if_source=False):
    """Выполняет процесс скачивания и бесшовной подмены бинарника на лету."""
    global _update_in_progress
    if _update_in_progress:
        return

    _update_in_progress = True
    handed_off = False
    try:
        build_type = get_build_type()

        if build_type == "source":
            if silent_if_source:
                return
            msg = QMessageBox(parent)
            msg.setIcon(QMessageBox.Icon.Information)
            msg.setWindowTitle(tr("Доступно обновление", "Update Available"))
            msg.setText(
                tr(
                    f"Доступна новая версия: {latest_version}.\n\nВы запустили приложение из исходного кода. Пожалуйста, обновите репозиторий вручную (например, с помощью git pull).",
                    f"A new version is available: {latest_version}.\n\nYou are running the application from source. Please update the repository manually (e.g., via git pull)."
                )
            )
            apply_dark_title_bar_safe(msg)
            msg.exec()
            return

        asset_name, download_url = find_matching_asset(assets, build_type, latest_version)
        if not download_url:
            msg = QMessageBox(parent)
            msg.setIcon(QMessageBox.Icon.Warning)
            msg.setWindowTitle(tr("Ошибка обновления", "Update Error"))
            msg.setText(
                tr(
                    f"Доступна новая версия {latest_version}, но не удалось найти подходящий файл сборки ({build_type}) среди ассетов релиза.\n\nПожалуйста, обновите программу вручную на GitHub.",
                    f"Version {latest_version} is available, but no matching build file ({build_type}) was found in the release assets.\n\nPlease update the program manually on GitHub."
                )
            )
            apply_dark_title_bar_safe(msg)
            msg.exec()
            return

        # Запрашиваем подтверждение
        msg = QMessageBox(parent)
        msg.setIcon(QMessageBox.Icon.Question)
        msg.setWindowTitle(tr("Автоматическое обновление", "Auto Update"))
        msg.setText(
            tr(
                f"Доступна новая версия {latest_version}.\nБудет скачан файл: {asset_name}\n\nХотите запустить автоматическое обновление прямо сейчас? (Программа перезапустится автоматически)",
                f"Version {latest_version} is available.\nAsset to download: {asset_name}\n\nDo you want to start the automatic update now? (The application will restart automatically)"
            )
        )
        msg.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        msg.setDefaultButton(QMessageBox.StandardButton.Yes)
        apply_dark_title_bar_safe(msg)

        if msg.exec() != QMessageBox.StandardButton.Yes:
            return

        # Начинаем скачивание
        current_exe_path = sys.executable
        dest_dir = os.path.dirname(current_exe_path)
        temp_exe_path = os.path.join(dest_dir, "update_new.tmp")
        expected_size = _ASSET_SIZES.get(download_url, 0)

        progress_dialog = DownloadProgressDialog(parent)
        progress_dialog.show()

        worker = FileDownloadWorker(download_url, temp_exe_path, expected_size=expected_size)
        _active_workers.add(worker)
        state = {"error_shown": False}

        def on_progress(percent, speed, downloaded, total):
            downloaded_mb = downloaded / (1024 * 1024)
            if total > 0:
                total_mb = total / (1024 * 1024)
                label_text = tr(
                    f"Скачивание обновления...\nЗагружено: {downloaded_mb:.1f} МБ из {total_mb:.1f} МБ\nСкорость: {speed}",
                    f"Downloading update...\nDownloaded: {downloaded_mb:.1f} MB of {total_mb:.1f} MB\nSpeed: {speed}"
                )
            else:
                label_text = tr(
                    f"Скачивание обновления...\nЗагружено: {downloaded_mb:.1f} МБ\nСкорость: {speed}",
                    f"Downloading update...\nDownloaded: {downloaded_mb:.1f} MB\nSpeed: {speed}"
                )
            progress_dialog.set_progress(percent, label_text)

        worker.progress.connect(on_progress)

        def on_finished(path):
            global _update_in_progress
            progress_dialog.close()
            _active_workers.discard(worker)
            if state["error_shown"] or worker.is_cancelled or not path or not os.path.exists(path):
                _update_in_progress = False
                return

            ok, validation_err = validate_downloaded_executable(path, expected_size=expected_size)
            if not ok:
                try:
                    os.remove(path)
                except OSError:
                    pass
                _update_in_progress = False
                show_update_error(
                    parent,
                    tr("Ошибка обновления", "Update Error"),
                    tr(
                        f"Скачанный файл обновления не прошёл проверку целостности:\n{validation_err}",
                        f"Downloaded update failed integrity check:\n{validation_err}",
                    ),
                    icon=QMessageBox.Icon.Critical,
                )
                return

            exe_path = sys.executable
            exe_dir = os.path.dirname(exe_path)
            exe_basename = os.path.basename(exe_path)
            old_exe_path = os.path.join(exe_dir, f"_old_{exe_basename}")

            try:
                if os.path.exists(old_exe_path):
                    os.remove(old_exe_path)
            except Exception:
                pass

            try:
                # Переименовываем работающий exe (это разрешено в Windows)
                os.rename(exe_path, old_exe_path)
            except Exception as e:
                _update_in_progress = False
                show_update_error(
                    parent,
                    tr("Ошибка обновления", "Update Error"),
                    tr(f"Не удалось подготовить файл к обновлению (ошибка переименования):\n{e}", f"Failed to prepare file for update (rename error):\n{e}")
                )
                try:
                    os.remove(path)
                except Exception:
                    pass
                return

            try:
                # Атомарно перемещаем скачанный файл на место оригинального exe
                os.replace(path, exe_path)
            except Exception as e:
                # В случае неудачи возвращаем старый файл на место
                try:
                    os.rename(old_exe_path, exe_path)
                except Exception:
                    pass
                try:
                    os.remove(path)
                except Exception:
                    pass
                _update_in_progress = False
                show_update_error(
                    parent,
                    tr("Ошибка обновления", "Update Error"),
                    tr(f"Не удалось применить новую версию:\n{e}", f"Failed to apply the new version:\n{e}")
                )
                return

            try:
                import subprocess
                clean_env = get_clean_env()

                if sys.platform == "win32":
                    bat_path = os.path.join(exe_dir, "_restart_update.bat")
                    with open(bat_path, "w", encoding="utf-8", errors="ignore") as f:
                        f.write('@echo off\n')
                        f.write('chcp 65001 > nul\n')
                        f.write('set "_MEIPASS="\n')
                        f.write('set "_MEIPASS2="\n')
                        f.write('set "_PYI_ARCHIVE_FILE="\n')
                        f.write('set "_PYI_APPLICATION_HOME_DIR="\n')
                        f.write('set "_PYI_PARENT_PROCESS_LEVEL="\n')
                        f.write('set "_PYI_SPLASH_IPC="\n')
                        f.write('set "PYINSTALLER_STRICT_UNPACK_MODE="\n')
                        f.write('set "PYTHONPATH="\n')
                        f.write('set "PYTHONHOME="\n')
                        f.write('for /l %%i in (1,1,15) do (\n')
                        f.write(f'    if exist "{old_exe_path}" (\n')
                        f.write(f'        del /f /q "{old_exe_path}" > nul 2>&1\n')
                        f.write(f'        if exist "{old_exe_path}" timeout /t 1 /nobreak > nul\n')
                        f.write('    )\n')
                        f.write(')\n')
                        f.write('timeout /t 1 /nobreak > nul\n')
                        f.write(f'start "" "{exe_path}"\n')
                        f.write('(goto) 2>nul & del "%~f0"\n')

                    subprocess.Popen(
                        ["cmd.exe", "/c", bat_path],
                        env=clean_env,
                        cwd=exe_dir,
                        creationflags=subprocess.CREATE_NO_WINDOW
                    )
                else:
                    subprocess.Popen([exe_path], env=clean_env, cwd=exe_dir)

                _update_in_progress = False
                QApplication.quit()
            except Exception as e:
                _update_in_progress = False
                show_update_error(
                    parent,
                    tr("Ошибка запуска", "Launch Error"),
                    tr(
                        f"Обновление успешно применилось, но не удалось автоматически перезапустить программу:\n{e}\nПожалуйста, запустите её вручную.",
                        f"Update applied successfully, but failed to restart the application automatically:\n{e}\nPlease launch it manually."
                    )
                )
                QApplication.quit()

        def on_error(err_msg):
            global _update_in_progress
            state["error_shown"] = True
            progress_dialog.close()
            _active_workers.discard(worker)
            _update_in_progress = False
            show_update_error(
                parent,
                tr("Ошибка скачивания", "Download Error"),
                tr(f"Произошла ошибка при загрузке обновления:\n{err_msg}", f"An error occurred while downloading the update:\n{err_msg}"),
                icon=QMessageBox.Icon.Critical
            )

        def on_cancel():
            global _update_in_progress
            worker.cancel()
            _active_workers.discard(worker)
            _update_in_progress = False

        worker.finished.connect(on_finished)
        worker.error.connect(on_error)
        progress_dialog.canceled.connect(on_cancel)

        handed_off = True
        worker.start()
    finally:
        if not handed_off:
            _update_in_progress = False
