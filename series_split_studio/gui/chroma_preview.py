from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QWidget


class ColorSample(QWidget):
    picked = Signal(str)

    def __init__(self):
        super().__init__()
        self.image = QImage()
        self.sampling = False
        self.setMinimumSize(220, 240)

    def image_rect(self):
        if self.image.isNull():
            return QRect()
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRect((self.width() - size.width()) // 2, (self.height() - size.height()) // 2,
                     size.width(), size.height())

    def show_image(self, image: QImage, *, sampling: bool):
        self.image = image
        self.sampling = sampling
        self.setCursor(Qt.CursorShape.CrossCursor if sampling else Qt.CursorShape.ArrowCursor)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self.image.isNull():
            painter.setPen(Qt.GlobalColor.lightGray)
            painter.drawText(self.rect(), int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap),
                             "Выберите кадр для пипетки\nили сформируйте наложение")
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(self.image_rect(), self.image)

    def mousePressEvent(self, event):
        rect = self.image_rect()
        point = event.position().toPoint()
        if (event.button() == Qt.MouseButton.LeftButton and self.sampling and rect.contains(point)):
            x = (point.x() - rect.left()) * self.image.width() // rect.width()
            y = (point.y() - rect.top()) * self.image.height() // rect.height()
            self.picked.emit(self.image.pixelColor(x, y).name().upper())
