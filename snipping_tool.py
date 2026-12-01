"""
Snapshot-First Multi-Monitor Snipping Tool for PyQt6.
Captures virtual desktop geometry in memory prior to overlay rendering,
eliminating self-capture and Windows DWM repaint race conditions.
"""

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import Qt, QRect, QPoint, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen, QPixmap, QCursor


class SnippingOverlay(QtWidgets.QWidget):
    """
    Fullscreen translucent overlay projected over a pre-captured virtual desktop bitmap.
    """
    snip_captured = pyqtSignal(bytes)
    cancelled = pyqtSignal()

    def __init__(self, full_screenshot: QPixmap, virtual_rect: QRect):
        super().__init__()
        self.full_screenshot = full_screenshot
        self.virtual_rect = virtual_rect

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))

        # Position to cover all monitors
        self.setGeometry(self.virtual_rect)

        self.start_pos = QPoint()
        self.current_pos = QPoint()
        self.is_selecting = False

    def paintEvent(self, event):
        painter = QPainter(self)
        # Draw pre-captured desktop
        painter.drawPixmap(0, 0, self.full_screenshot)

        # Draw dark tint over unselected screen
        dark_overlay = QColor(0, 0, 0, 120)
        painter.fillRect(self.rect(), dark_overlay)

        if self.is_selecting:
            selection_rect = QRect(self.start_pos, self.current_pos).normalized()

            # Clear out the selection rectangle to show clean desktop beneath
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.drawPixmap(selection_rect, self.full_screenshot, selection_rect)

            # Draw crisp blue selection boundary
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            pen = QPen(QColor(0, 150, 255), 2, Qt.PenStyle.SolidLine)
            painter.setPen(pen)
            painter.drawRect(selection_rect)

    def mousePressEvent(self, event: QtGui.QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.start_pos = event.pos()
            self.current_pos = event.pos()
            self.is_selecting = True
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.cancelled.emit()
            self.close()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent):
        if self.is_selecting:
            self.current_pos = event.pos()
            self.update()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton and self.is_selecting:
            self.is_selecting = False
            selection_rect = QRect(self.start_pos, self.current_pos).normalized()

            if selection_rect.width() > 10 and selection_rect.height() > 10:
                # Crop directly from in-memory pre-captured pixmap
                cropped_pixmap = self.full_screenshot.copy(selection_rect)

                # Convert to high-quality JPEG byte buffer in RAM
                byte_array = QtCore.QByteArray()
                buffer = QtCore.QBuffer(byte_array)
                buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
                cropped_pixmap.save(buffer, "JPEG", quality=90)
                buffer.close()

                self.snip_captured.emit(byte_array.data())
            else:
                self.cancelled.emit()

            self.close()

    def keyPressEvent(self, event: QtGui.QKeyEvent):
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            self.close()


def launch_snapshot_snipper(callback_on_snip, callback_on_cancel=None):
    """
    Takes an instant in-memory snapshot across all screens (per-screen DPR composited),
    then opens the SnippingOverlay widget.
    """
    screens = QtWidgets.QApplication.screens()
    if not screens:
        return None

    # Compute overall bounding virtual rectangle covering all screens
    virtual_rect = screens[0].geometry()
    for s in screens[1:]:
        virtual_rect = virtual_rect.united(s.geometry())

    # Composite each screen individually into logical virtual_rect coordinates
    full_screenshot = QPixmap(virtual_rect.size())
    full_screenshot.fill(Qt.GlobalColor.black)
    painter = QPainter(full_screenshot)
    try:
        for screen in screens:
            screen_shot = screen.grabWindow(0)
            target_rect = screen.geometry().translated(-virtual_rect.topLeft())
            painter.drawPixmap(target_rect, screen_shot)
    finally:
        painter.end()

    overlay = SnippingOverlay(full_screenshot, virtual_rect)
    overlay.snip_captured.connect(callback_on_snip)
    if callback_on_cancel:
        overlay.cancelled.connect(callback_on_cancel)
    overlay.show()
    return overlay
