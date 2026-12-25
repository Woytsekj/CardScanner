import glob
import os
import platform
import sys
from pathlib import Path
import cv2
import numpy as np
import requests
import traceback
import faulthandler
import re
import shlex
import time

try:
    # Include all Python thread stacks if ROCm/OpenCV/Qt aborts natively.
    faulthandler.enable(all_threads=True)
except Exception:
    pass
from datetime import datetime, timezone

from PySide6.QtCore import Qt, QSize, QTimer, QEvent, QSettings, QPointF, QThread, Signal
from PySide6.QtGui import (
    QImage, QPixmap, QFont, QKeyEvent, QIcon, QPainter, QColor, QKeySequence,
    QLinearGradient,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPushButton,
    QPlainTextEdit, QSizePolicy, QSpinBox, QSplitter, QVBoxLayout, QWidget,
    QToolButton, QMenu, QKeySequenceEdit
)

def _load_per_user_environment():
    """Load safe KEY=value settings for a frozen Windows install without shell execution."""
    if os.name != "nt":
        return
    app_data = os.environ.get("APPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Roaming"
    )
    config_file = Path(app_data) / "CardScanner" / "scanner.env"
    try:
        lines = config_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        if "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        try:
            parts = shlex.split(raw_value.strip(), comments=False, posix=True)
        except ValueError:
            continue
        value = parts[0] if parts else ""
        os.environ.setdefault(key, value)


_load_per_user_environment()


import scanner_engine as eng
from scanner_tracking import (
    candidate_continuity,
    is_portrait_card_rect,
    order_portrait_quad,
    select_outer_card_candidate,
    smooth_corners,
)


def _read_packaged_text(filename, fallback):
    try:
        value = Path(__file__).with_name(filename).read_text(encoding="utf-8").strip()
        return value or fallback
    except OSError:
        return fallback


APP_VERSION = _read_packaged_text("VERSION", "development")
APP_BUILD = _read_packaged_text("BUILD_INFO", "source checkout")


LOCAL_OWNER_FALLBACK = [
    x.strip() for x in os.environ.get(
        "MTG_SCANNER_OWNERS", "Me,Trade Binder,Friend"
    ).split(",") if x.strip()
]
if not LOCAL_OWNER_FALLBACK:
    LOCAL_OWNER_FALLBACK = ["Me"]


def discover_camera_sources():
    """Discover Linux V4L2 devices or probe native camera indexes on Windows/macOS."""
    cameras = []
    system = platform.system().casefold()
    if system in {"windows", "darwin"}:
        try:
            probe_count = max(
                1, min(16, int(os.environ.get("MTG_SCANNER_CAMERA_PROBE_COUNT", "10")))
            )
        except (TypeError, ValueError):
            probe_count = 10

        for index in range(probe_count):
            backend_name = eng.probe_camera_source(index)
            if backend_name:
                cameras.append((f"Camera {index} ({backend_name})", str(index)))
        return cameras

    paths = sorted(
        glob.glob("/dev/video[0-9]*"),
        key=lambda path: int(Path(path).name[5:]) if Path(path).name[5:].isdigit() else 9999,
    )
    for path in paths:
        node_name = Path(path).name
        name_file = Path("/sys/class/video4linux") / node_name / "name"
        try:
            device_name = name_file.read_text(encoding="utf-8").strip()
        except OSError:
            device_name = node_name
        label = f"{device_name} ({path})" if device_name else path
        cameras.append((label, path))
    return cameras


def fetch_scanner_options():
    """Load normalized person/account mappings and physical storage locations."""
    return eng.fetch_scanner_options()


def _compact_collector(value):
    value = str(value or "").strip().lower().replace(" ", "")
    if not value:
        return ""
    if "/" in value:
        value = value.split("/", 1)[0]
    if value.isdigit():
        return value.lstrip("0") or "0"
    return value


def search_local_cards(query, limit=40):
    """Search the full local printing catalog by name + optional collector number.

    Queries such as ``Forest 304`` are interpreted as card name ``Forest`` and
    collector number ``304``. A set symbol is optional; all matching printings
    are returned and ranked by name/collector exactness.
    """
    raw = str(query or "").strip()
    if not raw:
        return []

    tokens = raw.lower().replace("#", " ").split()
    number_query = None
    name_tokens = []
    for token in tokens:
        cleaned = re.sub(r"[^0-9a-z/\-]", "", token)
        if re.fullmatch(r"\d{1,4}(?:/\d{1,4})?", cleaned):
            number_query = _compact_collector(cleaned)
        elif cleaned:
            name_tokens.append(cleaned)
    name_query = " ".join(name_tokens).strip()

    # Exact card-name searches use the prebuilt printing index. Partial/fuzzy
    # user queries keep the historical full-catalog fallback.
    indexed_candidates = eng.cards_by_name.get(name_query.casefold())
    candidate_pool = indexed_candidates if indexed_candidates is not None else eng.all_hashes_flat
    results = []
    for card in candidate_pool:
        name = str(card.get("name") or "")
        set_code = str(card.get("set") or "")
        collector = str(card.get("collector_number") or "")
        tcg_id = str(card.get("tcg_id") or "")
        ln = name.lower()
        ls = set_code.lower()
        lc = _compact_collector(collector)
        lt = tcg_id.lower()

        if name_query:
            nwords = [w for w in name_query.split() if w]
            if not all(w in ln for w in nwords):
                continue
        if number_query and lc != number_query:
            continue

        score = 0
        if name_query:
            if ln == name_query:
                score += 0
            elif ln.startswith(name_query):
                score += 5
            elif name_query in ln:
                score += 12
            else:
                score += 25
        if number_query:
            score += 0
        else:
            raw_l = raw.lower()
            if raw_l == ls:
                score += 30
            elif raw_l in ls:
                score += 40
            elif not name_query and raw_l == lt:
                score += 50
        results.append((score, len(name), ln, ls, lc, card))

    results.sort(key=lambda x: x[:5])
    return [x[5] for x in results[:limit]]



def _manual_collector_key(value):
    return re.sub(r"[^0-9a-z]", "", str(value or "").casefold()).lstrip("0") or "0"


def search_manual_printings(query, limit=40):
    """Search by card name, optional set code, and collector number."""
    raw = str(query or "").strip()
    if not raw:
        return []

    known_sets = {str(set_code).upper() for set_code in eng.all_card_sets}
    name_tokens = []
    set_code = None
    collector_number = None

    for token in raw.split():
        cleaned = re.sub(r"[^0-9a-z/]", "", token.casefold())
        if re.fullmatch(r"\d{1,4}[a-z]?(?:/\d{1,4}[a-z]?)?", cleaned):
            collector_number = cleaned
        elif len(cleaned) in range(2, 6) and (
            token.isupper() or cleaned.upper() in known_sets
        ):
            set_code = cleaned.upper()
        elif cleaned:
            name_tokens.append(token)

    name = " ".join(name_tokens).strip()
    if not name:
        return []

    name_tokens_for_match = [token.casefold() for token in name.split() if token]

    def matches(card):
        if set_code and str(card.get("set") or "").upper() != set_code:
            return False
        if collector_number and (
            _manual_collector_key(card.get("collector_number"))
            != _manual_collector_key(collector_number)
        ):
            return False
        card_name = str(card.get("name") or "").casefold()
        return all(token in card_name for token in name_tokens_for_match)

    # Prefer the narrowest prebuilt local index. A set+collector lookup remains
    # correct even when one card has more printings than the old 200-result scan
    # window could hold.
    if set_code and collector_number:
        indexed = eng.cards_by_set_collector.get(
            (set_code.casefold(), eng._normalize_collector_number(collector_number)),
            [],
        )
        local_cards = [card for card in indexed if matches(card)]
        if local_cards:
            return local_cards[:limit]

    if set_code:
        candidate_pool = eng.cards_by_set.get(set_code.casefold(), [])
        local_cards = [card for card in candidate_pool if matches(card)]
    else:
        exact_name_candidates = eng.cards_by_name.get(name.casefold())
        if exact_name_candidates is not None:
            local_cards = [card for card in exact_name_candidates if matches(card)]
        else:
            local_query = " ".join([name, collector_number or ""]).strip()
            local_cards = [
                card for card in search_local_cards(local_query, max(limit * 5, 200))
                if matches(card)
            ]

    if local_cards:
        local_cards.sort(key=lambda card: (
            len(str(card.get("name") or "")),
            str(card.get("name") or "").casefold(),
            str(card.get("set") or "").casefold(),
            _manual_collector_key(card.get("collector_number")),
        ))
        return local_cards[:limit]

    # Prefer a direct Scryfall set/collector lookup when OCR supplied both.
    # This is exact and avoids the first-page limit of broad name searches.
    if set_code and collector_number:
        exact_remote = eng._scryfall_exact_set_collector_print(
            set_code, collector_number, expected_name=name
        )
        if exact_remote and matches(exact_remote):
            exact_remote.setdefault("rarity", "?")
            return [exact_remote]

    # Fall back to Scryfall name search if the local catalog lacks this printing.
    try:
        remote_cards = eng._scryfall_exact_name_prints(name)
        results = []
        for card in remote_cards:
            if matches(card):
                item = dict(card)
                item.setdefault("rarity", "?")
                results.append(item)
        return results[:limit]
    except Exception as exc:
        print(f"[MANUAL SEARCH] Online printing lookup failed: {exc}")
        return []


class CameraPreviewLabel(QLabel):
    """Live camera display with mouse-only zoom/pan; never changes scan pixels."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._frame_pixmap = QPixmap()
        self.zoom = 1.0
        self.offset = QPointF(0.0, 0.0)
        self._drag_position = None
        self.capture_message = ""
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAlignment(Qt.AlignCenter)
        self.setMouseTracking(True)
        self.setCursor(Qt.OpenHandCursor)
        self.setToolTip(
            "Mouse wheel: zoom in/out · Left-click and drag: move the view · "
            "Double-click: reset view"
        )

    def set_frame_pixmap(self, pixmap):
        self._frame_pixmap = pixmap if isinstance(pixmap, QPixmap) else QPixmap()
        if not self._frame_pixmap.isNull():
            self.setText("")
        self.update()

    def set_capture_message(self, message):
        self.capture_message = str(message or "")
        self.update()

    def reset_view(self):
        self.zoom = 1.0
        self.offset = QPointF(0.0, 0.0)
        self._clamp_offset()
        self.update()

    def _base_scale(self):
        if self._frame_pixmap.isNull() or self.width() <= 0 or self.height() <= 0:
            return 1.0
        return min(
            self.width() / self._frame_pixmap.width(),
            self.height() / self._frame_pixmap.height(),
        )

    def _scaled_dimensions(self):
        scale = self._base_scale() * self.zoom
        return (
            scale,
            max(1.0, self._frame_pixmap.width() * scale),
            max(1.0, self._frame_pixmap.height() * scale),
        )

    def _image_origin(self):
        _scale, scaled_width, scaled_height = self._scaled_dimensions()
        return (
            (self.width() - scaled_width) / 2.0 + self.offset.x(),
            (self.height() - scaled_height) / 2.0 + self.offset.y(),
        )

    def _clamp_offset(self):
        if self._frame_pixmap.isNull():
            self.offset = QPointF(0.0, 0.0)
            return
        _scale, scaled_width, scaled_height = self._scaled_dimensions()
        limit_x = max(0.0, (scaled_width - self.width()) / 2.0)
        limit_y = max(0.0, (scaled_height - self.height()) / 2.0)
        self.offset = QPointF(
            max(-limit_x, min(limit_x, self.offset.x())),
            max(-limit_y, min(limit_y, self.offset.y())),
        )

    def wheelEvent(self, event):
        if self._frame_pixmap.isNull():
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y()
        if not delta:
            event.accept()
            return

        anchor = event.position()
        old_scale, _old_width, _old_height = self._scaled_dimensions()
        old_left, old_top = self._image_origin()
        source_x = max(0.0, min(
            float(self._frame_pixmap.width()),
            (anchor.x() - old_left) / old_scale,
        ))
        source_y = max(0.0, min(
            float(self._frame_pixmap.height()),
            (anchor.y() - old_top) / old_scale,
        ))

        self.zoom = max(1.0, min(8.0, self.zoom * (1.18 ** (delta / 120.0))))
        new_scale, new_width, new_height = self._scaled_dimensions()
        base_left = (self.width() - new_width) / 2.0
        base_top = (self.height() - new_height) / 2.0
        self.offset = QPointF(
            anchor.x() - source_x * new_scale - base_left,
            anchor.y() - source_y * new_scale - base_top,
        )
        self._clamp_offset()
        self.update()
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setFocus(Qt.MouseFocusReason)
        if event.button() == Qt.LeftButton and self.zoom > 1.01:
            self._drag_position = event.position()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_position is not None:
            current = event.position()
            delta = current - self._drag_position
            self._drag_position = current
            self.offset = QPointF(
                self.offset.x() + delta.x(),
                self.offset.y() + delta.y(),
            )
            self._clamp_offset()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._drag_position is not None:
            self._drag_position = None
            self.setCursor(Qt.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._clamp_offset()

    def paintEvent(self, event):
        if self._frame_pixmap.isNull():
            super().paintEvent(event)
            return
        # Let QLabel/QSS paint the panel background and border first, then
        # draw the zoomable frame inside the content area.
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setClipRect(self.contentsRect())
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        _scale, scaled_width, scaled_height = self._scaled_dimensions()
        left, top = self._image_origin()
        painter.drawPixmap(
            int(round(left)),
            int(round(top)),
            int(round(scaled_width)),
            int(round(scaled_height)),
            self._frame_pixmap,
        )
        if self.capture_message:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#148b76"))
            painter.drawRoundedRect(12, 12, 300, 34, 7, 7)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(22, 34, self.capture_message)
        painter.end()


class ClickableImageLabel(QLabel):
    clicked = Signal()

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.source_pixmap = QPixmap()
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Click to open an expanded card image for comparison.")

    def set_source_pixmap(self, pixmap):
        self.source_pixmap = pixmap if isinstance(pixmap, QPixmap) else QPixmap()
        self._refresh_pixmap()

    def _refresh_pixmap(self):
        if self.source_pixmap.isNull():
            self.setPixmap(QPixmap())
            return
        self.setPixmap(
            self.source_pixmap.scaled(
                self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
        )

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            if not self.source_pixmap.isNull():
                self.clicked.emit()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_pixmap()


class ExpandedCardImageDialog(QDialog):
    def __init__(self, printing_images, captured_pixmap=None, parent=None):
        super().__init__(parent)
        if isinstance(printing_images, QPixmap):
            printing_images = [("Selected Printing", printing_images)]
        self.printing_images = [
            (str(label), pixmap)
            for label, pixmap in (printing_images or [])
            if isinstance(pixmap, QPixmap) and not pixmap.isNull()
        ]
        self.captured_pixmap = (
            captured_pixmap if isinstance(captured_pixmap, QPixmap) else QPixmap()
        )
        column_count = len(self.printing_images) + (0 if self.captured_pixmap.isNull() else 1)
        self.setWindowTitle("Card Review · Printing Comparison")
        self.setMinimumSize(max(760, 340 * max(1, column_count)), 620)
        self.resize(max(1040, 360 * max(1, column_count)), 900)
        self.setStyleSheet(
            "QDialog { background:#09111f; color:#e9f2ff; } "
            "QLabel { color:#e9f2ff; }"
        )
        layout = QVBoxLayout(self)
        images_row = QHBoxLayout()
        images_row.setSpacing(12)
        self.image_columns = []

        if not self.captured_pixmap.isNull():
            self.image_columns.append(
                self._add_image_column(images_row, "CAPTURED CAMERA IMAGE", self.captured_pixmap)
            )
        for label, pixmap in self.printing_images:
            self.image_columns.append(
                self._add_image_column(images_row, f"SELECTED PRINTING · {label}", pixmap)
            )
        layout.addLayout(images_row, 1)

        close_button = QPushButton("Close")
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button)
        self._refresh_images()

    def _add_image_column(self, row, heading, pixmap):
        column = QVBoxLayout()
        label = QLabel(heading)
        label.setWordWrap(True)
        label.setStyleSheet("color:#9eb2cc; font-size:12px; font-weight:800;")
        column.addWidget(label)
        image = QLabel()
        image.setAlignment(Qt.AlignCenter)
        image.setMinimumSize(280, 500)
        image.setStyleSheet(
            "background:#07101e; border:1px solid #304765; border-radius:8px;"
        )
        image._source_pixmap = pixmap
        column.addWidget(image, 1)
        row.addLayout(column, 1)
        return image

    def _refresh_images(self):
        for image in self.image_columns:
            pixmap = getattr(image, "_source_pixmap", QPixmap())
            if not pixmap.isNull():
                image.setPixmap(
                    pixmap.scaled(
                        image.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation
                    )
                )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_images()


def compose_review_face_preview(face_items):
    """Create a compact side-by-side front/back thumbnail for a double-faced card."""
    valid = [
        (str(label), pixmap)
        for label, pixmap in (face_items or [])
        if isinstance(pixmap, QPixmap) and not pixmap.isNull()
    ]
    if not valid:
        return QPixmap()
    if len(valid) == 1:
        return valid[0][1]

    card_width = 300
    card_height = 420
    margin = 14
    gap = 12
    header_height = 28
    width = margin * 2 + len(valid) * card_width + (len(valid) - 1) * gap
    height = margin * 2 + header_height + card_height
    preview = QPixmap(width, height)
    preview.fill(QColor("#07101e"))
    painter = QPainter(preview)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.setPen(QColor("#d8e6f7"))
    painter.setFont(QFont("Sans Serif", 15, QFont.Weight.Bold))
    for index, (label, pixmap) in enumerate(valid):
        x = margin + index * (card_width + gap)
        painter.drawText(x, margin + 19, label.upper())
        scaled = pixmap.scaled(
            QSize(card_width, card_height),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        image_x = x + (card_width - scaled.width()) // 2
        image_y = margin + header_height + (card_height - scaled.height()) // 2
        painter.drawPixmap(image_x, image_y, scaled)
    painter.end()
    return preview


class ScanRecognitionWorker(QThread):
    """Run OCR, catalog matching, and price lookups without blocking the camera UI."""

    result_ready = Signal(object)
    error_ready = Signal(str, str)

    def __init__(self, scan_crop, requested_finish):
        super().__init__()
        self.scan_crop = scan_crop.copy()
        self.finish = eng.normalize_print_finish(requested_finish)
        self.is_foil_mode = self.finish != "normal"

    def run(self):
        try:
            hashes = eng.build_printing_scan_hashes(self.scan_crop)
            match = eng.identify_card_hybrid(self.scan_crop, self.is_foil_mode)
            if isinstance(match, dict):
                match = dict(match)

            ocr_name = str(getattr(eng, "LAST_OCR_NAME_GUESS", "") or "").strip()
            ocr_score = float(getattr(eng, "LAST_OCR_NAME_SCORE", 0.0) or 0.0)
            ocr_set = str(getattr(eng, "LAST_OCR_SET_GUESS", "") or "").strip().upper()
            ocr_collector = str(getattr(eng, "LAST_OCR_COLLECTOR_GUESS", "") or "").strip()

            prices = {}
            card_pricing = None
            price = "N/A"
            finish = self.finish

            if match:
                tcg_raw = match.get("tcg_id")
                tcg_id = None
                if tcg_raw:
                    try:
                        tcg_id = str(int(float(tcg_raw)))
                    except (TypeError, ValueError):
                        pass

                prices = eng.get_remote_prices(tcg_id) if tcg_id else None
                card_pricing = eng.get_remote_card_pricing(match) if (
                    match.get("id") and eng.SERVER_URL and eng.server_authenticated()
                ) else None
                if card_pricing:
                    match["server_finishes"] = (
                        card_pricing.get("finishes") or match.get("finishes") or []
                    )
                    if prices is None:
                        prices = {
                            "normal": card_pricing.get("normal"),
                            "foil": card_pricing.get("foil"),
                        }
                    tcg_id = card_pricing.get("tcgplayer_id") or tcg_id
                if prices is None:
                    prices = eng.tcg_prices.get(tcg_id, {}) if tcg_id else {}

                available_finishes = (
                    (card_pricing or {}).get("finishes")
                    or match.get("server_finishes")
                    or match.get("finishes")
                    or []
                )
                finish = eng.choose_supported_print_finish(finish, available_finishes)

                # There is no generic Etched price. Never substitute ordinary
                # foil/nonfoil pricing for a distinct etched physical finish.
                chosen = prices.get(finish) if isinstance(prices, dict) else None
                price = f"{chosen:.2f}" if isinstance(chosen, (float, int)) else "N/A"
                match["_finish_prices"] = dict(prices) if isinstance(prices, dict) else {}

            self.result_ready.emit({
                "hashes": hashes,
                "match": match,
                "ocr_name": ocr_name,
                "ocr_score": ocr_score,
                "ocr_set": ocr_set,
                "ocr_collector": ocr_collector,
                "ocr_available": bool(getattr(eng, "OCR_AVAILABLE", True)),
                "price": price,
                "finish": finish,
            })
        except Exception as exc:
            self.error_ready.emit(str(exc), traceback.format_exc())


class ServerDataSyncWorker(QThread):
    """Restore, synchronize, and load scanner data without blocking the GUI."""

    result_ready = Signal(object)

    def __init__(
        self,
        *,
        restore_session=False,
        sync=True,
        load_catalog=True,
        fetch_options=True,
        flush_queue=True,
        parent=None,
    ):
        super().__init__(parent)
        self.restore_session = bool(restore_session)
        self.sync_enabled = bool(sync)
        self.load_catalog = bool(load_catalog)
        self.fetch_options = bool(fetch_options)
        self.flush_queue = bool(flush_queue)

    def run(self):
        result = {
            "restore": None,
            "sync": None,
            "catalog_loaded": None,
            "options": None,
            "queued": 0,
            "error": "",
        }
        try:
            if self.restore_session and eng.SERVER_URL:
                result["restore"] = eng.restore_server_session()

            authenticated = eng.server_authenticated()
            if self.sync_enabled and authenticated:
                result["sync"] = eng.sync_server_data()

            if self.load_catalog:
                result["catalog_loaded"] = bool(eng.load_local_data())

            if self.fetch_options:
                result["options"] = fetch_scanner_options()

            if self.flush_queue and eng.server_authenticated():
                result["queued"] = int(eng.flush_pending_queue() or 0)
        except Exception as exc:
            result["error"] = str(exc)
            eng.debug_event(f"Background server task failed: {type(exc).__name__}")
        self.result_ready.emit(result)


class ScannerWindow(QMainWindow):
    # Engine diagnostics can originate in OCR/network worker threads. Always
    # marshal them to the GUI thread before touching QPlainTextEdit.
    debug_log_signal = Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"MTG Card Scanner · v{APP_VERSION}")
        self.resize(1440, 940)
        self.setMinimumSize(900, 700)
        self.setStyleSheet("""
            QMainWindow, QWidget { background:#09111f; color:#e9f2ff; }
            QLabel { color:#e9f2ff; }
            QLabel#brandTitle { color:#e9f2ff; font-size:22px; font-weight:800; }
            QLabel#brandSubtitle { color:#39bde8; font-size:10px; font-weight:800; letter-spacing:1px; }
            QLabel#eyebrow { color:#9eb2cc; font-size:10px; font-weight:700; }
            QLabel#sectionHeading { color:#e9f2ff; font-size:14px; font-weight:800; }
            QLabel#muted { color:#9eb2cc; }
            QFrame#panel, QFrame#reviewPanel {
                background:#111d31; border:1px solid #304765; border-radius:10px;
            }
            QComboBox, QPushButton, QSpinBox, QLineEdit {
                min-height:40px; border-radius:6px; border:1px solid #39516f;
                background:#17263d; color:#e9f2ff; padding:0 11px; font-size:14px;
                selection-background-color:#148b76;
            }
            QComboBox:hover, QSpinBox:hover, QLineEdit:hover,
            QComboBox:focus, QSpinBox:focus, QLineEdit:focus {
                border-color:#39bde8;
            }
            QComboBox::drop-down {
                subcontrol-origin:padding; subcontrol-position:top right;
                width:28px; border-left:1px solid #39516f;
            }
            QComboBox::down-arrow {
                image:none; width:0; height:0;
                border-left:5px solid transparent;
                border-right:5px solid transparent;
                border-top:6px solid #9eb2cc;
            }
            QComboBox::editable { padding-right:4px; }
            QComboBox QAbstractItemView {
                background:#111d31; color:#e9f2ff; border:1px solid #39516f;
                selection-background-color:#1a4b57; outline:0;
            }
            QPushButton {
                background:#1a2a43; color:#e9f2ff; border:1px solid #39516f;
                border-radius:6px; padding:7px 12px; font-size:14px; font-weight:600;
            }
            QPushButton:hover { background:#243a59; border-color:#39bde8; }
            QPushButton:pressed { background:#10263a; }
            QPushButton#primary {
                background:#148b76; border-color:#20a58e; color:#ffffff; font-weight:800;
            }
            QPushButton#primary:hover { background:#18a28a; border-color:#39bde8; }
            QPushButton#danger { background:#63353e; border-color:#8f4d59; }
            QPushButton#danger:hover { background:#7a3d49; border-color:#e06470; }
            QPushButton:disabled { color:#74869e; background:#172338; border-color:#2a3e59; }
            QCheckBox { color:#e9f2ff; font-size:14px; spacing:9px; padding:5px; }
            QCheckBox::indicator { width:20px; height:20px; }
            QCheckBox::indicator:unchecked { background:#17263d; border:1px solid #49617f; border-radius:4px; }
            QCheckBox::indicator:checked { background:#148b76; border:1px solid #39bde8; border-radius:4px; }
            QListWidget {
                background:#0d1828; color:#e9f2ff; border:1px solid #304765;
                border-radius:6px; padding:3px; font-size:12px;
            }
            QListWidget::item { padding:7px; border-radius:4px; min-height:34px; }
            QListWidget::item:hover { background:#172c45; }
            QListWidget::item:selected { background:#1a4b57; color:#ffffff; border-left:3px solid #39bde8; }
            QPlainTextEdit {
                background:#07101e; color:#b9d8ce; border:1px solid #304765;
                border-radius:6px; font-family:monospace; font-size:11px;
            }
            QSplitter::handle { background:#243a59; }
            QSplitter::handle:hover { background:#39bde8; }
            QToolTip { background:#1a2a43; color:#e9f2ff; border:1px solid #39516f; padding:5px; }
        """)

        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_KeyCompression, False)
        self.capture = None
        self.selected_camera_source = None
        self.camera_settings = QSettings("Woytsekj", "CardScannerDesktop")
        # The account-level Preferences setting is loaded from the authenticated
        # scanner-options API. Local-only/offline use defaults to vending enabled.
        self.vending_default = True
        self.hotkeys = {
            "scan": str(self.camera_settings.value("hotkey_scan", "Space") or "Space"),
            "save": str(self.camera_settings.value("hotkey_save", "Y") or "Y"),
            "cancel": str(self.camera_settings.value("hotkey_cancel", "N") or "N"),
            "finish": str(self.camera_settings.value("hotkey_finish", "F") or "F"),
        }
        # Enable a remembered debug session before restoring auth or syncing so
        # startup requests are captured before the Qt debug panel is constructed.
        eng.set_debug_mode(
            self.camera_settings.value("debug_mode", False, type=bool)
        )
        saved_server_url = self.camera_settings.value("server_url", None)
        if saved_server_url is not None:
            try:
                eng.configure_server_url(str(saved_server_url), restore_session=False)
            except ValueError as exc:
                print(f"[SERVER] Ignoring invalid saved server URL: {exc}")
        self.camera_frame_error_shown = False

        # Network validation and catalog loading begin after the window is visible.
        self.initial_auth_result = None
        self.initial_sync_result = None
        self.catalog_ready = False
        self.server_sync_worker = None
        self._close_when_sync_finishes = False
        self._close_when_sync_finishes = False
        self.latest_frame = None
        self.latest_warped = None
        self.pending_scan_hashes = None
        self.pending_card = None
        self.review_active = False
        self.current_person = None
        self.review_image_cache = {}
        self.review_image_face_cache = {}
        self.current_review_image_sid = None
        self.pending_price = None
        self.pending_finish = "normal"
        self.pending_quantity = 1
        self.is_foil_mode = False
        self.scan_busy = False
        self.scan_worker = None
        self.captured_card_pixmap = QPixmap()
        self.last_detection_state = None
        self.last_detection_run = 0.0
        self.detection_interval = 0.10
        self.last_good_warped = None
        self.last_good_corners = None
        self.last_good_detection_at = 0.0
        self.detection_grace_seconds = 0.20
        self.scan_block_until = 0.0
        self.space_latched = False
        self.status_text = "Scan a card, or type a name in Card Review for manual entry."

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(10)
        brand_title = QLabel("CardScanner")
        brand_title.setObjectName("brandTitle")
        brand_subtitle = QLabel(f"DESKTOP SCANNER · v{APP_VERSION}")
        brand_subtitle.setObjectName("brandSubtitle")
        header.addWidget(brand_title)
        header.addWidget(brand_subtitle, alignment=Qt.AlignBottom)
        header.addStretch(1)

        camera_top_label = QLabel("CAMERA")
        camera_top_label.setObjectName("eyebrow")
        header.addWidget(camera_top_label)

        self.camera_combo = QComboBox()
        self.camera_combo.setMinimumWidth(210)
        self.camera_combo.setMaximumWidth(300)
        self.camera_combo.setToolTip("Select the camera used for live preview and scanning.")
        self.camera_combo.currentIndexChanged.connect(self.on_camera_selected)
        header.addWidget(self.camera_combo)

        self.refresh_cameras_button = QPushButton("Refresh")
        self.refresh_cameras_button.setToolTip("Refresh available camera devices.")
        self.refresh_cameras_button.clicked.connect(self.refresh_cameras)
        header.addWidget(self.refresh_cameras_button)

        self.connection_light = QLabel("●")
        self.connection_light.setFixedWidth(18)
        self.connection_light.setAlignment(Qt.AlignCenter)
        self.connection_light.setToolTip("CardScanner server connection status")
        header.addWidget(self.connection_light)

        self.settings_button = QToolButton()
        self.settings_button.setObjectName("topbarSettingsButton")
        self.settings_button.setText("⚙  Settings")
        self.settings_button.setPopupMode(QToolButton.InstantPopup)
        self.settings_button.setToolTip("Open server, account, and keyboard shortcut settings.")
        self.settings_button.setStyleSheet("""
            QToolButton#topbarSettingsButton {
                min-height:40px; padding:0 22px 0 14px;
                border:1px solid #20a58e; border-radius:7px;
                background:#148b76; color:#ffffff;
                font-size:13px; font-weight:800;
            }
            QToolButton#topbarSettingsButton:hover {
                background:#18a28a; border-color:#39bde8;
            }
            QToolButton#topbarSettingsButton::menu-indicator {
                subcontrol-origin:padding; subcontrol-position:right center; right:8px;
            }
        """)
        self.settings_menu = QMenu(self.settings_button)
        self.settings_menu.setStyleSheet("""
            QMenu { background:#111d31; color:#e9f2ff; border:1px solid #39516f; padding:5px; }
            QMenu::item { padding:8px 22px 8px 10px; border-radius:4px; }
            QMenu::item:selected { background:#1a4b57; }
            QMenu::separator { height:1px; background:#304765; margin:5px 4px; }
        """)
        self.settings_menu.addAction("Server & account settings…", self.open_settings_dialog)
        self.settings_menu.addAction("Keyboard shortcuts…", self.open_hotkey_settings)
        self.settings_button.setMenu(self.settings_menu)
        header.addWidget(self.settings_button)

        self.profile_button = QToolButton()
        self.profile_button.setObjectName("profileButton")
        self.profile_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.profile_button.setIconSize(QSize(32, 32))
        self.profile_button.setPopupMode(QToolButton.InstantPopup)
        self.profile_button.setToolTip("Open your CardScanner account menu.")
        self.profile_button.setStyleSheet("""
            QToolButton#profileButton {
                min-height:40px; padding:3px 14px 3px 6px;
                border:1px solid #39516f; border-radius:22px;
                background:#17263d; color:#e9f2ff;
                font-size:13px; font-weight:700;
            }
            QToolButton#profileButton:hover {
                background:#203653; border-color:#39bde8;
            }
            QToolButton#profileButton::menu-indicator {
                subcontrol-origin:padding; subcontrol-position:right center; right:7px;
            }
        """)
        self.profile_menu = QMenu(self.profile_button)
        self.profile_menu.setStyleSheet(self.settings_menu.styleSheet())
        self.profile_identity_action = self.profile_menu.addAction("Not signed in")
        self.profile_identity_action.setEnabled(False)
        self.profile_menu.addSeparator()
        self.profile_menu.addAction("Server & account settings…", self.open_settings_dialog)
        self.profile_auth_action = self.profile_menu.addAction(
            "Sign in to CardScanner", self.authenticate_server
        )
        self.profile_menu.addSeparator()
        self.profile_menu.addAction("About CardScanner Desktop…", self.show_about_dialog)
        self.profile_button.setMenu(self.profile_menu)
        header.addWidget(self.profile_button)
        root.addLayout(header)

        scan_workspace = QHBoxLayout()
        scan_workspace.setSpacing(12)

        self.video_label = CameraPreviewLabel()
        self.video_label.setMinimumSize(360, 270)
        self.video_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video_label.setStyleSheet("background:#07101e; border:1px solid #304765; border-radius:10px;")
        scan_workspace.addWidget(self.video_label, 3)

        review_panel = QFrame()
        review_panel.setObjectName("reviewPanel")
        review_panel.setMinimumWidth(290)
        review_panel.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        review_layout = QVBoxLayout(review_panel)
        review_layout.setContentsMargins(14, 14, 14, 14)
        review_layout.setSpacing(8)

        review_heading = QLabel("CARD REVIEW")
        review_heading.setObjectName("brandTitle")
        review_heading.setFont(QFont("Sans Serif", 17, QFont.Weight.Bold))
        review_layout.addWidget(review_heading)

        self.review_image_label = ClickableImageLabel("Scan a card to preview its printing")
        self.review_image_label.setAlignment(Qt.AlignCenter)
        self.review_image_label.clicked.connect(self.open_expanded_review_image)
        self.review_image_label.setFixedSize(220, 180)
        self.review_image_label.setStyleSheet(
            "background:#07101e; border:1px solid #304765; border-radius:8px; color:#9eb2cc;"
        )
        review_layout.addWidget(self.review_image_label, alignment=Qt.AlignHCenter)

        self.review_ocr_label = QLabel(
            "OCR name guess will appear here."
            if getattr(eng, "OCR_AVAILABLE", True)
            else "CardScanner Lite · automatic text recognition is disabled. Search by card name manually."
        )
        self.review_ocr_label.setWordWrap(True)
        self.review_ocr_label.setStyleSheet("color:#c4d3e7; font-size:12px;")
        review_layout.addWidget(self.review_ocr_label)

        review_layout.addWidget(QLabel("Card name"))
        self.review_name_edit = QLineEdit()
        self.review_name_edit.setPlaceholderText("Scan a card or type a name to search")
        self.review_name_edit.textChanged.connect(self.on_review_fields_changed)
        review_layout.addWidget(self.review_name_edit)

        review_layout.addWidget(QLabel("Set code"))
        self.review_set_edit = QLineEdit()
        self.review_set_edit.setPlaceholderText("Set code")
        self.review_set_edit.textChanged.connect(self.on_review_fields_changed)
        review_layout.addWidget(self.review_set_edit)

        review_layout.addWidget(QLabel("Collector number"))
        self.review_collector_edit = QLineEdit()
        self.review_collector_edit.setPlaceholderText("Collector number")
        self.review_collector_edit.textChanged.connect(self.on_review_fields_changed)
        review_layout.addWidget(self.review_collector_edit)

        finish_heading = QLabel("Finish")
        review_layout.addWidget(finish_heading)
        self.finish_combo = QComboBox()
        self.finish_combo.addItem("Normal", "normal")
        self.finish_combo.addItem("Foil", "foil")
        self.finish_combo.addItem("Etched Foil", "etched")
        self.finish_combo.currentIndexChanged.connect(self.on_finish_changed)
        review_layout.addWidget(self.finish_combo)

        quantity_row = QHBoxLayout()
        quantity_row.addWidget(QLabel("Quantity"))
        self.review_quantity_spin = QSpinBox()
        self.review_quantity_spin.setRange(1, 9999)
        self.review_quantity_spin.setValue(1)
        self.review_quantity_spin.valueChanged.connect(self.on_review_quantity_changed)
        quantity_row.addWidget(self.review_quantity_spin)
        review_layout.addLayout(quantity_row)

        self.review_detail_label = QLabel("No printing selected. Scan a card to begin.")
        self.review_detail_label.setWordWrap(True)
        self.review_detail_label.setStyleSheet("color:#c4d3e7; font-size:12px;")
        review_layout.addWidget(self.review_detail_label)

        matches_heading = QLabel("PRINTING MATCHES")
        matches_heading.setObjectName("sectionHeading")
        review_layout.addWidget(matches_heading)
        search_hint = QLabel(
            "Live search works for scans and manual entry. Results use set/collector OCR and artwork hash scores."
        )
        search_hint.setWordWrap(True)
        search_hint.setStyleSheet("color:#9eb2cc; font-size:11px;")
        review_layout.addWidget(search_hint)

        self.review_results = QListWidget()
        # Keep full printing objects in Python; Qt.UserRole stores only a safe string key.
        self.review_result_cards = {}
        self.review_results.setMinimumHeight(120)
        self.review_results.setStyleSheet("")
        self.review_results.currentItemChanged.connect(self.on_review_search_selection_changed)
        self.review_results.itemDoubleClicked.connect(
            lambda _item: self.apply_selected_review_printing()
        )
        review_layout.addWidget(self.review_results)

        self.change_printing_button = QPushButton("Use Selected Printing")
        self.change_printing_button.setEnabled(False)
        self.change_printing_button.setToolTip(
            "Confirm the highlighted printing. Search results are ranked against the OCR set and collector guesses."
        )
        self.change_printing_button.clicked.connect(self.apply_selected_review_printing)
        review_layout.addWidget(self.change_printing_button)

        self.review_search_timer = QTimer(self)
        self.review_search_timer.setSingleShot(True)
        self.review_search_timer.setInterval(300)
        self.review_search_timer.timeout.connect(self.run_review_search_safely)

        panel = QFrame()
        panel.setObjectName("panel")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(16, 14, 16, 14)
        panel_layout.setSpacing(10)

        self.status_label = QLabel(self.status_text)
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("statusLabel")
        self.status_label.setFont(QFont("Sans Serif", 16, QFont.Weight.Bold))
        self.status_label.setMinimumHeight(44)
        panel_layout.addWidget(self.status_label)

        # Location and vending are independent of deck assignment and owner.
        # The server remains authoritative for any deck/vending conflicts.
        inventory_controls = QHBoxLayout()
        inventory_controls.setSpacing(10)
        location_block = QVBoxLayout()
        location_title = QLabel("Storage location")
        location_title.setStyleSheet("color:#aaa; font-size:15px;")
        self.location_combo = QComboBox()
        self.location_combo.setEditable(True)
        self.location_combo.setInsertPolicy(QComboBox.NoInsert)
        self.location_combo.setToolTip("Select a known location or type a new physical storage label.")
        location_block.addWidget(location_title)
        location_block.addWidget(self.location_combo)
        inventory_controls.addLayout(location_block, 2)
        self.vending_panel = QFrame()
        self.vending_panel.setObjectName("vendingPanel")
        self.vending_panel.setStyleSheet("""
            QFrame#vendingPanel {
                background:#2c291f;
                border:1px solid #927b45;
                border-radius:8px;
            }
            QFrame#vendingPanel QLabel {
                color:#f2d58a;
                font-size:13px;
                font-weight:800;
                border:0;
            }
            QFrame#vendingPanel QCheckBox {
                color:#fff4d6;
                font-size:18px;
                font-weight:800;
                spacing:12px;
                padding:8px 10px;
                border:0;
            }
            QFrame#vendingPanel QCheckBox::indicator {
                width:32px;
                height:32px;
                border:2px solid #c3a45c;
                border-radius:5px;
                background:#171a22;
            }
            QFrame#vendingPanel QCheckBox::indicator:checked {
                background:#c69a3d;
                border:2px solid #f2d58a;
            }
        """)
        vending_layout = QVBoxLayout(self.vending_panel)
        vending_layout.setContentsMargins(12, 8, 12, 8)
        vending_layout.setSpacing(2)
        vending_title = QLabel("VENDING STOCK")
        vending_layout.addWidget(vending_title)
        self.vending_checkbox = QCheckBox("Mark this card for vending")
        self.vending_checkbox.setChecked(self.vending_default)
        self.vending_checkbox.setToolTip(
            "Add this copy to your vending inventory. This is independent of its storage location."
        )
        vending_layout.addWidget(self.vending_checkbox)
        vending_note = QLabel("Checked cards are saved as vending inventory.")
        vending_layout.addWidget(vending_note)
        inventory_controls.addWidget(self.vending_panel, 2, Qt.AlignVCenter)
        panel_layout.addLayout(inventory_controls)

        buttons = QVBoxLayout()
        buttons.setSpacing(8)

        self.settings_dialog = QDialog(self)
        self.settings_dialog.setWindowTitle("CardScanner Settings")
        self.settings_dialog.setMinimumWidth(580)
        self.settings_dialog.setStyleSheet(
            "QDialog { background:#09111f; color:#e9f2ff; } "
            "QLabel { color:#e9f2ff; }"
        )
        settings_layout = QVBoxLayout(self.settings_dialog)
        settings_layout.setContentsMargins(22, 20, 22, 18)
        settings_layout.setSpacing(12)
        settings_heading = QLabel("SERVER CONNECTION")
        settings_heading.setObjectName("sectionHeading")
        settings_layout.addWidget(settings_heading)
        settings_note = QLabel(
            "Choose a CardScanner server, sign in with your account, or synchronize its card catalog. "
            "Each server keeps its own login session and offline queue."
        )
        settings_note.setWordWrap(True)
        settings_note.setStyleSheet("color:#9eb2cc;")
        settings_layout.addWidget(settings_note)

        server_row = QHBoxLayout()
        server_label = QLabel("Server URL")
        server_label.setStyleSheet("color:#9eb2cc; font-size:13px; font-weight:700;")
        self.server_combo = QComboBox()
        self.server_combo.setEditable(True)
        self.server_combo.setInsertPolicy(QComboBox.NoInsert)
        self.server_combo.setMinimumWidth(220)
        self.server_combo.setToolTip(
            "Choose a previously used CardScanner server or enter another server URL. "
            "Each server keeps a separate login session and offline queue."
        )
        if self.server_combo.lineEdit():
            self.server_combo.lineEdit().setPlaceholderText("https://your-cardscanner-server")
        saved_servers = self.camera_settings.value("server_urls", [])
        if isinstance(saved_servers, str):
            saved_servers = [saved_servers]
        server_profiles = []
        for candidate in [eng.SERVER_URL, *(saved_servers or [])]:
            value = str(candidate or "").strip()
            if value and value not in server_profiles:
                server_profiles.append(value)
        self.server_combo.addItems(server_profiles)
        self.server_combo.setEditText(eng.SERVER_URL)
        self.use_server_button = QPushButton("Use Server")
        self.use_server_button.clicked.connect(self.apply_server_selection)
        server_row.addWidget(server_label)
        server_row.addWidget(self.server_combo, 1)
        server_row.addWidget(self.use_server_button)
        settings_layout.addLayout(server_row)

        utility_buttons = QHBoxLayout()
        utility_buttons.setSpacing(10)

        self.auth_button = QPushButton("Sign in to CardScanner")
        self.auth_button.clicked.connect(self.authenticate_server)
        utility_buttons.addWidget(self.auth_button, 2)

        self.sync_data_button = QPushButton("Sync Server Data")
        self.sync_data_button.setToolTip(
            "Download updated art hashes and TCGCSV prices from the configured server."
        )
        self.sync_data_button.clicked.connect(self.sync_server_data)
        utility_buttons.addWidget(self.sync_data_button, 2)

        settings_layout.addLayout(utility_buttons)

        scan_preferences_heading = QLabel("SCANNING PREFERENCES")
        scan_preferences_heading.setObjectName("sectionHeading")
        settings_layout.addWidget(scan_preferences_heading)
        scan_preferences_note = QLabel(
            "Set the default vending mark in Preferences on the CardScanner website. "
            "The desktop scanner loads that account setting when it signs in or refreshes server options. "
            "You can still change the mark on an individual card before saving."
        )
        scan_preferences_note.setWordWrap(True)
        scan_preferences_note.setStyleSheet("color:#9eb2cc;")
        settings_layout.addWidget(scan_preferences_note)

        settings_close = QDialogButtonBox(QDialogButtonBox.Close)
        settings_close.rejected.connect(self.settings_dialog.reject)
        settings_close.accepted.connect(self.settings_dialog.accept)
        settings_layout.addWidget(settings_close)

        action_buttons = QHBoxLayout()
        action_buttons.setSpacing(10)

        self.scan_button = QPushButton("Scan Card")
        self.scan_button.setObjectName("primary")
        self.scan_button.clicked.connect(self.scan_card)
        action_buttons.addWidget(self.scan_button, 2)

        self.save_button = QPushButton("Save Card")
        self.save_button.setObjectName("primary")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.save_pending)
        action_buttons.addWidget(self.save_button, 1)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("danger")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_pending)
        action_buttons.addWidget(self.cancel_button, 1)

        buttons.addLayout(action_buttons)
        panel_layout.addLayout(buttons)

        self.hotkey_label = QLabel()
        self.hotkey_label.setStyleSheet("color:#bdbdbd; font-size:14px;")
        self.update_hotkey_label()
        panel_layout.addWidget(self.hotkey_label)

        debug_controls = QHBoxLayout()
        self.debug_mode_checkbox = QCheckBox("Debug mode")
        self.debug_mode_checkbox.setToolTip(
            "Show timestamped scanner/server diagnostics. Passwords, cookies, and CSRF tokens are never logged."
        )
        self.debug_mode_checkbox.setChecked(
            self.camera_settings.value("debug_mode", False, type=bool)
        )
        # This checkbox is mouse-operated; letting it retain keyboard focus
        # makes Space toggle Debug instead of invoking the configured Scan key.
        self.debug_mode_checkbox.setFocusPolicy(Qt.NoFocus)
        self.debug_mode_checkbox.toggled.connect(self.on_debug_mode_changed)
        debug_controls.addWidget(self.debug_mode_checkbox)
        debug_controls.addStretch(1)
        self.copy_debug_button = QPushButton("Copy debug log")
        self.copy_debug_button.clicked.connect(self.copy_debug_log)
        debug_controls.addWidget(self.copy_debug_button)
        self.clear_debug_button = QPushButton("Clear debug log")
        self.clear_debug_button.clicked.connect(
            lambda: self.debug_log_view.clear()
        )
        debug_controls.addWidget(self.clear_debug_button)
        panel_layout.addLayout(debug_controls)

        self.debug_log_view = QPlainTextEdit()
        self.debug_log_signal.connect(
            self._append_debug_log_gui,
            Qt.QueuedConnection,
        )
        self.debug_log_view.setReadOnly(True)
        self.debug_log_view.setMaximumBlockCount(500)
        self.debug_log_view.setPlaceholderText(
            "Enable Debug mode, then retry sign-in. Redacted request/response details will appear here."
        )
        self.debug_log_view.setStyleSheet("")
        self.debug_log_view.setMaximumHeight(150)
        self.debug_log_view.setVisible(self.debug_mode_checkbox.isChecked())
        # A draggable splitter gives the camera workspace and Card Review
        # independent responsive widths while preserving the full-height sidebar.
        left_column = QWidget()
        left_layout = QVBoxLayout(left_column)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(10)
        left_layout.addLayout(scan_workspace, 3)
        left_layout.addWidget(panel, 2)

        self.workspace_splitter = QSplitter(Qt.Horizontal)
        self.workspace_splitter.setObjectName("workspaceSplitter")
        self.workspace_splitter.setHandleWidth(7)
        self.workspace_splitter.setChildrenCollapsible(False)
        self.workspace_splitter.addWidget(left_column)
        self.workspace_splitter.addWidget(review_panel)
        self.workspace_splitter.setStretchFactor(0, 5)
        self.workspace_splitter.setStretchFactor(1, 2)
        self.workspace_splitter.setSizes([980, 400])
        root.addWidget(self.workspace_splitter, 1)
        root.addWidget(self.debug_log_view)

        eng.set_debug_mode(
            self.debug_mode_checkbox.isChecked(),
            self.append_debug_log,
        )
        if self.debug_mode_checkbox.isChecked():
            for entry in eng.get_debug_history():
                self.append_debug_log(entry)
            self.append_debug_log(
                f"Debug mode enabled; active server={eng._safe_debug_url(eng.SERVER_URL) if eng.SERVER_URL else 'local-only'}; "
                f"saved session present={bool(eng.SESSION_AUTHENTICATED)}"
            )

        self.people_options = []
        self.current_person = None
        self.scanner_options_endpoint_ok = False
        self.update_connection_status()
        self.refresh_cameras()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_frame)
        self.timer.start(30)
        QTimer.singleShot(0, self.startup_background_tasks)

    def release_camera(self):
        if self.capture is not None:
            self.capture.release()
        self.capture = None
        self.latest_frame = None
        self.latest_warped = None
        if hasattr(self, "video_label"):
            self.video_label.set_frame_pixmap(QPixmap())

    def refresh_cameras(self):
        """Refresh available camera devices and restore the last usable selection."""
        saved_source = str(self.camera_settings.value("camera_source", "") or "")
        previous_source = self.selected_camera_source or saved_source
        cameras = discover_camera_sources()

        self.camera_combo.blockSignals(True)
        self.camera_combo.clear()
        for label, source in cameras:
            self.camera_combo.addItem(label, source)

        if not cameras:
            self.camera_combo.addItem("No video devices found", "")
            self.camera_combo.setEnabled(False)
            self.camera_combo.blockSignals(False)
            self.release_camera()
            self.video_label.setText(
                "No camera detected. Connect a webcam or virtual camera, then select Refresh cameras."
            )
            self.set_status("No camera detected. Connect a camera and refresh the device list.")
            self.scan_button.setEnabled(False)
            return

        self.camera_combo.setEnabled(True)
        sources = [source for _label, source in cameras]
        preferred_source = previous_source if previous_source in sources else str(eng.VIDEO_SOURCE)
        selected_index = sources.index(preferred_source) if preferred_source in sources else 0
        self.camera_combo.setCurrentIndex(selected_index)
        selected_source = self.camera_combo.currentData()
        self.camera_combo.blockSignals(False)
        self.open_camera_source(selected_source)

    def on_camera_selected(self, _index=None):
        source = self.camera_combo.currentData()
        if source:
            self.open_camera_source(str(source))

    def open_camera_source(self, source):
        """Switch the live preview to a selected camera and remember it."""
        source = str(source).strip()
        if not source:
            return False
        self.debug_event(f"Opening camera source {source}")
        self.release_camera()
        self.last_good_warped = None
        self.last_good_corners = None
        self.last_good_detection_at = 0.0
        self.last_detection_state = None
        self.video_label.reset_view()

        capture = eng.open_camera(source)
        if not capture.isOpened():
            self.debug_event(f"Camera open failed for {source}")
            capture.release()
            self.set_status(
                f"Could not open {source}. Check that the device is a capture camera and is not in use."
            )
            self.video_label.setText(f"Could not open camera: {source}")
            self.scan_button.setEnabled(False)
            return False

        frame = None
        for _attempt in range(6):
            ok, candidate = capture.read()
            if ok and candidate is not None and candidate.size:
                frame = candidate
                break
            time.sleep(0.08)

        if frame is None:
            self.debug_event(f"Camera opened but returned no frames: {source}")
            capture.release()
            self.set_status(
                f"{source} opened but did not deliver video frames. Try another camera or refresh the list."
            )
            self.video_label.setText(f"No video frames received from {source}")
            self.scan_button.setEnabled(False)
            return False

        self.capture = capture
        self.selected_camera_source = source
        self.camera_settings.setValue("camera_source", source)
        self.camera_frame_error_shown = False
        self.latest_frame = frame.copy()
        self.latest_warped = None
        self.show_cv_frame(frame)
        self.scan_button.setEnabled(self.catalog_ready and self.pending_card is None)
        self.debug_event(f"Camera ready: {source}; first frame={frame.shape[1]}x{frame.shape[0]}")
        self.set_status(f"Camera ready: {self.camera_combo.currentText()}")
        return True

    def append_debug_log(self, message):
        """Thread-safe diagnostic callback; never touches a widget directly."""
        self.debug_log_signal.emit(str(message or ""))

    def _append_debug_log_gui(self, message):
        """Append diagnostics only on the Qt GUI thread."""
        timestamp = datetime.now().astimezone().strftime("%H:%M:%S")
        self.debug_log_view.appendPlainText(f"{timestamp}  {message}")

    def copy_debug_log(self):
        QApplication.clipboard().setText(self.debug_log_view.toPlainText())
        self.set_status("Debug log copied to clipboard. Review it before sharing.")

    def debug_event(self, message):
        eng.debug_event(message)

    def show_about_dialog(self):
        details = (
            f"CardScanner Desktop\n"
            f"Version: {APP_VERSION}\n"
            f"Build: {APP_BUILD}\n\n"
            "Desktop MTG card scanner."
        )
        QMessageBox.about(self, "About CardScanner Desktop", details)

    def on_debug_mode_changed(self, enabled):
        self.camera_settings.setValue("debug_mode", bool(enabled))
        self.debug_log_view.setVisible(bool(enabled))
        eng.set_debug_mode(bool(enabled), self.append_debug_log if enabled else None)
        if enabled:
            self.debug_event(
                f"Debug mode enabled; active server={eng.SERVER_URL or 'local-only'}; "
                f"authenticated={eng.server_authenticated()}; "
                f"camera={self.selected_camera_source or 'not selected'}"
            )
        else:
            self.debug_log_view.appendPlainText(
                f"{datetime.now().astimezone().strftime('%H:%M:%S')}  Debug mode disabled."
            )

    def apply_server_selection(self):
        """Switch servers without crossing login sessions or replaying another server's queue."""
        if self.scan_busy or self.pending_card is not None or self.review_active:
            self.set_status("Save or cancel the current card review before switching servers.")
            return

        requested = self.server_combo.currentText().strip()
        self.debug_event(
            f"Use Server clicked; requested URL={eng._safe_debug_url(requested) if requested else 'local-only'}"
        )
        self.use_server_button.setEnabled(False)
        self.set_status("Switching CardScanner server…")
        QApplication.processEvents()
        try:
            result = eng.configure_server_url(requested, restore_session=False)
            self.debug_event(
                f"Server selection result: active={eng._safe_debug_url(eng.SERVER_URL) if eng.SERVER_URL else 'local-only'}; "
                f"session restored={result.get('authenticated')}; "
                f"session restore result={result.get('session_restore', {}).get('error', 'valid')}"
            )
        except ValueError as exc:
            self.set_status(f"Invalid server URL: {exc}")
            self.use_server_button.setEnabled(True)
            return
        except Exception as exc:
            traceback.print_exc()
            self.set_status(f"Could not switch CardScanner server: {exc}")
            self.use_server_button.setEnabled(True)
            return

        active_url = eng.SERVER_URL
        self.camera_settings.setValue("server_url", active_url)
        profiles = self.camera_settings.value("server_urls", [])
        if isinstance(profiles, str):
            profiles = [profiles]
        if active_url:
            profiles = [active_url] + [
                str(value) for value in (profiles or [])
                if str(value).strip() and str(value).strip() != active_url
            ]
            profiles = profiles[:10]
            self.camera_settings.setValue("server_urls", profiles)
        self.server_combo.blockSignals(True)
        self.server_combo.clear()
        for value in profiles or []:
            self.server_combo.addItem(str(value))
        self.server_combo.setEditText(active_url)
        self.server_combo.blockSignals(False)

        self.update_connection_status()
        if not active_url:
            self.set_status("Local-only mode selected. Loading the local card catalog…")
        else:
            self.set_status(f"Checking the saved session for {active_url} in the background…")
        self.start_server_data_tasks(
            restore_session=bool(active_url),
            sync=bool(active_url and eng.DATA_SYNC_ON_STARTUP),
            load_catalog=True,
            fetch_options=True,
            flush_queue=True,
            reason="server selection",
        )

    def authenticate_server(self):
        """Sign in/out using a normal CardScanner account, never a shared key."""
        if eng.SESSION_AUTHENTICATED:
            eng.logout_from_server()
            self.refresh_people()
            self.update_connection_status()
            self.set_status("Signed out of CardScanner. Offline scans remain queued for their originating account.")
            return

        if not eng.SERVER_URL:
            self.set_status("Choose a CardScanner server in Settings before signing in.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Sign in to CardScanner")
        dialog.setFixedWidth(440)
        dialog.setModal(True)
        dialog.setStyleSheet("""
            QDialog { background:#1a1a1a; color:#f1f1f1; }
            QLabel { color:#f1f1f1; font-size:14px; }
            QLineEdit {
                min-height:40px;
                padding:5px 10px;
                border:1px solid #454545;
                border-radius:6px;
                background:#242424;
                color:#f1f1f1;
                font-size:15px;
            }
            QPushButton {
                min-height:38px;
                padding:0 16px;
                border:1px solid #454545;
                border-radius:6px;
                background:#242424;
                color:#f1f1f1;
            }
        """)

        dialog_layout = QVBoxLayout(dialog)
        dialog_layout.setContentsMargins(22, 20, 22, 18)
        dialog_layout.setSpacing(10)

        intro = QLabel("Enter your CardScanner account credentials.")
        intro.setWordWrap(True)
        dialog_layout.addWidget(intro)

        dialog_layout.addWidget(QLabel("Username"))
        username_edit = QLineEdit()
        username_edit.setPlaceholderText("CardScanner username")
        username_edit.setClearButtonEnabled(True)
        dialog_layout.addWidget(username_edit)

        dialog_layout.addWidget(QLabel("Password"))
        password_edit = QLineEdit()
        password_edit.setPlaceholderText("Password")
        password_edit.setEchoMode(QLineEdit.Password)
        password_row = QHBoxLayout()
        password_row.setSpacing(6)
        password_row.addWidget(password_edit, 1)
        password_eye_button = QPushButton("👁")
        password_eye_button.setCheckable(True)
        password_eye_button.setFixedWidth(54)
        password_eye_button.setToolTip("Show password")
        password_eye_button.toggled.connect(
            lambda visible: (
                password_edit.setEchoMode(
                    QLineEdit.Normal if visible else QLineEdit.Password
                ),
                password_eye_button.setText("🙈" if visible else "👁"),
                password_eye_button.setToolTip(
                    "Hide password" if visible else "Show password"
                ),
            )
        )
        password_row.addWidget(password_eye_button)
        dialog_layout.addLayout(password_row)

        dialog_buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        dialog_buttons.button(QDialogButtonBox.Ok).setText("Sign in")
        dialog_buttons.accepted.connect(dialog.accept)
        dialog_buttons.rejected.connect(dialog.reject)
        dialog_layout.addWidget(dialog_buttons)

        username_edit.returnPressed.connect(password_edit.setFocus)
        password_edit.returnPressed.connect(dialog.accept)
        username_edit.setFocus()

        if dialog.exec() != QDialog.Accepted:
            return

        username = username_edit.text().strip()
        password = password_edit.text()

        if not username or not password:
            self.set_status("Enter both your CardScanner username and password.")
            return

        self.debug_event(
            f"Sign-in dialog submitted; selected server={eng._safe_debug_url(eng.SERVER_URL)}"
        )
        self.auth_button.setEnabled(False)
        self.set_status("Signing in to CardScanner…")
        QApplication.processEvents()
        self.debug_event(
            f"Sign-in submitted to {eng._safe_debug_url(eng.SERVER_URL)}; username value redacted"
        )
        result = eng.login_to_server(username, password)
        password = ""
        password_edit.clear()
        # Accounts with two-step login: ask for the code and finish the sign-in.
        # A wrong code ends the attempt, so offer a couple of tries per sign-in.
        if result.get("mfa_required"):
            code, accepted = QInputDialog.getText(
                self, "Two-step login",
                "Enter the 6-digit code from your authenticator app,\nor one of your recovery codes:",
            )
            if accepted and code.strip():
                self.set_status("Verifying your code…")
                QApplication.processEvents()
                result = eng.submit_mfa_code(code)
            else:
                eng.clear_server_session()
                result = {"success": False, "error": "Two-step code not entered."}
        self.debug_event(
            f"Sign-in result: success={result.get('success')}; "
            f"username={result.get('username', '<none>') if result.get('success') else '<not authenticated>'}; "
            f"error={result.get('error', '')}"
        )
        if not result.get("success"):
            self.set_status(f"Sign-in failed: {result.get('error', 'Unknown authentication error')}")
            self.auth_button.setEnabled(True)
            self.update_connection_status()
            return

        self.update_connection_status()
        self.set_status(
            f"Signed in as {result.get('username')}. "
            "Synchronizing the card catalog and prices in the background…"
        )
        self.start_server_data_tasks(
            restore_session=False,
            sync=eng.DATA_SYNC_ON_STARTUP,
            load_catalog=True,
            fetch_options=True,
            flush_queue=True,
            reason="sign-in",
        )

    def startup_background_tasks(self):
        """Restore the saved account and load server/local data after the window is shown."""
        self.start_server_data_tasks(
            restore_session=bool(eng.SERVER_URL),
            sync=bool(eng.DATA_SYNC_ON_STARTUP),
            load_catalog=True,
            fetch_options=True,
            flush_queue=True,
            reason="startup",
        )

    def start_server_data_tasks(
        self,
        *,
        restore_session=False,
        sync=True,
        load_catalog=True,
        fetch_options=True,
        flush_queue=True,
        reason="server",
    ):
        """Run server and catalog work in a QThread; the UI remains responsive."""
        if self.server_sync_worker is not None and self.server_sync_worker.isRunning():
            self.set_status("A server synchronization task is already running.")
            return False
        if load_catalog and (self.scan_busy or self.pending_card is not None or self.review_active):
            self.set_status("Save or cancel the pending card review before refreshing the card catalog.")
            return False

        if load_catalog:
            self.catalog_ready = False
            if hasattr(self, "scan_button"):
                self.scan_button.setEnabled(False)
        if hasattr(self, "sync_data_button"):
            self.sync_data_button.setEnabled(False)
        if hasattr(self, "use_server_button"):
            self.use_server_button.setEnabled(False)
        if hasattr(self, "server_combo"):
            self.server_combo.setEnabled(False)
        if hasattr(self, "auth_button"):
            self.auth_button.setEnabled(False)

        message = (
            "Checking the selected server data manifest and downloading changes…"
            if sync and eng.SERVER_URL
            else "Loading the local card catalog and checking the selected account…"
        )
        self.set_status(message)
        self.debug_event(
            f"Background server task started ({reason}); "
            f"server={eng._safe_debug_url(eng.SERVER_URL) if eng.SERVER_URL else 'local-only'}; "
            f"restore={bool(restore_session)}; sync={bool(sync)}; load_catalog={bool(load_catalog)}"
        )

        worker = ServerDataSyncWorker(
            restore_session=restore_session,
            sync=sync,
            load_catalog=load_catalog,
            fetch_options=fetch_options,
            flush_queue=flush_queue,
            parent=self,
        )
        worker.result_ready.connect(self.on_server_data_tasks_finished)
        worker.finished.connect(self.on_server_data_worker_stopped)
        self.server_sync_worker = worker
        worker.start()
        return True

    def on_server_data_tasks_finished(self, result):
        """Apply background task results to Qt widgets on the GUI thread."""
        result = result if isinstance(result, dict) else {}
        self.initial_auth_result = result.get("restore")
        self.initial_sync_result = result.get("sync")
        if "options" in result and isinstance(result.get("options"), dict):
            self.refresh_people(result["options"])

        if result.get("catalog_loaded") is not None:
            self.catalog_ready = bool(result.get("catalog_loaded"))
        if hasattr(self, "scan_button"):
            self.scan_button.setEnabled(
                self.catalog_ready
                and self.capture is not None
                and self.pending_card is None
                and not self.scan_busy
            )

        sync_result = result.get("sync")
        if not self.catalog_ready:
            self.set_status(
                "The card catalog could not be loaded. Existing local data was left untouched; "
                "check the debug log or terminal for details."
            )
        elif result.get("error"):
            self.set_status(f"Background server task finished with an error: {result['error']}")
        elif isinstance(sync_result, dict) and not sync_result.get("success"):
            errors = sync_result.get("errors", [])
            detail = "; ".join(str(value) for value in errors if value)
            detail = detail or str(sync_result.get("error") or "The server did not provide updated data.")
            self.set_status(
                "Catalog synchronization did not complete. The last working local catalog was retained. "
                + detail
            )
        elif isinstance(sync_result, dict):
            changed = sync_result.get("downloaded", [])
            if changed:
                details = []
                for name in changed:
                    info = sync_result.get("details", {}).get(name, {})
                    if name == "mtg_art_hashes.db":
                        rows = info.get("row_count")
                        hashes = info.get("phash_count")
                        rows_text = f"{int(rows):,}" if rows is not None else "unknown"
                        hashes_text = f"{int(hashes):,}" if hashes is not None else "unknown"
                        details.append(f"{rows_text} printings / {hashes_text} image hashes")
                    elif name == "tcg_prices.json":
                        price_rows = info.get("price_rows")
                        price_rows_text = f"{int(price_rows):,}" if price_rows is not None else "unknown"
                        details.append(f"{price_rows_text} price rows")
                note = "; ".join(details) if details else ", ".join(changed)
                if not eng.SERVER_URL or self.current_person is not None:
                    self.set_status(f"Server data synchronized. Updated: {note}.")
            elif not eng.SERVER_URL or self.current_person is not None:
                self.set_status("Server data is already up to date. Local catalog is ready.")
        elif not eng.SERVER_URL or self.current_person is not None:
            self.set_status("Local card catalog loaded. Scanner is ready.")

        queued = int(result.get("queued") or 0)
        if queued:
            self.set_status(
                f"{self.status_text} Uploaded {queued} queued scan(s) for this account."
            )
        self.debug_event(
            f"Background server task result: catalog_loaded={self.catalog_ready}; "
            f"sync_success={sync_result.get('success') if isinstance(sync_result, dict) else 'not requested'}; "
            f"downloaded={sync_result.get('downloaded', []) if isinstance(sync_result, dict) else []}; "
            f"queued={queued}; error={result.get('error', '')}"
        )
        self.update_connection_status()

    def on_server_data_worker_stopped(self):
        """Release the worker and controls after its finished signal reaches the GUI."""
        self.server_sync_worker = None
        self.sync_data_button.setEnabled(True)
        self.use_server_button.setEnabled(True)
        self.server_combo.setEnabled(True)
        self.auth_button.setEnabled(True)
        if self.capture is not None and self.pending_card is None and not self.scan_busy:
            self.scan_button.setEnabled(self.catalog_ready)
        if self._close_when_sync_finishes:
            self._close_when_sync_finishes = False
            QTimer.singleShot(0, self.close)

    def sync_server_data(self):
        """Start a manual catalog/price refresh without blocking the scanner window."""
        return self.start_server_data_tasks(
            restore_session=False,
            sync=True,
            load_catalog=True,
            fetch_options=False,
            flush_queue=False,
            reason="manual sync",
        )

    def refresh_people(self, options=None):
        """Resolve exactly the person linked to the signed-in account.

        Admin/manager accounts may be offered several authorized people by the API.
        The desktop scanner deliberately selects only the record whose account_id
        matches the authenticated username; it never lets the operator scan for
        another person.
        """
        options = options if isinstance(options, dict) else fetch_scanner_options()
        self.scanner_options_endpoint_ok = bool(options.get("options_endpoint_ok"))
        if self.scanner_options_endpoint_ok:
            self.vending_default = bool(options.get("scanner_vending_default", True))
            if hasattr(self, "vending_checkbox") and not self.review_active:
                self.vending_checkbox.setChecked(self.vending_default)
        self.people_options = options.get("people", [])
        self.current_person = None

        if not eng.SERVER_URL:
            # Local-only mode has one owner identity and no person picker.
            self.current_person = {
                "id": None,
                "name": LOCAL_OWNER_FALLBACK[0],
                "account_id": None,
                "account_name": None,
            }
        elif eng.server_authenticated():
            username = str(eng.SESSION_USERNAME or "").strip()
            own_people = [
                person for person in self.people_options
                if str(person.get("account_id") or "").strip().casefold() == username.casefold()
            ]
            if len(own_people) == 1:
                self.current_person = own_people[0]

        current_location = self.location_combo.currentData() if hasattr(self, "location_combo") else None
        current_location_name = self.location_combo.currentText() if hasattr(self, "location_combo") else ""
        self.location_combo.blockSignals(True)
        self.location_combo.clear()
        self.location_combo.addItem("Server default / none", None)
        for location in options.get("locations", []):
            self.location_combo.addItem(str(location.get("name") or "Unknown location"), location)
        for index in range(self.location_combo.count()):
            location = self.location_combo.itemData(index)
            if current_location and isinstance(location, dict) and (
                (current_location.get("id") is not None and location.get("id") == current_location.get("id"))
                or location.get("name") == current_location.get("name")
            ):
                self.location_combo.setCurrentIndex(index)
                break
            if not current_location and self.location_combo.itemText(index) == current_location_name:
                self.location_combo.setCurrentIndex(index)
        # Preserve user-entered storage labels that have not appeared in inventory yet.
        if not current_location and current_location_name.strip() and current_location_name.strip().casefold() != "server default / none":
            if self.location_combo.findText(current_location_name, Qt.MatchFixedString) < 0:
                self.location_combo.setEditText(current_location_name)
        self.location_combo.blockSignals(False)

        location_note = (
            f" · {len(options.get('locations', []))} location(s)"
            if options.get("locations") else " · server-default location"
        )
        if options.get("requires_sign_in"):
            self.set_status("Sign in to CardScanner to scan into your own collection.")
        elif eng.SERVER_URL and not options.get("options_endpoint_ok"):
            self.set_status("CardScanner account is signed in, but account scanner options could not be loaded.")
        elif eng.SERVER_URL and self.current_person is None:
            self.set_status(
                f"Account '{eng.SESSION_USERNAME}' is not mapped to exactly one active person. "
                "Ask the administrator to map your account before saving scans."
            )
        else:
            detail = self.current_person.get("name") if self.current_person else "your local collection"
            self.set_status(f"Scanner identity: {detail}{location_note}. Cards can only be saved to this collection.")

        if hasattr(self, "save_button"):
            self.update_review_save_state()

    def update_connection_status(self):
        if eng.SERVER_URL and eng.SESSION_AUTHENTICATED:
            self.auth_button.setText("Sign out")
            self.auth_button.setEnabled(True)
            if self.current_person:
                self.connection_light.setStyleSheet(
                    "color:#36d399; font-size:18px; border:0;"
                )
                self.connection_light.setToolTip(
                    f"Connected to {eng.SERVER_URL} as {eng.SESSION_USERNAME} · "
                    f"collection: {self.current_person.get('name')}"
                )
            else:
                self.connection_light.setStyleSheet(
                    "color:#f2c45a; font-size:18px; border:0;"
                )
                self.connection_light.setToolTip(
                    f"Signed in to {eng.SERVER_URL}, but no personal collection mapping is available."
                )
        elif eng.SERVER_URL:
            self.auth_button.setText("Sign in to CardScanner")
            self.auth_button.setEnabled(True)
            self.connection_light.setStyleSheet(
                "color:#f2c45a; font-size:18px; border:0;"
            )
            self.connection_light.setToolTip(
                f"Server selected but not signed in: {eng.SERVER_URL}"
            )
        else:
            self.auth_button.setText("Server not configured")
            self.auth_button.setEnabled(False)
            self.connection_light.setStyleSheet(
                "color:#8291a7; font-size:18px; border:0;"
            )
            self.connection_light.setToolTip(
                "Local-only mode. Scans stay on this computer."
            )

        self.update_profile_button()

    def _make_profile_avatar_icon(self, username):
        """Draw the same initial-based gradient avatar used by the web header."""
        initial = (str(username or "").strip()[:1] or "?").upper()
        avatar = QPixmap(64, 64)
        avatar.fill(Qt.transparent)
        painter = QPainter(avatar)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        gradient = QLinearGradient(0, 0, 64, 64)
        gradient.setColorAt(0.0, QColor("#287c95"))
        gradient.setColorAt(1.0, QColor("#31518d"))
        painter.setBrush(gradient)
        painter.setPen(QColor(255, 255, 255, 46))
        painter.drawEllipse(2, 2, 60, 60)
        painter.setPen(QColor("#f4fbff"))
        painter.setFont(QFont("Sans Serif", 25, QFont.Weight.ExtraBold))
        painter.drawText(avatar.rect(), Qt.AlignmentFlag.AlignCenter, initial)
        painter.end()
        return QIcon(avatar)

    def update_profile_button(self):
        """Keep the top-bar avatar and account menu in sync with session state."""
        if not hasattr(self, "profile_button"):
            return

        if eng.SERVER_URL and eng.SESSION_AUTHENTICATED:
            username = str(eng.SESSION_USERNAME or "").strip() or "CardScanner user"
            self.profile_button.setText(username)
            self.profile_button.setIcon(self._make_profile_avatar_icon(username))
            self.profile_button.setToolTip(f"Signed in as {username}. Open account actions.")
            self.profile_identity_action.setText(f"Signed in as {username}")
            self.profile_auth_action.setText("Sign out")
            self.profile_auth_action.setEnabled(True)
        elif eng.SERVER_URL:
            self.profile_button.setText("Not signed in")
            self.profile_button.setIcon(self._make_profile_avatar_icon("?"))
            self.profile_button.setToolTip("No CardScanner account is signed in. Open account actions.")
            self.profile_identity_action.setText("No account signed in")
            self.profile_auth_action.setText("Sign in to CardScanner")
            self.profile_auth_action.setEnabled(True)
        else:
            self.profile_button.setText("Local only")
            self.profile_button.setIcon(self._make_profile_avatar_icon("L"))
            self.profile_button.setToolTip("Local-only mode. No CardScanner server account is selected.")
            self.profile_identity_action.setText("Local-only mode")
            self.profile_auth_action.setText("Sign in unavailable")
            self.profile_auth_action.setEnabled(False)

    def set_status(self, text):
        self.status_text = str(text)
        self.status_label.setText(self.status_text)

    def review_fields_match_pending(self):
        """Only permit saving when editable identification fields still match the selected printing."""
        if not self.pending_card:
            return False
        expected_name = str(self.pending_card.get("name") or "").strip().casefold()
        expected_set = str(self.pending_card.get("set") or "").strip().upper()
        expected_number = str(self.pending_card.get("collector_number") or "").strip().casefold()
        return (
            self.review_name_edit.text().strip().casefold() == expected_name
            and self.review_set_edit.text().strip().upper() == expected_set
            and self.review_collector_edit.text().strip().casefold() == expected_number
        )

    def pending_printing_finishes(self):
        """Return the selected printing's known Scryfall finish list, if available."""
        card = self.pending_card if isinstance(self.pending_card, dict) else {}
        for key in ("server_finishes", "finishes"):
            finishes = card.get(key)
            if isinstance(finishes, (list, tuple)) and finishes:
                return list(finishes)
        return []

    def pending_finish_is_supported(self):
        """Etched must be explicitly advertised by this exact printing."""
        if eng.normalize_print_finish(getattr(self, "pending_finish", "normal")) != "etched":
            return True
        return eng.supports_print_finish("etched", self.pending_printing_finishes())

    def update_review_save_state(self):
        if not hasattr(self, "save_button"):
            return
        identity_ready = bool(self.current_person)
        if eng.SERVER_URL:
            identity_ready = bool(
                identity_ready
                and eng.server_authenticated()
                and str((self.current_person or {}).get("account_id") or "").strip().casefold()
                    == str(eng.SESSION_USERNAME or "").strip().casefold()
                and (self.current_person or {}).get("id") is not None
            )
        fields_match = self.review_fields_match_pending()
        finish_supported = self.pending_finish_is_supported()
        self.save_button.setEnabled(bool(
            self.review_active and identity_ready and fields_match and finish_supported
        ))
        if self.review_active and self.pending_card and not finish_supported:
            self.review_detail_label.setText(
                "Etched Foil is not listed as a supported finish for this printing. "
                "Choose a finish that this printing actually offers."
            )
        elif self.review_active and self.pending_card and not fields_match:
            self.review_detail_label.setText(
                "The edited name, set, or collector number no longer matches the selected printing. "
                "Choose the correct printing from the inline results before saving."
            )
        elif self.review_active and self.pending_card and not identity_ready:
            self.review_detail_label.setText(
                "The current CardScanner account has no unique self-collection mapping. "
                "Saving is disabled until the account is mapped."
            )

    def on_review_fields_changed(self, _value=None):
        if getattr(self, "review_active", False):
            self.update_review_save_state()
        self.schedule_review_search()

    def on_review_quantity_changed(self, value):
        self.pending_quantity = max(1, int(value))

    def open_settings_dialog(self):
        """Open server selection, account authentication, and catalog sync settings."""
        if self.server_combo.count() == 0 and eng.SERVER_URL:
            self.server_combo.addItem(eng.SERVER_URL)
        self.server_combo.setEditText(eng.SERVER_URL or self.server_combo.currentText())
        self.update_connection_status()
        self.settings_dialog.exec()

    def update_hotkey_label(self):
        names = {
            "scan": "Scan",
            "save": "Save",
            "cancel": "Cancel",
            "finish": "Normal/Foil",
        }
        parts = [
            f"{self.hotkeys.get(key, default)} = {names[key]}"
            for key, default in (
                ("scan", "Space"), ("save", "Y"),
                ("cancel", "N"), ("finish", "F"),
            )
        ]
        self.hotkey_label.setText(
            "Hotkeys: " + " · ".join(parts)
            + " · Mouse wheel = Zoom · Drag = Pan · Double-click = Reset view"
        )
        if hasattr(self, "scan_button"):
            self.scan_button.setText(
                f"Scan Card  [{self.hotkeys.get('scan', 'Space')}]"
            )

    def _sequence_for_hotkey(self, binding):
        text = str(binding or "").strip()
        if text.casefold() in {"space", "spacebar"}:
            return QKeySequence(Qt.Key_Space)
        if text.casefold() in {"enter", "return"}:
            return QKeySequence(Qt.Key_Return)
        if text.casefold() in {"esc", "escape"}:
            return QKeySequence(Qt.Key_Escape)
        return QKeySequence.fromString(text, QKeySequence.PortableText)

    def _event_hotkey_text(self, event):
        # PySide6 exposes Qt 6 keyboard modifiers as an enum with an integer
        # .value; int(enum) is not supported by all supported PySide6 builds.
        modifiers = event.modifiers()
        modifier_bits = int(getattr(modifiers, "value", modifiers))
        sequence = QKeySequence(int(event.key()) | modifier_bits)
        return sequence.toString(QKeySequence.PortableText).casefold()

    def eventFilter(self, watched, event):
        """Handle scanner shortcuts before focused widgets receive their key events."""
        if event.type() == QEvent.KeyRelease:
            if self._event_hotkey_text(event) == self.hotkeys["scan"].casefold():
                self.space_latched = False
            return super().eventFilter(watched, event)

        if event.type() != QEvent.KeyPress:
            return super().eventFilter(watched, event)

        # Dialogs and text-entry controls keep normal keyboard behavior,
        # including native key auto-repeat while the user is typing.
        if QApplication.activeModalWidget() is not None:
            return super().eventFilter(watched, event)

        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QPlainTextEdit, QKeySequenceEdit)):
            return super().eventFilter(watched, event)
        if isinstance(focus, QComboBox) and focus.isEditable():
            return super().eventFilter(watched, event)

        # Do not let a held scanner key repeat scans or other actions.
        if event.isAutoRepeat():
            return True

        key_text = self._event_hotkey_text(event)
        key = event.key()

        if key_text == self.hotkeys["scan"].casefold():
            # A single physical key press can start at most one scan.
            if self.space_latched or self.scan_busy or self.review_active:
                self.space_latched = True
                return True
            if time.monotonic() < self.scan_block_until:
                self.space_latched = True
                return True

            self.space_latched = True
            print("[HOTKEY] scan key handler activated", flush=True)
            self.debug_event("Scan shortcut activated.")
            self.scan_card()
            return True

        if (
            key_text == self.hotkeys["save"].casefold()
            or key in (Qt.Key_Return, Qt.Key_Enter)
        ):
            if self.pending_card is not None:
                print("[HOTKEY] save key handler activated", flush=True)
                self.debug_event("Save shortcut activated.")
                self.save_pending()
                return True

        if key_text == self.hotkeys["cancel"].casefold():
            if self.pending_card is not None or self.review_active:
                print("[HOTKEY] cancel key handler activated", flush=True)
                self.debug_event("Cancel shortcut activated.")
                self.cancel_pending()
                return True

        if key_text == self.hotkeys["finish"].casefold():
            if self.pending_card is None and not self.scan_busy:
                print("[HOTKEY] finish key handler activated", flush=True)
                self.debug_event("Finish shortcut activated.")
                next_index = (self.finish_combo.currentIndex() + 1) % max(1, self.finish_combo.count())
                self.finish_combo.setCurrentIndex(next_index)
                return True

        return super().eventFilter(watched, event)

    def open_hotkey_settings(self):
        """Edit single-key bindings and persist them in QSettings."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Keyboard Shortcuts")
        dialog.setMinimumWidth(480)
        dialog.setStyleSheet(
            "QDialog { background:#09111f; color:#e9f2ff; } "
            "QLabel { color:#e9f2ff; }"
        )
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            "Click a field and press a single key. Each action must use a different key."
        ))

        labels = {
            "scan": "Scan card",
            "save": "Save card",
            "cancel": "Cancel review",
            "finish": "Toggle Normal / Foil",
        }
        editors = {}
        for action, label_text in labels.items():
            row = QHBoxLayout()
            row.addWidget(QLabel(label_text), 1)
            editor = QKeySequenceEdit(QKeySequence(self.hotkeys[action]))
            editor.setMaximumSequenceLength(1)
            editor.setMinimumWidth(180)
            editors[action] = editor
            row.addWidget(editor)
            layout.addLayout(row)

        def reset_defaults():
            defaults = {"scan": "Space", "save": "Y", "cancel": "N", "finish": "F"}
            for action, editor in editors.items():
                editor.setKeySequence(QKeySequence(defaults[action]))

        reset_button = QPushButton("Restore defaults")
        reset_button.clicked.connect(reset_defaults)
        layout.addWidget(reset_button)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        layout.addWidget(buttons)

        def apply_shortcuts():
            values = {
                action: editor.keySequence().toString(QKeySequence.PortableText)
                for action, editor in editors.items()
            }
            if any(not value for value in values.values()):
                QMessageBox.warning(dialog, "Invalid shortcuts", "Every action needs a key.")
                return
            normalized = [value.casefold() for value in values.values()]
            if len(set(normalized)) != len(normalized):
                QMessageBox.warning(
                    dialog, "Duplicate shortcuts",
                    "Each action must have a different key. Change the duplicate binding and try again."
                )
                return
            self.hotkeys = values
            for action, value in values.items():
                self.camera_settings.setValue(f"hotkey_{action}", value)
            self.update_hotkey_label()
            dialog.accept()

        buttons.accepted.connect(apply_shortcuts)
        buttons.rejected.connect(dialog.reject)
        dialog.exec()

    def open_expanded_review_image(self):
        sid = str(getattr(self, "current_review_image_sid", "") or "")
        face_items = getattr(self, "review_image_face_cache", {}).get(sid, [])
        if not face_items:
            pixmap = getattr(self.review_image_label, "source_pixmap", QPixmap())
            face_items = [("Selected Printing", pixmap)] if not pixmap.isNull() else []
        if not face_items:
            return
        captured = getattr(self, "captured_card_pixmap", QPixmap())
        if (
            len(face_items) == 1
            and not captured.isNull()
            and captured.cacheKey() == face_items[0][1].cacheKey()
        ):
            # During OCR the review thumbnail is the captured image itself.
            captured = QPixmap()
        dialog = ExpandedCardImageDialog(face_items, captured, self)
        dialog.exec()

    def show_review_card_image(self, card):
        """Load the selected printing and every face of a double-sided card."""
        sid = str((card or {}).get("id") or "").strip()
        if not sid:
            self.current_review_image_sid = None
            captured = getattr(self, "captured_card_pixmap", QPixmap())
            if not captured.isNull():
                self.review_image_label.setText("")
                self.review_image_label.set_source_pixmap(captured)
            else:
                self.review_image_label.set_source_pixmap(QPixmap())
                self.review_image_label.setText("No matched printing yet")
            return

        self.current_review_image_sid = sid
        if sid in self.review_image_cache:
            self.review_image_label.setText("")
            self.review_image_label.set_source_pixmap(self.review_image_cache[sid])
            return

        selected = dict(card or {})
        cached_printing = None
        if not selected.get("image_faces") or not selected.get("image_url"):
            try:
                cached = eng._read_scryfall_cache()
                for prints in cached.values():
                    if not isinstance(prints, list):
                        continue
                    cached_printing = next(
                        (
                            item for item in prints
                            if isinstance(item, dict) and str(item.get("id") or "") == sid
                        ),
                        None,
                    )
                    if cached_printing:
                        break
            except Exception:
                cached_printing = None
        if cached_printing:
            for key in ("image_url", "image_faces", "layout", "face_names"):
                if not selected.get(key) and cached_printing.get(key):
                    selected[key] = cached_printing[key]

        layout = str(selected.get("layout") or "").casefold()
        face_names = selected.get("face_names") if isinstance(selected.get("face_names"), list) else []
        is_double_faced = (
            layout in getattr(eng, "DOUBLE_SIDED_LAYOUTS", set())
            or len(face_names) > 1
            or "//" in str(selected.get("name") or "")
        )
        image_faces = selected.get("image_faces")
        image_faces = image_faces if isinstance(image_faces, list) else []
        image_url = str(selected.get("image_url") or "").strip()

        # Old cache records and local-art matches may only have a front image.
        # Fetch the full Scryfall object for a DFC so the back face is not lost.
        if not image_faces or (is_double_faced and len(image_faces) < 2) or not image_url:
            try:
                scryfall_card = eng._request_scryfall_card(sid)
                metadata = eng.scryfall_printing_image_metadata(scryfall_card)
                if metadata.get("image_faces"):
                    image_faces = metadata["image_faces"]
                image_url = metadata.get("image_url") or image_url
            except Exception as exc:
                print(f"[REVIEW IMAGE] Could not retrieve printing {sid}: {exc}")

        if not image_faces and image_url:
            image_faces = [{
                "side": "Card",
                "name": str(selected.get("name") or "").strip(),
                "image_url": image_url,
            }]

        if not image_faces:
            self.review_image_label.set_source_pixmap(QPixmap())
            self.review_image_label.setText("Printing image unavailable")
            return

        downloaded_faces = []
        try:
            for index, face in enumerate(image_faces):
                if not isinstance(face, dict):
                    continue
                face_url = str(face.get("image_url") or "").strip()
                if not face_url:
                    continue
                response = requests.get(
                    face_url,
                    headers={"User-Agent": eng.SCRYFALL_USER_AGENT},
                    timeout=eng.SCRYFALL_TIMEOUT,
                )
                response.raise_for_status()
                pixmap = QPixmap()
                if not pixmap.loadFromData(response.content):
                    raise RuntimeError(f"Downloaded face {index + 1} could not be decoded")
                side = str(face.get("side") or ("Front" if index == 0 else "Back")).strip()
                face_name = str(face.get("name") or "").strip()
                label = f"{side} · {face_name}" if face_name else side
                downloaded_faces.append((label, pixmap))

            if not downloaded_faces:
                raise RuntimeError("Scryfall did not provide any usable printing images")
            self.review_image_face_cache[sid] = downloaded_faces
            preview = compose_review_face_preview(downloaded_faces)
            self.review_image_cache[sid] = preview
            self.review_image_label.setText("")
            self.review_image_label.set_source_pixmap(preview)
        except Exception as exc:
            print(f"[REVIEW IMAGE] Could not load printing {sid}: {exc}")
            self.review_image_label.set_source_pixmap(QPixmap())
            self.review_image_label.setText("Printing image unavailable")

    def populate_review_panel(
        self, card=None, *, name_guess="", ocr_score=0.0,
        use_printing_metadata=False, ocr_set_guess=None, ocr_collector_guess=None,
    ):
        self.review_active = True
        if ocr_set_guess is None:
            ocr_set_guess = str(getattr(eng, "LAST_OCR_SET_GUESS", "") or "").strip().upper()
        else:
            ocr_set_guess = str(ocr_set_guess or "").strip().upper()
        if ocr_collector_guess is None:
            ocr_collector_guess = str(getattr(eng, "LAST_OCR_COLLECTOR_GUESS", "") or "").strip()
        else:
            ocr_collector_guess = str(ocr_collector_guess or "").strip()

        self.review_name_edit.blockSignals(True)
        self.review_set_edit.blockSignals(True)
        self.review_collector_edit.blockSignals(True)
        field_name = (card or {}).get("name") if use_printing_metadata else (name_guess or (card or {}).get("name"))
        field_set = (card or {}).get("set") if use_printing_metadata else (ocr_set_guess or (card or {}).get("set"))
        field_collector = (
            (card or {}).get("collector_number")
            if use_printing_metadata
            else (ocr_collector_guess or (card or {}).get("collector_number"))
        )
        self.review_name_edit.setText(str(field_name or ""))
        self.review_set_edit.setText(str(field_set or "").upper())
        self.review_collector_edit.setText(str(field_collector or ""))
        self._review_initial_set_value = str(field_set or "").upper()
        self._review_initial_collector_value = str(field_collector or "")
        self._review_ocr_set_guess = ocr_set_guess
        self._review_ocr_collector_guess = ocr_collector_guess
        self.review_name_edit.blockSignals(False)
        self.review_set_edit.blockSignals(False)
        self.review_collector_edit.blockSignals(False)

        if not getattr(eng, "OCR_AVAILABLE", True):
            self.review_ocr_label.setText(
                "CardScanner Lite · automatic OCR is disabled. "
                "The candidate below is based on artwork matching; verify it manually."
            )
            if card:
                self.review_detail_label.setText(
                    f"Visual candidate: {card.get('set') or '?'} #{card.get('collector_number') or '?'} · "
                    f"{card.get('rarity') or 'Rarity unknown'}. Confirm the exact printing manually."
                )
            else:
                self.review_detail_label.setText(
                    "No confident artwork match. Type the card name below to search the local catalog."
                )
        else:
            score_text = f"{float(ocr_score):.0f}% name confidence" if ocr_score else "name confidence unavailable"
            ocr_parts = [f"name: {name_guess or 'unreadable'}", f"set: {ocr_set_guess or 'unreadable'}",
                         f"collector: {ocr_collector_guess or 'unreadable'}"]
            self.review_ocr_label.setText("OCR best guesses · " + " · ".join(ocr_parts) + f" · {score_text}")
            if card:
                self.review_detail_label.setText(
                    f"Candidate printing: {card.get('set') or '?'} #{card.get('collector_number') or '?'} · "
                    f"{card.get('rarity') or 'Rarity unknown'}. Compare with the OCR guesses and confirm."
                )
            else:
                self.review_detail_label.setText(
                    "No printing confirmed yet. Search results below are ranked against the OCR set and collector guesses."
                )
        self.show_review_card_image(card)
        self.update_review_save_state()
        self.review_results.clear()
        self.review_result_cards = {}
        if isinstance(card, dict):
            set_code = str(card.get("set") or "?").upper()
            collector = str(card.get("collector_number") or "?")
            candidate_item = QListWidgetItem(
                f"{card.get('name') or 'Recognized printing'}\n"
                f"{set_code} #{collector}  ·  SCAN CANDIDATE  ·  searching alternatives…"
            )
            review_key = eng.printing_review_key(card)
            self.review_result_cards[review_key] = card
            candidate_item.setData(Qt.UserRole, review_key)
            candidate_item.setToolTip(
                "This is the printing already identified by the scan. "
                "Other printings will appear here as the catalog search completes."
            )
            self.review_results.addItem(candidate_item)
            self.review_results.setCurrentRow(0)
        else:
            self.change_printing_button.setEnabled(False)
            waiting_item = QListWidgetItem("Searching the local printing catalog…")
            waiting_item.setFlags(Qt.NoItemFlags)
            self.review_results.addItem(waiting_item)
        self.schedule_review_search()

    def schedule_review_search(self):
        if not hasattr(self, "review_search_timer") or not hasattr(self, "review_results"):
            return
        self.review_search_timer.stop()
        self.review_search_timer.start()

    def review_metadata_guesses(self):
        """Use OCR values until the operator explicitly edits the set/collector fields."""
        current_set = self.review_set_edit.text().strip().upper()
        current_collector = self.review_collector_edit.text().strip()
        if not self.review_active:
            return current_set, _compact_collector(current_collector)

        initial_set = str(getattr(self, "_review_initial_set_value", "") or "").strip().upper()
        initial_collector = str(getattr(self, "_review_initial_collector_value", "") or "").strip()
        ocr_set = str(getattr(self, "_review_ocr_set_guess", "") or "").strip().upper()
        ocr_collector = str(getattr(self, "_review_ocr_collector_guess", "") or "").strip()

        effective_set = current_set if current_set != initial_set else ocr_set
        effective_collector = (
            current_collector
            if current_collector.casefold() != initial_collector.casefold()
            else ocr_collector
        )
        return effective_set, _compact_collector(effective_collector)

    def run_review_search_safely(self):
        """Keep the recognized printing visible if live catalog search raises."""
        try:
            self.update_review_search_results()
        except Exception as exc:
            trace = traceback.extract_tb(exc.__traceback__)
            location = trace[-1] if trace else None
            detail = (
                f" at {location.filename}:{location.lineno} in {location.name}"
                if location else ""
            )
            self.debug_event(
                f"Printing search crashed: {type(exc).__name__}: {exc}{detail}"
            )
            print(f"[PRINTING SEARCH] Unexpected error:\n{traceback.format_exc()}")
            self.review_results.clear()
            self.review_result_cards = {}
            self.change_printing_button.setEnabled(False)
            query = self.review_name_edit.text().strip()
            pending = getattr(self, "pending_card", None)
            if (
                isinstance(pending, dict)
                and eng.printing_name_query_matches(pending.get("name") or "", query)
            ):
                set_code = str(pending.get("set") or "?").upper()
                collector = str(pending.get("collector_number") or "?")
                item = QListWidgetItem(
                    f"{pending.get('name') or 'Recognized printing'}\n"
                    f"{set_code} #{collector}  ·  SCAN CANDIDATE  ·  search error"
                )
                review_key = eng.printing_review_key(pending)
                self.review_result_cards[review_key] = pending
                item.setData(Qt.UserRole, review_key)
                item.setToolTip(
                    "The scan candidate is still available. Review the debug log for "
                    "the printing-search error before relying on alternative results."
                )
            else:
                item = QListWidgetItem(
                    "Printing search failed. The scan candidate is not a match for the current name."
                )
                item.setFlags(Qt.NoItemFlags)
            self.review_results.addItem(item)
            if item.flags() != Qt.NoItemFlags:
                self.review_results.setCurrentRow(0)

    def update_review_search_results(self):
        query = self.review_name_edit.text().strip()
        if len(query) < 2:
            self.review_results.clear()
            self.review_result_cards = {}
            self.change_printing_button.setEnabled(False)
            item = QListWidgetItem("Enter at least two characters of the card name.")
            item.setFlags(Qt.NoItemFlags)
            self.review_results.addItem(item)
            return

        set_guess, collector_guess = self.review_metadata_guesses()

        # OCR hints can be incomplete or truncated (for example, 438 read as
        # 43). Search the strict OCR combination first, but progressively relax
        # the filters and include the current recognition candidate so a bad
        # footer read never hides a plausible printing.
        pending_candidate = getattr(self, "pending_card", None)
        candidate_matches_name = (
            isinstance(pending_candidate, dict)
            and eng.printing_name_query_matches(
                pending_candidate.get("name") or "", query
            )
        )
        if not candidate_matches_name:
            pending_candidate = None

        candidate_set = (
            str(pending_candidate.get("set") or "").strip().upper()
            if pending_candidate else self.review_set_edit.text().strip().upper()
        )
        candidate_collector = (
            str(pending_candidate.get("collector_number") or "").strip()
            if pending_candidate else ""
        )
        search_queries = eng.build_printing_search_queries(
            query,
            ocr_set_code=set_guess,
            ocr_collector_number=collector_guess,
            candidate_set_code=candidate_set,
            candidate_collector_number=candidate_collector,
        )
        self.debug_event(
            f"Printing search started: query_words={len(query.split())}; "
            f"candidate_retained={bool(pending_candidate)}; "
            f"query_count={len(search_queries)}; "
            f"set_hint={bool(set_guess)}; collector_hint={bool(collector_guess)}"
        )

        cards_by_key = {}
        for query_index, search_query in enumerate(search_queries, start=1):
            try:
                found_cards = search_manual_printings(search_query, 40)
                self.debug_event(
                    f"Printing search query {query_index}/{len(search_queries)} "
                    f"returned {len(found_cards)} candidates"
                )
            except Exception as exc:
                self.debug_event(
                    f"Printing search query {query_index}/{len(search_queries)} "
                    f"failed: {type(exc).__name__}"
                )
                print(f"[PRINTING SEARCH] Query failed for {search_query!r}: {exc}")
                continue
            for card in found_cards:
                key = str(card.get("id") or "").strip() or (
                    str(card.get("name") or "").casefold(),
                    str(card.get("set") or "").casefold(),
                    str(card.get("collector_number") or "").casefold(),
                )
                cards_by_key[key] = card

        # Keep the auto-recognized same-name printing available even if the
        # catalog search was narrowed by a bad OCR value or a missing export.
        if pending_candidate:
            candidate_key = str(pending_candidate.get("id") or "").strip() or (
                str(pending_candidate.get("name") or "").casefold(),
                str(pending_candidate.get("set") or "").casefold(),
                str(pending_candidate.get("collector_number") or "").casefold(),
            )
            cards_by_key.setdefault(candidate_key, pending_candidate)

        cards = list(cards_by_key.values())
        scan_hashes = getattr(self, "pending_scan_hashes", None)
        image_distances = eng.score_printing_candidates(scan_hashes, cards)
        self.debug_event(
            f"Printing search complete: candidates={len(cards)}; "
            f"scan_candidate_included={bool(pending_candidate)}; "
            f"scan_hashes={len(scan_hashes or [])}; "
            f"art_hashes_scored={len(image_distances)}"
        )

        def evidence(card):
            set_code = str(card.get("set") or "").strip().upper()
            collector = str(card.get("collector_number") or "").strip()
            set_match = bool(set_guess and set_code == set_guess)
            number_match = bool(
                collector_guess and _compact_collector(collector) == collector_guess
            )
            metadata_score = 0
            if set_guess:
                metadata_score += 12 if set_match else -8
            if collector_guess:
                metadata_score += 12 if number_match else -8
            distance = image_distances.get(str(card.get("id") or ""))
            visual_score = max(0, 50 - (2 * distance)) if distance is not None else 0
            return metadata_score + visual_score, metadata_score, distance, set_match, number_match

        candidate_id = str((pending_candidate or {}).get("id") or "").strip()

        def is_recognition_candidate(card):
            if candidate_id:
                return str(card.get("id") or "").strip() == candidate_id
            if not pending_candidate:
                return False
            return (
                str(card.get("name") or "").casefold()
                == str(pending_candidate.get("name") or "").casefold()
                and str(card.get("set") or "").casefold()
                == str(pending_candidate.get("set") or "").casefold()
                and str(card.get("collector_number") or "").casefold()
                == str(pending_candidate.get("collector_number") or "").casefold()
            )

        def sort_key(card):
            total, metadata, distance, _set_match, _number_match = evidence(card)
            exact_metadata_match = bool(
                set_guess and collector_guess and _set_match and _number_match
            )
            recognition_candidate = is_recognition_candidate(card)
            return (
                0 if exact_metadata_match else 1,
                0 if recognition_candidate else 1,
                -total,
                distance if distance is not None else 65,
                -metadata,
                str(card.get("name") or "").casefold(),
                str(card.get("set") or ""),
                str(card.get("collector_number") or ""),
            )

        cards.sort(key=sort_key)
        if len(cards) > 40:
            visible_cards = cards[:40]
            if pending_candidate:
                candidate_id = str(pending_candidate.get("id") or "").strip()
                if candidate_id and not any(
                    str(card.get("id") or "").strip() == candidate_id
                    for card in visible_cards
                ):
                    visible_cards[-1] = pending_candidate
                    visible_cards.sort(key=sort_key)
            cards = visible_cards
        if not cards:
            self.debug_event("Printing search produced no candidates for the current review query")
            self.review_results.clear()
            self.review_result_cards = {}
            self.change_printing_button.setEnabled(False)
            item = QListWidgetItem(
                "No printing matches for this search. Try another part of the card name or check the catalog."
            )
            item.setFlags(Qt.NoItemFlags)
            self.review_results.addItem(item)
            return

        # Keep the previous candidate visible until a completed search can replace it.
        self.review_results.clear()
        self.review_result_cards = {}
        self.review_result_scores = {}
        for card in cards:
            total, _metadata, distance, set_match, number_match = evidence(card)
            set_code = str(card.get("set") or "?").upper()
            collector = str(card.get("collector_number") or "?")
            if set_guess and collector_guess and set_match and number_match:
                comparison_label = "SET + NUMBER MATCH"
            elif is_recognition_candidate(card):
                comparison_label = "SCAN CANDIDATE · CHECK OCR"
            elif set_match:
                comparison_label = "SET MATCH"
            elif number_match:
                comparison_label = "NUMBER MATCH"
            elif set_guess or collector_guess:
                comparison_label = "METADATA DIFFERS"
            else:
                comparison_label = "NO SET/NUMBER GUESS"

            if distance is None:
                art_label = "ART HASH N/A"
                art_strength = "unavailable"
            elif distance <= 12:
                art_label = f"ART {distance}/64 · STRONG"
                art_strength = "strong visual match"
            elif distance <= 18:
                art_label = f"ART {distance}/64 · POSSIBLE"
                art_strength = "possible visual match"
            else:
                art_label = f"ART {distance}/64 · WEAK"
                art_strength = "weak visual match"

            label = (
                f"{card.get('name', 'Unknown')}\n"
                f"{set_code} #{collector}  ·  {art_label}  ·  {comparison_label}  ·  SCORE {total}"
            )
            item = QListWidgetItem(label)
            review_key = eng.printing_review_key(card)
            self.review_result_cards[review_key] = card
            item.setData(Qt.UserRole, review_key)
            item.setToolTip(
                f"{card.get('name', 'Unknown')} · {set_code} #{collector}\n"
                f"{art_strength}; {comparison_label.lower()}; combined ranking score {total}. "
                "Hash distance is a ranking aid, not proof of the printing."
            )
            self.review_results.addItem(item)
            self.review_result_scores[str(card.get("id") or "")] = {
                "score": total, "distance": distance, "art_strength": art_strength,
                "set_match": set_match, "number_match": number_match,
            }

        self.review_results.setCurrentRow(0)

    def on_review_search_selection_changed(self, current, _previous):
        review_key = current.data(Qt.UserRole) if current else None
        card = (
            self.review_result_cards.get(review_key)
            if isinstance(review_key, str) else None
        )
        self.change_printing_button.setEnabled(isinstance(card, dict))
        if not isinstance(card, dict):
            return
        set_code = str(card.get("set") or "?").upper()
        collector = str(card.get("collector_number") or "?")
        evidence = getattr(self, "review_result_scores", {}).get(str(card.get("id") or ""), {})
        distance = evidence.get("distance")
        art_text = (
            f"pHash distance {distance}/64 ({evidence.get('art_strength')})"
            if distance is not None else "no local artwork hash available"
        )
        metadata_text = []
        set_guess, collector_guess = self.review_metadata_guesses()
        if set_guess:
            metadata_text.append("set agrees" if evidence.get("set_match") else "set differs")
        if collector_guess:
            metadata_text.append("collector agrees" if evidence.get("number_match") else "collector differs")
        if not metadata_text:
            metadata_text.append("no OCR set/collector guess")
        self.review_detail_label.setText(
            f"Search candidate: {card.get('name')} · {set_code} #{collector}. "
            f"{'; '.join(metadata_text)}; {art_text}. Use Selected Printing to confirm."
        )
        self.show_review_card_image(card)

    def apply_selected_review_printing(self):
        item = self.review_results.currentItem()
        review_key = item.data(Qt.UserRole) if item else None
        selected = (
            self.review_result_cards.get(review_key)
            if isinstance(review_key, str) else None
        )
        if not isinstance(selected, dict):
            return

        manual_entry = not self.review_active
        selected = dict(selected)
        quantity = max(1, int(self.review_quantity_spin.value()))
        finish = eng.choose_supported_print_finish(
            getattr(self, "pending_finish", "normal"),
            selected.get("server_finishes") or selected.get("finishes") or [],
        )

        self.set_status(f"Looking up price for {selected.get('name', 'card')}…")
        QApplication.processEvents()
        tcg_id = selected.get("tcg_id")
        prices = eng.get_remote_prices(str(tcg_id)) if tcg_id else None
        pricing = eng.get_remote_card_pricing(selected) if (
            selected.get("id") and eng.SERVER_URL and eng.server_authenticated()
        ) else None
        if pricing:
            selected["server_finishes"] = pricing.get("finishes") or selected.get("finishes") or []
            finish = eng.choose_supported_print_finish(finish, selected["server_finishes"])
            if prices is None:
                prices = {
                    "normal": pricing.get("normal"),
                    "foil": pricing.get("foil"),
                }
            tcg_id = pricing.get("tcgplayer_id") or tcg_id
        if prices is None:
            prices = eng.tcg_prices.get(str(tcg_id), {}) if tcg_id else {}

        # Do not substitute a generic foil price for an etched physical finish.
        chosen = prices.get(finish) if isinstance(prices, dict) else None
        price = f"{chosen:.2f}" if isinstance(chosen, (float, int)) else "N/A"
        selected["_finish_prices"] = dict(prices) if isinstance(prices, dict) else {}

        self.pending_card = selected
        self.pending_finish = finish
        self.pending_quantity = quantity
        self.pending_price = price
        ocr_name = str(getattr(eng, "LAST_OCR_NAME_GUESS", "") or "").strip()
        ocr_score = float(getattr(eng, "LAST_OCR_NAME_SCORE", 0.0) or 0.0)
        self.populate_review_panel(
            selected,
            name_guess=(selected.get("name") if manual_entry else (ocr_name or selected.get("name"))),
            ocr_score=(0.0 if manual_entry else ocr_score),
            use_printing_metadata=True,
            ocr_set_guess=("" if manual_entry else None),
            ocr_collector_guess=("" if manual_entry else None),
        )
        self.set_finish_options(selected.get("server_finishes") or selected.get("finishes"), finish)
        finish = self.pending_finish
        chosen = selected["_finish_prices"].get(finish)
        price = f"{chosen:.2f}" if isinstance(chosen, (float, int)) else "N/A"
        self.pending_price = price
        self.review_quantity_spin.setValue(quantity)
        self.update_review_save_state()
        self.cancel_button.setEnabled(True)
        if manual_entry:
            self.review_ocr_label.setText(
                "Manual entry: printing selected from the local catalog / Scryfall. No camera OCR used."
            )

        collector = selected.get("collector_number") or "?"
        price_text = f"${price}" if price != "N/A" else "Price unavailable"
        label = "Manual printing selected" if manual_entry else "Printing confirmed"
        self.set_status(
            f"{label}: {selected.get('name')} · {eng.print_finish_label(finish)} · "
            f"{selected.get('set')} #{collector} · Qty {quantity} · {price_text}. "
            "Review and save when correct."
        )

    def set_finish_options(self, finishes=None, preferred=None, *, allow_unknown=False):
        """Show printing-supported finishes; unknown data never exposes Etched Foil."""
        supported = []
        for raw in finishes or []:
            finish = eng.normalize_print_finish(raw)
            if finish not in supported:
                supported.append(finish)
        if not supported:
            # Local art-hash entries don't include Scryfall finish metadata. Keep
            # the common choices, but never offer Etched without explicit proof.
            supported = ["normal", "foil", "etched"] if allow_unknown else ["normal", "foil"]
        supported = [finish for finish in ("normal", "foil", "etched") if finish in supported]
        if allow_unknown and not finishes:
            selected = eng.normalize_print_finish(
                preferred if preferred is not None else self.pending_finish
            )
        else:
            selected = eng.choose_supported_print_finish(
                preferred if preferred is not None else self.pending_finish,
                finishes,
            )
        if selected not in supported:
            selected = supported[0] if supported else "normal"

        was_blocked = self.finish_combo.blockSignals(True)
        self.finish_combo.clear()
        labels = {
            "normal": "Normal",
            "foil": "Foil",
            "etched": "Etched Foil",
        }
        for finish in supported:
            self.finish_combo.addItem(labels[finish], finish)
        self.finish_combo.setCurrentIndex(max(0, self.finish_combo.findData(selected)))
        self.finish_combo.blockSignals(was_blocked)
        self.pending_finish = selected
        self.is_foil_mode = selected != "normal"

    def on_finish_changed(self):
        self.pending_finish = eng.normalize_print_finish(self.finish_combo.currentData())
        self.is_foil_mode = self.pending_finish != "normal"
        if self.pending_card is None and not self.review_active:
            self.set_status(f"Finish: {eng.print_finish_label(self.pending_finish)}.")
        elif self.review_active:
            prices = getattr(self, "pending_card", None) or {}
            prices = prices.get("_finish_prices") if isinstance(prices, dict) else {}
            prices = prices if isinstance(prices, dict) else {}
            selected_price = prices.get(self.pending_finish)
            self.pending_price = (
                f"{selected_price:.2f}"
                if isinstance(selected_price, (float, int))
                else "N/A"
            )
            self.update_review_save_state()

    def update_frame(self):
        if self.capture is None or not self.capture.isOpened():
            return
        ret, frame = self.capture.read()
        if not ret:
            self.latest_warped = None
            if not self.camera_frame_error_shown:
                self.set_status("Camera frame unavailable. Check the selected camera connection.")
                self.camera_frame_error_shown = True
            return

        self.camera_frame_error_shown = False
        self.latest_frame = frame.copy()
        display = frame.copy()
        now = time.monotonic()

        # Keep the display at capture rate, but run contour analysis at 10 Hz.
        # A short hold over intermittent misses prevents the green outline from
        # flashing as lighting/reflections change around white card faces.
        if now - self.last_detection_run >= self.detection_interval:
            self.last_detection_run = now
            warped, corners = self.detect_card(frame)
            if warped is not None and corners is not None:
                self.last_good_warped = warped.copy()
                self.last_good_corners = np.asarray(corners, dtype=np.float32).copy()
                self.last_good_detection_at = now

        detection_fresh = (
            self.last_good_warped is not None
            and now - self.last_good_detection_at <= self.detection_grace_seconds
        )
        if detection_fresh:
            self.latest_warped = self.last_good_warped.copy()
            corners = self.last_good_corners
        else:
            self.latest_warped = None
            corners = None

        if detection_fresh != self.last_detection_state:
            self.last_detection_state = detection_fresh
            self.debug_event(
                "Card detection stable; "
                + str(getattr(self, "last_detector_diagnostic", "valid portrait card geometry"))
                if detection_fresh else
                "Card detection lost after grace period; "
                + str(getattr(self, "last_detector_diagnostic", "no valid card geometry"))
            )

        if corners is not None and self.pending_card is None:
            cv2.polylines(display, [np.int32(corners)], True, (80, 210, 150), 4)
        if self.pending_card is not None:
            cv2.rectangle(
                display,
                (10, 10),
                (display.shape[1] - 10, display.shape[0] - 10),
                (70, 180, 230),
                5,
            )
        self.show_cv_frame(display)

    def detect_card(self, frame):
        """Detect a portrait card on a reduced-resolution, contrast-normalized frame.

        Detection uses a resized copy for speed, but perspective rectification
        always samples the untouched camera frame so OCR keeps maximum detail.
        The rotated-rectangle approach is tolerant of rounded sleeves and white
        card faces while aspect/edge/size scoring rejects tray boundaries.
        """
        raw_h, raw_w = frame.shape[:2]
        detector_scale = min(1.0, 1440.0 / max(raw_h, raw_w))
        if detector_scale < 1.0:
            detector_frame = cv2.resize(
                frame,
                (
                    max(2, int(round(raw_w * detector_scale))),
                    max(2, int(round(raw_h * detector_scale))),
                ),
                interpolation=cv2.INTER_AREA,
            )
        else:
            detector_frame = frame

        work_h, work_w = detector_frame.shape[:2]
        frame_area = float(work_h * work_w)
        frame_center = np.array([work_w / 2.0, work_h / 2.0], dtype=np.float32)
        frame_diag = max(1.0, float(np.hypot(work_w, work_h)))
        target_aspect = 63.0 / 88.0

        # Prefer a candidate that continues the previously tracked card. Ignore
        # stale geometry after a short reacquisition window so a moved card can
        # be detected at its new location.
        previous_detector_corners = None
        previous_raw_corners = getattr(self, "last_good_corners", None)
        previous_age = time.monotonic() - float(
            getattr(self, "last_good_detection_at", 0.0) or 0.0
        )
        if previous_raw_corners is not None and previous_age <= 0.75:
            previous_array = np.asarray(previous_raw_corners, dtype=np.float32)
            if previous_array.shape == (4, 2) and np.isfinite(previous_array).all():
                previous_detector_corners = previous_array * detector_scale

        gray = cv2.cvtColor(detector_frame, cv2.COLOR_BGR2GRAY)
        # CLAHE strengthens the dark edge of a white card against a bright
        # tray; this is detection-only and never changes the OCR source image.
        gray = cv2.createCLAHE(
            clipLimit=2.0, tileGridSize=(8, 8)
        ).apply(gray)
        blur = cv2.GaussianBlur(gray, (5, 5), 0)
        edges = cv2.Canny(blur, 35, 120)
        edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
        threshold = cv2.adaptiveThreshold(
            blur,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV,
            31,
            5,
        )
        mask = cv2.bitwise_or(edges, threshold)
        contours, _hierarchy = cv2.findContours(
            mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
        )
        edge_support = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)

        candidates = []
        outer_candidates = []
        rejected = {
            "contour_area": 0,
            "aspect": 0,
            "rect_area": 0,
            "dimensions": 0,
            "orientation": 0,
            "score": 0,
        }
        for contour in contours:
            contour_area = float(cv2.contourArea(contour))
            if contour_area < frame_area * 0.0008 or contour_area > frame_area * 0.82:
                rejected["contour_area"] += 1
                continue

            rect = cv2.minAreaRect(contour)
            (cx, cy), (rw, rh), rect_angle = rect
            if rw <= 1 or rh <= 1:
                rejected["dimensions"] += 1
                continue

            # Do not normalize every rectangle to min(width,height) /
            # max(width,height) before checking orientation: that made a
            # landscape text/rules panel look exactly like a portrait card.
            if not is_portrait_card_rect(rw, rh, rect_angle, max_tilt=35.0):
                rejected["orientation"] += 1
                continue

            card_w, card_h = (rw, rh) if rw < rh else (rh, rw)
            aspect = float(card_w) / max(float(card_h), 1.0)
            if not (0.55 <= aspect <= 0.88):
                rejected["aspect"] += 1
                continue

            rect_area = float(card_w * card_h)
            area_ratio = rect_area / frame_area
            if not (0.018 <= area_ratio <= 0.72):
                rejected["rect_area"] += 1
                continue
            if card_w < work_w * 0.075 or card_h < work_h * 0.07:
                rejected["dimensions"] += 1
                continue

            center = np.array([cx, cy], dtype=np.float32)
            center_distance = float(np.linalg.norm(center - frame_center)) / frame_diag
            center_score = max(0.0, 1.0 - center_distance * 2.0)
            aspect_score = max(
                0.0, 1.0 - abs(aspect - target_aspect) / 0.22
            )
            # A physical card is generally the largest centered portrait
            # rectangle in the feeder. The old bell-shaped score over-rewarded
            # smaller art/text frames. Prefer larger valid boundaries instead.
            size_score = min(1.0, max(0.0, (area_ratio - 0.025) / 0.42))

            # Support from the actual rectangle edges prevents a smooth patch
            # of white foam/background from winning based on aspect ratio alone.
            pts = order_portrait_quad(cv2.boxPoints(rect).astype(np.float32))
            if pts is None:
                rejected["dimensions"] += 1
                continue
            edge_samples = []
            for first, second in zip(pts, np.roll(pts, -1, axis=0)):
                steps = max(24, int(np.linalg.norm(second - first) / 4))
                xs = np.linspace(first[0], second[0], steps).astype(np.int32)
                ys = np.linspace(first[1], second[1], steps).astype(np.int32)
                valid = (
                    (xs >= 1) & (xs < work_w - 1)
                    & (ys >= 1) & (ys < work_h - 1)
                )
                if np.any(valid):
                    edge_samples.extend(
                        edge_support[ys[valid], xs[valid]].astype(np.float32) / 255.0
                    )
            edge_score = float(np.mean(edge_samples)) if edge_samples else 0.0

            fill_ratio = contour_area / max(rect_area, 1.0)
            fill_score = min(1.0, fill_ratio / 0.22)
            score = (
                aspect_score * 0.34
                + center_score * 0.14
                + size_score * 0.28
                + edge_score * 0.18
                + fill_score * 0.06
            )
            if score < 0.30:
                rejected["score"] += 1
                continue

            continuity = candidate_continuity(
                pts, previous_detector_corners, frame_diag
            )
            candidate_item = {
                "score": score,
                "selection_score": score + continuity * 0.22,
                "continuity": continuity,
                "area": rect_area,
                "pts": pts,
                "center": center,
                "aspect": aspect,
                "edge_score": edge_score,
            }
            # Keep weaker but plausible boundaries available as possible
            # physical-card outlines around a stronger inner art-frame edge.
            outer_candidates.append(candidate_item)
            if score >= 0.43:
                candidates.append(candidate_item)

        if not candidates:
            largest_area = max(
                (float(cv2.contourArea(contour)) for contour in contours),
                default=0.0,
            )
            self.last_detector_diagnostic = (
                f"raw_frame={raw_w}x{raw_h}; detect_frame={work_w}x{work_h}; "
                f"contours={len(contours)}; largest_contour={largest_area / frame_area:.3%}; "
                f"rejected={rejected}; no card candidate passed detection scoring"
            )
            return None, None

        candidates.sort(
            key=lambda item: (
                item["selection_score"],
                item["score"],
                -float(np.linalg.norm(item["center"] - frame_center)),
            ),
            reverse=True,
        )
        best = candidates[0]
        inner_best = best
        expanded_boundary = select_outer_card_candidate(
            outer_candidates, inner_best, frame_diag
        )
        if expanded_boundary is not None:
            best = expanded_boundary

        # Convert the detected corners back into the raw camera frame, then
        # damp small frame-to-frame contour changes without resisting a real
        # card movement or a newly acquired camera source.
        detected_pts = best["pts"].astype(np.float32) / max(detector_scale, 1e-6)
        raw_frame_diag = max(1.0, float(np.hypot(raw_w, raw_h)))
        best_pts = smooth_corners(
            self.last_good_corners, detected_pts, raw_frame_diag
        )
        top_width = float(np.linalg.norm(best_pts[1] - best_pts[0]))
        bottom_width = float(np.linalg.norm(best_pts[2] - best_pts[3]))
        left_height = float(np.linalg.norm(best_pts[3] - best_pts[0]))
        right_height = float(np.linalg.norm(best_pts[2] - best_pts[1]))
        crop_width = max(2.0, (top_width + bottom_width) / 2.0)
        crop_height = max(2.0, (left_height + right_height) / 2.0)
        crop_aspect = crop_width / crop_height

        # This final guard prevents malformed/tall strips from ever reaching OCR.
        if not (0.55 <= crop_aspect <= 0.86):
            self.last_detector_diagnostic = (
                f"raw_frame={raw_w}x{raw_h}; selected_aspect={crop_aspect:.3f}; "
                f"selected_score={best['score']:.3f}; "
                "rejected invalid rectified card geometry after portrait corner ordering"
            )
            return None, None

        target_width = 720
        target_height = int(round(target_width / crop_aspect))
        if not (840 <= target_height <= 1310):
            self.last_detector_diagnostic = (
                f"raw_frame={raw_w}x{raw_h}; proposed_crop={target_width}x{target_height}; "
                "rejected implausible crop dimensions"
            )
            return None, None

        destination = np.float32([
            [0, 0],
            [target_width - 1, 0],
            [target_width - 1, target_height - 1],
            [0, target_height - 1],
        ])
        transform = cv2.getPerspectiveTransform(best_pts, destination)
        warped = cv2.warpPerspective(
            frame, transform, (target_width, target_height), flags=cv2.INTER_CUBIC
        )
        self.last_detector_diagnostic = (
            f"raw_frame={raw_w}x{raw_h}; detect_frame={work_w}x{work_h}; "
            f"contours={len(contours)}; candidates={len(candidates)}; "
            f"crop={target_width}x{target_height}; aspect={crop_aspect:.3f}; "
            f"score={best['score']:.3f}; track={best['continuity']:.3f}; "
            f"edge={best['edge_score']:.3f}; area={best['area'] / frame_area:.3%}; "
            + (
                f"boundary=expanded({best['boundary_scale_x']:.2f}x,"
                f"{best['boundary_scale_y']:.2f}y)"
                if best.get("boundary_expanded") else "boundary=primary"
            )
        )
        return warped, best_pts

    def show_cv_frame(self, frame):
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        qimg = QImage(rgb.data, w, h, 3*w, QImage.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(qimg)
        self.video_label.set_frame_pixmap(pixmap)

    def show_captured_card_preview(self, scan_crop):
        """Show the immutable card crop while recognition runs in the background."""
        rgb = cv2.cvtColor(scan_crop, cv2.COLOR_BGR2RGB)
        height, width = rgb.shape[:2]
        qimg = QImage(rgb.data, width, height, 3 * width, QImage.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(qimg)
        self.captured_card_pixmap = pixmap
        self.review_image_label.setText("")
        self.review_image_label.set_source_pixmap(pixmap)
        self.review_ocr_label.setText("Captured card · recognition in progress…")
        self.review_detail_label.setText(
            "This thumbnail is the fixed camera capture being analyzed. "
            "The live camera preview continues independently."
        )
        self.video_label.set_capture_message("CAPTURED CARD · RECOGNIZING")

    def scan_card(self):
        if self.scan_busy or self.review_active:
            return
        if not self.catalog_ready:
            self.set_status("The card catalog is still loading. Scanning will be available when synchronization finishes.")
            return
        if self.scan_worker is not None and self.scan_worker.isRunning():
            return
        if time.monotonic() < self.scan_block_until:
            return
        if self.capture is None or self.latest_frame is None:
            self.set_status("No active camera. Select a camera source or refresh the camera list.")
            return
        if self.latest_warped is None or not hasattr(self.latest_warped, "shape"):
            self.debug_event(
                "Scan requested without a stable card outline; "
                + str(getattr(self, "last_detector_diagnostic", "no detector diagnostic available"))
            )
            self.set_status("No card detected. Center the whole card in the camera and wait for the green outline.")
            return

        # Freeze exactly the rectified crop detected on this frame. OCR and
        # printing matching use this copy while the camera UI keeps updating.
        scan_crop = self.latest_warped.copy()
        self.scan_block_until = time.monotonic() + 0.65
        self.debug_event(
            f"Captured card frame; camera={self.selected_camera_source or 'unknown'}; "
            f"crop={scan_crop.shape[1]}x{scan_crop.shape[0]}"
        )

        self.scan_busy = True
        self.scan_button.blockSignals(True)
        self.scan_button.setEnabled(False)
        self.set_status("Card captured. Recognizing in the background; live preview remains active…")
        self.show_captured_card_preview(scan_crop)

        worker = ScanRecognitionWorker(scan_crop, self.pending_finish)
        self.scan_worker = worker
        worker.result_ready.connect(self.on_scan_recognition_result)
        worker.error_ready.connect(self.on_scan_recognition_error)
        worker.finished.connect(self.on_scan_worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def on_scan_recognition_result(self, result):
        """Apply worker results to the UI; this slot always runs on the GUI thread."""
        self.pending_scan_hashes = result.get("hashes")
        self.pending_quantity = 1
        self.review_quantity_spin.setValue(1)
        match = result.get("match")
        ocr_available = bool(result.get("ocr_available", getattr(eng, "OCR_AVAILABLE", True)))
        ocr_guess = str(result.get("ocr_name") or "").strip()
        ocr_score = float(result.get("ocr_score") or 0.0)
        ocr_set = str(result.get("ocr_set") or "").strip().upper()
        ocr_collector = str(result.get("ocr_collector") or "").strip()

        if not match:
            self.debug_event(
                f"No printing auto-match; OCR available={ocr_available}; OCR name available={bool(ocr_guess)}; "
                f"set guess available={bool(ocr_set)}; "
                f"collector guess available={bool(ocr_collector)}"
            )
            self.pending_card = None
            self.pending_price = "N/A"
            self.pending_finish = "normal"
            self.pending_quantity = 1
            self.video_label.set_capture_message("CAPTURED CARD · NO PRINTING MATCH")

            if not ocr_available:
                self.populate_review_panel(
                    card=None,
                    name_guess="",
                    ocr_score=0.0,
                    ocr_set_guess="",
                    ocr_collector_guess="",
                )
                self.save_button.setEnabled(False)
                self.cancel_button.setEnabled(True)
                self.review_ocr_label.setText(
                    "CardScanner Lite · OCR is not included. Search for this card by name below."
                )
                self.review_detail_label.setText(
                    "No confident artwork match was found. The captured image is preserved; "
                    "search the local catalog and choose the exact printing manually."
                )
                self.set_status(
                    "Lite edition: no confident artwork match. Search for the card name manually."
                )
                return

            if not ocr_guess:
                self.review_ocr_label.setText(
                    "No readable card name. The captured card is preserved above for review."
                )
                self.review_detail_label.setText(
                    "The card was detected and captured, but OCR/catalog matching could not identify it. "
                    "Adjust the physical card and scan again, or enter its name manually."
                )
                self.set_status(
                    "Card captured, but no name or printing could be identified. "
                    "Try again or enter the card name manually."
                )
                return

            self.populate_review_panel(
                name_guess=ocr_guess,
                ocr_score=ocr_score,
                ocr_set_guess=ocr_set,
                ocr_collector_guess=ocr_collector,
            )
            self.save_button.setEnabled(False)
            self.cancel_button.setEnabled(True)
            self.set_status(
                f"OCR best guess: {ocr_guess}. Review the inline printing matches "
                "and confirm the correct printing before saving."
            )
            self.video_label.set_capture_message("CAPTURED CARD · REVIEW")
            return

        match = dict(match)
        self.debug_event(
            f"Printing candidate selected: {match.get('name')} · {match.get('set')} "
            f"#{match.get('collector_number', '?')}"
        )
        finish = str(result.get("finish") or "normal")
        price = str(result.get("price") or "N/A")

        self.pending_card = match
        self.pending_finish = eng.normalize_print_finish(finish)
        self.pending_quantity = 1
        self.pending_price = price
        self.populate_review_panel(
            match,
            name_guess=ocr_guess or str(match.get("name") or ""),
            ocr_score=ocr_score,
            ocr_set_guess=ocr_set,
            ocr_collector_guess=ocr_collector,
        )
        if not ocr_available:
            self.review_ocr_label.setText(
                "CardScanner Lite · candidate found through artwork matching only. "
                "OCR is not included; verify the name and printing manually."
            )
        self.set_finish_options(match.get("server_finishes") or match.get("finishes"), finish)
        self.update_review_save_state()
        self.cancel_button.setEnabled(True)
        self.video_label.set_capture_message("CAPTURED CARD · REVIEW")

        collector = f" #{match.get('collector_number')}" if match.get("collector_number") else ""
        if ocr_available:
            status_prefix = f"OCR guess: {ocr_guess or match.get('name')}"
        else:
            status_prefix = f"Artwork match: {match.get('name')}"
        self.set_status(
            f"{status_prefix} · candidate: {match['name']} · "
            f"{match.get('set')}{collector}. Review the captured card and confirm the printing."
        )

    def on_scan_recognition_error(self, message, details):
        print("[SCAN ERROR]", message)
        print(details)
        self.debug_event(f"Background recognition failed: {message}")
        self.set_status(
            f"Recognition failed: {message}. The captured card remains available; press Scan Card to retry."
        )
        self.video_label.set_capture_message("CAPTURED CARD · RECOGNITION ERROR")

    def on_scan_worker_finished(self):
        self.scan_busy = False
        self.scan_block_until = time.monotonic() + 1.10
        if not self.review_active:
            self.scan_button.setEnabled(self.catalog_ready and self.capture is not None)
            self.scan_button.blockSignals(False)
        self.scan_worker = None

    def save_pending(self):
        if not self.pending_card or not self.review_active:
            return
        if not self.review_fields_match_pending():
            self.save_button.setEnabled(False)
            self.set_status(
                "Not saved: the edited card name, set, or collector number does not match the selected printing. "
                "Choose the correct printing from the inline results before saving."
            )
            return

        finish = eng.normalize_print_finish(
            getattr(self, "pending_finish", eng.normalized_finish(self.is_foil_mode))
        )
        if finish == "etched" and not self.pending_finish_is_supported():
            self.set_finish_options(self.pending_printing_finishes(), "normal")
            self.update_review_save_state()
            self.set_status(
                "Not saved: Etched Foil is not listed for this printing. "
                "The finish was reset to a supported option; verify the card and try again."
            )
            return

        person = self.current_person or {}
        if eng.SERVER_URL:
            expected_account = str(eng.SESSION_USERNAME or "").strip().casefold()
            mapped_account = str(person.get("account_id") or "").strip().casefold()
            if not eng.server_authenticated():
                self.set_status("Not saved: sign in to your CardScanner account first.")
                return
            if not person.get("id") or not expected_account or mapped_account != expected_account:
                self.set_status(
                    "Not saved: this account is not mapped to exactly one personal collection. "
                    "Ask the administrator to map your account."
                )
                return

        owner = str(person.get("name") or "Me").strip() or "Me"
        quantity = max(1, int(getattr(self, "pending_quantity", 1)))
        location_data = self.location_combo.currentData()
        location_name = location_data.get("name") if isinstance(location_data, dict) else None
        location_id = location_data.get("id") if isinstance(location_data, dict) else None
        if not location_name:
            entered_location = self.location_combo.currentText().strip()
            if entered_location and entered_location.casefold() != "server default / none":
                location_name = entered_location[:120]
        is_vending = self.vending_checkbox.isChecked()

        result = eng.save_scan(
            self.pending_card, self.pending_price, owner, finish, quantity=quantity,
            person_id=person.get("id"), account_id=person.get("account_id"),
            location=location_name, location_id=location_id, is_vending=is_vending,
        )
        self.update_connection_status()
        if result.get("mode") == "rejected" or not result.get("success", True):
            error = result.get("error") or "The server rejected this scan."
            self.set_status(f"Not saved: {error}. Check the storage location and vending selection, then retry.")
            return

        where = f" · {location_name}" if location_name else ""
        vending_note = " · VENDING" if is_vending else ""
        account_note = f" · {person.get('account_name')}" if person.get("account_name") else ""
        finish_label = eng.print_finish_label(finish)
        if result.get("mode") == "server":
            self.set_status(
                f"Saved to server · {self.pending_card['name']} · {finish_label} · "
                f"{owner}{account_note}{where}{vending_note} · +{quantity} (total {result.get('quantity','?')})"
            )
        elif result.get("mode") == "queued":
            self.set_status(
                f"Server unavailable — queued locally. {self.pending_card['name']} · "
                f"{owner}{where}{vending_note} · +{quantity}"
            )
        else:
            self.set_status(
                f"Saved locally · {self.pending_card['name']} · {finish_label} · "
                f"{owner}{account_note}{where}{vending_note} · +{quantity}"
            )
        self.clear_pending()

    def cancel_pending(self):
        self.clear_pending()
        self.set_status("Scan cancelled. Ready for the next card.")

    def clear_pending(self):
        self.pending_card = None
        self.pending_scan_hashes = None
        self.pending_price = None
        self.pending_finish = eng.normalize_print_finish(self.finish_combo.currentData())
        self.set_finish_options(None, self.pending_finish, allow_unknown=True)
        self.pending_quantity = 1
        self.review_quantity_spin.setValue(1)
        self.vending_checkbox.setChecked(self.vending_default)
        self.review_active = False
        self.review_name_edit.blockSignals(True)
        self.review_set_edit.blockSignals(True)
        self.review_collector_edit.blockSignals(True)
        self.review_name_edit.clear()
        self.review_set_edit.clear()
        self.review_collector_edit.clear()
        self.review_name_edit.blockSignals(False)
        self.review_set_edit.blockSignals(False)
        self.review_collector_edit.blockSignals(False)
        self.review_image_label.set_source_pixmap(QPixmap())
        self.captured_card_pixmap = QPixmap()
        self.review_image_label.setText("Scan a card to preview its printing")
        self.video_label.set_capture_message("")
        self.review_ocr_label.setText(
            "OCR name guess will appear here."
            if getattr(eng, "OCR_AVAILABLE", True)
            else "CardScanner Lite · automatic text recognition is disabled. Search by card name manually."
        )
        self.review_detail_label.setText("No printing selected. Scan a card to begin.")
        if hasattr(self, "review_search_timer"):
            self.review_search_timer.stop()
        self.review_results.clear()
        self.review_result_cards = {}
        self.review_result_scores = {}
        self.save_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.change_printing_button.setEnabled(False)
        self.scan_button.blockSignals(False)
        self.scan_button.setEnabled(self.catalog_ready and self.capture is not None)

    def closeEvent(self, event):
        if self.server_sync_worker is not None and self.server_sync_worker.isRunning():
            self._close_when_sync_finishes = True
            self.set_status("The scanner will close after the current background server task finishes.")
            event.ignore()
            return
        if self.scan_worker is not None and self.scan_worker.isRunning():
            self.scan_worker.wait()
        self.release_camera()
        event.accept()


def main():
    if "--self-test" in sys.argv[1:]:
        # Initialize Qt's platform plugin as well as the Python modules. CI sets
        # QT_QPA_PLATFORM=offscreen so missing bundled plugins fail the package.
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        test_app = QApplication(["CardScanner", "--self-test"])
        torch_version = getattr(eng.torch, "__version__", "unavailable") if eng.torch else "unavailable"
        print(f"CardScanner Desktop {APP_VERSION} ({APP_BUILD})")
        print(f"Python: {sys.version.split()[0]}")
        print(f"OpenCV: {cv2.__version__}")
        print(f"PySide6: {__import__('PySide6').__version__}")
        print(f"Qt platform: {test_app.platformName()}")
        print(f"PyTorch: {torch_version}; OCR GPU enabled={eng.OCR_GPU}")
        print(f"OCR available: {'yes' if getattr(eng, 'OCR_AVAILABLE', False) else 'no'}")
        print(f"Build variant: {'full' if getattr(eng, 'OCR_AVAILABLE', False) else 'lite'}")
        print(f"EasyOCR model directory: {eng.EASYOCR_MODEL_DIR}")
        return 0

    app = QApplication(sys.argv)
    try:
        window = ScannerWindow()
        app.installEventFilter(window)
    except Exception as exc:
        QMessageBox.critical(None, "MTG Scanner", str(exc))
        return 1
    window.show()
    return app.exec()



if __name__ == "__main__":
    raise SystemExit(main())
