from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon

import os

try:
    from qgis.PyQt.QtWidgets import QAction
except ImportError:
    from qgis.PyQt.QtGui import QAction

from .core import i18n, map_language, map_units, text_size
from .core.expressions import load_expressions
from .core.resources import PACKAGE_DIR
from .core.transliteration import functions_available
from .gui.dockwidget import XtopoDockWidget

ACTION_TOOLTIP = "Подготовка OSM и рельефа для топографической карты"


def _right_dock_area():
    try:
        return Qt.DockWidgetArea.RightDockWidgetArea
    except AttributeError:
        return Qt.RightDockWidgetArea


class QgisXtopoPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dock = None

    def initGui(self):
        self.action = QAction(
            QIcon(str(PACKAGE_DIR / "logo_icon.png")),
            "QGIS-xtopo",
            self.iface.mainWindow(),
        )
        self.action.setToolTip(i18n.tr(ACTION_TOOLTIP))
        self.action.triggered.connect(self.show_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&QGIS-xtopo", self.action)
        i18n.load_language()
        map_language.load_map_language()
        map_language.load_transliteration()
        map_language.load_level_of_detail()
        map_units.load_units()
        map_units.load_prep_units()
        text_size.load_percent()
        i18n.add_listener(self._language_changed)
        self.dock = XtopoDockWidget(self.iface, self.iface.mainWindow())
        self.iface.addDockWidget(_right_dock_area(), self.dock)
        self.dock.hide_panel()
        # Плагин запустили извне (ярлык или скрипт): выбор охвата
        # показывается отдельной рабочей областью, а панели QGIS при
        # открытии проекта скрываются.  При запуске из самого QGIS
        # остаётся прежний интерфейс с окном выбора охвата.
        self.dock.set_external_mode(bool(os.environ.get("QGIS_XTOPO_OPEN")))
        # Список тайлов Sonny DTM лежит в сети: обновляем его в фоне,
        # чтобы старт плагина не ждал ответа Google Drive.
        self.dock.refresh_sonny_catalogue()
        if os.environ.get("QGIS_XTOPO_OPEN"):
            # Запуск из tools/run_qgis.sh: показываем панель после того, как
            # QGIS восстановит сохранённое состояние окон (иначе оно наш
            # show() перезапишет).
            self.iface.initializationCompleted.connect(self.show_dock)
        load_expressions()
        if not functions_available():
            # Плагин перезагрузили без перезапуска QGIS: функции выражений
            # регистрируются заново, иначе подписи проекта не рисуются.
            load_expressions(force=True)

    def _language_changed(self, _code=None):
        if self.action is not None:
            self.action.setToolTip(i18n.tr(ACTION_TOOLTIP))

    def unload(self):
        i18n.remove_listener(self._language_changed)
        if self.dock is not None:
            # Возвращаем карту и панели QGIS, скрытые плагином.
            self.dock.leave_extent_mode(restore_panels=True)
            self.dock.remove_extent_workspace()
            self.dock.detach_language_listener()
            # Прокси плагин задаёт глобально: возвращаем настройку QGIS,
            # иначе выгруженный плагин оставит QGIS без прокси.
            self.dock.restore_proxy_settings()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.action is not None:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu("&QGIS-xtopo", self.action)
            self.action.deleteLater()
            self.action = None

    def show_dock(self):
        if self.dock is not None:
            self.dock.show()
            self.dock.raise_()
            # При запуске извне показываем выбор охвата вместо карты.
            # Если проект уже подготовлен или идёт подготовка, карту не
            # прячем.
            if (
                self.dock._external_mode
                and not self.dock._own_project_open
                and not self.dock._running
            ):
                self.dock.enter_extent_mode()
