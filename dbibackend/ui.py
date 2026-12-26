from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QSettings, QProcess, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

GAME_EXTS = {".nsp", ".xci", ".nsz", ".xcz"}


def normalize_title_id(value: Any) -> str:
    if not value:
        return ""
    s = str(value).strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    return s[:16] if len(s) >= 16 else s


def normalize_release_date(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{8}", s):
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    return None


def dedupe_keep_order(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            v = item.strip()
            if v not in seen:
                seen.add(v)
                out.append(v)
    return out


def classify_content_type(title_id: str, base_title_id: str, raw_type: Any) -> str:
    if isinstance(raw_type, str):
        t = raw_type.strip().lower()
        if t in {"base", "update", "dlc"}:
            return {"base": "Base", "update": "Update", "dlc": "DLC"}[t]
    if len(title_id) == 16 and len(base_title_id) == 16:
        if title_id == base_title_id:
            return "Base"
        if title_id.endswith("800") and title_id[:-3] == base_title_id[:-3]:
            return "Update"
        if title_id[:12] == base_title_id[:12] and not title_id.endswith("800"):
            return "DLC"
    return "Unknown"


@dataclass
class FileEntry:
    name: str
    full_path: Path
    version: str | None = None
    contents: list[dict[str, str]] = field(default_factory=list)
    enabled: bool = True

    @property
    def primary_type(self) -> str:
        types = [c.get("type", "Unknown") for c in self.contents if isinstance(c, dict)]
        for priority in ("Base", "Update", "DLC"):
            if priority in types:
                return priority
        return types[0] if types else "Unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "contents": self.contents,
        }


@dataclass
class GameEntry:
    title_id: str
    name: str = "Unknown Game"
    nsu_id: int | None = None
    publisher: str | None = None
    developer: str | None = None
    category: list[str] = field(default_factory=list)
    intro: str | None = None
    description: str | None = None
    number_of_players: int | None = None
    rating: int | None = None
    rating_content: list[str] = field(default_factory=list)
    icon_url: str | None = None
    banner_url: str | None = None
    screenshots: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    release_date: str | None = None
    files: list[FileEntry] = field(default_factory=list)

    def to_dict(self, only_enabled_files: bool = False) -> dict[str, Any]:
        files_src = [f for f in self.files if f.enabled] if only_enabled_files else self.files
        data: dict[str, Any] = {
            "title_id": self.title_id,
            "name": self.name,
        }
        if self.nsu_id is not None:
            data["nsuId"] = self.nsu_id
        if self.publisher is not None:
            data["publisher"] = self.publisher
        if self.developer is not None:
            data["developer"] = self.developer
        if self.category:
            data["category"] = self.category
        if self.intro is not None:
            data["intro"] = self.intro
        if self.description is not None:
            data["description"] = self.description
        if self.number_of_players is not None:
            data["numberOfPlayers"] = self.number_of_players
        if self.rating is not None:
            data["rating"] = self.rating
        if self.rating_content:
            data["ratingContent"] = self.rating_content
        if self.icon_url is not None:
            data["iconUrl"] = self.icon_url
        if self.banner_url is not None:
            data["bannerUrl"] = self.banner_url
        if self.screenshots:
            data["screenshots"] = self.screenshots
        if self.languages:
            data["languages"] = self.languages
        if self.release_date is not None:
            data["releaseDate"] = self.release_date
        data["files"] = [f.to_dict() for f in files_src]
        return data


def load_us_en_index(us_en_path: Path | None) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_nsu: dict[str, dict[str, Any]] = {}
    by_tid: dict[str, dict[str, Any]] = {}
    if not us_en_path or not us_en_path.is_file():
        return by_nsu, by_tid

    raw = json.loads(us_en_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return by_nsu, by_tid

    for key, item in raw.items():
        if not isinstance(item, dict):
            continue
        nsu_key = str(item.get("nsuId") or key).strip()
        if nsu_key:
            by_nsu[nsu_key] = item
        tid = normalize_title_id(item.get("id"))
        if tid:
            by_tid[tid] = item
    return by_nsu, by_tid


def apply_eshop_metadata(entry: GameEntry, meta: dict[str, Any]) -> None:
    name = meta.get("name")
    if isinstance(name, str) and name.strip():
        entry.name = name.strip()

    nsu_id = meta.get("nsuId")
    if isinstance(nsu_id, int):
        entry.nsu_id = nsu_id
    elif isinstance(nsu_id, str) and nsu_id.isdigit():
        entry.nsu_id = int(nsu_id)

    for attr, key in [
        ("publisher", "publisher"),
        ("developer", "developer"),
        ("intro", "intro"),
        ("description", "description"),
        ("icon_url", "iconUrl"),
        ("banner_url", "bannerUrl"),
    ]:
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            setattr(entry, attr, val.strip())

    if isinstance(meta.get("numberOfPlayers"), int):
        entry.number_of_players = meta["numberOfPlayers"]
    if isinstance(meta.get("rating"), int):
        entry.rating = meta["rating"]

    entry.category = dedupe_keep_order(meta.get("category"))
    entry.rating_content = dedupe_keep_order(meta.get("ratingContent"))
    entry.screenshots = dedupe_keep_order(meta.get("screenshots"))
    entry.languages = dedupe_keep_order(meta.get("languages"))
    entry.release_date = normalize_release_date(meta.get("releaseDate"))


def resolve_file_path(meta_dir: Path, root_dir: Path, file_name: str, file_index: dict[str, list[Path]]) -> Path:
    direct = meta_dir / file_name
    if direct.is_file():
        return direct.resolve()
    candidates = file_index.get(file_name.lower())
    if candidates:
        for p in candidates:
            if meta_dir in p.parents:
                return p.resolve()
        return candidates[0].resolve()
    return (root_dir / file_name).resolve()


def parse_files_field(
    raw_files: Any,
    base_title_id: str,
    meta_dir: Path,
    root_dir: Path,
    file_index: dict[str, list[Path]],
) -> list[FileEntry]:
    result: list[FileEntry] = []
    if not isinstance(raw_files, list):
        return result

    for f in raw_files:
        if isinstance(f, str):
            fname = Path(f).name
            result.append(FileEntry(
                name=fname,
                full_path=resolve_file_path(meta_dir, root_dir, fname, file_index),
                version=None,
                contents=[],
                enabled=True,
            ))
            continue
        if not isinstance(f, dict):
            continue

        raw_name = f.get("name") or f.get("filename") or ""
        fname = Path(str(raw_name)).name
        if not fname:
            continue
        ver = f.get("version")
        version_str = None if ver is None or str(ver).strip() == "" else str(ver).strip()

        contents_out: list[dict[str, str]] = []
        raw_contents = f.get("contents")
        if isinstance(raw_contents, list):
            for c in raw_contents:
                if isinstance(c, dict):
                    cid = normalize_title_id(c.get("title_id") or c.get("titleId") or c.get("id"))
                    if cid:
                        contents_out.append({
                            "title_id": cid,
                            "type": classify_content_type(cid, base_title_id, c.get("type")),
                        })

        result.append(FileEntry(
            name=fname,
            full_path=resolve_file_path(meta_dir, root_dir, fname, file_index),
            version=version_str,
            contents=contents_out,
            enabled=True,
        ))
    return result


def scan_library(root_dir: Path, us_en_path: Path | None) -> list[GameEntry]:
    by_nsu, by_tid = load_us_en_index(us_en_path)

    file_index: dict[str, list[Path]] = {}
    meta_files: list[Path] = []
    typo_meta_files: list[Path] = []
    for dir_name, _, file_names in os.walk(root_dir):
        for file_name in file_names:
            lower = file_name.lower()
            if lower == "metadata.json":
                meta_files.append(Path(dir_name, file_name))
            elif lower == "metedata.json":
                typo_meta_files.append(Path(dir_name, file_name))
            elif os.path.splitext(lower)[1] in GAME_EXTS:
                file_index.setdefault(lower, []).append(Path(dir_name, file_name))
    meta_files += typo_meta_files

    games: dict[str, GameEntry] = {}

    for meta_path in meta_files:
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue

        records = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else []
        for rec in records:
            if not isinstance(rec, dict):
                continue

            tid = normalize_title_id(
                rec.get("title_id") or rec.get("titleId") or rec.get("id") or meta_path.parent.name
            )
            if not tid:
                continue

            entry = games.get(tid)
            if entry is None:
                entry = GameEntry(title_id=tid)
                games[tid] = entry

            nsu_raw = rec.get("nsuId") or rec.get("nsu_id")
            eshop_meta = None
            if nsu_raw is not None and str(nsu_raw).strip() in by_nsu:
                eshop_meta = by_nsu[str(nsu_raw).strip()]
            elif tid in by_tid:
                eshop_meta = by_tid[tid]

            if eshop_meta:
                apply_eshop_metadata(entry, eshop_meta)
            elif isinstance(rec.get("name"), str) and rec["name"].strip():
                entry.name = rec["name"].strip()

            parsed_files = parse_files_field(rec.get("files"), tid, meta_path.parent, root_dir, file_index)
            if not parsed_files and meta_path.parent.is_dir():
                for fp in meta_path.parent.iterdir():
                    if fp.is_file() and fp.suffix.lower() in GAME_EXTS:
                        parsed_files.append(FileEntry(
                            name=fp.name,
                            full_path=fp.resolve(),
                            version=None,
                            contents=[{"title_id": tid, "type": classify_content_type(tid, tid, None)}],
                            enabled=True,
                        ))

            existing_names = {f.name for f in entry.files}
            for f in parsed_files:
                if f.name not in existing_names:
                    entry.files.append(f)
                    existing_names.add(f.name)

    return sorted(games.values(), key=lambda g: (g.name == "Unknown Game", g.name.lower(), g.title_id))


class ImageWorkerSignals(QObject):
    loaded = Signal(str, bytes)


class ImageWorker(QRunnable):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url
        self.signals = ImageWorkerSignals()

    def run(self) -> None:
        data = b""
        try:
            resp = requests.get(self.url, timeout=8)
            if resp.ok:
                data = resp.content
        except Exception:
            pass
        self.signals.loaded.emit(self.url, data)


class ScanSignals(QObject):
    done = Signal(object)
    failed = Signal(str)


class ScanWorker(QRunnable):
    def __init__(self, root_dir: Path, us_en_path: Path | None) -> None:
        super().__init__()
        self.root_dir = root_dir
        self.us_en_path = us_en_path
        self.signals = ScanSignals()

    def run(self) -> None:
        try:
            games = scan_library(self.root_dir, self.us_en_path)
        except Exception as exc:
            self.signals.failed.emit(str(exc))
        else:
            self.signals.done.emit(games)


def check_icon_path() -> str:
    """Draw the white tick once; Qt stylesheets can only load it from a file."""
    path = Path(tempfile.gettempdir()) / "dbi_library_check.png"
    pm = QPixmap(40, 40)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("white"), 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.drawLine(8, 21, 17, 30)
    painter.drawLine(17, 30, 32, 11)
    painter.end()
    pm.save(str(path))
    return path.as_posix()


class ElidedLabel(QLabel):
    """One-line label that shortens long text in the middle instead of widening the window."""

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        width = self.contentsRect().width()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, width)
        painter.drawText(self.contentsRect(), Qt.AlignmentFlag.AlignVCenter, text)


class GameCard(QFrame):
    clicked = Signal(object)
    toggled = Signal(str, int)

    def __init__(self, game: GameEntry, selected: bool, is_current: bool, pixmap: QPixmap | None) -> None:
        super().__init__()
        self.game = game
        self.setFixedWidth(182)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_style(is_current)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        top_row = QHBoxLayout()
        self.chk = QCheckBox()
        self.chk.setChecked(selected)
        self.chk.stateChanged.connect(lambda state: self.toggled.emit(self.game.title_id, state))
        top_row.addWidget(self.chk)
        top_row.addStretch()
        enabled_cnt = sum(1 for f in game.files if f.enabled)
        self.badge_lbl = QLabel(f"{enabled_cnt}/{len(game.files)} file")
        self.badge_lbl.setStyleSheet("color: #aaa; font-size: 11px;")
        top_row.addWidget(self.badge_lbl)
        layout.addLayout(top_row)

        self.img_lbl = QLabel("No AVT")
        self.img_lbl.setFixedSize(164, 164)
        self.img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_lbl.setStyleSheet("background: #222; border-radius: 6px; color: #777;")
        if pixmap is not None:
            self.set_pixmap(pixmap)
        layout.addWidget(self.img_lbl)

        self.name_lbl = QLabel(game.name)
        self.name_lbl.setWordWrap(True)
        self.name_lbl.setMaximumHeight(38)
        self.name_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        layout.addWidget(self.name_lbl)

        types_str = " • ".join(sorted({f.primary_type for f in game.files})) or "-"
        types_lbl = QLabel(types_str)
        types_lbl.setStyleSheet("color: #888; font-size: 11px;")
        layout.addWidget(types_lbl)

    def _apply_style(self, is_current: bool) -> None:
        app = QApplication.instance()
        dark = app is None or app.property("theme_mode") != "light"
        border_color = "#3b82f6" if is_current else "#444"
        background = "#1e1e1e" if dark else "#ffffff"
        self.setStyleSheet(
            f"GameCard {{ border: 2px solid {border_color}; border-radius: 8px; background: {background}; }}"
        )

    def set_current(self, is_current: bool) -> None:
        self._apply_style(is_current)

    def set_pixmap(self, pm: QPixmap) -> None:
        self.img_lbl.setText("")
        self.img_lbl.setPixmap(
            pm.scaled(self.img_lbl.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )

    def refresh_badge(self) -> None:
        enabled_cnt = sum(1 for f in self.game.files if f.enabled)
        self.badge_lbl.setText(f"{enabled_cnt}/{len(self.game.files)} file")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.game)
        super().mousePressEvent(event)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Switch Metadata File Picker (Table & Grid)")
        self.resize(1520, 880)

        self.all_games: list[GameEntry] = []
        self.filtered_games: list[GameEntry] = []
        self.selected_game_ids: set[str] = set()
        self.current_game: GameEntry | None = None

        self.image_cache: dict[str, QPixmap] = {}
        self.requested_urls: set[str] = set()
        self._scan_worker: ScanWorker | None = None
        self._rescan_pending = False
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(200)
        self.search_timer.timeout.connect(self._apply_filters)
        self.url_to_rows: dict[str, list[int]] = {}
        self.url_to_cards: dict[str, list[GameCard]] = {}
        self.grid_cards: list[GameCard] = []

        self.thread_pool = QThreadPool.globalInstance()
        self._syncing_files_table = False
        self.settings = QSettings("dbibackend", "LibraryUI")
        self.root_dir = str(self.settings.value("library_root", ""))
        self.us_en_path = str(self.settings.value("us_en_path", str(Path(__file__).with_name("US.en.json"))))
        self.theme = str(self.settings.value("theme", "dark"))
        self.dbi_process: QProcess | None = None

        self._build_ui()
        if self.root_dir and Path(self.root_dir).is_dir():
            self._run_scan()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)

        nav = QHBoxLayout()
        self.btn_library_page = QPushButton("Thư viện")
        self.btn_settings_page = QPushButton("Cài đặt")
        self.theme_button = QPushButton()
        self.theme_button.clicked.connect(self._toggle_theme)
        title = QLabel("Kho game Switch")
        title.setObjectName("title")
        nav.addWidget(title)
        nav.addSpacing(20)
        nav.addWidget(self.btn_library_page)
        nav.addWidget(self.btn_settings_page)
        nav.addStretch()
        nav.addWidget(self.theme_button)
        root_layout.addLayout(nav)
        self.page_stack = QStackedWidget()
        root_layout.addWidget(self.page_stack, 1)
        library_page = QWidget()
        main_layout = QVBoxLayout(library_page)
        self.page_stack.addWidget(library_page)
        self.settings_page = QWidget()
        self.page_stack.addWidget(self.settings_page)
        self.btn_library_page.clicked.connect(lambda: self.page_stack.setCurrentIndex(0))
        self.btn_settings_page.clicked.connect(lambda: self.page_stack.setCurrentIndex(1))
        self._build_settings_page()

        # Thanh thao tác thư viện
        top_bar = QHBoxLayout()
        self.library_path_lbl = ElidedLabel()
        self.btn_scan = QPushButton("Quét")
        self.btn_scan.clicked.connect(self._run_scan)

        self.btn_copy_paths = QPushButton("Copy đường dẫn")
        self.btn_copy_paths.clicked.connect(self._copy_selected_file_paths)
        self.btn_dbi = QPushButton("Chạy DBI")
        self.btn_dbi.setObjectName("primary")
        self.btn_dbi.clicked.connect(self._toggle_dbi_server)

        self.copy_summary_lbl = QLabel("0 file sẵn sàng")

        top_bar.addWidget(self.library_path_lbl, 1)
        top_bar.addWidget(self.btn_scan)
        top_bar.addWidget(self.btn_copy_paths)
        top_bar.addWidget(self.btn_dbi)
        top_bar.addWidget(self.copy_summary_lbl)
        main_layout.addLayout(top_bar)

        # Bộ lọc tìm kiếm chuyên sâu
        filter_group = QFrame()
        filter_group.setObjectName("card")
        filter_layout = QHBoxLayout(filter_group)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Tên, Title ID, Publisher, tên file...")
        self.search_input.textChanged.connect(lambda _text: self.search_timer.start())

        self.category_combo = QComboBox()
        self.category_combo.addItem("Tất cả Category")
        self.category_combo.currentTextChanged.connect(self._apply_filters)

        self.lang_combo = QComboBox()
        self.lang_combo.addItem("Tất cả Ngôn ngữ")
        self.lang_combo.currentTextChanged.connect(self._apply_filters)

        self.type_combo = QComboBox()
        self.type_combo.addItems(["Tất cả Type", "Base", "Update", "DLC", "Unknown"])
        self.type_combo.currentTextChanged.connect(self._apply_filters)

        self.rating_spin = QSpinBox()
        self.rating_spin.setRange(0, 18)
        self.rating_spin.setPrefix("Rating >= ")
        self.rating_spin.valueChanged.connect(self._apply_filters)

        self.unknown_only_chk = QCheckBox("Chỉ Unknown Game")
        self.unknown_only_chk.stateChanged.connect(self._apply_filters)

        filter_layout.addWidget(self.search_input, 2)
        filter_layout.addWidget(self.category_combo)
        filter_layout.addWidget(self.lang_combo)
        filter_layout.addWidget(self.type_combo)
        filter_layout.addWidget(self.rating_spin)
        filter_layout.addWidget(self.unknown_only_chk)
        main_layout.addWidget(filter_group)

        # Splitter chính: Trái (Table/Grid) | Phải (chi tiết + chỉnh sửa bật/tắt file)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)

        sel_bar = QHBoxLayout()
        self.btn_view_table = QPushButton("Table")
        self.btn_view_table.setCheckable(True)
        self.btn_view_table.setChecked(True)
        self.btn_view_table.clicked.connect(lambda: self._switch_view(0))

        self.btn_view_grid = QPushButton("Grid")
        self.btn_view_grid.setCheckable(True)
        self.btn_view_grid.clicked.connect(lambda: self._switch_view(1))

        btn_sel_f = QPushButton("Chọn tất cả đang lọc")
        btn_sel_f.clicked.connect(self._select_filtered)
        btn_clear_s = QPushButton("Bỏ chọn game")
        btn_clear_s.clicked.connect(self._clear_selection)

        btn_toggle_base = QPushButton("Bật Base / Tắt khác")
        btn_toggle_base.clicked.connect(lambda: self._bulk_set_type_enabled({"Base"}, True, disable_others=True))
        btn_enable_all_types = QPushButton("Bật hết Base/Update/DLC")
        btn_enable_all_types.clicked.connect(lambda: self._bulk_set_type_enabled({"Base", "Update", "DLC", "Unknown"}, True))

        sel_bar.addWidget(self.btn_view_table)
        sel_bar.addWidget(self.btn_view_grid)
        sel_bar.addSpacing(8)
        sel_bar.addWidget(btn_sel_f)
        sel_bar.addWidget(btn_clear_s)
        sel_bar.addWidget(btn_toggle_base)
        sel_bar.addWidget(btn_enable_all_types)
        sel_bar.addStretch()
        left_layout.addLayout(sel_bar)

        self.view_stack = QStackedWidget()

        # Page 0: Table
        self.game_table = QTableWidget(0, 6)
        self.game_table.setHorizontalHeaderLabels(["Chọn", "AVT", "Tên game", "Title ID", "Files", "Loại"])
        self.game_table.setIconSize(QSize(48, 48))
        self.game_table.verticalHeader().setDefaultSectionSize(56)
        self.game_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.game_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.game_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.game_table.currentCellChanged.connect(self._on_game_row_changed)
        for table in (self.game_table,):
            table.verticalHeader().setVisible(False)
            table.setShowGrid(False)
        self.view_stack.addWidget(self.game_table)

        # Page 1: Grid
        self.grid_scroll = QScrollArea()
        self.grid_scroll.setWidgetResizable(True)
        self.grid_container = QWidget()
        self.grid_layout = QGridLayout(self.grid_container)
        self.grid_layout.setSpacing(12)
        self.grid_layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.grid_scroll.setWidget(self.grid_container)
        self.view_stack.addWidget(self.grid_scroll)

        left_layout.addWidget(self.view_stack)
        splitter.addWidget(left_widget)

        # Panel phải: Avatar + Metadata + Chỉnh sửa bật/tắt file (Base/Update/DLC)
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        top_info = QHBoxLayout()
        self.detail_avatar = QLabel("AVT")
        self.detail_avatar.setFixedSize(112, 112)
        self.detail_avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail_avatar.setStyleSheet("border: 1px solid #666; border-radius: 6px;")

        info_form = QFormLayout()
        self.lbl_name = QLabel("-")
        self.lbl_name.setWordWrap(True)
        self.lbl_tid = QLabel("-")
        self.lbl_pub = QLabel("-")
        self.lbl_cat = QLabel("-")
        info_form.addRow("Game:", self.lbl_name)
        info_form.addRow("Title ID:", self.lbl_tid)
        info_form.addRow("Publisher:", self.lbl_pub)
        info_form.addRow("Category:", self.lbl_cat)

        top_info.addWidget(self.detail_avatar)
        top_info.addLayout(info_form, 1)
        right_layout.addLayout(top_info)

        files_box = QGroupBox("File của game")
        files_layout = QVBoxLayout(files_box)

        quick_row = QHBoxLayout()
        self.chk_filter_base = QCheckBox("Base")
        self.chk_filter_update = QCheckBox("Update")
        self.chk_filter_dlc = QCheckBox("DLC")
        self.chk_filter_unknown = QCheckBox("Unknown")
        for cb in (self.chk_filter_base, self.chk_filter_update, self.chk_filter_dlc, self.chk_filter_unknown):
            cb.setChecked(True)
            cb.stateChanged.connect(self._apply_type_checkboxes_to_current_game)

        quick_row.addWidget(QLabel("Bật nhanh:"))
        quick_row.addWidget(self.chk_filter_base)
        quick_row.addWidget(self.chk_filter_update)
        quick_row.addWidget(self.chk_filter_dlc)
        quick_row.addWidget(self.chk_filter_unknown)
        quick_row.addStretch()
        files_layout.addLayout(quick_row)

        self.files_table = QTableWidget(0, 5)
        self.files_table.setHorizontalHeaderLabels(["Bật", "Tên file", "Type", "Version", "Đường dẫn"])
        self.files_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.files_table.cellChanged.connect(self._on_file_cell_changed)
        self.files_table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files_table.setWordWrap(False)
        self.files_table.setColumnWidth(0, 44)
        self.files_table.setColumnWidth(2, 100)
        self.files_table.setColumnWidth(3, 80)
        self.files_table.setColumnWidth(4, 160)
        files_layout.addWidget(self.files_table)

        right_layout.addWidget(files_box, 2)

        self.json_preview = QPlainTextEdit()
        self.json_preview.setReadOnly(True)
        self.json_preview.setMaximumHeight(160)
        self.json_preview.setVisible(False)
        btn_json = QPushButton("Xem JSON")
        btn_json.setCheckable(True)
        btn_json.toggled.connect(self.json_preview.setVisible)
        right_layout.addWidget(btn_json, 0, Qt.AlignmentFlag.AlignLeft)
        right_layout.addWidget(self.json_preview)

        splitter.addWidget(right_widget)
        splitter.setSizes([860, 640])
        main_layout.addWidget(splitter, 1)

        dock = QFrame()
        dock.setObjectName("card")
        dock_layout = QGridLayout(dock)
        dock_layout.setContentsMargins(16, 12, 16, 12)
        dock_layout.setHorizontalSpacing(28)

        self.status_lbl = ElidedLabel("Sẵn sàng.")
        self.file_bar = QProgressBar()
        self.total_bar = QProgressBar()
        for bar in (self.file_bar, self.total_bar):
            bar.setRange(0, 1000)
            bar.setFixedHeight(18)
        self.file_bar.setFormat("File hiện tại  %p%")
        self.total_bar.setFormat("Tổng  %p%")
        dock_layout.addWidget(self.status_lbl, 0, 0)
        dock_layout.addWidget(self.file_bar, 1, 0)
        dock_layout.addWidget(self.total_bar, 2, 0)
        dock_layout.setColumnStretch(0, 1)

        def stat(column: int, caption: str) -> QLabel:
            head = QLabel(caption)
            head.setObjectName("muted")
            value = QLabel("—")
            value.setObjectName("stat")
            value.setMinimumWidth(110)
            dock_layout.addWidget(head, 0, column)
            dock_layout.addWidget(value, 1, column, 2, 1)
            return value

        self.dbi_eta_lbl = stat(1, "Còn lại")
        self.dbi_finish_lbl = stat(2, "Xong lúc")
        self.dbi_elapsed_lbl = stat(3, "Đã chạy")
        self.dbi_speed_lbl = stat(4, "Tốc độ")

        self.progress = QProgressBar()
        self.progress.setMaximumWidth(200)
        self.progress.setVisible(False)
        dock_layout.addWidget(self.progress, 3, 0)
        main_layout.addWidget(dock)

        self.started_at: float | None = None
        self.last_progress_at = 0.0
        self.eta_seconds: float | None = None
        self.clock = QTimer(self)
        self.clock.setInterval(1000)
        self.clock.timeout.connect(self._tick)
        self._refresh_library_path_label()
        self._apply_theme()

    def _build_settings_page(self) -> None:
        layout = QVBoxLayout(self.settings_page)
        layout.addWidget(QLabel("Thiết lập thư viện"))
        layout.addWidget(QLabel("Cấu hình một lần; ứng dụng sẽ ghi nhớ các đường dẫn này."))
        theme_row = QHBoxLayout()
        theme_row.addWidget(QLabel("Giao diện:"))
        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Tối", "dark")
        self.theme_combo.addItem("Sáng", "light")
        self.theme_combo.setCurrentIndex(0 if self.theme == "dark" else 1)
        self.theme_combo.currentIndexChanged.connect(self._theme_setting_changed)
        theme_row.addWidget(self.theme_combo)
        theme_row.addStretch()
        layout.addLayout(theme_row)
        form = QFormLayout()
        root_row = QHBoxLayout()
        self.root_dir_input = QLineEdit(self.root_dir)
        self.root_dir_input.setPlaceholderText("Thư mục chứa game và metadata.json")
        btn_dir = QPushButton("Duyệt…")
        btn_dir.clicked.connect(self._pick_root_dir)
        root_row.addWidget(self.root_dir_input, 1)
        root_row.addWidget(btn_dir)
        form.addRow("Thư mục thư viện:", root_row)
        us_row = QHBoxLayout()
        self.us_en_input = QLineEdit(self.us_en_path)
        btn_us = QPushButton("Duyệt…")
        btn_us.clicked.connect(self._pick_us_en)
        us_row.addWidget(self.us_en_input, 1)
        us_row.addWidget(btn_us)
        form.addRow("Cơ sở dữ liệu US.en.json:", us_row)
        layout.addLayout(form)
        self.btn_save_settings = QPushButton("Lưu cài đặt")
        self.btn_save_settings.clicked.connect(self._save_settings)
        layout.addWidget(self.btn_save_settings)
        layout.addStretch()

    def _theme_setting_changed(self, index: int) -> None:
        self.theme = str(self.theme_combo.itemData(index))
        self.settings.setValue("theme", self.theme)
        self._apply_theme()

    def _toggle_theme(self) -> None:
        self.theme = "light" if self.theme == "dark" else "dark"
        self.theme_combo.setCurrentIndex(1 if self.theme == "light" else 0)

    def _apply_theme(self) -> None:
        app = QApplication.instance()
        if app is None:
            return
        is_dark = self.theme == "dark"
        app.setProperty("theme_mode", self.theme)
        if is_dark:
            colors = {"bg": "#17191d", "panel": "#22252a", "text": "#e7e9ed", "muted": "#aeb4bf", "border": "#3a3f48", "input": "#1d2025", "accent": "#4f8cff"}
        else:
            colors = {"bg": "#f4f6f9", "panel": "#ffffff", "text": "#20242b", "muted": "#626b78", "border": "#cbd2dc", "input": "#ffffff", "accent": "#2563eb"}
        app.setStyleSheet(f"""
            QWidget {{ background: {colors['bg']}; color: {colors['text']}; font-size: 13px; }}
            QLabel, QCheckBox {{ background: transparent; }}
            QLabel#title {{ font-size: 20px; font-weight: 700; }}
            QLabel#muted {{ color: {colors['muted']}; font-size: 12px; }}
            QLabel#stat {{ font-size: 24px; font-weight: 600; }}
            QFrame#card, QGroupBox {{ background: {colors['panel']}; border: 1px solid {colors['border']}; border-radius: 10px; }}
            QFrame#card QWidget {{ background: transparent; }}
            QGroupBox {{ margin-top: 18px; padding: 8px; }}
            QGroupBox::title {{ subcontrol-origin: margin; left: 4px; }}
            QPushButton {{ background: {colors['panel']}; border: 1px solid {colors['border']}; border-radius: 6px; padding: 7px 14px; }}
            QPushButton:hover, QPushButton:focus {{ border-color: {colors['accent']}; }}
            QPushButton:checked, QPushButton#primary {{ background: {colors['accent']}; border-color: {colors['accent']}; color: white; font-weight: 600; }}
            QCheckBox {{ spacing: 8px; min-height: 30px; }}
            QCheckBox::indicator {{ width: 20px; height: 20px; border: 2px solid {colors['muted']}; border-radius: 5px; background: {colors['input']}; }}
            QCheckBox::indicator:hover {{ border-color: {colors['accent']}; }}
            QCheckBox::indicator:checked {{ background: {colors['accent']}; border-color: {colors['accent']}; image: url("{check_icon_path()}"); }}
            QTableWidget QWidget {{ background: transparent; }}
            QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {{ background: {colors['input']}; border: 1px solid {colors['border']}; border-radius: 6px; padding: 6px; }}
            QTableWidget {{ background: {colors['input']}; border: 1px solid {colors['border']}; border-radius: 8px; selection-background-color: {colors['accent']}; selection-color: white; }}
            QHeaderView::section {{ background: {colors['panel']}; color: {colors['muted']}; padding: 8px; border: 0; }}
            QProgressBar {{ background: {colors['input']}; border: 0; border-radius: 4px; text-align: center; }}
            QProgressBar::chunk {{ background: {colors['accent']}; border-radius: 4px; }}
            QScrollArea {{ border: 0; }}
        """)
        self.theme_button.setText("☀ Giao diện sáng" if is_dark else "☾ Giao diện tối")
        for card in self.grid_cards:
            card._apply_style(card.game is self.current_game)

    def _refresh_library_path_label(self) -> None:
        self.library_path_lbl.setText(f"Thư viện: {self.root_dir or 'Chưa cấu hình (mở Cài đặt)'}")

    def _save_settings(self) -> None:
        root_dir = self.root_dir_input.text().strip()
        if root_dir and not Path(root_dir).is_dir():
            QMessageBox.warning(self, "Thư mục không hợp lệ", "Thư mục thư viện không tồn tại.")
            return
        us_path = self.us_en_input.text().strip()
        if us_path and not Path(us_path).is_file():
            QMessageBox.warning(self, "Tệp không hợp lệ", "Không tìm thấy tệp US.en.json.")
            return
        self.root_dir, self.us_en_path = root_dir, us_path
        self.settings.setValue("library_root", root_dir)
        self.settings.setValue("us_en_path", us_path)
        self._refresh_library_path_label()
        self.page_stack.setCurrentIndex(0)
        if root_dir:
            self._run_scan()

    def _switch_view(self, index: int) -> None:
        self.btn_view_table.setChecked(index == 0)
        self.btn_view_grid.setChecked(index == 1)
        self.view_stack.setCurrentIndex(index)
        if index == 1:
            self._render_grid_view()

    def _pick_root_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Chọn thư mục gốc")
        if path:
            self.root_dir_input.setText(path)
            auto_us = Path(path) / "US.en.json"
            if auto_us.is_file() and self.us_en_input.text().strip() == str(Path(__file__).with_name("US.en.json")):
                self.us_en_input.setText(str(auto_us))

    def _pick_us_en(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Chọn US.en.json", "", "JSON (*.json)")
        if path:
            self.us_en_input.setText(path)

    def _run_scan(self) -> None:
        root_text = self.root_dir
        if not root_text:
            self.page_stack.setCurrentIndex(1)
            QMessageBox.information(self, "Chưa cấu hình thư viện", "Chọn thư mục thư viện trong trang Cài đặt rồi lưu một lần.")
            return
        root_dir = Path(root_text)
        if not root_dir.is_dir():
            QMessageBox.warning(self, "Không hợp lệ", "Thư mục không tồn tại.")
            return
        us_path = Path(self.us_en_path) if self.us_en_path else None

        if self._scan_worker is not None:
            self._rescan_pending = True
            return

        self.btn_scan.setEnabled(False)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.status_lbl.setText("Đang quét thư viện…")

        self._scan_worker = ScanWorker(root_dir, us_path)
        self._scan_worker.signals.done.connect(self._on_scan_done)
        self._scan_worker.signals.failed.connect(self._on_scan_failed)
        self.thread_pool.start(self._scan_worker)

    def _finish_scan(self) -> bool:
        self._scan_worker = None
        self.btn_scan.setEnabled(True)
        self.progress.setVisible(False)
        if self._rescan_pending:
            self._rescan_pending = False
            self._run_scan()
            return False
        return True

    def _on_scan_done(self, games: list[GameEntry]) -> None:
        if not self._finish_scan():
            return
        self.all_games = games
        self.selected_game_ids.clear()
        self.current_game = None
        self._rebuild_filters()
        self._apply_filters()
        self.status_lbl.setText(f"Đã quét {len(self.all_games)} game.")

    def _on_scan_failed(self, message: str) -> None:
        if self._finish_scan():
            self.status_lbl.setText(f"Quét lỗi: {message}")

    def _rebuild_filters(self) -> None:
        cats = sorted({c for g in self.all_games for c in g.category})
        langs = sorted({l for g in self.all_games for l in g.languages})

        self.category_combo.blockSignals(True)
        self.category_combo.clear()
        self.category_combo.addItem("Tất cả Category")
        self.category_combo.addItems(cats)
        self.category_combo.blockSignals(False)

        self.lang_combo.blockSignals(True)
        self.lang_combo.clear()
        self.lang_combo.addItem("Tất cả Ngôn ngữ")
        self.lang_combo.addItems(langs)
        self.lang_combo.blockSignals(False)

    def _apply_filters(self) -> None:
        q = self.search_input.text().strip().lower()
        cat = self.category_combo.currentText()
        lang = self.lang_combo.currentText()
        ftype = self.type_combo.currentText()
        min_rating = self.rating_spin.value()
        unknown_only = self.unknown_only_chk.isChecked()

        out: list[GameEntry] = []
        for g in self.all_games:
            if unknown_only and g.name != "Unknown Game":
                continue
            if cat != "Tất cả Category" and cat not in g.category:
                continue
            if lang != "Tất cả Ngôn ngữ" and lang not in g.languages:
                continue
            if min_rating > 0 and (g.rating is None or g.rating < min_rating):
                continue

            types_set = {f.primary_type for f in g.files}
            if ftype != "Tất cả Type" and ftype not in types_set:
                continue

            if q:
                haystack = " ".join([
                    g.title_id,
                    g.name,
                    g.publisher or "",
                    " ".join(f.name for f in g.files),
                ]).lower()
                if q not in haystack:
                    continue
            out.append(g)

        self.filtered_games = out
        self._render_views()

    def _render_views(self) -> None:
        self._render_game_table()
        if self.filtered_games:
            if self.current_game not in self.filtered_games:
                self.current_game = self.filtered_games[0]
            self.game_table.blockSignals(True)
            self.game_table.selectRow(self.filtered_games.index(self.current_game))
            self.game_table.blockSignals(False)
            self._show_game_detail(self.current_game)
        self._render_grid_view()
        self._update_copy_summary()

    def _render_game_table(self) -> None:
        self.url_to_rows.clear()
        self.game_table.blockSignals(True)
        self.game_table.setRowCount(len(self.filtered_games))

        for row, g in enumerate(self.filtered_games):
            chk = QCheckBox()
            chk.setChecked(g.title_id in self.selected_game_ids)
            chk.stateChanged.connect(lambda state, tid=g.title_id: self._toggle_game_select(tid, state))

            cell_w = QWidget()
            lay = QHBoxLayout(cell_w)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(chk)
            self.game_table.setCellWidget(row, 0, cell_w)

            avt_item = QTableWidgetItem()
            avt_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if g.icon_url and g.icon_url in self.image_cache:
                pm = self.image_cache[g.icon_url]
                avt_item.setIcon(pm.scaled(48, 48, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
            elif g.icon_url:
                avt_item.setText("...")
                self.url_to_rows.setdefault(g.icon_url, []).append(row)
                self._request_image(g.icon_url)
            else:
                avt_item.setText("-")
            self.game_table.setItem(row, 1, avt_item)

            types_str = ", ".join(sorted({f.primary_type for f in g.files}))
            enabled_cnt = sum(1 for f in g.files if f.enabled)
            self.game_table.setItem(row, 2, QTableWidgetItem(g.name))
            self.game_table.setItem(row, 3, QTableWidgetItem(g.title_id))
            self.game_table.setItem(row, 4, QTableWidgetItem(f"{enabled_cnt}/{len(g.files)}"))
            self.game_table.setItem(row, 5, QTableWidgetItem(types_str or "-"))
        self.game_table.blockSignals(False)

    def _render_grid_view(self) -> None:
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.grid_cards.clear()
        self.url_to_cards.clear()
        if self.view_stack.currentIndex() != 1:
            return

        cols = 4
        for idx, g in enumerate(self.filtered_games):
            pm = self.image_cache.get(g.icon_url) if g.icon_url else None

            card = GameCard(
                game=g,
                selected=g.title_id in self.selected_game_ids,
                is_current=(self.current_game is not None and g.title_id == self.current_game.title_id),
                pixmap=pm,
            )
            card.clicked.connect(self._on_grid_card_clicked)
            card.toggled.connect(self._toggle_game_select)

            if g.icon_url and pm is None:
                self.url_to_cards.setdefault(g.icon_url, []).append(card)
                self._request_image(g.icon_url)

            self.grid_cards.append(card)
            self.grid_layout.addWidget(card, idx // cols, idx % cols)

    def _request_image(self, url: str) -> None:
        if url in self.requested_urls:
            return
        self.requested_urls.add(url)
        worker = ImageWorker(url)
        worker.signals.loaded.connect(self._on_image_loaded)
        self.thread_pool.start(worker)

    def _on_image_loaded(self, url: str, data: bytes) -> None:
        pm = QPixmap()
        if not pm.loadFromData(data):
            return
        self.image_cache[url] = pm

        scaled_icon = pm.scaled(48, 48, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        for row in self.url_to_rows.get(url, []):
            if row < self.game_table.rowCount():
                item = self.game_table.item(row, 1)
                if item:
                    item.setText("")
                    item.setIcon(scaled_icon)

        for card in self.url_to_cards.get(url, []):
            card.set_pixmap(pm)

        if self.current_game and self.current_game.icon_url == url:
            self.detail_avatar.setPixmap(
                pm.scaled(self.detail_avatar.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )

    def _on_grid_card_clicked(self, game: GameEntry) -> None:
        self.current_game = game
        for c in self.grid_cards:
            c.set_current(c.game.title_id == game.title_id)
        self._show_game_detail(game)

    def _toggle_game_select(self, tid: str, state: int) -> None:
        if Qt.CheckState(state) == Qt.CheckState.Checked:
            self.selected_game_ids.add(tid)
        else:
            self.selected_game_ids.discard(tid)
        self._update_copy_summary()

    def _select_filtered(self) -> None:
        for g in self.filtered_games:
            self.selected_game_ids.add(g.title_id)
        self._render_views()

    def _clear_selection(self) -> None:
        self.selected_game_ids.clear()
        self._render_views()

    def _bulk_set_type_enabled(self, allowed: set[str], value: bool, disable_others: bool = False) -> None:
        target_games = [g for g in self.all_games if g.title_id in self.selected_game_ids] or self.filtered_games
        for g in target_games:
            for f in g.files:
                if f.primary_type in allowed:
                    f.enabled = value
                elif disable_others:
                    f.enabled = False
        self._render_views()

    def _on_game_row_changed(self, row: int, _c: int, _pr: int, _pc: int) -> None:
        if 0 <= row < len(self.filtered_games):
            self.current_game = self.filtered_games[row]
            self._show_game_detail(self.current_game)

    def _show_game_detail(self, g: GameEntry) -> None:
        self.lbl_name.setText(g.name)
        self.lbl_tid.setText(g.title_id)
        self.lbl_pub.setText(g.publisher or "-")
        self.lbl_cat.setText(", ".join(g.category) or "-")

        self.detail_avatar.setPixmap(QPixmap())
        self.detail_avatar.setText("No AVT")
        if g.icon_url and g.icon_url in self.image_cache:
            pm = self.image_cache[g.icon_url]
            self.detail_avatar.setPixmap(
                pm.scaled(self.detail_avatar.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )

        self._syncing_files_table = True
        self.files_table.setRowCount(len(g.files))
        for row, f in enumerate(g.files):
            chk = QCheckBox()
            chk.setChecked(f.enabled)
            chk.stateChanged.connect(lambda state, file_obj=f: self._on_file_enabled_changed(file_obj, state))

            cw = QWidget()
            lay = QHBoxLayout(cw)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(chk)
            self.files_table.setCellWidget(row, 0, cw)

            name_item = QTableWidgetItem(f.name)
            name_item.setToolTip(f.name)
            self.files_table.setItem(row, 1, name_item)

            type_combo = QComboBox()
            type_combo.addItems(["Base", "Update", "DLC", "Unknown"])
            type_combo.setCurrentText(f.primary_type)
            type_combo.currentTextChanged.connect(lambda val, file_obj=f: self._on_file_type_changed(file_obj, val))
            self.files_table.setCellWidget(row, 2, type_combo)

            ver_item = QTableWidgetItem(f.version or "")
            self.files_table.setItem(row, 3, ver_item)
            path_item = QTableWidgetItem(str(f.full_path))
            path_item.setToolTip(str(f.full_path))
            self.files_table.setItem(row, 4, path_item)
        self._syncing_files_table = False

        self.json_preview.setPlainText(json.dumps(g.to_dict(only_enabled_files=True), ensure_ascii=False, indent=2))

    def _on_file_enabled_changed(self, f: FileEntry, state: int) -> None:
        f.enabled = Qt.CheckState(state) == Qt.CheckState.Checked
        self._update_copy_summary()
        if self.current_game:
            enabled_cnt = sum(1 for item in self.current_game.files if item.enabled)
            for row, g in enumerate(self.filtered_games):
                if g.title_id == self.current_game.title_id:
                    self.game_table.setItem(row, 4, QTableWidgetItem(f"{enabled_cnt}/{len(g.files)}"))
                    break
            for card in self.grid_cards:
                if card.game.title_id == self.current_game.title_id:
                    card.refresh_badge()
                    break
            self.json_preview.setPlainText(json.dumps(self.current_game.to_dict(only_enabled_files=True), ensure_ascii=False, indent=2))

    def _on_file_type_changed(self, f: FileEntry, new_type: str) -> None:
        if not f.contents:
            f.contents.append({"title_id": "", "type": new_type})
        else:
            f.contents[0]["type"] = new_type
        self._on_file_enabled_changed(f, Qt.CheckState.Checked.value if f.enabled else Qt.CheckState.Unchecked.value)

    def _on_file_cell_changed(self, row: int, col: int) -> None:
        if self._syncing_files_table or col != 3 or not self.current_game:
            return
        if 0 <= row < len(self.current_game.files):
            txt = self.files_table.item(row, 3).text().strip()
            self.current_game.files[row].version = txt or None
            self.json_preview.setPlainText(json.dumps(self.current_game.to_dict(only_enabled_files=True), ensure_ascii=False, indent=2))

    def _apply_type_checkboxes_to_current_game(self) -> None:
        if self._syncing_files_table or not self.current_game:
            return
        allowed = set()
        if self.chk_filter_base.isChecked():
            allowed.add("Base")
        if self.chk_filter_update.isChecked():
            allowed.add("Update")
        if self.chk_filter_dlc.isChecked():
            allowed.add("DLC")
        if self.chk_filter_unknown.isChecked():
            allowed.add("Unknown")

        for f in self.current_game.files:
            f.enabled = f.primary_type in allowed
        self._show_game_detail(self.current_game)
        self._update_copy_summary()

    def _collect_enabled_paths(self) -> list[str]:
        games = [g for g in self.all_games if g.title_id in self.selected_game_ids]
        if not games and self.current_game:
            games = [self.current_game]

        paths: list[str] = []
        seen: set[str] = set()
        for g in games:
            for f in g.files:
                if f.enabled:
                    p = str(f.full_path)
                    if p not in seen:
                        seen.add(p)
                        paths.append(p)
        return paths

    def _update_copy_summary(self) -> None:
        count = len(self._collect_enabled_paths())
        self.copy_summary_lbl.setText(f"{count} file sẵn sàng copy")

    def _copy_selected_file_paths(self) -> None:
        paths = self._collect_enabled_paths()
        if not paths:
            QMessageBox.information(self, "Không có file", "Chưa có file nào được bật để copy.")
            return
        QApplication.clipboard().setText("\n".join(paths))
        self.status_lbl.setText(f"Đã copy {len(paths)} đường dẫn file vào clipboard.")

    def _toggle_dbi_server(self) -> None:
        if self.dbi_process and self.dbi_process.state() != QProcess.ProcessState.NotRunning:
            self.status_lbl.setText("Đang dừng DBI server…")
            self.dbi_process.terminate()
            process = self.dbi_process
            QTimer.singleShot(1500, process, process.kill)
            return

        paths = self._collect_enabled_paths()
        if not paths:
            QMessageBox.information(self, "Chưa chọn file", "Hãy chọn game và bật ít nhất một file trước khi chạy DBI.")
            return

        script = Path(__file__).with_name("dbibackend.py")
        if not script.is_file():
            QMessageBox.critical(self, "Thiếu backend", f"Không tìm thấy {script}")
            return

        process = QProcess(self)
        self.dbi_process = process
        process.setProgram(sys.executable)
        process.setArguments(["-u", str(script), "--files", *paths])
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.readyReadStandardOutput.connect(self._read_dbi_output)
        process.started.connect(lambda: self._set_dbi_running(True))
        process.finished.connect(self._on_dbi_finished)
        process.errorOccurred.connect(lambda _error: self._on_dbi_error())
        self.status_lbl.setText(f"Đang khởi chạy DBI với {len(paths)} file…")
        process.start()

    def _set_dbi_running(self, running: bool) -> None:
        self.btn_dbi.setText("Dừng DBI" if running else "Chạy DBI")
        if running:
            self.started_at, self.eta_seconds = None, None
            self.file_bar.setValue(0)
            self.total_bar.setValue(0)
            for label in (self.dbi_eta_lbl, self.dbi_finish_lbl, self.dbi_elapsed_lbl, self.dbi_speed_lbl):
                label.setText("—")
            self.status_lbl.setText("Đang chờ Switch. Cắm USB và mở DBI trên máy.")
            self.clock.start()
        else:
            self.clock.stop()
            for label in (self.dbi_eta_lbl, self.dbi_finish_lbl, self.dbi_speed_lbl):
                label.setText("—")

    def _tick(self) -> None:
        if self.started_at is None:
            return
        now = time.monotonic()
        self.dbi_elapsed_lbl.setText(self._format_duration(now - self.started_at))
        idle = now - self.last_progress_at
        if idle > 3:
            self.dbi_speed_lbl.setText("Tạm nghỉ")
            self.dbi_eta_lbl.setText("—")
            self.dbi_finish_lbl.setText("—")
        elif self.eta_seconds is not None:
            self.dbi_eta_lbl.setText(self._format_duration(self.eta_seconds - idle))

    def _read_dbi_output(self) -> None:
        if not self.dbi_process:
            return
        while self.dbi_process.canReadLine():
            line = bytes(self.dbi_process.readLine()).decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("DBI_PROGRESS "):
                try:
                    progress = json.loads(line[len("DBI_PROGRESS "):])
                    speed = float(progress["speed"])
                    eta = progress["eta"]
                    done, total = progress["done"], progress["total_size"]
                    file_done, file_size = progress["file_done"], progress["file_size"]
                    now = time.monotonic()
                    self.last_progress_at = now
                    self.started_at = now - float(progress["elapsed"])
                    self.eta_seconds = eta
                    self.file_bar.setValue(int(1000 * file_done / max(file_size, 1)))
                    self.total_bar.setValue(int(1000 * done / max(total, 1)))
                    self.dbi_speed_lbl.setText(self._format_speed(speed))
                    self.dbi_eta_lbl.setText(self._format_duration(eta))
                    self.dbi_finish_lbl.setText(
                        "—" if eta is None else time.strftime("%H:%M", time.localtime(time.time() + eta))
                    )
                    self.dbi_elapsed_lbl.setText(self._format_duration(progress["elapsed"]))
                    self.status_lbl.setText(
                        f"Đang gửi {progress['file']}  ({self._format_size(done)} / {self._format_size(total)})"
                    )
                except (KeyError, TypeError, ValueError):
                    self.status_lbl.setText(line)
            elif line.strip():
                self.status_lbl.setText(line.strip())

    @staticmethod
    def _format_speed(bytes_per_second: float) -> str:
        value = max(0, bytes_per_second)
        for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
            if value < 1024 or unit == "GB/s":
                return f"{value:.1f} {unit}"
            value /= 1024

    @staticmethod
    def _format_size(byte_count: int) -> str:
        value = max(0, byte_count)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                return f"{value:.1f} {unit}"
            value /= 1024

    @staticmethod
    def _format_duration(seconds: Any) -> str:
        if seconds is None:
            return "—"
        try:
            remaining = max(0, math.ceil(float(seconds)))
        except (TypeError, ValueError, OverflowError):
            return "—"
        hours, remaining = divmod(remaining, 3600)
        minutes, secs = divmod(remaining, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

    def _on_dbi_finished(self, exit_code: int, _exit_status) -> None:
        self._read_dbi_output()
        self._set_dbi_running(False)
        self.status_lbl.setText(f"DBI server đã dừng (mã {exit_code}).")

    def _on_dbi_error(self) -> None:
        self._set_dbi_running(False)
        if self.dbi_process:
            self.status_lbl.setText(f"Không chạy được DBI backend: {self.dbi_process.errorString()}")

    def closeEvent(self, event) -> None:
        if self.dbi_process and self.dbi_process.state() != QProcess.ProcessState.NotRunning:
            self.dbi_process.kill()
            self.dbi_process.waitForFinished(1000)
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()