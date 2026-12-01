from qgis.core import (
    QgsCoordinateTransform,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsWkbTypes,
)
from qgis.gui import QgsMapCanvasItem, QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import QEvent, QPointF, QRectF, Qt, pyqtSignal
from qgis.PyQt.QtGui import (
    QColor,
    QFont,
    QMouseEvent,
    QPainter,
    QPen,
)

from ..core.measure import distance_area, format_length, format_scale


def _enum(owner, group, name):
    try:
        return getattr(getattr(owner, group), name)
    except AttributeError:
        return getattr(owner, name)


def _middle_button_event(event, event_type, buttons):
    """Копия события мыши с средней кнопкой для панорамирования холста.

    QgsMapCanvas перетаскивается только средней кнопкой; правая кнопка
    в инструментах листов отправляется ему как средняя, чтобы работало
    штатное панорамирование (карта едет без перерисовки на каждом шаге).
    """
    position = QPointF(event.pos())
    modifiers = _enum(Qt, "KeyboardModifier", "NoModifier")
    button = _enum(Qt, "MouseButton", "MiddleButton")
    try:
        return QMouseEvent(event_type, position, button, buttons, modifiers)
    except TypeError:
        return QMouseEvent(
            event_type, position, position, button, buttons, modifiers
        )


class _RightButtonPan:
    """Перетаскивание карты правой кнопкой в инструментах листов атласа."""

    def _start_right_pan(self, event):
        if event.button() != _enum(Qt, "MouseButton", "RightButton"):
            return False
        self.canvas.mousePressEvent(
            _middle_button_event(
                event,
                _enum(QEvent, "Type", "MouseButtonPress"),
                _enum(Qt, "MouseButton", "MiddleButton"),
            )
        )
        return True

    def _finish_right_pan(self, event):
        if event.button() != _enum(Qt, "MouseButton", "RightButton"):
            return False
        self.canvas.mouseReleaseEvent(
            _middle_button_event(
                event,
                _enum(QEvent, "Type", "MouseButtonRelease"),
                _enum(Qt, "MouseButton", "NoButton"),
            )
        )
        return True


class SheetMarker(QgsMapCanvasItem):
    """Number drawn at the centre of an atlas sheet."""

    def __init__(self, canvas, number, parent=None):
        super().__init__(canvas)
        self.canvas = canvas
        self.number = number
        self.point = None
        self.setZValue(1000)
        self.setVisible(False)

    def set_number(self, number):
        self.number = number
        self.update()

    def set_map_point(self, point):
        self.point = QgsPointXY(point)
        self.updatePosition()
        self.setVisible(True)

    def updatePosition(self):
        if self.point is not None:
            self.setPos(self.toCanvasCoordinates(self.point))

    def boundingRect(self):
        return QRectF(-14, -14, 28, 28)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(
            _enum(QPainter, "RenderHint", "Antialiasing"), True
        )
        painter.setPen(QPen(QColor(0, 120, 215), 2))
        painter.setBrush(QColor(255, 255, 255, 235))
        painter.drawEllipse(QPointF(0, 0), 12, 12)
        painter.setPen(QColor(0, 75, 140))
        font = QFont()
        font.setBold(True)
        font.setPixelSize(14)
        painter.setFont(font)
        painter.drawText(
            QRectF(-12, -12, 24, 24),
            _enum(Qt, "AlignmentFlag", "AlignCenter"),
            str(self.number),
        )


class SheetSizeLabels(QgsMapCanvasItem):
    """Размеры страницы атласа вдоль границ прямоугольника.

    Подписи показывают, сколько местности покрывает лист: ширину —
    под нижней стороной, высоту — сбоку от левой.  Рисуются так же,
    как размеры рамки в окне выбора охвата: буквы с белой обводкой,
    без подложки.  Цвет букв повторяет цвет рамки листа, а рядом с
    шириной показывается масштаб, который получится при экспорте.
    """

    def __init__(self, canvas, parent=None, page_width_mm=None):
        super().__init__(canvas)
        self.canvas = canvas
        self.rectangle = None
        self.crs = None
        self.page_width_mm = page_width_mm
        self.width_text = ""
        self.height_text = ""
        self.color = QColor(0, 120, 215)
        self._size = QRectF()
        self.setZValue(999)
        self.setVisible(False)

    def set_color(self, color):
        """Цвет подписей: тот же, что у рамки листа."""
        self.color = QColor(color)
        self.update()

    def set_rectangle(self, rectangle, crs):
        """Задаёт прямоугольник листа и подписи его сторон."""
        self.rectangle = QgsRectangle(rectangle)
        self.crs = crs
        self._update_text()
        self.updatePosition()
        self.setVisible(True)

    def _update_text(self):
        if self.rectangle is None:
            return
        # Расстояния считаются в системе координат самого листа.
        distance = distance_area(self.crs)
        bottom = self.rectangle.yMinimum()
        left = self.rectangle.xMinimum()
        width = distance.measureLine(
            QgsPointXY(left, bottom), QgsPointXY(self.rectangle.xMaximum(), bottom)
        ) / 1000.0
        height = distance.measureLine(
            QgsPointXY(left, bottom), QgsPointXY(left, self.rectangle.yMaximum())
        ) / 1000.0
        self.width_text = format_length(width)
        scale = format_scale(width, self.page_width_mm or 0)
        if scale:
            self.width_text += "   " + scale
        self.height_text = format_length(height)

    def updatePosition(self):
        if self.rectangle is None:
            return
        center = self.rectangle.center()
        position = self.toCanvasCoordinates(center)
        self.setPos(position)
        transform = self.canvas.mapSettings().mapToPixel()
        left = transform.transform(QgsPointXY(self.rectangle.xMinimum(), center.y()))
        right = transform.transform(
            QgsPointXY(self.rectangle.xMaximum(), center.y())
        )
        top = transform.transform(QgsPointXY(center.x(), self.rectangle.yMaximum()))
        bottom = transform.transform(QgsPointXY(center.x(), self.rectangle.yMinimum()))
        # Размеры листа считаются в координатах холста, а рисуются в
        # координатах элемента: из них вычитается позиция элемента
        # (центр листа), иначе подписи уезжают на вектор центра.
        rect = QRectF(
            left.x(), top.y(), right.x() - left.x(), bottom.y() - top.y()
        ).normalized()
        self._size = rect.translated(-position.x(), -position.y())

    def boundingRect(self):
        return self._size.adjusted(-90, -60, 90, 60)

    def paint(self, painter, option, widget=None):
        if not self.width_text or not self.height_text:
            return
        painter.setRenderHint(
            _enum(QPainter, "RenderHint", "Antialiasing"), True
        )
        painter.setRenderHint(
            _enum(QPainter, "RenderHint", "TextAntialiasing"), True
        )
        font = QFont()
        font.setBold(True)
        font.setPixelSize(11)
        # Субпиксельное сглаживание даёт цветную кайму на пёстрой карте.
        font.setStyleStrategy(
            _enum(QFont, "StyleStrategy", "NoSubpixelAntialias")
        )
        painter.setFont(font)
        metrics = painter.fontMetrics()
        size = self._size
        gap = 3.0
        height = metrics.height()

        def draw(rect, text, rotate=False):
            painter.save()
            if rotate:
                painter.translate(rect.center())
                painter.rotate(-90)
                rect = QRectF(
                    -rect.height() / 2, -rect.width() / 2,
                    rect.height(), rect.width(),
                )
            x = rect.left() + (rect.width() - metrics.horizontalAdvance(text)) / 2
            y = rect.top() + (rect.height() - metrics.height()) / 2 + metrics.ascent()
            # Обводка — тот же текст, сдвинутый на пиксель в четыре
            # стороны: контур буквы с заливкой не совпадает по хинтингу.
            painter.setPen(QColor(255, 255, 255))
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                painter.drawText(QPointF(x + dx, y + dy), text)
            painter.setPen(self.color)
            painter.drawText(QPointF(x, y), text)
            painter.restore()

        # Ширина — под нижней стороной, высота — сбоку от левой.
        draw(
            QRectF(
                size.left(), size.bottom() + gap,
                size.width(), height,
            ),
            self.width_text,
        )
        band = height + 2
        length = metrics.horizontalAdvance(self.height_text) + 6
        middle = size.center().y()
        draw(
            QRectF(
                size.left() - gap - band, middle - length / 2, band, length
            ),
            self.height_text,
            rotate=True,
        )


class SheetHandles(QgsMapCanvasItem):
    """Square handles of editable atlas sheets: corners only.

    A side has no separate midpoint handle: dragging any point of the
    perimeter resizes that side, while the sheet keeps its proportions.
    """

    def __init__(self, canvas, tool):
        super().__init__(canvas)
        self.canvas = canvas
        self.tool = tool
        self.setZValue(1001)

    def boundingRect(self):
        return QRectF(-12, -12, self.canvas.width() + 24, self.canvas.height() + 24)

    def updatePosition(self):
        self.setPos(0, 0)
        self.update()

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(
            _enum(QPainter, "RenderHint", "Antialiasing"), True
        )
        painter.setPen(QPen(QColor(0, 75, 140), 1))
        painter.setBrush(QColor(255, 255, 255, 245))
        for point in self.tool.corner_positions():
            painter.drawRect(QRectF(point.x() - 4, point.y() - 4, 8, 8))


class SheetEditMapTool(_RightButtonPan, QgsMapTool):
    """Move atlas sheets and resize them by any point of the perimeter."""

    CORNER_COUNT = 4
    EDGE_TOLERANCE = 8.0

    sheetEdited = pyqtSignal(int, object)
    sheetActivated = pyqtSignal(int)
    sheetPreview = pyqtSignal(int, object)
    sheetRemoveRequested = pyqtSignal(int)

    def __init__(self, canvas, sheets, aspect=210.0 / 297.0):
        super().__init__(canvas)
        self.canvas = canvas
        self.sheets = sheets
        self.aspect = max(0.01, float(aspect))
        self._operation = None
        self._index = None
        self._active_index = None
        self._handle = None
        self._operation_aspect = self.aspect
        self._original = None
        self._press_point = None
        self.band = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        self.band.setColor(QColor(220, 140, 20))
        self.band.setFillColor(QColor(220, 140, 20, 45))
        self.band.setWidth(2)
        self.band.hide()
        self.handles = SheetHandles(canvas, self)
        self.handles.show()

    def set_aspect(self, aspect):
        self.aspect = max(0.01, float(aspect))

    def set_active_index(self, index):
        if index is not None and not 0 <= index < len(self.sheets):
            index = None
        self._active_index = index

    def _canvas_crs(self):
        return self.canvas.mapSettings().destinationCrs()

    def _to_sheet(self, point, crs):
        canvas_crs = self._canvas_crs()
        if crs == canvas_crs:
            return QgsPointXY(point)
        return QgsCoordinateTransform(
            canvas_crs, crs, QgsProject.instance()
        ).transform(point)

    def _to_canvas(self, point, crs):
        canvas_crs = self._canvas_crs()
        if crs == canvas_crs:
            return QgsPointXY(point)
        return QgsCoordinateTransform(
            crs, canvas_crs, QgsProject.instance()
        ).transform(point)

    @staticmethod
    def _corners(rectangle):
        return (
            QgsPointXY(rectangle.xMinimum(), rectangle.yMinimum()),
            QgsPointXY(rectangle.xMaximum(), rectangle.yMinimum()),
            QgsPointXY(rectangle.xMaximum(), rectangle.yMaximum()),
            QgsPointXY(rectangle.xMinimum(), rectangle.yMaximum()),
        )

    def _screen(self, point, crs):
        return self.toCanvasCoordinates(self._to_canvas(point, crs))

    def _screen_rect(self, rectangle, crs):
        """Рамка листа в координатах холста."""
        points = [
            self._screen(point, crs)
            for point in self._corners(rectangle)
        ]
        left = min(point.x() for point in points)
        right = max(point.x() for point in points)
        top = min(point.y() for point in points)
        bottom = max(point.y() for point in points)
        return QRectF(left, top, right - left, bottom - top)

    def corner_positions(self):
        return [
            self._screen(point, crs)
            for rectangle, crs in self.sheets
            for point in self._corners(rectangle)
        ]

    def _zone_at(self, position, rectangle, crs):
        """Угол или сторона листа под курсором.

        Номера те же, что в ``_current_rectangle``: 0–3 — углы, 4–7 —
        левая, правая, нижняя и верхняя стороны.  Сторона ловится по
        всей длине, отдельных маркеров посередине нет.
        """
        rect = self._screen_rect(rectangle, crs)
        tolerance = self.EDGE_TOLERANCE
        x, y = position.x(), position.y()
        near_left = abs(x - rect.left()) <= tolerance
        near_right = abs(x - rect.right()) <= tolerance
        near_top = abs(y - rect.top()) <= tolerance
        near_bottom = abs(y - rect.bottom()) <= tolerance
        within_x = rect.left() - tolerance <= x <= rect.right() + tolerance
        within_y = rect.top() - tolerance <= y <= rect.bottom() + tolerance
        if within_x and within_y:
            if near_left and near_top:
                return 3
            if near_right and near_top:
                return 2
            if near_right and near_bottom:
                return 1
            if near_left and near_bottom:
                return 0
        if within_y and near_left:
            return 4
        if within_y and near_right:
            return 5
        if within_x and near_bottom:
            return 6
        if within_x and near_top:
            return 7
        return None

    def _hit(self, position, map_point):
        for index in range(len(self.sheets) - 1, -1, -1):
            rectangle, crs = self.sheets[index]
            handle = self._zone_at(position, rectangle, crs)
            if handle is not None:
                return index, handle
        for index in range(len(self.sheets) - 1, -1, -1):
            rectangle, crs = self.sheets[index]
            if rectangle.contains(self._to_sheet(map_point, crs)):
                return index, None
        return None, None

    def canvasPressEvent(self, event):
        if self._start_right_pan(event):
            return
        if event.button() != _enum(Qt, "MouseButton", "LeftButton"):
            return
        map_point = self.toMapCoordinates(event.pos())
        self._index, self._handle = self._hit(event.pos(), map_point)
        if self._index is None:
            return
        self._active_index = self._index
        self.sheetActivated.emit(self._index)
        rectangle, crs = self.sheets[self._index]
        self._original = QgsRectangle(rectangle)
        self._press_point = self._to_sheet(map_point, crs)
        if self._handle is None:
            self._operation = "move"
        else:
            self._operation = "resize"
            # Лист всегда держит стандартный аспект страницы своей
            # ориентации: у листов бывает своя ориентация, если её
            # сменили после рисования.  Сырой аспект не используем,
            # иначе растянутый лист так и остался бы нестандартным.
            landscape = self._original.width() >= self._original.height()
            page_aspect = self.aspect
            if page_aspect >= 1.0:
                standard = page_aspect if landscape else 1.0 / page_aspect
            else:
                standard = (1.0 / page_aspect) if landscape else page_aspect
            self._operation_aspect = max(0.01, standard)

    def _current_rectangle(self, map_point):
        if self._index is None or self._original is None:
            return QgsRectangle()
        rectangle, crs = self.sheets[self._index]
        current = self._to_sheet(map_point, crs)
        if self._operation == "move":
            dx = current.x() - self._press_point.x()
            dy = current.y() - self._press_point.y()
            return QgsRectangle(
                self._original.xMinimum() + dx,
                self._original.yMinimum() + dy,
                self._original.xMaximum() + dx,
                self._original.yMaximum() + dy,
            )
        if self._handle >= self.CORNER_COUNT:
            # Сторона: противоположная сторона стоит, а перпендикулярный
            # размер меняется симметрично, чтобы пропорции листа не
            # изменились.
            result = QgsRectangle(self._original)
            aspect = self._operation_aspect
            center = self._original.center()
            if self._handle in (4, 5):
                anchor = (
                    self._original.xMaximum()
                    if self._handle == 4
                    else self._original.xMinimum()
                )
                width = abs(current.x() - anchor)
                height = width / aspect if aspect else 0.0
                result.setXMinimum(min(anchor, current.x()))
                result.setXMaximum(max(anchor, current.x()))
                result.setYMinimum(center.y() - height / 2.0)
                result.setYMaximum(center.y() + height / 2.0)
            else:
                anchor = (
                    self._original.yMaximum()
                    if self._handle == 6
                    else self._original.yMinimum()
                )
                height = abs(current.y() - anchor)
                width = height * aspect
                result.setYMinimum(min(anchor, current.y()))
                result.setYMaximum(max(anchor, current.y()))
                result.setXMinimum(center.x() - width / 2.0)
                result.setXMaximum(center.x() + width / 2.0)
            result.normalize()
            return result
        corners = self._corners(self._original)
        anchor = corners[(self._handle + 2) % 4]
        selected = corners[self._handle]
        sign_x = 1.0 if selected.x() >= anchor.x() else -1.0
        sign_y = 1.0 if selected.y() >= anchor.y() else -1.0
        width = abs(current.x() - anchor.x())
        height = abs(current.y() - anchor.y())
        aspect = self._operation_aspect
        if width / aspect >= height:
            height = width / aspect
        else:
            width = height * aspect
        result = QgsRectangle(
            anchor.x(),
            anchor.y(),
            anchor.x() + sign_x * width,
            anchor.y() + sign_y * height,
        )
        result.normalize()
        return result

    def _show_preview(self, rectangle):
        if rectangle.isEmpty() or rectangle.width() <= 0 or rectangle.height() <= 0:
            return
        _original, crs = self.sheets[self._index]
        self.band.setToGeometry(QgsGeometry.fromRect(rectangle), crs)
        self.band.show()

    @staticmethod
    def _cursor_for_hit(index, handle):
        if index is None:
            return "ArrowCursor"
        if handle is None:
            return "SizeAllCursor"
        if handle in (0, 2):
            return "SizeBDiagCursor"
        if handle in (1, 3):
            return "SizeFDiagCursor"
        if handle in (4, 5):
            return "SizeHorCursor"
        return "SizeVerCursor"

    def canvasMoveEvent(self, event):
        map_point = self.toMapCoordinates(event.pos())
        if self._operation is None:
            index, handle = self._hit(event.pos(), map_point)
            cursor = self._cursor_for_hit(index, handle)
            self.canvas.setCursor(_enum(Qt, "CursorShape", cursor))
            return
        rectangle = self._current_rectangle(map_point)
        self._show_preview(rectangle)
        if self._index is not None and not rectangle.isEmpty():
            self.sheetPreview.emit(self._index, rectangle)

    def canvasReleaseEvent(self, event):
        if self._finish_right_pan(event):
            return
        if (
            self._operation is None
            or event.button() != _enum(Qt, "MouseButton", "LeftButton")
        ):
            return
        rectangle = self._current_rectangle(self.toMapCoordinates(event.pos()))
        index = self._index
        self._clear_operation()
        if rectangle.isEmpty() or rectangle.width() <= 0 or rectangle.height() <= 0:
            return
        self.sheetEdited.emit(index, rectangle)

    def keyPressEvent(self, event):
        """Delete убирает выделенный лист, а не объекты слоя QGIS.

        Холст считает клавишу обработанной инструментом, если тот пометил
        событие ``ignore()``: иначе QGIS удалил бы выбранные объекты
        активного слоя.
        """
        if (
            event.key() in (
                _enum(Qt, "Key", "Key_Delete"),
                _enum(Qt, "Key", "Key_Backspace"),
            )
            and self._active_index is not None
            and 0 <= self._active_index < len(self.sheets)
        ):
            event.ignore()
            self.sheetRemoveRequested.emit(self._active_index)
            return
        super().keyPressEvent(event)

    def _clear_operation(self):
        self._operation = None
        self._index = None
        self._handle = None
        self._operation_aspect = self.aspect
        self._original = None
        self._press_point = None
        self.band.reset(QgsWkbTypes.PolygonGeometry)
        self.band.hide()
        self.handles.update()

    def activate(self):
        super().activate()
        self.handles.show()
        self.handles.update()

    def deactivate(self):
        self._clear_operation()
        self._active_index = None
        self.band.hide()
        self.handles.hide()
        self.canvas.setCursor(_enum(Qt, "CursorShape", "ArrowCursor"))
        super().deactivate()

    def dispose(self):
        self._clear_operation()
        for item in (self.handles, self.band):
            try:
                scene = item.scene()
                if scene is not None:
                    scene.removeItem(item)
            except Exception:
                pass


class SheetMapTool(_RightButtonPan, QgsMapTool):
    """Draw atlas sheets with the aspect ratio of the selected page."""

    sheetDrawn = pyqtSignal(object)

    def __init__(self, canvas, aspect=210.0 / 297.0, page_width_mm=None):
        super().__init__(canvas)
        self.canvas = canvas
        self.aspect = max(0.01, float(aspect))
        self.page_width_mm = page_width_mm
        self.start_point = None
        self.number = 1
        self.band = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        self.band.setColor(QColor(0, 120, 215))
        self.band.setFillColor(QColor(0, 120, 215, 35))
        self.band.setWidth(2)
        self.band.hide()
        self.marker = SheetMarker(canvas, self.number)
        self.marker.hide()
        # Размеры листа и масштаб видны уже при протяжке рамки.
        self.size_labels = SheetSizeLabels(
            canvas, page_width_mm=page_width_mm
        )
        self.size_labels.hide()

    def set_aspect(self, aspect):
        self.aspect = max(0.01, float(aspect))

    def set_page_width_mm(self, width):
        """Ширина страницы: по ней считается масштаб листа."""
        self.page_width_mm = width
        self.size_labels.page_width_mm = width

    def set_number(self, number):
        self.number = max(1, int(number))
        self.marker.set_number(self.number)

    def canvasPressEvent(self, event):
        if self._start_right_pan(event):
            return
        if event.button() != _enum(Qt, "MouseButton", "LeftButton"):
            return
        self.start_point = self.toMapCoordinates(event.pos())
        self.marker.set_number(self.number)

    def canvasMoveEvent(self, event):
        if self.start_point is None:
            return
        rectangle = self._rectangle(self.toMapCoordinates(event.pos()))
        if rectangle.isEmpty():
            return
        crs = self.canvas.mapSettings().destinationCrs()
        self.band.setToGeometry(QgsGeometry.fromRect(rectangle), crs)
        self.band.show()
        self.marker.set_map_point(rectangle.center())
        # Длина сторон и масштаб листа обновляются на каждом движении
        # мыши, а не только после отпускания кнопки.
        self.size_labels.set_rectangle(rectangle, crs)

    def canvasReleaseEvent(self, event):
        if self._finish_right_pan(event):
            return
        if (
            self.start_point is None
            or event.button() != _enum(Qt, "MouseButton", "LeftButton")
        ):
            return
        rectangle = self._rectangle(self.toMapCoordinates(event.pos()))
        self.start_point = None
        self._clear_preview()
        if rectangle.isEmpty():
            return
        if rectangle.width() <= 0 or rectangle.height() <= 0:
            return
        self.sheetDrawn.emit(rectangle)

    def _rectangle(self, current):
        dx = current.x() - self.start_point.x()
        dy = current.y() - self.start_point.y()
        sign_x = 1.0 if dx >= 0 else -1.0
        sign_y = 1.0 if dy >= 0 else -1.0
        width = abs(dx)
        height = abs(dy)
        if width <= 0 or height <= 0:
            return QgsRectangle()
        if width / self.aspect >= height:
            height = width / self.aspect
        else:
            width = height * self.aspect
        rectangle = QgsRectangle(
            self.start_point.x(),
            self.start_point.y(),
            self.start_point.x() + sign_x * width,
            self.start_point.y() + sign_y * height,
        )
        rectangle.normalize()
        return rectangle

    def _clear_preview(self):
        self.band.reset(QgsWkbTypes.PolygonGeometry)
        self.band.hide()
        self.marker.hide()
        self.size_labels.hide()

    def dispose(self):
        self.start_point = None
        self._clear_preview()
        for item in (self.marker, self.size_labels, self.band):
            try:
                scene = item.scene()
                if scene is not None:
                    scene.removeItem(item)
            except Exception:
                pass

    def deactivate(self):
        self.start_point = None
        self._clear_preview()
        super().deactivate()
