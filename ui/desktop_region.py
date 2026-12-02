"""
Desktop region mapping:
- RegionSelectOverlay: drag a rectangle anywhere on the desktop.
- RegionBorderOverlay: click-through visual border showing the mapped region.
- DesktopSelectionMonitor: detects drag-selection or double-click inside the
  mapped desktop region, sends Ctrl+C, reads the copied text, restores the
  previous clipboard text, and emits `text_captured(str)`.
"""

import ctypes
import sys
import time
from ctypes import wintypes

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

VK_LBUTTON = 0x01
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_C = 0x43
GA_ROOT = 2

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002


def point_in_rect(pt: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    """Return True if (x, y) lies within (left, top, right, bottom)."""
    x, y = pt
    left, top, right, bottom = rect
    return left <= x <= right and top <= y <= bottom


def is_drag_selection(
    down_pos: tuple[int, int],
    up_pos: tuple[int, int],
    threshold: int = 6,
) -> bool:
    """Return True if pointer moved at least `threshold` pixels between down and up."""
    return (
        abs(up_pos[0] - down_pos[0]) >= threshold
        or abs(up_pos[1] - down_pos[1]) >= threshold
    )


def is_double_click(
    prev_pos: tuple[int, int] | None,
    prev_time: float,
    cur_pos: tuple[int, int],
    cur_time: float,
    max_dist: int = 6,
    max_interval: float = 0.45,
) -> bool:
    """Return True if two clicks occurred close in time and space."""
    if prev_pos is None:
        return False
    if (cur_time - prev_time) > max_interval:
        return False
    return (
        abs(cur_pos[0] - prev_pos[0]) <= max_dist
        and abs(cur_pos[1] - prev_pos[1]) <= max_dist
    )


if sys.platform == "win32":
    _user32 = ctypes.windll.user32

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("_u",)
        _fields_ = [
            ("type", wintypes.DWORD),
            ("_u", _INPUT_UNION),
        ]

    def _get_cursor_pos() -> tuple[int, int]:
        pt = wintypes.POINT()
        _user32.GetCursorPos(ctypes.byref(pt))
        return (pt.x, pt.y)

    def _get_root_hwnd_at(pt: tuple[int, int]) -> int:
        hwnd = _user32.WindowFromPoint(wintypes.POINT(pt[0], pt[1]))
        if not hwnd:
            return 0
        root = _user32.GetAncestor(hwnd, GA_ROOT)
        return int(root or hwnd)

    def _is_key_down(vk: int) -> bool:
        return bool(_user32.GetAsyncKeyState(vk) & 0x8000)

    def _get_clipboard_seq() -> int:
        return int(_user32.GetClipboardSequenceNumber())

    def _send_ctrl_c() -> None:
        inputs = (_INPUT * 4)()
        for idx, (vk, flags) in enumerate((
            (VK_CONTROL, 0),
            (VK_C, 0),
            (VK_C, KEYEVENTF_KEYUP),
            (VK_CONTROL, KEYEVENTF_KEYUP),
        )):
            inputs[idx].type = INPUT_KEYBOARD
            inputs[idx].ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
        _user32.SendInput(4, ctypes.byref(inputs), ctypes.sizeof(_INPUT))
else:
    def _get_cursor_pos() -> tuple[int, int]:
        return (0, 0)

    def _get_root_hwnd_at(pt: tuple[int, int]) -> int:
        return 0

    def _is_key_down(vk: int) -> bool:
        return False

    def _get_clipboard_seq() -> int:
        return 0

    def _send_ctrl_c() -> None:
        pass


class RegionSelectOverlay(QWidget):
    """Full-desktop transparent overlay for dragging a capture rectangle."""

    region_selected = Signal(object, object)  # (logical QRect, physical (l, t, r, b))
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setCursor(Qt.CursorShape.CrossCursor)

        virtual_rect = QRect()
        for screen in QGuiApplication.screens():
            virtual_rect = virtual_rect.united(screen.geometry())
        self.setGeometry(virtual_rect)

        self._dragging = False
        self._start_local = QPoint()
        self._end_local = QPoint()
        self._start_phys = (0, 0)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            self.close()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._start_local = event.position().toPoint()
            self._end_local = self._start_local
            self._start_phys = _get_cursor_pos()
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.cancelled.emit()
            self.close()

    def mouseMoveEvent(self, event):
        if self._dragging:
            self._end_local = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._end_local = event.position().toPoint()
            end_phys = _get_cursor_pos()

            logical = QRect(self._start_local, self._end_local).normalized()
            logical.translate(self.geometry().topLeft())

            phys = (
                min(self._start_phys[0], end_phys[0]),
                min(self._start_phys[1], end_phys[1]),
                max(self._start_phys[0], end_phys[0]),
                max(self._start_phys[1], end_phys[1]),
            )
            self.close()
            if logical.width() >= 20 and logical.height() >= 20:
                self.region_selected.emit(logical, phys)
            else:
                self.cancelled.emit()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 70))
        if self._dragging:
            sel = QRect(self._start_local, self._end_local).normalized()
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            painter.fillRect(sel, Qt.GlobalColor.transparent)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            pen = QPen(QColor(0, 153, 255, 230), 2)
            painter.setPen(pen)
            painter.drawRect(sel)


class RegionBorderOverlay(QWidget):
    """Click-through border frame indicating the mapped desktop region."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def show_region(self, logical_rect: QRect):
        self.setGeometry(logical_rect)
        self.show()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        pen = QPen(QColor(0, 153, 255, 200), 2, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.drawRect(self.rect().adjusted(1, 1, -1, -1))


class DesktopSelectionMonitor(QObject):
    """Polls left mouse button to auto-copy text selected inside a desktop region."""

    text_captured = Signal(str)

    def __init__(self, exclude_hwnd: int = 0, parent=None):
        super().__init__(parent)
        self._exclude_hwnd = exclude_hwnd
        self._phys_rect: tuple[int, int, int, int] | None = None
        self._enabled = False

        self._was_down = False
        self._down_pos = (0, 0)
        self._last_click_pos: tuple[int, int] | None = None
        self._last_click_time = 0.0
        self._copy_pending = False
        self._last_text = ""
        self._last_emit_time = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._poll)

    def set_exclude_hwnd(self, hwnd: int) -> None:
        self._exclude_hwnd = int(hwnd)

    def set_region(self, phys_rect: tuple[int, int, int, int] | None) -> None:
        self._phys_rect = phys_rect

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self._was_down = False
        if enabled and self._phys_rect is not None and sys.platform == "win32":
            self._timer.start()
        else:
            self._timer.stop()

    def _poll(self) -> None:
        if not self._enabled or self._phys_rect is None or self._copy_pending:
            return

        is_down = _is_key_down(VK_LBUTTON)
        if is_down and not self._was_down:
            self._was_down = True
            self._down_pos = _get_cursor_pos()
            return

        if not is_down and self._was_down:
            self._was_down = False
            if _is_key_down(VK_CONTROL) or _is_key_down(VK_MENU):
                return

            up_pos = _get_cursor_pos()
            if not (point_in_rect(up_pos, self._phys_rect) and point_in_rect(self._down_pos, self._phys_rect)):
                return

            if self._exclude_hwnd and _get_root_hwnd_at(up_pos) == self._exclude_hwnd:
                return

            now = time.monotonic()
            drag = is_drag_selection(self._down_pos, up_pos)
            dbl = is_double_click(self._last_click_pos, self._last_click_time, up_pos, now)
            self._last_click_pos = up_pos
            self._last_click_time = now

            if not (drag or dbl):
                return

            self._copy_pending = True
            QTimer.singleShot(45, self._trigger_copy)

    def _trigger_copy(self) -> None:
        clipboard = QApplication.clipboard()
        prev_text = clipboard.text() if clipboard.mimeData().hasText() else None
        seq_before = _get_clipboard_seq()
        _send_ctrl_c()
        QTimer.singleShot(85, lambda: self._finish_copy(seq_before, prev_text))

    def _finish_copy(self, seq_before: int, prev_text: str | None) -> None:
        try:
            seq_after = _get_clipboard_seq()
            if seq_after == seq_before:
                return
            clipboard = QApplication.clipboard()
            copied = clipboard.text().strip()
            if prev_text is not None:
                clipboard.setText(prev_text)
            if not copied:
                return
            now = time.monotonic()
            if copied == self._last_text and (now - self._last_emit_time) < 0.6:
                return
            self._last_text = copied
            self._last_emit_time = now
            self.text_captured.emit(copied)
        finally:
            self._copy_pending = False
