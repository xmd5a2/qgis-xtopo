"""Левая рабочая область выбора охвата.

В отличие от окна выбора охвата, это не диалог: панель живёт в доке
плагина, пока пользователь выбирает рамку, и закрывается только после
успешной подготовки данных.
"""

from .extentdialog import ExtentPanel


class ExtentWorkspace(ExtentPanel):
    """Панель охвата для левой области главного окна QGIS."""

    def __init__(self, bbox_text="", parent=None, estimate_provider=None):
        super().__init__(
            bbox_text, parent, estimate_provider, embedded=True
        )
        self.setObjectName("QgisXtopoExtentWorkspace")
