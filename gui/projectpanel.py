import hashlib
import re
import time
import zipfile
from pathlib import Path

from qgis.core import (
    QgsAbstractVectorLayerLabeling,
    QgsApplication,
    QgsColorRampShader,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsExpression,
    QgsExpressionContextUtils,
    QgsFeature,
    QgsFeatureRenderer,
    QgsFeatureRequest,
    QgsGeometry,
    QgsLayoutExporter,
    QgsLayoutItem,
    QgsLayoutItemLabel,
    QgsLayoutItemMap,
    QgsLayoutItemScaleBar,
    QgsLayoutObject,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsProject,
    QgsProperty,
    QgsRasterLayer,
    QgsReadWriteContext,
    QgsRectangle,
    QgsRuleBasedLabeling,
    QgsRuleBasedRenderer,
    Qgis,
    QgsUnitTypes,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.gui import QgsMapToolPan, QgsRubberBand
from qgis.PyQt.QtCore import (
    QEvent, QRectF, QSize, Qt, QTimer, pyqtSignal,
)
from qgis.PyQt.QtGui import (
    QColor, QFontMetrics, QFontMetricsF, QIcon, QImageWriter, QPainter,
    QPen, QPixmap,
)
from qgis.PyQt.QtPrintSupport import QPrintDialog, QPrinter
from qgis.PyQt.QtWidgets import (
    QApplication, QCheckBox, QColorDialog, QComboBox, QDialog, QDockWidget,
    QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QMenu,
    QMessageBox, QProgressDialog, QPushButton, QRadioButton, QSlider, QStyle,
    QStyleOptionComboBox, QStylePainter, QToolBar, QToolButton, QVBoxLayout,
    QWidget,
)
from qgis.PyQt.QtXml import QDomDocument

try:
    from qgis.PyQt.QtWidgets import QAction
except ImportError:  # QGIS 4 / Qt 6
    from qgis.PyQt.QtGui import QAction

from ..core import (
    basemap, i18n, isoline_density, label_style, map_language, map_units,
    slope_style, text_size,
)
from ..core.project import fit_project_extent
from ..core.resources import plugin_version, template_path
from .atlas import (
    SheetEditMapTool, SheetMapTool, SheetMarker, SheetSizeLabels,
)
from .canvasscalebar import CanvasScaleBar
from .exportpreview import ExportPreviewDialog, PreviewShade
from .layoutgrid import LayoutCoordinateGridItem
from .layoutscalebar import (
    DEFAULT_BOTTOM_MM,
    DEFAULT_HEIGHT_MM,
    DEFAULT_WIDTH_MM,
    DEFAULT_X_MM,
    DEFAULT_Z_VALUE,
    LayoutScaleBarItem,
)
from .projecticons import terrain_icon
from .translation import translate_tree

try:
    from qgis.PyQt import sip as _sip
except ImportError:
    _sip = None


def _object_ref(obj):
    """Устойчивый признак объекта PyQGIS для отпечатка состояния.

    ``id()`` обёртки не годится: PyQt создаёт новый Python-объект на
    каждый вызов, хотя C++-объект тот же.  ``sip.unwrapinstance`` даёт
    адрес C++-объекта, а он не меняется без пересоздания.
    """
    if obj is None:
        return 0
    if _sip is not None:
        try:
            return _sip.unwrapinstance(obj)
        except Exception:
            pass
    return id(obj)

PAGE_FORMATS = {
    "A4": (210.0, 297.0),
    "A3": (297.0, 420.0),
    "A5": (148.0, 210.0),
}

MEMORY_BUDGET = 800 * 1024 * 1024

# Длинная сторона картинки предпросмотра: лист остаётся читаемым при
# увеличении, но рендер идёт заметно быстрее настоящего экспорта.
PREVIEW_LONG_SIDE = 1280

# Предел обхода слоя изогипс, если фильтр правила пришлось считать самим:
# без предела слой читается целиком и панель замирает на секунды.
RULE_SCAN_LIMIT = 20000
RULE_SCAN_SECONDS = 1.0

# Проверка «свой ли это проект» ходит по диску, поэтому результат
# кэшируется на несколько секунд.
XTOPO_PROJECT_TTL = 5.0
_XTOPO_PROJECT_CACHE = {"key": None, "value": False, "time": 0.0}

# Краткая подпись в поле списка: полные названия видны в раскрытом списке.
MAP_LANGUAGE_SHORT = {
    code: ("Местные" if code == map_language.LOCAL_LANGUAGE else code.upper())
    for code, _label, _script in map_language.MAP_LANGUAGES
}


class MapLanguageCombo(QComboBox):
    """Список языков подписей: краткий код в поле, полные названия в списке."""

    @staticmethod
    def short_label(code):
        return i18n.tr(MAP_LANGUAGE_SHORT.get(code, code or ""))

    def short_text(self):
        return self.short_label(self.currentData())

    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = self.short_text()
        painter.drawComplexControl(
            _enum(QStyle, "ComplexControl", "CC_ComboBox"), option
        )
        painter.drawControl(
            _enum(QStyle, "ControlElement", "CE_ComboBoxLabel"), option
        )


def _enum(owner, group, name):
    try:
        return getattr(getattr(owner, group), name)
    except AttributeError:
        return getattr(owner, name)

ISOLINES_LAYER = "[TERRAIN] isolines regular"
GLACIER_ISOLINES_LAYER = "[TERRAIN] isolines glacier"
ISOLINES_OVERVIEW_LAYER = "[TERRAIN] isolines regular overview"
GLACIER_ISOLINES_OVERVIEW_LAYER = "[TERRAIN] isolines glacier overview"
# Подробные и обзорные изолинии — одна сущность для панели: цвет,
# ширина, видимость и кратности применяются ко всем четырём слоям.
ISOLINE_LAYERS = (ISOLINES_LAYER, ISOLINES_OVERVIEW_LAYER)
GLACIER_ISOLINE_LAYERS = (
    GLACIER_ISOLINES_LAYER, GLACIER_ISOLINES_OVERVIEW_LAYER,
)
ALL_ISOLINE_LAYERS = ISOLINE_LAYERS + GLACIER_ISOLINE_LAYERS
STEEP_LAYER = "[TERRAIN] slope (steep)"
SLIGHT_LAYER = "[TERRAIN] slope (slight)"
HILLSHADE_LAYER = "[TERRAIN] hillshade"

# Варианты окраски крутых склонов: это слои с общей подложкой
# slope.tif, но разными цветовыми шкалами — для гор, предгорий
# и равнин. Показывается только один вариант, остальные скрыты.
#
# Последний вариант — шкала уклонов для оценки лавинной опасности
# (классы Outdooractive через 5° от 30° до 55°). По рельефу он не
# выбирается: первые три записи совпадают с индексами slope_style.
#
# Привязка строго по полному имени слоя: в проекте есть и другие слои
# с суффиксом «var1», их нельзя путать с вариантом окраски уклонов.
STEEP_VARIANTS = (
    ("[TERRAIN] slope (steep) var1", "Горы"),
    ("[TERRAIN] slope (steep) var2", "Предгорья"),
    ("[TERRAIN] slope (steep) var3", "Равнины"),
    ("[TERRAIN] slope (steep) var4", "Лавины"),
)

# Варианты отмывки рельефа: два слоя с общей подложкой
# hillshade_composite.tif, но разными цветовыми шкалами. var1 — светлый
# фон для равнин, var2 — текущая отмывка для гор. Показывается только
# один вариант, по умолчанию var1.
HILLSHADE_VARIANTS = (
    ("[TERRAIN] hillshade var1", "Вариант 1 (равнины)"),
    ("[TERRAIN] hillshade var2", "Вариант 2 (горы)"),
)
MOUNTAIN_LAYER = "mountain area"
NATURE_RESERVE_LAYER = "nature_reserve"

LAYER_NAMES = (
    ISOLINES_LAYER,
    GLACIER_ISOLINES_LAYER,
    STEEP_LAYER,
    SLIGHT_LAYER,
    HILLSHADE_LAYER,
    MOUNTAIN_LAYER,
    NATURE_RESERVE_LAYER,
)

# Шкала затенения рельефа задаёт прозрачность теней: 50% — исходный вид
# шаблона, меньше — темнее (0% — тени непрозрачные), больше — светлее.
HILLSHADE_DEFAULT = 50

# Переменная проекта, на которую умножается ширина линий изогипс.
ISOLINES_WIDTH_VARIABLE = "isolines_width_mult"

# Переменная проекта, которая включает пунктир запретов доступа на
# дорогах.  Отсутствие переменной означает «включено»: шаблон по
# умолчанию рисует запреты.
ACCESS_VARIABLE = "show_access"

# Переменная проекта, которая отключает раскраску дорог по качеству
# поверхности.  `true` — все дороги рисуются статическим цветом, как
# будто качество максимальное; `false` — по полю `highway_integrity`.
SURFACE_INTEGRITY_VARIABLE = "disable_surface_integrity"

# Слои, в символах и подписях которых читается переменная.
SURFACE_INTEGRITY_LAYERS = (
    "bridge area",
    "highway main overview",
    "highway service overview",
    "highway main area",
    "highway main bridge",
    "highway main bridge names",
    "highway main",
    "highway main layer >=1",
    "highway main layer <=-1",
    "highway main tunnel",
    "place square highway area names",
    "track",
)

# Слои, в символах которых живёт пунктир запретов доступа.
ACCESS_LAYERS = (
    "highway main",
    "highway main bridge",
    "highway main tunnel",
    "highway main layer >=1",
    "highway main layer <=-1",
    "track",
    "track bridge",
    "path",
    "path bridge",
)

# На растровой подложке изогипсы принудительно зелёные и вдвое толще:
# тёмные линии и подписи теряются на спутниковом снимке.
BASEMAP_ISOLINE_COLOR = "#00ff00"
BASEMAP_WIDTH_PROPERTY = "qgis_xtopo/basemap_isolines_width"
BASEMAP_COLOR_PROPERTY = "qgis_xtopo/basemap_isolines_color"
# Что из ширины и цвета изогипс поменял пользователь сам: подложка
# переключает их автоматически, но выбор пользователя не отменяет.
BASEMAP_OVERRIDE_PROPERTY = "qgis_xtopo/basemap_isolines_override"


def _instant_popup():
    """Режим кнопки, открывающей меню сразу по нажатию."""
    try:
        return QToolButton.ToolButtonPopupMode.InstantPopup
    except AttributeError:
        return QToolButton.InstantPopup


def _tool_button_icon_only():
    try:
        return Qt.ToolButtonStyle.ToolButtonIconOnly
    except AttributeError:
        return Qt.ToolButtonIconOnly


def _ramp_items(items, baseline, number):
    """Цветовая шкала для заданной прозрачности теней.

    number=50 — исходный вид, меньше — темнее (прозрачность теней меньше),
    больше — светлее.
    """
    factor = (100.0 - number) / float(HILLSHADE_DEFAULT)
    updated = []
    for item, base in zip(items, baseline):
        alpha = max(0, min(255, int(round(base * factor))))
        color = QColor(item.color)
        color.setAlpha(alpha)
        updated.append(
            QgsColorRampShader.ColorRampItem(item.value, color, item.label)
        )
    return updated


def _rule_descendants(rule):
    """Правило отрисовки или подписей вместе со всеми вложенными."""
    yield rule
    for child in rule.children():
        yield from _rule_descendants(child)


def _renderer_symbols(renderer):
    """Все символы отрисовщика, включая символы вложенных правил."""
    if renderer is None:
        return
    if isinstance(renderer, QgsRuleBasedRenderer):
        for rule in _rule_descendants(renderer.rootRule()):
            symbol = rule.symbol()
            if symbol is not None:
                yield symbol
        return
    try:
        symbol = renderer.symbol()
    except Exception:
        symbol = None
    if symbol is not None:
        yield symbol


def _symbol_layers(symbol):
    """Слои символа вместе с вложенными символами (например, штрихи)."""
    for index in range(symbol.symbolLayerCount()):
        layer = symbol.symbolLayer(index)
        if layer is None:
            continue
        yield layer
        try:
            sub = layer.subSymbol()
        except Exception:
            sub = None
        if sub is not None:
            yield from _symbol_layers(sub)


def _label_settings(labeling):
    """Пары «ключ правила, настройки» для подписей слоя.

    Настройки берутся копией: указатель на внутренний объект Python
    удаляет при сборке мусора, и правило остаётся с испорченными
    настройками. Подробности — в `core/label_style.py`.
    """
    return label_style.label_settings(labeling)


def _renderer_symbol_colors(renderer):
    """Цвета всех слоёв символов отрисовщика в порядке обхода."""
    colors = []
    for symbol in _renderer_symbols(renderer):
        for symbol_layer in _symbol_layers(symbol):
            color = symbol_layer.color()
            colors.append(QColor(color) if color.isValid() else None)
    return colors


def _labeling_styles(labeling):
    """Цвет и обводка подписей в порядке обхода."""
    styles = []
    for _key, settings in _label_settings(labeling):
        text, _halo, halo_enabled = label_style.label_colors(settings)
        styles.append((QColor(text), halo_enabled))
    return styles


def _isoline_symbol_colors(layer):
    """Цвета всех слоёв символов изогипс в порядке обхода."""
    return _renderer_symbol_colors(layer.renderer())


def _isoline_label_styles(layer):
    """Цвет и обводка подписей изогипс в порядке обхода."""
    return _labeling_styles(layer.labeling())


def label_color_for(color, light=False):
    """Оттенок цвета линии для подписей.

    Обычно подпись темнее линии.  На спутниковой подложке, наоборот,
    нужен светлый оттенок: тёмный текст сливается с снимком.
    """
    source = QColor(color)
    hue, saturation, value, alpha = source.getHsvF()
    if hue < 0:
        hue, saturation = 0.0, 0.0
    if light:
        return QColor.fromHsvF(
            hue,
            min(1.0, saturation * 0.2),
            1.0,
            alpha,
        )
    return QColor.fromHsvF(
        hue,
        min(1.0, saturation + 0.1),
        max(0.0, value * 0.45),
        alpha,
    )


def _repaint_layer(layer):
    layer.triggerRepaint()
    try:
        layer.emitStyleChanged()
    except Exception:
        pass


def apply_isoline_label_bold(layer, bold):
    """Делает подписи изогипс жирными или обычными."""
    if layer is None:
        return False
    labeling = layer.labeling()
    changed = False
    for key, settings in _label_settings(labeling):
        if not label_style.set_label_colors(settings, bold=bold):
            continue
        label_style.set_label_settings(labeling, key, settings)
        changed = True
    if changed:
        _repaint_layer(layer)
    return changed


def apply_isoline_color(layer, color, light=False, bold=None):
    """Перекрашивает линии, штрихи и подписи изогипс одним цветом.

    Альфа исходных слоёв сохраняется, поэтому невидимые служебные линии
    остаются невидимыми. Подписи получают затемнённый оттенок того же
    цвета и остаются без обводки.  ``light`` выбирает светлый оттенок
    для растровой подложки, ``bold`` при необходимости меняет жирность.
    """
    if layer is None:
        return False
    pen = QColor(color)
    text = label_color_for(pen, light=light)
    changed = False
    for symbol in _renderer_symbols(layer.renderer()):
        for symbol_layer in _symbol_layers(symbol):
            old = symbol_layer.color()
            new = QColor(pen)
            if old.isValid():
                new.setAlpha(old.alpha())
            if old.isValid() and old == new:
                continue
            symbol_layer.setColor(new)
            changed = True
    labeling = layer.labeling()
    for key, settings in _label_settings(labeling):
        if not label_style.set_label_colors(
            settings,
            text_color=text,
            halo_enabled=False,
            bold=bold,
        ):
            continue
        label_style.set_label_settings(labeling, key, settings)
        changed = True
    if changed:
        _repaint_layer(layer)
    return changed


def restore_isoline_style(layer, symbol_colors, label_styles):
    """Возвращает изогипсам цвета из шаблона проекта."""
    if layer is None:
        return False
    changed = False
    symbol_layers = []
    for symbol in _renderer_symbols(layer.renderer()):
        symbol_layers.extend(_symbol_layers(symbol))
    for symbol_layer, base in zip(symbol_layers, symbol_colors):
        if base is None or symbol_layer.color() == base:
            continue
        symbol_layer.setColor(QColor(base))
        changed = True
    labeling = layer.labeling()
    settings_list = list(_label_settings(labeling))
    for (key, settings), (base, buffer_enabled) in zip(
        settings_list, label_styles
    ):
        if not label_style.set_label_colors(
            settings,
            text_color=QColor(base),
            halo_enabled=buffer_enabled,
        ):
            continue
        label_style.set_label_settings(labeling, key, settings)
        changed = True
    if changed:
        _repaint_layer(layer)
    return changed


_TEMPLATE_ISOLINE_STYLES = {}


def _template_layer_objects(layer_name):
    """Отрисовщик и подписи слоя из шаблона automap.qgz."""
    path = template_path()
    try:
        with zipfile.ZipFile(path) as archive:
            text = archive.read("automap.qgs").decode("utf-8")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    document = QDomDocument()
    try:
        parsed = document.setContent(text)
    except Exception:
        return None
    if isinstance(parsed, tuple):
        parsed = parsed[0]
    if not parsed:
        return None
    maplayers = document.elementsByTagName("maplayer")
    context = QgsReadWriteContext()
    for index in range(maplayers.count()):
        element = maplayers.at(index).toElement()
        if element.firstChildElement("layername").text() != layer_name:
            continue
        renderer = QgsFeatureRenderer.load(
            element.firstChildElement("renderer-v2"), context
        )
        labeling = None
        labeling_element = element.firstChildElement("labeling")
        if not labeling_element.isNull():
            try:
                labeling = QgsAbstractVectorLayerLabeling.create(
                    labeling_element, context
                )
            except Exception:
                labeling = None
        return renderer, labeling
    return None


def _color_to_text(color):
    """Цвет строкой ``#rrggbb`` или ``#rrggbbaa``."""
    if color is None or not color.isValid():
        return ""
    return color.name(QColor.HexArgb) if color.alpha() < 255 else (
        color.name()
    )


def _color_from_text(value):
    """Цвет из строки ``#rrggbb`` или ``#rrggbbaa``."""
    if not value:
        return None
    color = QColor(value)
    return color if color.isValid() else None


def _template_styles_cache_path():
    """Файл кэша стилей изогипс из шаблона."""
    from qgis.PyQt.QtCore import QStandardPaths

    base = QStandardPaths.writableLocation(QStandardPaths.CacheLocation)
    return Path(base) / "qgis-xtopo" / "template_isoline_styles.json"


def _template_signature():
    """Отпечаток шаблона: по нему кэш стилей сбрасывается."""
    try:
        path = template_path()
        stat = path.stat()
    except OSError:
        return ""
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _read_template_styles_cache():
    """Стили из кэша: (сигнатура шаблона, {слой: стили})."""
    import json

    path = _template_styles_cache_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", {}
    signature = str(data.get("template") or "")
    layers = data.get("layers") or {}
    styles = {}
    for name, item in layers.items():
        try:
            colors = [_color_from_text(value) for value in item["colors"]]
            labels = [
                (_color_from_text(pair[0]), bool(pair[1]))
                for pair in item["labels"]
            ]
        except (KeyError, TypeError, ValueError):
            continue
        styles[name] = (colors, labels)
    return signature, styles


def _write_template_styles_cache(layers):
    """Сохранить стили изогипс: разбор шаблона занимает секунды."""
    import json

    path = _template_styles_cache_path()
    payload = {
        "template": _template_signature(),
        "layers": {
            name: {
                "colors": [_color_to_text(color) for color in colors],
                "labels": [
                    [_color_to_text(color), bool(halo)]
                    for color, halo in labels
                ],
            }
            for name, (colors, labels) in layers.items()
        },
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".part")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        pass


def template_isoline_styles(layer_name):
    """Исходные цвета линий и подписей изогипс из automap.qgz.

    Шаблон — это десятки мегабайт XML, и его разбор в GUI-потоке
    подвешивал QGIS на несколько секунд при открытии проекта с
    изолиниями.  Разобранные стили кладутся в кэш на диске: повторное
    открытие проекта берёт их оттуда.
    """
    if layer_name in _TEMPLATE_ISOLINE_STYLES:
        return _TEMPLATE_ISOLINE_STYLES[layer_name]
    signature = _template_signature()
    cached_signature, cached = _read_template_styles_cache()
    if cached_signature == signature and layer_name in cached:
        _TEMPLATE_ISOLINE_STYLES.update(cached)
        return _TEMPLATE_ISOLINE_STYLES[layer_name]
    objects = _template_layer_objects(layer_name)
    if objects is None:
        return None
    renderer, labeling = objects
    styles = (
        _renderer_symbol_colors(renderer),
        _labeling_styles(labeling),
    )
    _TEMPLATE_ISOLINE_STYLES[layer_name] = styles
    if not cached:
        # Кэш собирается целиком: шаблон разбирается один раз, а не по
        # одному слою.
        collected = dict(_TEMPLATE_ISOLINE_STYLES)
        for name in (
            "[TERRAIN] isolines regular",
            "[TERRAIN] isolines regular overview",
            "[TERRAIN] isolines glacier",
            "[TERRAIN] isolines glacier overview",
        ):
            if name in collected:
                continue
            objects = _template_layer_objects(name)
            if objects is None:
                continue
            renderer, labeling = objects
            collected[name] = (
                _renderer_symbol_colors(renderer),
                _labeling_styles(labeling),
            )
        _write_template_styles_cache(collected)
    return styles


def isoline_reset_styles(layer, captured):
    """Цвета для сброса: из шаблона, а если он не подходит — сохранённые."""
    styles = template_isoline_styles(layer.name())
    if styles is not None:
        colors, labels = styles
        if (
            len(colors) == len(_isoline_symbol_colors(layer))
            and len(labels) == len(_isoline_label_styles(layer))
        ):
            return styles
    return captured


def isoline_styles_differ(layer):
    """Текущие цвета изогипс отличаются от шаблона automap.qgz."""
    styles = template_isoline_styles(layer.name())
    if styles is None:
        return False
    return (
        _isoline_symbol_colors(layer) != styles[0]
        or _isoline_label_styles(layer) != styles[1]
    )


def color_swatch_icon(color, width=34, height=14):
    """Значок-образец выбранного цвета для маленькой кнопки."""
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pixmap)
    painter.setRenderHint(_enum(QPainter, "RenderHint", "Antialiasing"), True)
    border = QColor(120, 120, 120)
    painter.setPen(QPen(border, 1))
    painter.setBrush(QColor(color))
    painter.drawRoundedRect(
        QRectF(0.5, 0.5, width - 1, height - 1), 2, 2
    )
    painter.end()
    return QIcon(pixmap)


def isolines_width_doubled(project=None):
    """Включена ли двойная ширина линий изогипс."""
    project = project or QgsProject.instance()
    try:
        value = project.customVariables().get(ISOLINES_WIDTH_VARIABLE)
    except Exception:
        return False
    try:
        return abs(float(value) - 2.0) < 1e-6
    except (TypeError, ValueError):
        return False


def set_isolines_width_doubled(enabled, project=None):
    """Включает или выключает двойную ширину линий изогипс.

    Шаблон проекта умножает ширину линий на переменную
    `@isolines_width_mult`, поэтому достаточно задать её в проекте.
    """
    project = project or QgsProject.instance()
    if enabled:
        QgsExpressionContextUtils.setProjectVariable(
            project, ISOLINES_WIDTH_VARIABLE, "2"
        )
    else:
        QgsExpressionContextUtils.removeProjectVariable(
            project, ISOLINES_WIDTH_VARIABLE
        )


def access_restrictions_visible(project=None):
    """Включён ли пунктир запретов доступа на дорогах.

    Переменной может не быть в старом проекте: шаблон считает
    отсутствующее значение включённым.
    """
    project = project or QgsProject.instance()
    try:
        value = project.customVariables().get(ACCESS_VARIABLE)
    except Exception:
        return True
    return str(value).strip().lower() != "false"


def set_access_restrictions_visible(enabled, project=None):
    """Включает или выключает пунктир запретов доступа на дорогах.

    Шаблон читает переменную `@show_access` в data-defined свойствах
    пунктира, поэтому перерисовки слоёв достаточно.
    """
    project = project or QgsProject.instance()
    QgsExpressionContextUtils.setProjectVariable(
        project, ACCESS_VARIABLE, "true" if enabled else "false"
    )
    for name in ACCESS_LAYERS:
        for layer in project.mapLayersByName(name):
            _repaint_layer(layer)


def surface_integrity_coloring(project=None):
    """Включена ли раскраска дорог по качеству поверхности.

    Шаблон читает `@disable_surface_integrity`: при `true` поверхность
    берёт статический цвет и дорога выглядит как с максимальным
    качеством.  Отсутствие переменной старый проект трактует как
    включённую раскраску — так же, как выражение шаблона.
    """
    project = project or QgsProject.instance()
    try:
        value = project.customVariables().get(SURFACE_INTEGRITY_VARIABLE)
    except Exception:
        return True
    return str(value).strip().lower() != "true"


def set_surface_integrity_coloring(enabled, project=None):
    """Включает или выключает раскраску дорог по качеству поверхности.

    `enabled=False` пишет `disable_surface_integrity=true`: все дороги
    рисуются как с максимальным качеством.  Перерисовываем слои, чьи
    символы и подписи читают переменную.
    """
    project = project or QgsProject.instance()
    QgsExpressionContextUtils.setProjectVariable(
        project, SURFACE_INTEGRITY_VARIABLE,
        "false" if enabled else "true",
    )
    for name in SURFACE_INTEGRITY_LAYERS:
        for layer in project.mapLayersByName(name):
            _repaint_layer(layer)


class ProjectPanel(QWidget):
    """Map settings for a project prepared by QGIS-xtopo."""

    statusMessage = pyqtSignal(str)

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self._syncing = False
        self._tool_syncing = False
        self._root = None
        self._style_layer = None
        self._pan_tool = None
        self._canvas_object = None
        self._canvas_filter_widgets = ()
        self._canvas_scale_bar = None
        self._canvas_scale_bar_canvas = None
        self._measure_dialogs_connected = False
        self._measure_dialog_timer = QTimer(self)
        self._measure_dialog_timer.setSingleShot(True)
        self._measure_dialog_timer.timeout.connect(self._measure_dialog_closed)
        self._layer_boxes = []
        self._rule_checks = []
        self._rule_available = {}
        self._sheets = []
        self._sheet_items = []
        self._active_sheet_index = None
        self._sheet_tool = None
        self._edit_sheet_tool = None
        self._atlas_layer = None
        self._layout_original_layers = None
        self._layout_scale_bar = None
        self._layout_scale_bar_original = None
        self._layout_snapshot = None
        self._scale_bar_geometry = None
        self._export_grid_item = None
        self._export_progress = None
        self._export_preview = None
        # Кэш предпросмотра: готовые кадры и отпечаток состояния, при
        # котором они построены.  Сбрасывается на изменение слоёв и
        # настроек, но не на сам рендер.
        self._preview_images = None
        self._preview_key = None
        self._preview_busy = False
        self._preview_shade = None
        self._opacity_baseline = {}
        self._hillshade_baseline = {}
        self._hillshade_before_basemap = False
        self._slope_before_basemap = (False, False)
        self._isoline_color = None
        self._isoline_baseline = {}
        self._basemap_isoline_forced = False
        self._baseline_project = None
        # Набор слоёв, для которого собраны меню вариантов окраски.
        self._steep_variant_menu_names = None
        self._hillshade_variant_menu_names = None
        self._build_ui()
        self._connect_root()
        self._connect_measure_dialogs()
        self._connect_preview_signals()
        self.destroyed.connect(
            lambda *_args: self._dispose_canvas_items()
        )

    def _dispose_canvas_items(self):
        """Убирает с канвы всё, что плагин добавил поверх проекта."""
        self._hide_preview_shade()
        for item in getattr(self, "_sheet_items", []):
            self._dispose_sheet_item(item)
        self._sheet_items = []
        self._dispose_sheet_tool()
        self._dispose_edit_sheet_tool()
        self._dispose_canvas_scale_bar()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_wrapped_labels()

    def _fit_wrapped_labels(self):
        """Подписи с переносом строк не должны обрезаться по высоте.

        QLabel с wordWrap не сообщает layout'у нужную высоту, если её
        не задать явно: текст переносится, но нижние строки срезаются.
        """
        for label in getattr(self, "_wrapped_labels", []):
            width = label.width()
            if width <= 0:
                width = label.sizeHint().width()
            height = label.heightForWidth(width)
            if height > 0:
                label.setMinimumHeight(height)

    @staticmethod
    def is_xtopo_project(project=None):
        """Похож ли открытый проект на проект, собранный плагином.

        Проверка ходит по диску (файл crop.geojson), поэтому результат
        кэшируется: панель переспрашивает её при каждой смене настроек,
        а на сетевом каталоге это заметная задержка.
        """
        project = project or QgsProject.instance()
        try:
            layers = list(project.mapLayers().values())
        except Exception:
            return False
        key = (
            project.fileName(),
            tuple(sorted(layer.id() for layer in layers)),
        )
        now = time.monotonic()
        cached = _XTOPO_PROJECT_CACHE
        if cached["key"] == key and now - cached["time"] < XTOPO_PROJECT_TTL:
            return cached["value"]
        value = ProjectPanel._project_files_of_plugin(layers, project.fileName())
        cached["key"] = key
        cached["time"] = now
        cached["value"] = value
        return value

    @staticmethod
    def _project_files_of_plugin(layers, file_name):
        """Проверка по файлам проекта (без кэша)."""
        for layer in layers:
            if layer.name() != "BBOX":
                continue
            source = (layer.source() or "").split("|", 1)[0]
            if Path(source).name == "crop.geojson" and Path(source).exists():
                return True
        if file_name:
            crop = Path(file_name).parent / "crop.geojson"
            names = {layer.name() for layer in layers}
            if crop.exists() and names.intersection(LAYER_NAMES):
                return True
        return False

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.toolbar = QToolBar(self)
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.toolbar.setIconSize(QSize(18, 18))
        self.toolbar.setToolButtonStyle(_tool_button_icon_only())
        self.fit_action = QAction(
            QgsApplication.getThemeIcon("mActionZoomFullExtent.svg"),
            "Вписать карту в экран",
            self,
        )
        self.fit_action.setToolTip("Вписать карту в экран")
        self.fit_action.triggered.connect(self.fit_to_screen)
        self.pan_action = QAction(
            QgsApplication.getThemeIcon("mActionPan.svg"),
            "Прокрутка карты",
            self,
        )
        self.pan_action.setToolTip("Прокрутка карты: перетаскивание мышью")
        self.pan_action.setCheckable(True)
        self.pan_action.toggled.connect(self._toggle_pan)
        self.toolbar.addAction(self.pan_action)
        self.toolbar.addAction(self.fit_action)
        # Штатные инструменты QGIS: измерение и определение объектов.
        self.measure_action = QAction(
            QgsApplication.getThemeIcon("mActionMeasure.svg"),
            i18n.tr("Измерить"),
            self,
        )
        self.measure_action.setToolTip(i18n.tr("Измерить: длина, площадь, угол"))
        measure_menu = QMenu(self)
        for object_name, title in (
            ("mActionMeasure", i18n.tr("Расстояние")),
            ("mActionMeasureArea", i18n.tr("Площадь")),
            ("mActionMeasureAngle", i18n.tr("Угол")),
            ("mActionMeasureBearing", i18n.tr("Азимут")),
        ):
            action = QAction(title, measure_menu)
            action.triggered.connect(
                lambda checked=False, name=object_name:
                self._trigger_qgis_action(name)
            )
            measure_menu.addAction(action)
        self.measure_action.setMenu(measure_menu)
        self.toolbar.addAction(self.measure_action)
        measure_button = self.toolbar.widgetForAction(self.measure_action)
        if measure_button is not None:
            measure_button.setPopupMode(_instant_popup())
        self.identify_action = QAction(
            QgsApplication.getThemeIcon("mActionIdentify.svg"),
            i18n.tr("Определить объект"),
            self,
        )
        self.identify_action.setToolTip(
            i18n.tr("Определить объект: показать сведения об объекте под курсором")
        )
        self.identify_action.triggered.connect(
            lambda: self._trigger_qgis_action("mActionIdentify")
        )
        self.toolbar.addAction(self.identify_action)
        layout.addWidget(self.toolbar)

        self.map_language_row = QWidget(self)
        map_language_layout = QHBoxLayout(self.map_language_row)
        map_language_layout.setContentsMargins(0, 0, 0, 0)
        map_language_layout.setSpacing(6)
        self.map_language_label = QLabel("Язык карты", self.map_language_row)
        self.map_language_combo = MapLanguageCombo(self.map_language_row)
        self.map_language_combo.currentIndexChanged.connect(
            self._map_language_changed
        )
        self.transliteration_check = QCheckBox(
            "Транслитерация", self.map_language_row
        )
        self.transliteration_check.setToolTip(
            "Запасное название (когда нет name:xx) приводится к читаемому "
            "виду: незнакомая письменность переводится в латиницу"
        )
        self.transliteration_check.toggled.connect(
            self._transliteration_toggled
        )
        self.units_combo = QComboBox(self.map_language_row)
        self.units_combo.setObjectName("mapUnitsCombo")
        self.units_combo.currentIndexChanged.connect(self._units_changed)
        map_language_layout.addWidget(self.map_language_label)
        map_language_layout.addWidget(self.map_language_combo)
        map_language_layout.addWidget(self.transliteration_check)
        map_language_layout.addWidget(self.units_combo)
        map_language_layout.addStretch(1)
        layout.addWidget(self.map_language_row)

        # Уровень детализации — отдельной строкой: в одной строке с языком
        # и транслитерацией список не помещается в узкой панели.
        self.detail_row = QWidget(self)
        detail_layout = QHBoxLayout(self.detail_row)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(6)
        # Сколько подробностей показывать: тот же уровень, что задан в
        # шаблоне переменной проекта level_of_detail.
        self.detail_label = QLabel("Детализация", self.detail_row)
        self.detail_combo = QComboBox(self.detail_row)
        self.detail_combo.currentIndexChanged.connect(self._detail_changed)
        detail_layout.addWidget(self.detail_label)
        detail_layout.addWidget(self.detail_combo)
        detail_layout.addStretch(1)
        layout.addWidget(self.detail_row)

        # Размер подписей: переменная проекта text_size_mult умножает
        # размер каждой подписи в шаблоне.
        self.text_size_row = QWidget(self)
        text_size_layout = QHBoxLayout(self.text_size_row)
        text_size_layout.setContentsMargins(0, 0, 0, 0)
        text_size_layout.setSpacing(6)
        self.text_size_label = QLabel("Размер текста", self.text_size_row)
        self.text_size_combo = QComboBox(self.text_size_row)
        self.text_size_combo.currentIndexChanged.connect(
            self._text_size_changed
        )
        text_size_layout.addWidget(self.text_size_label)
        text_size_layout.addWidget(self.text_size_combo)
        text_size_layout.addStretch(1)
        layout.addWidget(self.text_size_row)

        # Спутниковая подложка: слой XYZ в самом низу проекта; площадные
        # слои на время её включения показывают только названия.
        self.basemap_row = QWidget(self)
        basemap_layout = QHBoxLayout(self.basemap_row)
        basemap_layout.setContentsMargins(0, 0, 0, 0)
        basemap_layout.setSpacing(6)
        self.basemap_check = QCheckBox(
            "Растровая подложка", self.basemap_row
        )
        self.basemap_check.toggled.connect(self._basemap_toggled)
        self.basemap_combo = QComboBox(self.basemap_row)
        self.basemap_combo.currentIndexChanged.connect(
            self._basemap_source_changed
        )
        self.basemap_invert_check = QCheckBox(
            "Инверсия", self.basemap_row
        )
        self.basemap_invert_check.setToolTip(
            "Инверсия: дороги и тропы светлые, скалы светло-коричневые, "
            "ЛЭП серые, подъёмники серо-белые, чёрные значки получают "
            "белую полупрозрачную обводку и не перекрашиваются; цвет "
            "текста и halo меняются местами. Надписи дорог и площадных "
            "дорог не меняются"
        )
        self.basemap_invert_check.setEnabled(False)
        self.basemap_invert_check.toggled.connect(
            self._basemap_inversion_toggled
        )
        basemap_layout.addWidget(self.basemap_check)
        basemap_layout.addWidget(self.basemap_combo)
        basemap_layout.addWidget(self.basemap_invert_check)
        basemap_layout.addStretch(1)
        layout.addWidget(self.basemap_row)
        self._fill_map_language_combo()
        self._fill_units_combo()
        self._fill_detail_combo()
        self._fill_text_size_combo()
        self._fill_basemap_combo()

        self.access_check = QCheckBox("Запреты доступа", self)
        self.access_check.setToolTip(
            "Показывать запреты и ограничения доступа на дорогах: "
            "частные и закрытые — красным, по пропуску — зелёным; "
            "customers не показывается. У основных дорог — короткий "
            "пунктир, у треков и троп — круги. Линия видна до "
            "масштаба 1:100 000"
        )
        self.access_check.setChecked(True)
        self.access_check.toggled.connect(self._access_toggled)

        self.isolines_check = self._checkbox(
            "Контуры высот (изогипсы)", "isolines"
        )
        self.isolines_check.toggled.connect(
            lambda checked: self._layer_box_toggled(ISOLINES_LAYER, checked)
        )
        self.isolines_color_row = QWidget(self)
        isolines_color_layout = QHBoxLayout(self.isolines_color_row)
        isolines_color_layout.setContentsMargins(0, 0, 8, 0)
        isolines_color_layout.setSpacing(4)
        isolines_color_layout.addWidget(self.isolines_check, 1)
        self.isolines_width_button = QToolButton(self)
        self.isolines_width_button.setText("2×")
        self.isolines_width_button.setCheckable(True)
        self.isolines_width_button.setAutoRaise(True)
        bold = self.isolines_width_button.font()
        bold.setBold(True)
        metrics = QFontMetrics(bold)
        self.isolines_width_button.setFixedSize(
            QSize(max(24, metrics.horizontalAdvance("2×") + 14), 18)
        )
        self.isolines_width_button.setToolTip(
            "Двойная ширина линий изогипс"
        )
        self.isolines_width_button.toggled.connect(
            self._isoline_width_toggled
        )
        self.isolines_color_button = QToolButton(self)
        self.isolines_color_button.setAutoRaise(True)
        self.isolines_color_button.setFixedSize(QSize(38, 18))
        self.isolines_color_button.setIconSize(QSize(34, 14))
        self.isolines_color_button.setToolTip(
            "Цвет изогипс: выбрать произвольный цвет"
        )
        self.isolines_color_button.clicked.connect(self._pick_isoline_color)
        self.isolines_color_reset = QToolButton(self)
        self.isolines_color_reset.setIcon(
            QgsApplication.getThemeIcon("mActionReload.svg")
        )
        self.isolines_color_reset.setAutoRaise(True)
        self.isolines_color_reset.setFixedSize(QSize(18, 18))
        self.isolines_color_reset.setIconSize(QSize(14, 14))
        self.isolines_color_reset.setToolTip(
            "Сбросить цвет изогипс до исходного"
        )
        self.isolines_color_reset.setEnabled(False)
        self.isolines_color_reset.clicked.connect(self._reset_isoline_color)
        isolines_color_layout.addWidget(self.isolines_width_button)
        isolines_color_layout.addWidget(self.isolines_color_button)
        isolines_color_layout.addWidget(self.isolines_color_reset)
        layout.addWidget(self.isolines_color_row)
        self.isolines_density_row = QWidget(self)
        isolines_density_layout = QHBoxLayout(self.isolines_density_row)
        isolines_density_layout.setContentsMargins(20, 0, 8, 0)
        isolines_density_layout.setSpacing(6)
        self.isolines_density_label = QLabel(
            "Плотность:", self.isolines_density_row
        )
        self.isolines_density_combo = QComboBox(
            self.isolines_density_row
        )
        self.isolines_density_combo.setToolTip(
            i18n.tr(
                "Плотность изолиний: как долго подробные горизонтали "
                "остаются на карте при уменьшении масштаба. На равнинах "
                "выбирается автоматически по крутизне склонов; выбор "
                "можно изменить"
            )
        )
        self.isolines_density_combo.currentIndexChanged.connect(
            self._isoline_density_changed
        )
        isolines_density_layout.addWidget(self.isolines_density_label)
        isolines_density_layout.addWidget(self.isolines_density_combo)
        isolines_density_layout.addStretch(1)
        layout.addWidget(self.isolines_density_row)
        self._fill_isoline_density_combo()
        self.rules_title = QLabel("Кратность:", self)
        self.rules_title.setStyleSheet("padding-left: 20px;")
        self.rules_title.setVisible(False)
        layout.addWidget(self.rules_title)
        self.rules_container = QWidget(self)
        self.rules_layout = QGridLayout(self.rules_container)
        self.rules_layout.setContentsMargins(20, 0, 0, 0)
        self.rules_layout.setHorizontalSpacing(6)
        self.rules_layout.setVerticalSpacing(2)
        layout.addWidget(self.rules_container)

        self.steep_check = self._checkbox(
            "Раскр. уклонов", "steep"
        )
        self.steep_check.toggled.connect(self._steep_toggled)
        # Выбор варианта — кнопка с меню: в узкой панели выпадающий
        # список обрезал названия, а в меню помещаются все варианты.
        # В свёрнутом виде показывается первая буква выбранного варианта.
        self.steep_variant_button = QToolButton(self)
        self.steep_variant_button.setToolTip(
            "Вариант окраски уклонов: для гор, предгорий, равнин или "
            "лавинной опасности. Одновременно показывается только один "
            "вариант."
        )
        self.steep_variant_button.setPopupMode(_instant_popup())
        self.steep_variant_button.setToolButtonStyle(
            Qt.ToolButtonTextBesideIcon
        )
        self.steep_variant_button.setAutoRaise(True)
        # Системный индикатор меню у QToolButton нарисован мелким
        # треугольником и в узкой панели его почти не видно. Рисуем
        # стрелку сами: крупным глифом в тексте, а штатный индикатор
        # убираем, чтобы стрелка была одна.
        self.steep_variant_button.setStyleSheet(
            "QToolButton::menu-indicator { image: none; width: 0px; }"
        )
        self.steep_variant_button.setFixedHeight(
            self.steep_check.sizeHint().height()
        )
        self.steep_variant_menu = QMenu(self)
        self.steep_variant_button.setMenu(self.steep_variant_menu)
        self._steep_variant_name = None
        self.steep_opacity = self._layer_row(
            self.steep_check, STEEP_LAYER, extra=self.steep_variant_button
        )
        layout.addWidget(self.steep_opacity)

        self.slight_check = self._checkbox(
            "Равнинные участки", "slight"
        )
        self.slight_check.toggled.connect(
            lambda checked: self._layer_box_toggled(SLIGHT_LAYER, checked)
        )
        self.slight_opacity = self._layer_row(self.slight_check, SLIGHT_LAYER)
        layout.addWidget(self.slight_opacity)

        self.hillshade_check = self._checkbox(
            "Затенение", "hillshade1"
        )
        self.hillshade_check.setToolTip("Затенение рельефа")
        self.hillshade_check.toggled.connect(self._hillshade_toggled)
        # Выбор варианта — такая же кнопка с меню, как у крутых склонов.
        self.hillshade_variant_button = QToolButton(self)
        self.hillshade_variant_button.setToolTip(
            "Вариант отмывки рельефа: равнины или горы. "
            "Одновременно показывается только один вариант."
        )
        self.hillshade_variant_button.setPopupMode(_instant_popup())
        self.hillshade_variant_button.setToolButtonStyle(
            Qt.ToolButtonTextBesideIcon
        )
        self.hillshade_variant_button.setAutoRaise(True)
        self.hillshade_variant_button.setStyleSheet(
            "QToolButton::menu-indicator { image: none; width: 0px; }"
        )
        self.hillshade_variant_button.setFixedHeight(
            self.hillshade_check.sizeHint().height()
        )
        self.hillshade_variant_menu = QMenu(self)
        self.hillshade_variant_button.setMenu(self.hillshade_variant_menu)
        self._hillshade_variant_name = None
        self.hillshade_opacity = self._layer_row(
            self.hillshade_check, HILLSHADE_LAYER,
            extra=self.hillshade_variant_button,
        )
        layout.addWidget(self.hillshade_opacity)

        self.mountain_check = self._checkbox(
            "Подписи горных массивов", "labels"
        )
        self.mountain_check.toggled.connect(
            lambda checked: self._layer_box_toggled(MOUNTAIN_LAYER, checked)
        )
        # Строка общая с запретами доступа: отдельная строка выводила
        # минимальную высоту панели за 700 px.
        self.surface_integrity_check = QCheckBox("Поверхность", self)
        self.surface_integrity_check.setToolTip(
            "Красить дороги по качеству поверхности. Выключено — все "
            "дороги рисуются как с максимальным качеством."
        )
        self.surface_integrity_check.toggled.connect(
            self._surface_integrity_toggled
        )
        access_row = QWidget(self)
        access_layout = QHBoxLayout(access_row)
        access_layout.setContentsMargins(0, 0, 0, 0)
        access_layout.setSpacing(8)
        access_layout.addWidget(self.access_check)
        access_layout.addWidget(self.mountain_check)
        access_layout.addWidget(self.surface_integrity_check)
        access_layout.addStretch(1)
        layout.addWidget(access_row)

        self.nature_reserve_check = self._checkbox(
            "Природоохранные зоны", "nature"
        )
        self.nature_reserve_check.toggled.connect(
            lambda checked: self._layer_box_toggled(
                NATURE_RESERVE_LAYER, checked
            )
        )
        self.nature_reserve_labels_check = QCheckBox("Подписи", self)
        self.nature_reserve_labels_check.toggled.connect(
            self._nature_reserve_labels_toggled
        )
        nature_reserve_row = QWidget(self)
        nature_reserve_layout = QHBoxLayout(nature_reserve_row)
        nature_reserve_layout.setContentsMargins(0, 0, 0, 0)
        nature_reserve_layout.setSpacing(8)
        nature_reserve_layout.addWidget(self.nature_reserve_check)
        nature_reserve_layout.addWidget(self.nature_reserve_labels_check)
        nature_reserve_layout.addStretch(1)
        layout.addWidget(nature_reserve_row)
        self._build_atlas_ui(layout)
        layout.addStretch(1)

        self._layer_boxes = [
            (self.steep_check, STEEP_LAYER),
            (self.slight_check, SLIGHT_LAYER),
            (self.hillshade_check, HILLSHADE_LAYER),
            (self.mountain_check, MOUNTAIN_LAYER),
            (self.nature_reserve_check, NATURE_RESERVE_LAYER),
        ]
        self._opacity_widgets = {
            STEEP_LAYER: self.steep_opacity,
            SLIGHT_LAYER: self.slight_opacity,
            HILLSHADE_LAYER: self.hillshade_opacity,
        }

    def _layer_row(self, check_box, layer_name, extra=None):
        """Строка слоя рельефа: галочка, шкала прозрачности, значение, сброс."""
        # Строки держим по 24 px: так панель остаётся в пределах 600 px.
        check_box.setFixedHeight(24)
        row = QWidget(self)
        line = QHBoxLayout(row)
        # Небольшой отступ справа: шкала и кнопка сброса не прилипают к краю.
        line.setContentsMargins(0, 0, 8, 0)
        line.setSpacing(4)
        hillshade = layer_name == HILLSHADE_LAYER
        initial = HILLSHADE_DEFAULT if hillshade else 100
        slider = QSlider(Qt.Horizontal, row)
        slider.setRange(0, 100)
        slider.setValue(initial)
        slider.setFixedWidth(70)
        if hillshade:
            slider.setToolTip(
                "Прозрачность теней рельефа: 50% — исходный вид, "
                "меньше — темнее (0% — тени непрозрачные), больше — светлее."
            )
        else:
            slider.setToolTip(
                i18n.trf(
                    "Прозрачность слоя «{}»",
                    layer_name.replace("[TERRAIN] ", ""),
                )
            )
        value = QLabel(f"{initial}%", row)
        value.setMinimumWidth(34)
        value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        reset = QToolButton(row)
        reset.setIcon(QgsApplication.getThemeIcon("mActionReload.svg"))
        reset.setToolTip("Сбросить прозрачность до исходного значения")
        reset.setAutoRaise(True)
        reset.setFixedSize(QSize(18, 18))
        reset.setIconSize(QSize(14, 14))
        reset.setEnabled(False)
        reset.clicked.connect(
            lambda _checked=False, ln=layer_name: self._reset_opacity(ln)
        )
        line.addWidget(check_box, 1)
        if extra is not None:
            extra.setFixedHeight(24)
            line.addWidget(extra)
        line.addWidget(slider)
        line.addWidget(value)
        line.addWidget(reset)
        slider.valueChanged.connect(
            lambda number: self._opacity_changed(layer_name, number, value)
        )
        row.setProperty("slider", slider)
        row.setProperty("value_label", value)
        row.setProperty("check_box", check_box)
        row.setProperty("reset_button", reset)
        return row

    def _checkbox(self, text, icon_kind):
        box = QCheckBox(text, self)
        icon = terrain_icon(icon_kind, self.palette())
        if not icon.isNull():
            box.setIcon(icon)
            box.setIconSize(QSize(16, 16))
        return box

    def _build_atlas_ui(self, layout):
        self.export_group = QGroupBox("Экспорт", self)
        group_layout = QVBoxLayout(self.export_group)
        group_layout.setContentsMargins(4, 4, 4, 4)
        group_layout.setSpacing(2)

        options = QHBoxLayout()
        options.setSpacing(4)
        options.addWidget(QLabel("Формат:"))
        self.page_format = QComboBox()
        for code in ("A4", "A3", "A5"):
            self.page_format.addItem(code, code)
        options.addWidget(self.page_format)
        options.addSpacing(6)
        options.addWidget(QLabel("Ориентация:"))
        self.page_orientation = QComboBox()
        self.page_orientation.addItem("Альбомная", "landscape")
        self.page_orientation.addItem("Портретная", "portrait")
        options.addWidget(self.page_orientation)
        options.addStretch(1)
        group_layout.addLayout(options)

        quality = QHBoxLayout()
        quality.setSpacing(4)
        quality.addWidget(QLabel("Разрешение, dpi:"))
        self.export_dpi = QComboBox()
        for value in (96, 150, 300):
            self.export_dpi.addItem(str(value), value)
        self.export_dpi.setCurrentIndex(self.export_dpi.findData(300))
        self.export_dpi.setToolTip(
            "Больше dpi — выше качество и нагрузка на память. "
            "При нехватке памяти используйте 150 или 96."
        )
        quality.addWidget(self.export_dpi)
        quality.addSpacing(8)
        self.export_grid = QCheckBox("Координатная сетка", self)
        self.export_grid.setToolTip(
            "Широта и долгота по краям листа: подписи снизу и справа"
        )
        quality.addWidget(self.export_grid)
        quality.addStretch(1)
        group_layout.addLayout(quality)

        self.sheets_group = QGroupBox(
            "Атлас (несколько листов с нумерацией)", self
        )
        sheets_layout = QVBoxLayout(self.sheets_group)
        sheets_layout.setContentsMargins(4, 4, 4, 4)
        sheets_layout.setSpacing(2)

        sheet_buttons = QHBoxLayout()
        sheet_buttons.setSpacing(2)
        self.add_sheet_button = QPushButton(
            QgsApplication.getThemeIcon("mActionAdd.svg"), "Добавить"
        )
        self.add_sheet_button.setCheckable(True)
        self.add_sheet_button.setToolTip(
            "Добавить лист: протянуть рамку на карте"
        )
        self.edit_sheet_button = QPushButton(
            QgsApplication.getThemeIcon("mActionToggleEditing.svg"), "Изменить"
        )
        self.edit_sheet_button.setCheckable(True)
        self.edit_sheet_button.setToolTip(
            "Перетащите рамку листа или потяните за угол либо любую точку "
            "периметра: пропорции листа сохраняются"
        )
        self.remove_sheet_button = QPushButton(
            QgsApplication.getThemeIcon("mActionRemove.svg"), "Удалить"
        )
        self.remove_sheet_button.setToolTip("Удалить последний лист")
        self.clear_sheets_button = QPushButton(
            QgsApplication.getThemeIcon("mActionDeleteSelected.svg"),
            "Очистить",
        )
        self.clear_sheets_button.setToolTip("Удалить все листы")
        for button in (
            self.add_sheet_button, self.edit_sheet_button,
            self.remove_sheet_button, self.clear_sheets_button,
        ):
            button.setIconSize(QSize(16, 16))
            sheet_buttons.addWidget(button)
        bold = self.add_sheet_button.font()
        bold.setBold(True)
        self.add_sheet_button.setFont(bold)
        sheets_layout.addLayout(sheet_buttons)

        self.sheets_label = QLabel("Листов: 0 — будет экспортирован текущий вид")
        self.sheets_label.setWordWrap(True)
        sheets_layout.addWidget(self.sheets_label)
        hint = QLabel(
            "«Добавить» — нарисовать рамку, «Изменить» — двигать её."
        )
        hint.setWordWrap(True)
        sheets_layout.addWidget(hint)
        # Подписи с переносом строк: без пересчёта высоты текст обрезается.
        self._wrapped_labels = [self.sheets_label, hint]
        group_layout.addWidget(self.sheets_group)

        export_buttons = QHBoxLayout()
        self.preview_button = QPushButton(
            QgsApplication.getThemeIcon("mActionZoomIn.svg"), "Предпросмотр"
        )
        self.preview_button.setIconSize(QSize(16, 16))
        self.preview_button.setToolTip(
            "Собрать листы в HD и открыть просмотрщик"
        )
        bold = self.preview_button.font()
        bold.setBold(True)
        self.preview_button.setFont(bold)
        export_buttons.addWidget(self.preview_button)
        self.export_png_button = QPushButton(
            QgsApplication.getThemeIcon("mActionFileSave.svg"), "PNG"
        )
        self.export_pdf_button = QPushButton(
            QgsApplication.getThemeIcon("mActionExport.svg"), "PDF"
        )
        self.print_button = QPushButton(
            QgsApplication.getThemeIcon("mActionFilePrint.svg"), "Печать"
        )
        for button in (
            self.export_png_button, self.export_pdf_button, self.print_button,
        ):
            button.setIconSize(QSize(16, 16))
            export_buttons.addWidget(button)
        group_layout.addLayout(export_buttons)
        layout.addWidget(self.export_group)

        self.page_format.currentIndexChanged.connect(self._atlas_page_changed)
        self.page_orientation.currentIndexChanged.connect(
            self._atlas_page_changed
        )
        self.add_sheet_button.toggled.connect(self._toggle_sheet_tool)
        self.edit_sheet_button.toggled.connect(self._toggle_edit_sheet_tool)
        self.remove_sheet_button.clicked.connect(self._remove_last_sheet)
        self.clear_sheets_button.clicked.connect(self._clear_sheets)
        self.preview_button.clicked.connect(self._show_export_preview)
        self.export_png_button.clicked.connect(
            lambda: self._export("png")
        )
        self.export_pdf_button.clicked.connect(
            lambda: self._export("pdf")
        )
        self.print_button.clicked.connect(lambda: self._print_atlas())
        self._restore_export_settings()
        self.page_format.currentIndexChanged.connect(self._save_export_settings)
        self.page_orientation.currentIndexChanged.connect(
            self._save_export_settings
        )
        self.export_dpi.currentIndexChanged.connect(self._save_export_settings)
        self.export_grid.toggled.connect(self._save_export_settings)
        self._update_sheet_controls()

    def _export_settings(self):
        """Настройки экспорта: общие для всех проектов."""
        from qgis.PyQt.QtCore import QSettings

        from ..core import i18n

        return QSettings(*i18n.SETTINGS_GROUP)

    def _restore_export_settings(self):
        """Вернуть формат листа, ориентацию, разрешение и сетку.

        Без этого после перезапуска экспорт снова шёл в A4, альбомной
        ориентации и 300 dpi, а координатная сетка выключалась.
        """
        settings = self._export_settings()
        format_index = self.page_format.findData(
            settings.value("export/page_format", "A4")
        )
        if format_index >= 0:
            self.page_format.setCurrentIndex(format_index)
        orientation_index = self.page_orientation.findData(
            settings.value("export/orientation", "landscape")
        )
        if orientation_index >= 0:
            self.page_orientation.setCurrentIndex(orientation_index)
        try:
            dpi = int(settings.value("export/dpi", 300))
        except (TypeError, ValueError):
            dpi = 300
        dpi_index = self.export_dpi.findData(dpi)
        if dpi_index >= 0:
            self.export_dpi.setCurrentIndex(dpi_index)
        self.export_grid.setChecked(
            str(settings.value("export/grid", "false")).lower() == "true"
        )

    def _save_export_settings(self, *_args):
        """Запомнить параметры экспорта."""
        settings = self._export_settings()
        settings.setValue("export/page_format", self.page_format.currentData())
        settings.setValue(
            "export/orientation", self.page_orientation.currentData()
        )
        settings.setValue("export/dpi", self.export_dpi.currentData())
        settings.setValue(
            "export/grid", str(self.export_grid.isChecked()).lower()
        )

    def _update_sheet_controls(self):
        count = len(self._sheets)
        if count:
            text = f"Листов: {count}"
            if self._active_sheet_index is not None:
                text += f" · выбран {self._active_sheet_index + 1}"
        else:
            text = i18n.tr("Листов: 0 — будет экспортирован текущий вид")
        self.sheets_label.setText(i18n.tr(text))
        self._fit_wrapped_labels()
        if count:
            self.page_orientation.setToolTip(i18n.tr(
                "Ориентация первого листа задаёт ориентацию всего "
                "экспорта; здесь выбирается ориентация новых листов"
            ))
        else:
            self.page_orientation.setToolTip(
                i18n.tr("Ориентация листа и экспорта")
            )
        self.edit_sheet_button.setEnabled(count > 0)
        self.remove_sheet_button.setEnabled(count > 0)
        self.remove_sheet_button.setToolTip(
            i18n.tr(
                "Удалить выбранный лист"
                if self._active_sheet_index is not None
                else "Удалить последний лист"
            )
        )
        self.clear_sheets_button.setEnabled(count > 0)
        if not count and self.edit_sheet_button.isChecked():
            self.edit_sheet_button.setChecked(False)

    def _oriented_page_size_mm(self, orientation):
        """Размер текущего формата в заданной ориентации."""
        width, height = PAGE_FORMATS.get(
            self.page_format.currentData(), PAGE_FORMATS["A4"]
        )
        if orientation == "landscape":
            return max(width, height), min(width, height)
        return min(width, height), max(width, height)

    def _page_size_mm(self):
        """Страница для рисования новых листов и экспорта без листов."""
        return self._oriented_page_size_mm(
            self.page_orientation.currentData() or "landscape"
        )

    @staticmethod
    def _rectangle_orientation(rectangle):
        return (
            "landscape"
            if rectangle.width() >= rectangle.height()
            else "portrait"
        )

    def _sheet_orientation(self, index):
        return self._rectangle_orientation(self._sheets[index][0])

    def _project_orientation(self):
        """Ориентация экспорта: её задаёт первый лист атласа.

        Смена комбобокса не переворачивает уже нарисованный атлас: новый
        выбор относится только к новым листам.  Если первый лист удалён,
        ориентация переходит к следующему первому листу; без листов она
        берётся из комбобокса.
        """
        if self._sheets:
            return self._sheet_orientation(0)
        return self.page_orientation.currentData() or "landscape"

    def _project_page_size_mm(self):
        return self._oriented_page_size_mm(self._project_orientation())

    def _sheet_rotation(self, index):
        """0 для листа ориентации проекта, 90 для повёрнутого."""
        if index < 0 or index >= len(self._sheets):
            return 0
        if self._sheet_orientation(index) == self._project_orientation():
            return 0
        return 90

    def _page_aspect(self):
        width, height = self._page_size_mm()
        return width / height

    def _atlas_page_changed(self, _index=None):
        if self._sheet_tool is not None:
            self._sheet_tool.set_aspect(self._page_aspect())
            self._sheet_tool.set_page_width_mm(self._page_size_mm()[0])
        if self._edit_sheet_tool is not None:
            self._edit_sheet_tool.set_aspect(self._page_aspect())
        if self._sheets:
            # Новый формат и ориентация касаются только новых листов:
            # уже нарисованные рамки не поворачиваем и не масштабируем.
            # Подписи пересобираются: у них меняется масштаб страницы.
            self._rebuild_sheet_items()
        self._remove_atlas_layer()

    def _canvas(self):
        if self.iface is None:
            return None
        canvas = getattr(self.iface, "mapCanvas", None)
        if callable(canvas):
            return canvas()
        return canvas

    def _freeze_canvas(self):
        canvas = self._canvas()
        if canvas is not None and hasattr(canvas, "freeze"):
            try:
                canvas.freeze(True)
            except Exception:
                pass
            if hasattr(canvas, "stopRendering"):
                try:
                    canvas.stopRendering()
                except Exception:
                    pass
        return canvas

    def _unfreeze_canvas(self, canvas):
        if canvas is not None and hasattr(canvas, "freeze"):
            try:
                canvas.freeze(False)
            except Exception:
                pass

    def _toggle_sheet_tool(self, active):
        if self._tool_syncing:
            return
        canvas = self._canvas()
        if active:
            if canvas is None:
                self.add_sheet_button.setChecked(False)
                return
            if self._sheet_tool is None:
                self._sheet_tool = SheetMapTool(
                    canvas, self._page_aspect(), self._page_size_mm()[0]
                )
                self._sheet_tool.sheetDrawn.connect(self._sheet_drawn)
            self._sheet_tool.set_aspect(self._page_aspect())
            self._sheet_tool.set_number(len(self._sheets) + 1)
            canvas.setMapTool(self._sheet_tool)
        elif self._sheet_tool is not None and canvas is not None:
            canvas.unsetMapTool(self._sheet_tool)
            self._sheet_tool._clear_preview()
            self._activate_pan()

    def _toggle_edit_sheet_tool(self, active):
        if self._tool_syncing:
            return
        canvas = self._canvas()
        if active:
            if canvas is None or not self._sheets:
                self.edit_sheet_button.setChecked(False)
                return
            if self._edit_sheet_tool is None:
                self._edit_sheet_tool = SheetEditMapTool(
                    canvas, self._sheets, self._page_aspect()
                )
                self._edit_sheet_tool.sheetEdited.connect(self._sheet_edited)
                self._edit_sheet_tool.sheetActivated.connect(
                    self._sheet_activated
                )
                self._edit_sheet_tool.sheetPreview.connect(
                    self._sheet_preview
                )
                self._edit_sheet_tool.sheetRemoveRequested.connect(
                    self._remove_sheet
                )
            self._edit_sheet_tool.set_aspect(self._page_aspect())
            self._edit_sheet_tool.set_active_index(
                self._active_sheet_index
            )
            canvas.setMapTool(self._edit_sheet_tool)
        else:
            if self._edit_sheet_tool is not None and canvas is not None:
                canvas.unsetMapTool(self._edit_sheet_tool)
                self._edit_sheet_tool._clear_operation()
            self._set_active_sheet(None)
            self._activate_pan()

    def _sheet_activated(self, index):
        self._set_active_sheet(index)

    def _sheet_preview(self, index, rectangle):
        """Двигает подписи размеров вместе с рамкой при перетаскивании."""
        if index < 0 or index >= len(self._sheet_items):
            return
        _old, crs = self._sheets[index]
        self._sheet_items[index][2].set_rectangle(rectangle, crs)

    def _set_active_sheet(self, index):
        if index is not None and (index < 0 or index >= len(self._sheets)):
            return
        self._active_sheet_index = index
        if self._edit_sheet_tool is not None:
            self._edit_sheet_tool.set_active_index(index)
        self._update_sheet_colors()
        self._update_sheet_controls()

    def _sheet_band_colors(self, index):
        if index == self._active_sheet_index:
            return QColor(220, 140, 20), QColor(220, 140, 20, 45)
        return QColor(0, 120, 215), QColor(0, 120, 215, 30)

    def _update_sheet_colors(self):
        for index, (band, _marker, labels) in enumerate(self._sheet_items):
            color, fill = self._sheet_band_colors(index)
            band.setColor(color)
            band.setFillColor(fill)
            band.update()
            labels.set_color(color)

    def _sheet_edited(self, index, rectangle):
        if index < 0 or index >= len(self._sheets):
            return
        self._active_sheet_index = index
        _old_rectangle, crs = self._sheets[index]
        self._sheets[index] = (QgsRectangle(rectangle), crs)
        self._rebuild_sheet_items()
        self._remove_atlas_layer()

    def _sheet_drawn(self, rectangle):
        crs = QgsCoordinateReferenceSystem(
            self._canvas().mapSettings().destinationCrs()
        )
        self._sheets.append((QgsRectangle(rectangle), crs))
        number = len(self._sheets)
        self._insert_sheet_items(QgsRectangle(rectangle), crs, number)
        if self._sheet_tool is not None:
            self._sheet_tool.set_number(number + 1)
        self._update_sheet_controls()
        self._remove_atlas_layer()
        self.statusMessage.emit(f"Лист {number} добавлен")

    def _insert_sheet_items(self, rectangle, crs, number):
        canvas = self._canvas()
        if canvas is None:
            return
        band = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        color, fill = self._sheet_band_colors(number - 1)
        band.setColor(color)
        band.setFillColor(fill)
        band.setWidth(2)
        band.setToGeometry(QgsGeometry.fromRect(rectangle), crs)
        band.show()
        marker = SheetMarker(canvas, number)
        marker.set_map_point(rectangle.center())
        marker.show()
        # Размеры страницы вдоль границ прямоугольника.  Ширина берётся
        # по ориентации самого листа: у листа бывает своя ориентация,
        # если её сменили после рисования.
        page_width = self._oriented_page_size_mm(
            self._rectangle_orientation(rectangle)
        )[0]
        labels = SheetSizeLabels(canvas, page_width_mm=page_width)
        labels.set_color(color)
        labels.set_rectangle(rectangle, crs)
        labels.show()
        self._sheet_items.append((band, marker, labels))

    def _dispose_sheet_item(self, item):
        band, marker, labels = item
        try:
            band.reset(QgsWkbTypes.PolygonGeometry)
            band.hide()
        except Exception:
            pass
        for graphics_item in (marker, labels, band):
            try:
                graphics_item.hide()
            except Exception:
                pass
            try:
                scene = graphics_item.scene()
                if scene is not None:
                    scene.removeItem(graphics_item)
            except Exception:
                pass

    def _dispose_sheet_tool(self):
        if self._sheet_tool is None:
            return
        try:
            self._sheet_tool.dispose()
        except Exception:
            pass
        self._sheet_tool = None

    def _dispose_edit_sheet_tool(self):
        if self._edit_sheet_tool is None:
            return
        try:
            self._edit_sheet_tool.dispose()
        except Exception:
            pass
        self._edit_sheet_tool = None

    def _rebuild_sheet_items(self):
        for item in self._sheet_items:
            self._dispose_sheet_item(item)
        self._sheet_items = []
        for number, (rectangle, crs) in enumerate(self._sheets, 1):
            self._insert_sheet_items(rectangle, crs, number)
        if self._sheet_tool is not None:
            self._sheet_tool.set_number(len(self._sheets) + 1)
        if self._edit_sheet_tool is not None:
            self._edit_sheet_tool.set_active_index(self._active_sheet_index)
            self._edit_sheet_tool.handles.update()
        self._update_sheet_controls()

    def _remove_last_sheet(self):
        """Удаляет выбранный лист, а без выбора — последний."""
        if not self._sheets:
            return
        index = (
            self._active_sheet_index
            if self._active_sheet_index is not None
            else len(self._sheets) - 1
        )
        self._remove_sheet(index)

    def _remove_sheet(self, index):
        if index < 0 or index >= len(self._sheets):
            return
        self._sheets.pop(index)
        if self._active_sheet_index is not None:
            # Выделение переходит на лист, вставший на место удалённого,
            # а у последнего — на предыдущий.
            self._active_sheet_index = (
                min(index, len(self._sheets) - 1) if self._sheets else None
            )
        self._rebuild_sheet_items()
        self._remove_atlas_layer()
        self.statusMessage.emit(f"Лист {index + 1} удалён")

    def clear_atlas(self, notify=True):
        """Убирает листы атласа и созданный для них слой.

        ``notify`` выключает сообщение о очистке: при новой подготовке
        журнал начинается заново, и строка об очистке в нём лишняя.
        """
        if (
            self._sheets
            or self._sheet_items
            or self._atlas_layer is not None
            or self.add_sheet_button.isChecked()
            or self.edit_sheet_button.isChecked()
        ):
            self._clear_sheets(notify=notify)

    def reset_atlas_state(self):
        """Сбросить состояние атласа, не трогая очищаемый проект.

        Вызывается при закрытии проекта: слои и макеты всё равно удаляются
        вместе с проектом, а обращение к нему из сигнала «cleared» приводит
        к падению QGIS.
        """
        self.add_sheet_button.setChecked(False)
        self.edit_sheet_button.setChecked(False)
        self._hide_preview_shade()
        if self._export_preview is not None:
            self._export_preview.close()
            self._export_preview = None
        self._preview_images = None
        self._preview_key = None
        self._sheets = []
        for item in self._sheet_items:
            self._dispose_sheet_item(item)
        self._sheet_items = []
        self._active_sheet_index = None
        self._atlas_layer = None
        self._layout_original_layers = None
        self._layout_scale_bar = None
        self._layout_scale_bar_original = None
        self._layout_snapshot = None
        self._export_grid_item = None
        self._dispose_sheet_tool()
        self._dispose_edit_sheet_tool()
        self._update_sheet_controls()

    def _clear_sheets(self, notify=True):
        if self.add_sheet_button.isChecked():
            self.add_sheet_button.setChecked(False)
        if self.edit_sheet_button.isChecked():
            self.edit_sheet_button.setChecked(False)
        self._sheets = []
        self._active_sheet_index = None
        self._preview_images = None
        self._preview_key = None
        self._rebuild_sheet_items()
        self._remove_atlas_layer()
        self._dispose_sheet_tool()
        self._dispose_edit_sheet_tool()
        self._activate_pan()
        if notify:
            self.statusMessage.emit("Листы атласа очищены")

    def _remove_atlas_layer(self):
        layout = QgsProject.instance().layoutManager().layoutByName("Detailed")
        if layout is not None:
            try:
                # Пока карта управляется атласом, она держит ссылку на слой
                # покрытия: слой нельзя удалять, не отключив эту связь.
                for item in layout.items():
                    if isinstance(item, QgsLayoutItemMap) and item.atlasDriven():
                        item.setAtlasDriven(False)
                layout.atlas().setEnabled(False)
                layout.atlas().setCoverageLayer(None)
            except Exception:
                pass
        if self._atlas_layer is not None:
            try:
                QgsProject.instance().removeMapLayer(self._atlas_layer.id())
            except Exception:
                pass
            self._atlas_layer = None

    def _visible_layers_in_order(self):
        """Visible layers in legend order (topmost first), as QgsMapSettings expects."""
        project = QgsProject.instance()
        try:
            return list(project.mapThemeCollection().masterVisibleLayers())
        except Exception:
            root = project.layerTreeRoot()
            if root is None:
                return list(project.mapLayers().values())
            return [
                node.layer()
                for node in root.findLayers()
                if node.layer() is not None
            ]

    def _layers_for_extent(self, map_crs, extent):
        project = QgsProject.instance()
        layers = []
        for layer in self._visible_layers_in_order():
            if layer is None or not layer.isValid():
                continue
            try:
                if layer.crs() != map_crs:
                    transform = QgsCoordinateTransform(
                        map_crs, layer.crs(), project
                    )
                    layer_extent = transform.transformBoundingBox(extent)
                else:
                    layer_extent = extent
                if not layer.extent().intersects(layer_extent):
                    continue
                if isinstance(layer, QgsVectorLayer):
                    request = QgsFeatureRequest()
                    request.setFilterRect(layer_extent)
                    request.setLimit(1)
                    if next(layer.getFeatures(request), None) is None:
                        continue
            except Exception:
                pass
            layers.append(layer)
        return layers

    def _configure_map_layers(self, map_item, extent):
        if self._layout_original_layers is None:
            self._layout_original_layers = (
                map_item, list(map_item.layers())
            )
        filtered = self._layers_for_extent(map_item.crs(), extent)
        map_item.setLayers(filtered)

    def _restore_map_layers(self):
        self._restore_export_grid()
        self._restore_layout_scale_bar()
        self._restore_layout_state()
        if self._layout_original_layers is None:
            return
        map_item, layers = self._layout_original_layers
        self._layout_original_layers = None
        try:
            map_item.setLayers(layers)
        except Exception:
            pass
        self._sync_from_project()

    def _configure_export_grid(self, map_item):
        """Добавляет координатную сетку, если отмечена галочка экспорта."""
        self._restore_export_grid()
        if not self.export_grid.isChecked():
            return
        layout = map_item.layout()
        if layout is None:
            return
        item = LayoutCoordinateGridItem(layout, map_item)
        position = map_item.pagePositionWithUnits()
        item.attemptMove(
            QgsLayoutPoint(position.x(), position.y(), position.units())
        )
        item.attemptResize(map_item.sizeWithUnits())
        item.setZValue(map_item.zValue() + 0.5)
        layout.addLayoutItem(item)
        self._export_grid_item = (layout, item)

    def _restore_export_grid(self):
        state = self._export_grid_item
        if state is None:
            return
        self._export_grid_item = None
        layout, item = state
        try:
            layout.removeLayoutItem(item)
        except Exception:
            pass

    def _replace_layout_scale_bar(self, layout, map_item, page_height):
        """Удаляет штатную шкалу макета и ставит гибкую шкалу окна охвата."""
        self._restore_layout_scale_bar()
        original = next(
            (
                item for item in layout.items()
                if isinstance(item, QgsLayoutItemScaleBar)
            ),
            None,
        )
        if original is not None:
            # Позиция штатной шкалы относится к исходной странице
            # макета, а не к той, которую сейчас ставит плагин.  Иначе
            # после смены ориентации шкала уезжает от нижнего края.
            base_height = page_height
            if self._layout_snapshot is not None:
                try:
                    base_height = self._layout_snapshot[
                        "page_size"
                    ].height()
                except (KeyError, AttributeError):
                    pass
            self._scale_bar_geometry = (
                original.referencePoint(),
                original.zValue(),
                original.positionWithUnits(),
                original.sizeWithUnits(),
                base_height,
            )
            self._layout_scale_bar_original = (layout, original)
            layout.removeLayoutItem(original)
        geometry = self._scale_bar_geometry
        if geometry is None:
            self._scale_bar_geometry = (
                _enum(QgsLayoutItem, "ReferencePoint", "MiddleLeft"),
                DEFAULT_Z_VALUE,
                QgsLayoutPoint(
                    DEFAULT_X_MM,
                    max(0.0, page_height - DEFAULT_BOTTOM_MM),
                    QgsUnitTypes.LayoutMillimeters,
                ),
                QgsLayoutSize(
                    DEFAULT_WIDTH_MM,
                    DEFAULT_HEIGHT_MM,
                    QgsUnitTypes.LayoutMillimeters,
                ),
                page_height,
            )
            geometry = self._scale_bar_geometry
        reference, z_value, position, size, base_height = geometry
        if abs(page_height - base_height) > 1e-6:
            position = QgsLayoutPoint(
                position.x(),
                position.y() + page_height - base_height,
                position.units(),
            )
        bar = LayoutScaleBarItem(layout, map_item)
        bar.setReferencePoint(reference)
        bar.setZValue(z_value)
        bar.attemptMove(position)
        bar.attemptResize(size)
        layout.addLayoutItem(bar)
        self._layout_scale_bar = (layout, bar)

    def _restore_layout_scale_bar(self):
        state = self._layout_scale_bar
        if state is not None:
            self._layout_scale_bar = None
            layout, bar = state
            try:
                layout.removeLayoutItem(bar)
            except Exception:
                pass
        original = self._layout_scale_bar_original
        if original is not None:
            self._layout_scale_bar_original = None
            layout, bar = original
            try:
                layout.addLayoutItem(bar)
            except Exception:
                pass

    def _create_atlas_layer(self, map_crs, preview=False):
        self._remove_atlas_layer()
        crs_id = map_crs.authid() or "EPSG:3857"
        layer = QgsVectorLayer(
            f"Polygon?crs={crs_id}&field=sheet:integer"
            "&field=rotation:integer",
            "Xtopo atlas sheets",
            "memory",
        )
        provider = layer.dataProvider()
        sheet_index = layer.fields().indexOf("sheet")
        rotation_index = layer.fields().indexOf("rotation")
        for number, (rectangle, crs) in enumerate(self._sheets, 1):
            if crs != map_crs:
                transform = QgsCoordinateTransform(
                    crs, map_crs, QgsProject.instance()
                )
                rectangle = transform.transformBoundingBox(rectangle)
            feature = QgsFeature(layer.fields())
            feature.setAttribute(sheet_index, number)
            feature.setAttribute(
                rotation_index,
                0 if preview else self._sheet_rotation(number - 1),
            )
            feature.setGeometry(QgsGeometry.fromRect(rectangle))
            provider.addFeature(feature)
        layer.updateExtents()
        QgsProject.instance().addMapLayer(layer, False)
        self._atlas_layer = layer
        return layer

    def _fit_copyright_label(self, layout=None):
        """Подгоняет прямоугольник подписи атрибуции под её текст.

        В шаблоне рамка подписи широкая (210 мм), чтобы длинная строка
        атрибуции не переносилась. Видимая заливка должна быть лишь чуть
        шире текста, поэтому перед показом и экспортом элемент сжимается
        по текущему тексту.
        """
        if layout is None:
            layout = QgsProject.instance().layoutManager().layoutByName(
                "Detailed"
            )
        if layout is None:
            return None
        item = next(
            (
                item for item in layout.items()
                if isinstance(item, QgsLayoutItemLabel)
                and "OpenStreetMap" in item.text()
            ),
            None,
        )
        if item is not None:
            text = item.text()
            old = "QGIS v[%@qgis_short_version%]"
            if old in text:
                item.setText(
                    text.replace(old, f"QGIS-xtopo v{plugin_version()}")
                )
            item.adjustSizeToText()
        return item

    def _snapshot_layout(self, layout):
        """Запоминает макет до экспорта: предпросмотр и печать его меняют."""
        if self._layout_snapshot is not None:
            return
        page = layout.pageCollection().page(0)
        map_item = next(
            (item for item in layout.items() if isinstance(item, QgsLayoutItemMap)),
            None,
        )
        if map_item is None:
            return
        atlas = layout.atlas()
        labels = []
        for item in layout.items():
            if not isinstance(item, QgsLayoutItemLabel):
                continue
            labels.append({
                "item": item,
                "text": item.text(),
                "reference": item.referencePoint(),
                "position": item.positionWithUnits(),
                "size": item.sizeWithUnits(),
                "halign": item.hAlign(),
            })
        self._layout_snapshot = {
            "page": page,
            "page_size": page.pageSize(),
            "map": map_item,
            "map_crs": map_item.crs(),
            "map_position": map_item.positionWithUnits(),
            "map_size": map_item.sizeWithUnits(),
            "map_extent": QgsRectangle(map_item.extent()),
            "map_rotation": map_item.mapRotation(),
            "map_rotation_property": QgsProperty(
                map_item.dataDefinedProperties().property(
                    QgsLayoutObject.DataDefinedProperty.MapRotation
                )
            ),
            "map_atlas_driven": map_item.atlasDriven(),
            "map_atlas_scaling": map_item.atlasScalingMode(),
            "map_atlas_margin": map_item.atlasMargin(),
            "labels": labels,
            "atlas": atlas,
            "atlas_enabled": atlas.enabled(),
            "atlas_coverage": atlas.coverageLayer(),
            "atlas_filename": atlas.filenameExpression(),
            "atlas_hide": atlas.hideCoverage(),
            "atlas_sort": atlas.sortExpression(),
            "atlas_sort_ascending": atlas.sortAscending(),
            "atlas_sort_features": atlas.sortFeatures(),
        }

    def _restore_layout_state(self):
        """Возвращает страницу, карту, подписи и атлас к состоянию до экспорта."""
        snapshot = self._layout_snapshot
        if snapshot is None:
            return
        self._layout_snapshot = None
        try:
            snapshot["page"].setPageSize(snapshot["page_size"])
        except Exception:
            pass
        try:
            map_item = snapshot["map"]
            crs = snapshot["map_crs"]
            if crs is not None and crs.isValid():
                map_item.setCrs(crs)
            map_item.attemptMove(snapshot["map_position"])
            map_item.attemptResize(snapshot["map_size"])
            extent = snapshot["map_extent"]
            if extent is not None and not extent.isEmpty():
                map_item.zoomToExtent(extent)
            map_item.setMapRotation(snapshot["map_rotation"])
            map_item.dataDefinedProperties().setProperty(
                QgsLayoutObject.DataDefinedProperty.MapRotation,
                QgsProperty(snapshot["map_rotation_property"]),
            )
            map_item.setAtlasDriven(snapshot["map_atlas_driven"])
            map_item.setAtlasScalingMode(snapshot["map_atlas_scaling"])
            map_item.setAtlasMargin(snapshot["map_atlas_margin"])
        except Exception:
            pass
        for label in snapshot["labels"]:
            try:
                item = label["item"]
                item.setText(label["text"])
                item.setReferencePoint(label["reference"])
                item.setHAlign(label["halign"])
                # Сначала размер, затем положение: у подписи с опорной
                # точкой LowerRight размер сдвигает саму рамку.
                item.attemptResize(label["size"])
                item.attemptMove(label["position"])
            except Exception:
                pass
        try:
            atlas = snapshot["atlas"]
            atlas.setEnabled(snapshot["atlas_enabled"])
            atlas.setCoverageLayer(snapshot["atlas_coverage"])
            atlas.setFilenameExpression(snapshot["atlas_filename"])
            atlas.setHideCoverage(snapshot["atlas_hide"])
            atlas.setSortExpression(snapshot["atlas_sort"])
            atlas.setSortAscending(snapshot["atlas_sort_ascending"])
            atlas.setSortFeatures(snapshot["atlas_sort_features"])
        except Exception:
            pass

    def _configure_layout(self, filename_prefix=None, preview=False):
        layout = QgsProject.instance().layoutManager().layoutByName("Detailed")
        if layout is None:
            raise RuntimeError("В проекте нет макета печати «Detailed»")
        if self._sheets:
            width, height = self._project_page_size_mm()
        else:
            width, height = self._page_size_mm()
        units = _enum(QgsUnitTypes, "LayoutUnit", "LayoutMillimeters")
        page = layout.pageCollection().page(0)
        map_item = next(
            (item for item in layout.items() if isinstance(item, QgsLayoutItemMap)),
            None,
        )
        if map_item is None:
            raise RuntimeError("В макете «Detailed» нет карты")
        self._snapshot_layout(layout)
        page.setPageSize(QgsLayoutSize(width, height, units))
        project_crs = QgsProject.instance().crs()
        if project_crs.isValid():
            map_item.setCrs(project_crs)
        map_item.attemptMove(QgsLayoutPoint(0, 0, units))
        map_item.attemptResize(QgsLayoutSize(width, height, units))
        if self._sheets:
            if preview:
                # В предпросмотре каждый лист показывается севером
                # вверх; страницу под его ориентацию переключает
                # _render_preview_images.
                map_item.dataDefinedProperties().setProperty(
                    QgsLayoutObject.DataDefinedProperty.MapRotation,
                    QgsProperty(),
                )
                map_item.setMapRotation(0)
            else:
                # Страница остаётся в ориентации проекта, а карта
                # чужого листа поворачивается на 90°: тогда атлас
                # точно вписывает размеченный прямоугольник.
                map_item.dataDefinedProperties().setProperty(
                    QgsLayoutObject.DataDefinedProperty.MapRotation,
                    QgsProperty.fromExpression(
                        "attribute(@atlas_feature, 'rotation')"
                    ),
                )
        number_item = next(
            (
                item for item in layout.items()
                if isinstance(item, QgsLayoutItemLabel)
                and "@atlas_featurenumber" in item.text()
            ),
            None,
        )
        if number_item is not None:
            # В старых проектах подпись ещё печатает номер единственного
            # листа; заменяем выражение и при экспорте.
            number_item.setText(
                "[% if(@atlas_totalfeatures>1,@atlas_featurenumber,'') %]"
            )
            # В макете номер листа стоит в левом верхнем углу, но подпись
            # центрирована в своей рамке: слева от цифры пустого места
            # больше, чем сверху. Прижимаем текст влево и добавляем к
            # половине вертикального запаса тот же подъём цифры над
            # строкой, что даёт верхний зазор.
            number_item.setReferencePoint(
                _enum(QgsLayoutItem, "ReferencePoint", "UpperLeft")
            )
            line_height = number_item.sizeForText().height()
            metrics = QFontMetricsF(number_item.textFormat().font())
            correction = 0.0
            if metrics.height() > 0 and line_height > 0:
                tight = metrics.tightBoundingRect("1")
                correction = line_height * (
                    metrics.ascent() + tight.top() - tight.left()
                ) / metrics.height()
            gap = max(
                0.0,
                (number_item.sizeWithUnits().height() - line_height) / 2.0,
            )
            number_item.setHAlign(
                _enum(Qt, "AlignmentFlag", "AlignLeft")
            )
            number_item.attemptMove(
                QgsLayoutPoint(gap + max(0.0, correction), 0.0, units)
            )
        copyright_item = self._fit_copyright_label(layout)
        if copyright_item is not None:
            # В макете копирайт прижат к правому нижнему углу страницы:
            # опорная точка элемента — его правый нижний угол.
            copyright_item.setReferencePoint(
                _enum(QgsLayoutItem, "ReferencePoint", "LowerRight")
            )
            copyright_item.attemptMove(
                QgsLayoutPoint(width, height, units)
            )
        atlas = layout.atlas()
        if self._sheets:
            union = QgsRectangle()
            for rectangle, crs in self._sheets:
                if crs != map_item.crs():
                    transform = QgsCoordinateTransform(
                        crs, map_item.crs(), QgsProject.instance()
                    )
                    rectangle = transform.transformBoundingBox(rectangle)
                if union.isEmpty():
                    union = QgsRectangle(rectangle)
                else:
                    union.combineExtentWith(rectangle)
        else:
            canvas = self._canvas()
            if canvas is not None:
                union = canvas.extent()
                canvas_crs = canvas.mapSettings().destinationCrs()
                if canvas_crs != map_item.crs():
                    transform = QgsCoordinateTransform(
                        canvas_crs, map_item.crs(), QgsProject.instance()
                    )
                    union = transform.transformBoundingBox(union)
            else:
                union = map_item.extent()
        self._configure_map_layers(map_item, union)
        self._configure_export_grid(map_item)
        self._replace_layout_scale_bar(layout, map_item, height)
        if self._sheets:
            layer = self._create_atlas_layer(map_item.crs(), preview=preview)
            atlas.setCoverageLayer(layer)
            atlas.setEnabled(True)
            atlas.setSortFeatures(True)
            atlas.setSortExpression("sheet")
            atlas.setSortAscending(True)
            atlas.setHideCoverage(True)
            # Выражение имени файла задаётся здесь, а не перед экспортом:
            # смена выражения во время рендера атласа ломает память в QGIS.
            prefix = (filename_prefix or "sheet").replace("'", "''")
            if len(self._sheets) == 1:
                # Один лист сохраняется ровно под именем, которое выбрал
                # пользователь, без суффикса номера.
                atlas.setFilenameExpression(f"'{prefix}'")
            else:
                atlas.setFilenameExpression(
                    f"'{prefix}_' || @atlas_featurenumber"
                )
            map_item.setAtlasDriven(True)
            map_item.setAtlasScalingMode(
                _enum(QgsLayoutItemMap, "AtlasScalingMode", "Auto")
            )
            map_item.setAtlasMargin(0.0)
        else:
            self._remove_atlas_layer()
            atlas.setEnabled(False)
            atlas.setCoverageLayer(None)
            map_item.setAtlasDriven(False)
            map_item.zoomToExtent(union)
        return layout, atlas

    def _default_export_path(self, extension):
        project_path = QgsProject.instance().fileName()
        if project_path:
            base = Path(project_path).parent
            name = Path(project_path).stem
        else:
            base = Path.home()
            name = "map"
        return str(base / f"{name}.{extension}")

    def _show_export_preview(self):
        """Открывает просмотрщик листов или поднимает уже открытый."""
        if self._export_preview is not None:
            self._export_preview.bring_to_front()
            return
        try:
            images = self._render_export_preview()
        except Exception as exc:
            QMessageBox.warning(
                self, "QGIS-xtopo",
                i18n.trf("Не удалось подготовить предпросмотр: {}", exc),
            )
            return
        if images is None:
            self._notify("Предпросмотр отменён")
            return
        window = self._preview_window()
        dialog = ExportPreviewDialog(images, window or self)
        dialog.setWindowModality(
            _enum(Qt, "WindowModality", "ApplicationModal")
        )
        dialog.watch_window(window if window is not self else None)
        dialog.exportRequested.connect(
            lambda extension, window=dialog: self._preview_export(
                extension, window
            )
        )
        dialog.finished.connect(
            lambda _result=0, window=dialog: self._export_preview_closed(
                window
            )
        )
        self._export_preview = dialog
        self._show_preview_shade()
        dialog.showMaximized()
        dialog.bring_to_front()

    def _preview_window(self):
        """Главное окно QGIS: предпросмотр модален для всего приложения."""
        if self.iface is not None:
            try:
                window = self.iface.mainWindow()
            except Exception:
                window = None
            if window is not None:
                return window
        return self.window()

    def _preview_container(self):
        """Виджет панели плагина, который затеняется при предпросмотре."""
        widget = self.parentWidget()
        while widget is not None:
            if isinstance(widget, QDockWidget):
                return widget.widget() or widget
            widget = widget.parentWidget()
        return self

    def _show_preview_shade(self):
        """Затеняет элементы управления плагина, пока открыт предпросмотр."""
        if self._preview_shade is not None:
            return
        shade = PreviewShade(self._preview_container())
        self._preview_shade = shade
        shade.show()
        shade.raise_()

    def _hide_preview_shade(self):
        shade = self._preview_shade
        self._preview_shade = None
        if shade is None:
            return
        try:
            shade.hide()
            shade.deleteLater()
        except RuntimeError:
            pass

    def _export_preview_closed(self, window):
        if self._export_preview is window:
            self._export_preview = None
            self._hide_preview_shade()

    def _connect_preview_signals(self):
        """Сбрасывает кэш предпросмотра при изменении карты или проекта."""
        project = QgsProject.instance()
        for signal in (
            project.dirtySet,
            project.layersAdded,
            project.layersRemoved,
            project.crsChanged,
            project.cleared,
        ):
            try:
                signal.connect(self._preview_state_changed)
            except (AttributeError, TypeError):
                pass
        root = project.layerTreeRoot()
        if root is not None:
            for signal in (
                root.visibilityChanged,
                root.addedChildren,
                root.removedChildren,
            ):
                try:
                    signal.connect(self._preview_state_changed)
                except (AttributeError, TypeError):
                    pass

    def _preview_state_changed(self, *_args):
        # Во время подготовки предпросмотра проект меняет сам плагин:
        # его собственные сигналы кэш сбрасывать не должны.
        if self._preview_busy:
            return
        self._preview_images = None
        self._preview_key = None

    def _preview_cache_key(self):
        """Отпечаток состояния, из которого строится предпросмотр.

        Включает настройки листа, рамки атласа, видимые слои с их
        оформлением и переменные проекта.  Рендер слоёв и подписей
        зависит именно от них; при совпадении отпечатка готовые кадры
        берутся из памяти.
        """
        project = QgsProject.instance()
        try:
            layout = project.layoutManager().layoutByName("Detailed")
            layout_xml = ""
            if layout is not None:
                document = QDomDocument()
                document.appendChild(
                    layout.writeXml(document, QgsReadWriteContext())
                )
                # Охват карты и настройки атласа плагин задаёт сам и
                # возвращает после рендера; в отпечатке они не нужны,
                # иначе служебный слой атласа менял бы кэш.
                data = re.sub(
                    rb"<(?:Extent|Atlas|AtlasMap) [^>]*/>",
                    b"",
                    bytes(document.toByteArray()),
                )
                layout_xml = hashlib.sha1(data).hexdigest()
            layers = []
            for layer in self._visible_layers_in_order():
                state = [
                    layer.id(),
                    layer.name(),
                    layer.providerType(),
                    layer.source(),
                    int(layer.blendMode()),
                    round(float(layer.opacity()), 4),
                    layer.styleManager().currentStyle(),
                ]
                renderer = (
                    layer.renderer()
                    if hasattr(layer, "renderer") else None
                )
                if renderer is not None:
                    dump = renderer.dump() if hasattr(renderer, "dump") else ""
                    state.append(
                        dump if isinstance(dump, str) else _object_ref(renderer)
                    )
                if isinstance(layer, QgsVectorLayer):
                    state.append(bool(layer.labelsEnabled()))
                    state.append(_object_ref(layer.labeling()))
                layers.append(tuple(state))
            sheets = tuple(
                (
                    round(rectangle.xMinimum(), 6),
                    round(rectangle.yMinimum(), 6),
                    round(rectangle.xMaximum(), 6),
                    round(rectangle.yMaximum(), 6),
                    crs.authid(),
                )
                for rectangle, crs in self._sheets
            )
            view = None
            if not sheets:
                # Без листов экспортируется текущий вид карты, поэтому
                # его охват входит в отпечаток.
                canvas = self._canvas()
                if canvas is not None:
                    extent = canvas.extent()
                    view = (
                        round(extent.xMinimum(), 6),
                        round(extent.yMinimum(), 6),
                        round(extent.xMaximum(), 6),
                        round(extent.yMaximum(), 6),
                        canvas.mapSettings().destinationCrs().authid(),
                    )
            parts = (
                project.fileName(),
                project.crs().authid(),
                layout_xml,
                self.page_format.currentData(),
                self.page_orientation.currentData(),
                self._project_orientation(),
                tuple(
                    self._sheet_rotation(index)
                    for index in range(len(self._sheets))
                ),
                bool(self.export_grid.isChecked()),
                sheets,
                view,
                tuple(sorted(project.customVariables().items())),
                tuple(layers),
            )
        except Exception:
            return None
        return hashlib.sha1(
            repr(parts).encode("utf-8", "replace")
        ).hexdigest()

    def _preview_export(self, extension, window):
        """Запускает экспорт или печать из открытого предпросмотра.

        Успешный экспорт закрывает просмотрщик; при ошибке уведомление
        показывается поверх него.
        """
        if extension == "print":
            self._print_atlas(parent=window)
        else:
            self._export(extension, parent=window)

    def _render_export_preview(self):
        canvas = self._freeze_canvas()
        QApplication.setOverrideCursor(
            _enum(Qt, "CursorShape", "WaitCursor")
        )
        self._preview_busy = True
        cache_hit = False
        try:
            key = self._preview_cache_key()
            if (
                key is not None
                and key == self._preview_key
                and self._preview_images
            ):
                cache_hit = True
                return list(self._preview_images)
            layout, atlas = self._configure_layout("preview", preview=True)
            images = self._render_preview_images(layout, atlas)
            if images is not None and key is not None:
                self._preview_key = key
                self._preview_images = list(images)
            return images
        finally:
            QApplication.restoreOverrideCursor()
            if not cache_hit:
                # Готовые кадры не трогали макет: убирать чужой атлас и
                # восстанавливать слои в этом случае нельзя.
                self._remove_atlas_layer()
                self._restore_map_layers()
            self._unfreeze_canvas(canvas)
            # Служебные слои и возврат макета тоже шлют сигналы проекта;
            # снимаем защиту только после уборки, иначе кэш обнулится сам.
            self._preview_busy = False

    @staticmethod
    def _layout_map_item(layout):
        return next(
            (
                item for item in layout.items()
                if isinstance(item, QgsLayoutItemMap)
            ),
            None,
        )

    @staticmethod
    def _layout_copyright_label(layout):
        return next(
            (
                item for item in layout.items()
                if isinstance(item, QgsLayoutItemLabel)
                and "OpenStreetMap" in item.text()
            ),
            None,
        )

    def _resize_export_grid(self, map_item):
        """Держит координатную сетку по размеру карты на каждой странице."""
        state = self._export_grid_item
        if state is None:
            return
        _layout, item = state
        position = map_item.pagePositionWithUnits()
        item.attemptMove(
            QgsLayoutPoint(position.x(), position.y(), position.units())
        )
        item.attemptResize(map_item.sizeWithUnits())

    def _apply_preview_page(self, layout, index):
        """Ставит страницу предпросмотра по ориентации листа."""
        width, height = self._oriented_page_size_mm(
            self._sheet_orientation(index)
        )
        units = _enum(QgsUnitTypes, "LayoutUnit", "LayoutMillimeters")
        page = layout.pageCollection().page(0)
        page.setPageSize(QgsLayoutSize(width, height, units))
        map_item = self._layout_map_item(layout)
        if map_item is None:
            return
        # В предпросмотре лист показывается севером вверх: страница
        # повторяет его ориентацию, а карта не поворачивается.
        map_item.setMapRotation(0)
        map_item.attemptMove(QgsLayoutPoint(0, 0, units))
        map_item.attemptResize(QgsLayoutSize(width, height, units))
        copyright_item = self._layout_copyright_label(layout)
        if copyright_item is not None:
            copyright_item.setReferencePoint(
                _enum(QgsLayoutItem, "ReferencePoint", "LowerRight")
            )
            copyright_item.attemptMove(
                QgsLayoutPoint(width, height, units)
            )
        self._replace_layout_scale_bar(layout, map_item, height)
        self._resize_export_grid(map_item)

    def _render_preview_images(self, layout, atlas):
        """Рендерит листы в память с длинной стороной PREVIEW_LONG_SIDE."""
        if self._sheets:
            width, height = self._project_page_size_mm()
        else:
            width, height = self._page_size_mm()
        dpi = PREVIEW_LONG_SIDE * 25.4 / max(width, height, 1.0)
        total = max(1, len(self._sheets))
        progress = QProgressDialog(
            i18n.tr("Подготовка предпросмотра…"),
            i18n.tr("Отмена"),
            0,
            total,
            self,
        )
        progress.setWindowTitle("QGIS-xtopo")
        progress.setWindowModality(
            _enum(Qt, "WindowModality", "WindowModal")
        )
        progress.setMinimumDuration(0)
        progress.setValue(0)
        QApplication.processEvents()

        context = layout.renderContext()
        previous_dpi = context.dpi()
        context.setDpi(dpi)
        exporter = QgsLayoutExporter(layout)
        images = []
        memory_error = i18n.tr(
            "Недостаточно памяти для предпросмотра листа"
        )
        try:
            if atlas.enabled():
                if not atlas.beginRender():
                    raise RuntimeError(
                        i18n.tr("В атласе нет листов для экспорта")
                    )
                try:
                    for index in range(total):
                        if progress.wasCanceled():
                            return None
                        # Страница переключается до atlas.next(): от неё
                        # зависит, какой охват атлас впишет в карту.
                        self._apply_preview_page(layout, index)
                        if not atlas.next():
                            break
                        progress.setLabelText(i18n.trf(
                            "Предпросмотр: лист {} из {}…",
                            len(images) + 1,
                            total,
                        ))
                        progress.setValue(len(images))
                        QApplication.processEvents()
                        if progress.wasCanceled():
                            return None
                        image = exporter.renderPageToImage(0, QSize(), dpi)
                        if image.isNull():
                            raise RuntimeError(memory_error)
                        images.append(image)
                finally:
                    atlas.endRender()
            else:
                image = exporter.renderPageToImage(0, QSize(), dpi)
                if image.isNull():
                    raise RuntimeError(memory_error)
                images.append(image)
            progress.setValue(total)
            return images
        finally:
            context.setDpi(previous_dpi)
            progress.close()
            progress.deleteLater()

    def _export(self, extension, parent=None):
        atlas_export = bool(self._sheets)
        if atlas_export:
            title = i18n.trf("Экспорт атласа {}", extension.upper())
        else:
            title = i18n.trf("Экспорт {}", extension.upper())
        dialog = QFileDialog(parent or self, title)
        dialog.setAcceptMode(_enum(QFileDialog, "AcceptMode", "AcceptSave"))
        dialog.setFileMode(_enum(QFileDialog, "FileMode", "AnyFile"))
        dialog.setNameFilter(f"{extension.upper()} (*.{extension})")
        default = self._default_export_path(extension)
        dialog.setDirectory(str(Path(default).parent))
        dialog.selectFile(default)
        if len(self._sheets) > 1:
            # Только у многостраничного атласа файлы получают суффиксы
            # (_1, _2, ...).  При одном листе имя точное, поэтому
            # подтверждение перезаписи нужно как у обычного экспорта.
            dialog.setOption(
                _enum(QFileDialog, "FileDialogOption", "DontConfirmOverwrite"),
                True,
            )
        accepted = _enum(QDialog, "DialogCode", "Accepted")
        if dialog.exec() != accepted:
            # Диалог остаётся скрытым ребёнком панели: без deleteLater
            # он копится и держит модели файловой системы.
            dialog.deleteLater()
            return
        files = dialog.selectedFiles()
        dialog.deleteLater()
        if not files or not files[0]:
            return
        self._export_to(files[0], extension, parent)

    def _estimate_export_memory(self, layout, dpi):
        if self._sheets:
            width, height = self._project_page_size_mm()
        else:
            width, height = self._page_size_mm()
        pixels = (width / 25.4 * dpi) * (height / 25.4 * dpi)
        # The map is painted directly onto the page image; full-size per-layer
        # buffers are only needed for raster layers and layers with blending.
        return (1 + self._rasterized_layer_count(layout)) * pixels * 4

    def _rasterized_layer_count(self, layout):
        map_item = next(
            (item for item in layout.items() if isinstance(item, QgsLayoutItemMap)),
            None,
        )
        if map_item is not None and map_item.layers():
            layers = map_item.layers()
        else:
            root = QgsProject.instance().layerTreeRoot()
            layers = [
                layer
                for layer in QgsProject.instance().mapLayers().values()
                if root is not None
                and (node := root.findLayer(layer.id())) is not None
                and node.itemVisibilityChecked()
            ]
        count = 0
        for layer in layers:
            if isinstance(layer, QgsRasterLayer):
                count += 1
            elif layer.blendMode() != 0 or layer.opacity() < 1.0:
                count += 1
        return count

    def _safe_export_dpi(self, layout, preferred):
        for dpi in (preferred, 150, 96):
            if self._estimate_export_memory(layout, dpi) <= MEMORY_BUDGET:
                return dpi
        return 96

    def _confirm_export_dpi(self, layout, preferred, parent=None):
        estimate = self._estimate_export_memory(layout, preferred)
        if estimate <= MEMORY_BUDGET:
            return preferred
        safe = self._safe_export_dpi(layout, preferred)
        if safe >= preferred:
            return preferred
        box = QMessageBox(parent or self)
        box.setIcon(_enum(QMessageBox, "Icon", "Warning"))
        box.setWindowTitle("QGIS-xtopo")
        box.setText(
            i18n.trf(
                "Экспорт при {} dpi может потребовать около {} ГБ памяти.",
                preferred,
                f"{estimate / (1024 ** 3):.1f}",
            )
        )
        box.setInformativeText(
            i18n.trf("Снизить разрешение до {} dpi?", safe)
        )
        lower = box.addButton(
            i18n.trf("Снизить до {} dpi", safe),
            _enum(QMessageBox, "ButtonRole", "AcceptRole"),
        )
        box.addButton(
            i18n.tr("Продолжить"),
            _enum(QMessageBox, "ButtonRole", "DestructiveRole"),
        )
        cancel = box.addButton(
            i18n.tr("Отмена"),
            _enum(QMessageBox, "ButtonRole", "RejectRole"),
        )
        box.setDefaultButton(lower)
        if hasattr(box, "exec"):
            box.exec()
            box.deleteLater()
        else:
            box.exec_()
        clicked = box.clickedButton()
        if clicked is cancel:
            return None
        if clicked is lower:
            self.export_dpi.setCurrentIndex(
                self.export_dpi.findData(safe)
            )
            return safe
        return preferred

    def _export_to(self, path, extension, parent=None):
        canvas = self._freeze_canvas()
        try:
            self._export_to_impl(path, extension, parent)
        finally:
            self._unfreeze_canvas(canvas)

    def _export_to_impl(self, path, extension, parent=None):
        try:
            layout, atlas = self._configure_layout(Path(path).stem)
        except Exception as exc:
            self._remove_atlas_layer()
            self._restore_map_layers()
            QMessageBox.warning(parent or self, "QGIS-xtopo", i18n.tr(str(exc)))
            return
        self._export_layout(layout, atlas, path, extension, parent)

    def _export_layout(self, layout, atlas, path, extension, parent=None):
        dpi = self._confirm_export_dpi(
            layout, int(self.export_dpi.currentData() or 150), parent
        )
        if dpi is None:
            self._remove_atlas_layer()
            self._restore_map_layers()
            return
        self.statusMessage.emit(i18n.trf("Экспорт {}…", extension.upper()))
        self._notify(f"Экспорт {extension.upper()}…")
        started = time.monotonic()
        progress_connected = atlas.enabled()
        if progress_connected:
            self._export_progress = (extension.upper(), len(self._sheets))
            atlas.featureChanged.connect(self._atlas_export_feature)
        QApplication.setOverrideCursor(
            _enum(Qt, "CursorShape", "WaitCursor")
        )
        # Диалог нужен, чтобы окно перерисовывалось: экспорт большого
        # атласа идёт в GUI-потоке, и без него QGIS выглядит зависшим.
        progress = QProgressDialog(
            i18n.trf("Экспорт {}…", extension.upper()),
            i18n.tr("Отмена"),
            0,
            0,
            parent or self,
        )
        progress.setWindowTitle("QGIS-xtopo")
        progress.setWindowModality(
            _enum(Qt, "WindowModality", "WindowModal")
        )
        progress.setMinimumDuration(0)
        progress.setValue(0)
        try:
            QApplication.processEvents()
            if extension == "png":
                settings = QgsLayoutExporter.ImageExportSettings()
                settings.dpi = dpi
                exporter = QgsLayoutExporter(layout)
                result, error = self._export_png(
                    exporter, layout, atlas, path, settings, progress
                )
            else:
                settings = QgsLayoutExporter.PdfExportSettings()
                settings.dpi = dpi
                exporter = QgsLayoutExporter(layout)
                if atlas.enabled():
                    result, error = exporter.exportToPdf(
                        atlas, path, settings
                    )
                else:
                    result = exporter.exportToPdf(path, settings)
                    error = ""
        except Exception as exc:
            QMessageBox.critical(
                parent or self, "QGIS-xtopo",
                i18n.trf("Ошибка экспорта: {}", exc),
            )
            return
        finally:
            progress.close()
            progress.deleteLater()
            if progress_connected:
                try:
                    atlas.featureChanged.disconnect(self._atlas_export_feature)
                except Exception:
                    pass
            self._export_progress = None
            QApplication.restoreOverrideCursor()
            self._remove_atlas_layer()
            self._restore_map_layers()
        self._export_result(
            result, error, path, extension,
            elapsed=time.monotonic() - started, parent=parent,
        )

    def _export_png(self, exporter, layout, atlas, path, settings,
                    progress=None):
        """Экспорт PNG без геопривязки QGIS.

        ``QgsLayoutExporter.exportToImage`` после сохранения пытается
        записать в PNG геопривязку через GDAL, но драйвер PNG не умеет
        обновлять готовый файл и пишет в консоль ERROR 6.  Страницы
        рендерим сами и сохраняем через ``QImageWriter``.
        """
        context = layout.renderContext()
        previous = (
            context.dpi(), context.flags(), context.predefinedScales()
        )
        context.setDpi(settings.dpi)
        context.setFlags(settings.flags)
        context.setPredefinedScales(settings.predefinedMapScales)
        try:
            if atlas.enabled():
                return self._export_png_atlas(
                    exporter, layout, atlas, path, settings, progress
                )
            return self._export_png_pages(
                exporter, layout, path, settings, progress
            )
        finally:
            context.setDpi(previous[0])
            context.setFlags(previous[1])
            context.setPredefinedScales(previous[2])

    def _export_png_atlas(self, exporter, layout, atlas, path, settings,
                          progress=None):
        success = _enum(QgsLayoutExporter, "ExportResult", "Success")
        base = str(Path(path).with_suffix(""))
        if not atlas.beginRender():
            return (
                _enum(QgsLayoutExporter, "ExportResult", "IteratorError"),
                i18n.tr("В атласе нет листов для экспорта"),
            )
        try:
            while atlas.next():
                if progress is not None:
                    if progress.wasCanceled():
                        return (
                            _enum(
                                QgsLayoutExporter, "ExportResult",
                                "Canceled",
                            ),
                            i18n.tr("Экспорт отменён"),
                        )
                    QApplication.processEvents()
                result, error = self._export_png_pages(
                    exporter, layout,
                    atlas.filePath(base, "png"), settings, progress,
                )
                if result != success:
                    return result, error
        finally:
            atlas.endRender()
        return success, ""

    def _export_png_pages(self, exporter, layout, path, settings,
                          progress=None):
        success = _enum(QgsLayoutExporter, "ExportResult", "Success")
        pages = list(settings.pages)
        if not pages:
            pages = list(range(layout.pageCollection().pageCount()))
        for page in pages:
            if not layout.pageCollection().shouldExportPage(page):
                continue
            if progress is not None:
                # Страницы рендерятся по одной, поэтому отмену видно
                # сразу, а не после всего экспорта.
                if progress.wasCanceled():
                    return (
                        _enum(
                            QgsLayoutExporter, "ExportResult", "Canceled",
                        ),
                        i18n.tr("Экспорт отменён"),
                    )
                QApplication.processEvents()
            image = exporter.renderPageToImage(
                page, settings.imageSize, settings.dpi
            )
            if image.isNull():
                return (
                    _enum(QgsLayoutExporter, "ExportResult", "MemoryError"),
                    i18n.tr("Недостаточно памяти для экспорта страницы"),
                )
            error = self._write_png(
                image, self._png_page_path(path, page), layout, settings
            )
            if error:
                return (
                    _enum(QgsLayoutExporter, "ExportResult", "FileError"),
                    error,
                )
        return success, ""

    @staticmethod
    def _png_page_path(path, page):
        if page == 0:
            return str(path)
        source = Path(path)
        return str(
            source.with_name(f"{source.stem}_{page + 1}{source.suffix}")
        )

    @staticmethod
    def _write_png(image, path, layout, settings):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        writer = QImageWriter(str(path), b"png")
        writer.setQuality(getattr(settings, "quality", -1))
        if settings.exportMetadata:
            metadata = layout.project().metadata()
            creator = f"QGIS {Qgis.version()}"
            writer.setText("Author", metadata.author())
            writer.setText("Creator", creator)
            writer.setText("Producer", creator)
            writer.setText("Subject", metadata.abstract())
            writer.setText(
                "Created",
                metadata.creationDateTime().toString(
                    _enum(Qt, "DateFormat", "ISODate")
                ),
            )
            writer.setText("Title", metadata.title())
            keywords = metadata.keywords()
            writer.setText(
                "Keywords",
                ";".join(
                    f"{key}: {', '.join(values)}"
                    for key, values in keywords.items()
                ),
            )
        if writer.write(image):
            return ""
        return writer.errorString()

    def _atlas_export_feature(self, feature):
        """Сообщает, какой лист атласа сейчас рендерится.

        Обработчик вызывается из экспортера, поэтому он не должен
        обрабатывать события Qt: `processEvents` во время рендеринга
        выполняет таймеры и слоты панели, и состояние, которое читает
        рендерер, может измениться на лету.  Интерфейс идёт с курсором
        ожидания, а прогресс виден по строке статуса.
        """
        if self._export_progress is None or not feature.isValid():
            return
        kind, total = self._export_progress
        try:
            number = int(feature.attribute("sheet"))
        except (KeyError, TypeError, ValueError):
            number = feature.id()
        self._notify(f"Экспорт {kind}: лист {number} из {total}…")

    def _print_atlas(self, parent=None):
        canvas = self._freeze_canvas()
        try:
            self._print_atlas_impl(parent)
        finally:
            self._unfreeze_canvas(canvas)

    def _print_atlas_impl(self, parent=None):
        try:
            layout, atlas = self._configure_layout()
        except Exception as exc:
            self._remove_atlas_layer()
            self._restore_map_layers()
            QMessageBox.warning(
                parent or self, "QGIS-xtopo", i18n.tr(str(exc))
            )
            return
        self._print_layout(layout, atlas, parent)

    def _print_layout(self, layout, atlas, parent=None):
        dpi = self._confirm_export_dpi(
            layout, int(self.export_dpi.currentData() or 150), parent
        )
        if dpi is None:
            self._remove_atlas_layer()
            self._restore_map_layers()
            return
        try:
            mode = getattr(QPrinter, "HighResolution", None)
            if mode is None:
                mode = QPrinter.PrinterMode.HighResolution
            printer = QPrinter(mode)
            dialog = QPrintDialog(printer, parent or self)
            if dialog.exec() != _enum(QDialog, "DialogCode", "Accepted"):
                dialog.deleteLater()
                return
            dialog.deleteLater()
            settings = QgsLayoutExporter.PrintExportSettings()
            settings.dpi = dpi
            exporter = QgsLayoutExporter(layout)
            if atlas.enabled():
                result, error = exporter.print(atlas, printer, settings)
            else:
                result = exporter.print(printer, settings)
                error = ""
        except Exception as exc:
            QMessageBox.critical(
                parent or self, "QGIS-xtopo",
                i18n.trf("Ошибка печати: {}", exc),
            )
            return
        finally:
            self._remove_atlas_layer()
            self._restore_map_layers()
        self._export_result(result, error, "", "print", parent=parent)

    def _export_result(self, result, error, path, kind, elapsed=None,
                       parent=None):
        if result == _enum(QgsLayoutExporter, "ExportResult", "Success"):
            if kind == "print":
                message = i18n.tr("Печать отправлена")
            else:
                message = i18n.trf("Экспорт: {}", path)
                if elapsed is not None:
                    message += i18n.trf(" ({} с)", f"{elapsed:.1f}")
            self._notify(message)
            # Экспорт запускали кнопкой просмотрщика: после успеха он
            # больше не нужен, а строка уведомления пряталась за ним.
            if parent is not None and parent is self._export_preview:
                parent.close()
            return
        detail = error or i18n.trf("код {}", int(result))
        self._export_error(
            parent, i18n.trf("Не удалось выполнить экспорт: {}", detail)
        )

    def _export_error(self, parent, message):
        """Показывает ошибку поверх предпросмотра, если он открыт."""
        window = parent
        if window is None or window is self:
            window = self._export_preview or self
        box = self._export_error_box(window, message)
        if hasattr(box, "exec"):
            box.exec()
        else:
            box.exec_()

    @staticmethod
    def _export_error_box(parent, message):
        box = QMessageBox(parent)
        box.setIcon(_enum(QMessageBox, "Icon", "Critical"))
        box.setWindowTitle("QGIS-xtopo")
        box.setText(message)
        box.deleteLater()
        return box

    def _notify(self, message):
        """Сообщение в журнал и всплывающее уведомление QGIS."""
        message = i18n.tr(message)
        self.statusMessage.emit(message)
        iface = self.iface
        if iface is None:
            return
        try:
            bar = iface.messageBar()
            bar.pushMessage(
                "QGIS-xtopo",
                message,
                _enum(Qgis, "MessageLevel", "Info"),
                8,
            )
        except Exception:
            pass

    def retranslate(self):
        """Переводит подписи панели на текущий язык."""
        self._update_sheet_controls()
        self._update_isoline_controls()
        translate_tree(self)
        self._fill_map_language_combo()
        self._fill_units_combo()
        self._fill_detail_combo()
        self._fill_text_size_combo()
        self._fill_basemap_combo()
        self._fill_isoline_density_combo()
        # Название варианта в кнопке и в меню зависит от языка.
        self._update_steep_variants(force=True)
        self._update_hillshade_variants(force=True)

    def _fill_map_language_combo(self):
        """Заполняет список языков подписей, сохраняя выбор."""
        combo = self.map_language_combo
        current = combo.currentData() or map_language.language()
        combo.blockSignals(True)
        try:
            combo.clear()
            for code, label, _script in map_language.MAP_LANGUAGES:
                combo.addItem(i18n.tr(label), code)
                combo.setItemData(
                    combo.count() - 1,
                    " → ".join(map_language.tags_for(code)),
                    _enum(Qt, "ItemDataRole", "ToolTipRole"),
                )
            index = combo.findData(current)
            combo.setCurrentIndex(max(0, index))
        finally:
            combo.blockSignals(False)
        combo.setToolTip(i18n.tr("Язык подписей на карте"))
        metrics = QFontMetrics(combo.font())
        width = max(
            metrics.horizontalAdvance(MapLanguageCombo.short_label(code))
            for code, _label, _script in map_language.MAP_LANGUAGES
        )
        combo.setFixedWidth(max(56, width + 34))
        combo.setFixedHeight(24)
        self._update_transliteration_state()

    def _map_language_changed(self, _index=None):
        code = self.map_language_combo.currentData()
        if not code:
            return
        map_language.set_map_language(code)
        self._update_transliteration_state()
        if self.is_xtopo_project():
            map_language.apply_map_language(code, iface=self.iface)

    def _update_transliteration_state(self):
        """Транслитерация нужна там, где запасное название может быть
        записано в незнакомой читателю письменности.

        Для местных названий запасного варианта нет, поэтому галочка
        недоступна.
        """
        code = self.map_language_combo.currentData() or map_language.language()
        available = code != map_language.LOCAL_LANGUAGE
        self.transliteration_check.setEnabled(available)
        if not available and self.transliteration_check.isChecked():
            self.transliteration_check.setChecked(False)
            map_language.set_transliteration(False)
        elif available and map_language.transliteration_enabled():
            self.transliteration_check.blockSignals(True)
            self.transliteration_check.setChecked(True)
            self.transliteration_check.blockSignals(False)

    def _transliteration_toggled(self, checked):
        map_language.set_transliteration(bool(checked))
        if self.is_xtopo_project():
            map_language.apply_map_language(iface=self.iface)

    UNITS_TIP = (
        "Единицы карты: подписи высот вершин, перевалов и вулканов и шкала "
        "масштаба. Изолинии не пересчитываются и остаются в единицах "
        "подготовки; при расхождении появится предупреждение"
    )

    def _fill_units_combo(self):
        """Заполняет компактный список единиц длины, сохраняя выбор."""
        combo = self.units_combo
        current = combo.currentData() or map_units.units()
        combo.blockSignals(True)
        try:
            combo.clear()
            for code in map_units.UNITS:
                combo.addItem(i18n.tr(map_units.short_label(code)), code)
                combo.setItemData(
                    combo.count() - 1,
                    i18n.tr(map_units.title(code)),
                    _enum(Qt, "ItemDataRole", "ToolTipRole"),
                )
            combo.setCurrentIndex(max(0, combo.findData(current)))
        finally:
            combo.blockSignals(False)
        tip = i18n.tr(self.UNITS_TIP)
        combo.setToolTip(tip)
        combo.setAccessibleName(i18n.tr("Единицы карты"))
        metrics = combo.fontMetrics()
        text_width = max(
            (metrics.horizontalAdvance(combo.itemText(i))
             for i in range(combo.count())),
            default=0,
        )
        combo.setFixedWidth(max(40, text_width + 30))
        combo.setFixedHeight(22)

    def _units_changed(self, _index=None):
        value = self.units_combo.currentData()
        if not value:
            return
        project = QgsProject.instance()
        if self.is_xtopo_project(project):
            data_units = map_units.project_data_units(project)
            map_units.set_project_units(
                value, project=project, iface=self.iface
            )
            if value != data_units:
                # Изолинии остаются в единицах подготовки: готовые
                # данные не пересчитываются, меняются только подписи.
                self._notify(map_units.prepared_warning(data_units))
            self._repaint_canvas()
        else:
            map_units.set_units(value)

    def _sync_units_combo(self):
        """Показывает единицы отображения открытого проекта."""
        project = QgsProject.instance()
        if not self.is_xtopo_project(project):
            return
        units = map_units.display_units(project)
        combo = self.units_combo
        if combo.currentData() != units:
            combo.blockSignals(True)
            try:
                combo.setCurrentIndex(max(0, combo.findData(units)))
            finally:
                combo.blockSignals(False)

    DETAIL_TITLES = {
        2: "2 — минимум",
        3: "3 — главное",
        4: "4 — обычный",
        5: "5 — подробнее",
        6: "6 — всё",
    }
    DETAIL_TIPS = {
        2: "Самый краткий вариант: без хуторов на 1:100 000–200 000 "
           "и большинства мелких объектов",
        3: "Только главные объекты: без мелких родников, троп и остановок",
        4: "Обычная подробность карты",
        5: "Больше мелких объектов: тропы, родники, остановки",
        6: "Все мелкие объекты, какие есть в данных",
    }

    def _fill_detail_combo(self):
        """Заполняет список уровней детализации, сохраняя выбор."""
        combo = self.detail_combo
        current = combo.currentData()
        if current is None:
            current = map_language.level_of_detail()
        combo.blockSignals(True)
        try:
            combo.clear()
            # Переводим сами: панель проекта переводится не всегда (её
            # retranslate откладывается до открытия проекта), а список
            # пересобирается при каждой смене выбора.
            for level in map_language.DETAIL_LEVELS:
                combo.addItem(i18n.tr(self.DETAIL_TITLES[level]), level)
                combo.setItemData(
                    combo.count() - 1,
                    i18n.tr(self.DETAIL_TIPS[level]),
                    _enum(Qt, "ItemDataRole", "ToolTipRole"),
                )
            index = combo.findData(current)
            combo.setCurrentIndex(max(0, index))
        finally:
            combo.blockSignals(False)
        combo.setToolTip(
            i18n.tr(
                "Уровень детализации: какие мелкие объекты показывать "
                "(названия, дороги, тропы, родники)"
            )
        )
        metrics = combo.fontMetrics()
        text_width = max(
            (metrics.horizontalAdvance(combo.itemText(i))
             for i in range(combo.count())),
            default=0,
        )
        combo.setFixedWidth(max(120, text_width + 40))
        combo.setFixedHeight(22)

    def _detail_changed(self, _index=None):
        level = self.detail_combo.currentData()
        if level is None:
            return
        map_language.set_level_of_detail(level)
        # Открытый проект правится на месте (признак карты проекта — слой
        # BBOX, а не имя файла: несохранённый проект тоже бывает собран
        # плагином); новый получит значение из шаблона при сборке.
        project = QgsProject.instance()
        if self.is_xtopo_project(project):
            map_language.set_project_detail(level, project)
            # Пользователь сменил уровень: переменная проекта изменилась,
            # проект надо сохранить.
            try:
                project.setDirty(True)
            except Exception:
                pass
            self._repaint_canvas()

    def _sync_detail_combo(self):
        """Показывает в списке уровень детализации открытого проекта."""
        project = QgsProject.instance()
        try:
            value = project.customVariables().get(
                map_language.DETAIL_VARIABLE
            )
        except Exception:
            value = None
        if value is None or not self.is_xtopo_project(project):
            return
        level = map_language.normalize_detail(value)
        combo = self.detail_combo
        if combo.currentData() == level:
            return
        combo.blockSignals(True)
        try:
            combo.setCurrentIndex(max(0, combo.findData(level)))
        finally:
            combo.blockSignals(False)
        map_language.sync_level_of_detail(level)

    TEXT_SIZE_TIP = (
        "Размер текста: множитель размера всех подписей на карте"
    )

    def _fill_text_size_combo(self):
        """Заполняет список размеров текста, сохраняя выбор."""
        combo = self.text_size_combo
        current = combo.currentData()
        if current is None:
            current = text_size.percent()
        combo.blockSignals(True)
        try:
            combo.clear()
            for value in text_size.PERCENTS:
                combo.addItem(f"{value} %", value)
            combo.setCurrentIndex(max(0, combo.findData(current)))
        finally:
            combo.blockSignals(False)
        combo.setToolTip(i18n.tr(self.TEXT_SIZE_TIP))
        metrics = combo.fontMetrics()
        width = max(
            metrics.horizontalAdvance(combo.itemText(i))
            for i in range(combo.count())
        )
        combo.setFixedWidth(max(78, width + 34))
        combo.setFixedHeight(22)

    def _text_size_changed(self, _index=None):
        value = self.text_size_combo.currentData()
        if value is None:
            return
        text_size.set_percent(value)
        project = QgsProject.instance()
        if self.is_xtopo_project(project):
            text_size.set_project_text_size(value, project)
            self._repaint_canvas()

    def _sync_text_size_combo(self):
        """Показывает в списке размер текста открытого проекта.

        Возвращает True, если переменная в проекте есть: тогда трогать её
        не нужно.  Старый проект мог хранить множитель, которого нет
        среди пунктов списка (например, 1.2); ближайший пункт только
        показывается, а значение проекта не перезаписывается.
        """
        project = QgsProject.instance()
        try:
            value = project.customVariables().get(text_size.VARIABLE)
        except Exception:
            value = None
        if value is None or not self.is_xtopo_project(project):
            return False
        percent = text_size.percent_from_multiplier(value)
        combo = self.text_size_combo
        if combo.currentData() != percent:
            combo.blockSignals(True)
            try:
                combo.setCurrentIndex(max(0, combo.findData(percent)))
            finally:
                combo.blockSignals(False)
        text_size.set_percent(percent, save=False)
        return True

    BASEMAP_TIP = (
        "Растровая подложка: снимок или карта OSM под картой; "
        "площадные слои показывают только названия"
    )

    def _fill_basemap_combo(self):
        """Заполняет список подложек, сохраняя текущий выбор."""
        combo = self.basemap_combo
        current = combo.currentData() or basemap.last_source()
        combo.blockSignals(True)
        try:
            combo.clear()
            for item in basemap.SOURCES:
                combo.addItem(item.name, item.key)
            combo.setCurrentIndex(max(0, combo.findData(current)))
        finally:
            combo.blockSignals(False)
        tip = i18n.tr(self.BASEMAP_TIP)
        combo.setToolTip(tip)
        self.basemap_check.setToolTip(tip)
        combo.setEnabled(self.basemap_check.isChecked())
        metrics = combo.fontMetrics()
        width = max(
            metrics.horizontalAdvance(combo.itemText(i))
            for i in range(combo.count())
        )
        combo.setFixedWidth(max(100, width + 34))
        combo.setFixedHeight(22)

    def _basemap_toggled(self, checked):
        self.basemap_combo.setEnabled(bool(checked))
        project = QgsProject.instance()
        if not self.is_xtopo_project(project):
            return
        if checked:
            # Состояние уклонов запоминаем до добавления слоя подложки:
            # добавление вызывает синхронизацию панели, а она уже видит
            # подложку и успевает снять галки.
            slope_before = (
                self.steep_check.isChecked(),
                self.slight_check.isChecked(),
            )
            key = self.basemap_combo.currentData() or basemap.DEFAULT_SOURCE
            if basemap.apply(key, project) is None:
                self.basemap_check.blockSignals(True)
                try:
                    self.basemap_check.setChecked(False)
                finally:
                    self.basemap_check.blockSignals(False)
                self.basemap_combo.setEnabled(False)
                self._notify("Не удалось включить растровую подложку")
                return
            basemap.set_last_source(key)
            self._apply_basemap_isoline_style()
            self._set_basemap_inversion(True)
            self._block_hillshade()
            self._block_slope(slope_before)
        else:
            self._set_basemap_inversion(False)
            self._restore_isoline_style_after_basemap()
            basemap.remove(project)
            self._unblock_hillshade()
            self._unblock_slope()
        self._update_isoline_controls()
        self._repaint_canvas()

    def _basemap_source_changed(self, _index=None):
        key = self.basemap_combo.currentData()
        if not key:
            return
        basemap.set_last_source(key)
        if not self.basemap_check.isChecked():
            return
        project = QgsProject.instance()
        if not self.is_xtopo_project(project):
            return
        if basemap.apply(key, project) is None:
            self._notify("Не удалось включить растровую подложку")
            return
        self._apply_basemap_isoline_style()
        self._update_isoline_controls()
        self._repaint_canvas()

    def _basemap_inversion_toggled(self, checked):
        """Галка инверсии: надписи и символы перекрашиваются для снимка."""
        if self._syncing:
            return
        project = QgsProject.instance()
        if basemap.active_source(project) is None:
            return
        if checked:
            basemap.invert_labels(project)
            basemap.invert_symbols(project)
        else:
            basemap.restore_labels(project)
            basemap.restore_symbols(project)
        basemap.set_label_inversion(bool(checked), project)
        self._repaint_canvas()

    def _set_basemap_inversion(self, checked):
        """Включает или выключает инверсию вместе с галкой."""
        project = QgsProject.instance()
        self.basemap_invert_check.blockSignals(True)
        try:
            self.basemap_invert_check.setChecked(bool(checked))
            # Без подложки галка недоступна.
            self.basemap_invert_check.setEnabled(bool(checked))
        finally:
            self.basemap_invert_check.blockSignals(False)
        if checked:
            basemap.invert_labels(project)
            basemap.invert_symbols(project)
        else:
            basemap.restore_labels(project)
            basemap.restore_symbols(project)
        basemap.set_label_inversion(bool(checked), project)
        self._repaint_canvas()

    def _block_hillshade(self):
        """На подложке отмывка выключена: снимок показывает рельеф лучше.

        Прежнее состояние запоминается: после выключения подложки
        отмывка возвращается в прежний вид.
        """
        self._hillshade_before_basemap = self.hillshade_check.isChecked()
        basemap.set_hillshade_state(self._hillshade_before_basemap)
        self.hillshade_check.setChecked(False)
        self._update_hillshade_block()

    def _unblock_hillshade(self):
        """Подложка выключена — отмывка возвращается в прежний вид."""
        restore = self._hillshade_before_basemap
        self._hillshade_before_basemap = False
        self._update_hillshade_block()
        if restore:
            self.hillshade_check.setChecked(True)

    def _update_hillshade_block(self):
        """Пока подложка включена, отмывку включить нельзя."""
        blocked = basemap.active_source() is not None
        self.hillshade_check.setEnabled(not blocked)
        if blocked:
            self.hillshade_check.setToolTip(
                "На растровой подложке отмывка не используется"
            )
            # Отмывка на снимке не нужна: слой прячем, даже если его
            # включили в дереве слоёв QGIS.
            self._apply_hillshade_visibility(False)
        else:
            self.hillshade_check.setToolTip("Затенение рельефа")

    def _block_slope(self, before=None):
        """На подложке раскраска уклонов выключена.

        Снимок сам показывает рельеф, а цветные уклоны его закрывают.
        Прежнее состояние запоминается в слое подложки и возвращается
        после её выключения.  ``before`` передаётся, если подложка уже
        добавлена и синхронизация панели успела снять галки.
        """
        if before is None:
            before = (
                self.steep_check.isChecked(),
                self.slight_check.isChecked(),
            )
        self._slope_before_basemap = before
        basemap.set_slope_state(*before)
        previous = self._syncing
        self._syncing = True
        try:
            self._apply_steep_visibility(False)
            self._set_layer_visible(SLIGHT_LAYER, False)
            self.steep_check.setChecked(False)
            self.slight_check.setChecked(False)
        finally:
            self._syncing = previous
        self._update_slope_block()

    def _unblock_slope(self):
        """Подложка выключена — раскраска уклонов возвращается."""
        steep, slight = self._slope_before_basemap
        self._slope_before_basemap = (False, False)
        previous = self._syncing
        self._syncing = True
        try:
            self._apply_steep_visibility(steep)
            self._set_layer_visible(SLIGHT_LAYER, slight)
            self.steep_check.setChecked(steep)
            self.slight_check.setChecked(slight)
        finally:
            self._syncing = previous
        self._update_slope_block()

    def _update_slope_block(self):
        """Пока подложка включена, раскраску уклонов включить нельзя."""
        blocked = basemap.active_source() is not None
        steep_available = bool(self._steep_variant_names())
        slight_available = self._layer(SLIGHT_LAYER) is not None
        self.steep_check.setEnabled(not blocked and steep_available)
        self.slight_check.setEnabled(not blocked and slight_available)
        if blocked:
            tooltip = (
                "На растровой подложке раскраска уклонов не используется"
            )
            self.steep_check.setToolTip(tooltip)
            self.slight_check.setToolTip(tooltip)
            # Раскраска на снимке не нужна: слои прячем, даже если их
            # включили в дереве слоёв QGIS.
            self._apply_steep_visibility(False)
            self._set_layer_visible(SLIGHT_LAYER, False)
            self.steep_check.setChecked(False)
            self.slight_check.setChecked(False)
        else:
            self.steep_check.setToolTip("")
            self.slight_check.setToolTip("")
        self._update_steep_variant_state()

    def _sync_basemap_state(self):
        """Показывает в панели подложку, сохранённую в проекте."""
        active = basemap.active_source()
        check = self.basemap_check
        combo = self.basemap_combo
        check.blockSignals(True)
        try:
            check.setChecked(active is not None)
        finally:
            check.blockSignals(False)
        if active is not None:
            index = combo.findData(active.key)
            if index >= 0 and combo.currentData() != active.key:
                combo.blockSignals(True)
                try:
                    combo.setCurrentIndex(index)
                finally:
                    combo.blockSignals(False)
            basemap.sync()
            self._apply_basemap_isoline_style()
            # Инверсия хранится в слое подложки: после открытия проекта
            # галка остаётся в том же виде, в каком её оставили.
            inversion = basemap.label_inversion_enabled()
            self.basemap_invert_check.blockSignals(True)
            try:
                self.basemap_invert_check.setChecked(inversion)
            finally:
                self.basemap_invert_check.blockSignals(False)
            self.basemap_invert_check.setEnabled(True)
            if inversion:
                basemap.invert_labels()
                basemap.invert_symbols()
            # Прежнее состояние отмывки лежит в слое подложки: после
            # выключения подложки отмывка вернётся в прежний вид.
            self._hillshade_before_basemap = basemap.hillshade_state()
            # Так же хранится состояние раскраски уклонов.
            self._slope_before_basemap = basemap.slope_state()
        else:
            # Если слой подложки удалили вручную, вернуть обычные стили.
            basemap.remove()
            self._restore_isoline_style_after_basemap()
            self._apply_isoline_bold()
            self._hillshade_before_basemap = False
            self._slope_before_basemap = (False, False)
            self.basemap_invert_check.blockSignals(True)
            try:
                self.basemap_invert_check.setChecked(False)
            finally:
                self.basemap_invert_check.blockSignals(False)
            self.basemap_invert_check.setEnabled(False)
        combo.setEnabled(check.isChecked())
        self._update_hillshade_block()
        self._update_slope_block()
        self._update_isoline_controls()

    def _repaint_canvas(self):
        canvas = self._canvas()
        if canvas is not None:
            try:
                canvas.refresh()
            except Exception:
                pass

    def refresh(self):
        self._connect_root()
        self._connect_measure_dialogs()
        own = self.is_xtopo_project()
        self.setEnabled(own)
        self._update_tool_actions(own)
        if not own:
            self._style_layer = None
            # Закрытый проект: при следующем открытии вариант уклонов снова
            # подбирается по рельефу (данные могли переподготовить).
            self._baseline_project = None
            return
        file_name = QgsProject.instance().fileName()
        if file_name != self._baseline_project:
            self._baseline_project = file_name
            self._opacity_baseline = {}
            self._hillshade_baseline = {}
            self._isoline_color = None
            self._isoline_baseline = {}
            # Раскраску уклонов ставим по типу рельефа нового проекта;
            # ручной выбор пользователя в этом же проекте не трогаем.
            self._steep_variant_name = None
            variant = slope_style.choose_variant(
                slope_style.project_raster(file_name)
            )
            self._auto_steep_variant(variant)
            self._auto_isoline_density(variant)
            self._capture_hillshade_baseline()
        self._connect_style_layer()
        self._rebuild_rules()
        self._sync_from_project()
        self._sync_units_combo()
        self._sync_isoline_color()
        # Прямоугольник подписи атрибуции сжимается по тексту: в шаблоне
        # он широкий, чтобы длинная строка не переносилась.
        self._fit_copyright_label()
        # Уровень детализации для проекта берётся из списка панели: проект,
        # собранный старым шаблоном, может не иметь переменной вовсе.
        before = self.detail_combo.currentData()
        self._sync_detail_combo()
        if before == self.detail_combo.currentData():
            self._keep_project_clean(
                lambda: map_language.set_project_detail(
                    self.detail_combo.currentData()
                    or map_language.level_of_detail()
                )
            )
        # Размер текста: если переменной в проекте нет, ставим выбранный
        # в панели; существующее значение (в том числе 1.2 из старых
        # проектов) не перезаписываем.
        if not self._sync_text_size_combo():
            self._keep_project_clean(
                lambda: text_size.set_project_text_size(
                    self.text_size_combo.currentData() or text_size.percent()
                )
            )
        self._sync_basemap_state()

    def _keep_project_clean(self, action):
        """Выполняет действие, не оставляя проект изменённым.

        Переменные проекта добавляются и при открытии проекта: без
        явного действия пользователя вопрос «сохранить проект?» не
        должен появляться.
        """
        project = QgsProject.instance()
        try:
            was_dirty = project.isDirty()
        except Exception:
            was_dirty = False
        try:
            action()
        finally:
            try:
                project.setDirty(was_dirty)
            except Exception:
                pass

    def focus_first(self):
        widget = self.toolbar.widgetForAction(self.fit_action)
        if widget is not None:
            widget.setFocus()

    def _canvas(self):
        if self.iface is None:
            return None
        canvas = getattr(self.iface, "mapCanvas", None)
        if callable(canvas):
            return canvas()
        return canvas

    def _update_tool_actions(self, own):
        canvas = self._canvas() if own else None
        self._connect_canvas(canvas)
        self._sync_canvas_scale_bar(canvas)
        self.fit_action.setEnabled(canvas is not None)
        self.pan_action.setEnabled(canvas is not None)
        if canvas is None and self.pan_action.isChecked():
            self.pan_action.setChecked(False)

    def _sync_canvas_scale_bar(self, canvas):
        """Показывает шкалу масштаба только у проекта плагина."""
        if canvas is self._canvas_scale_bar_canvas:
            return
        self._dispose_canvas_scale_bar()
        if canvas is None:
            return
        self._canvas_scale_bar = CanvasScaleBar(canvas)
        self._canvas_scale_bar_canvas = canvas

    def _dispose_canvas_scale_bar(self):
        bar = self._canvas_scale_bar
        self._canvas_scale_bar = None
        self._canvas_scale_bar_canvas = None
        if bar is None:
            return
        try:
            bar.hide()
            bar.setParent(None)
            bar.deleteLater()
        except RuntimeError:
            pass

    def _connect_canvas(self, canvas):
        if canvas is self._canvas_object:
            return
        for widget in self._canvas_filter_widgets:
            try:
                widget.removeEventFilter(self)
            except Exception:
                pass
        self._canvas_filter_widgets = ()
        if self._canvas_object is not None:
            try:
                self._canvas_object.mapToolSet.disconnect(
                    self._map_tool_changed
                )
            except Exception:
                pass
        self._canvas_object = canvas
        if canvas is not None:
            widgets = [canvas]
            viewport = getattr(canvas, "viewport", None)
            if callable(viewport):
                widgets.append(viewport())
            for widget in widgets:
                widget.installEventFilter(self)
            self._canvas_filter_widgets = tuple(widgets)
            try:
                canvas.mapToolSet.connect(self._map_tool_changed)
            except Exception:
                pass

    def _connect_measure_dialogs(self):
        """Подключает слежение за окнами «Измерение» QGIS.

        Закрытие окна не снимает измерительный инструмент с холста:
        карта остаётся в режиме измерения, и перетаскивание не работает.
        Ловим закрытие окна и возвращаем «Перетаскивание карты».
        """
        if self.iface is None or self._measure_dialogs_connected:
            return
        try:
            window = self.iface.mainWindow()
        except Exception:
            return
        connected = False
        for dialog in window.findChildren(QDialog):
            try:
                name = dialog.metaObject().className()
            except Exception:
                continue
            if name != "QgsMeasureDialog":
                continue
            dialog.installEventFilter(self)
            # QgsMeasureTool создаёт окна измерения ещё до загрузки
            # плагинов и держит их скрытыми. Менять настройку проекта
            # при подключении нельзя: скрытое окно испортило бы новый
            # проект и вызвало вопрос «сохранить проект?» при старте.
            if dialog.isVisible():
                self._prefer_ellipsoid_measure(dialog)
            connected = True
        if connected:
            self._measure_dialogs_connected = True

    def _prefer_ellipsoid_measure(self, dialog=None):
        """Включает измерение по эллипсоиду WGS84.

        Проект остаётся в EPSG:3857 ради прежней картинки, а его метры на
        широте 62° вдвое длиннее земных.  Эллипсоидный режим даёт реальные
        расстояния; пользователь может переключить его обратно вручную.
        """
        if dialog is None:
            if self.iface is None:
                return
            try:
                window = self.iface.mainWindow()
            except Exception:
                return
            for candidate in window.findChildren(QDialog):
                if self._is_measure_dialog(candidate):
                    self._prefer_ellipsoid_measure(candidate)
            return
        # Готовый проект мог быть собран с Ellipsoid=NONE: без эллипсоида
        # даже режим «На эллипсоиде» считает по плоскости.  Меняем только
        # настройку измерения в памяти; картинка и стили не зависят от неё.
        project = QgsProject.instance()
        try:
            was_dirty = project.isDirty()
        except Exception:
            was_dirty = False
        changed = project.ellipsoid() in ("", "NONE")
        if changed:
            project.setEllipsoid("EPSG:7030")
            # Измерение не должно вызывать вопрос «сохранить проект?»:
            # флаг изменений возвращаем как был. Значение сохранится,
            # если пользователь всё равно сохранит проект.
            try:
                project.setDirty(was_dirty)
            except Exception:
                pass
        try:
            radio = dialog.findChild(QRadioButton, "mEllipsoidal")
        except Exception:
            radio = None
        if radio is not None and (changed or not radio.isChecked()):
            radio.setChecked(False)
            radio.setChecked(True)

    @staticmethod
    def _is_measure_dialog(widget):
        try:
            return widget.metaObject().className() == "QgsMeasureDialog"
        except Exception:
            return False

    @staticmethod
    def _is_measure_tool(tool):
        if tool is None:
            return False
        try:
            name = tool.metaObject().className()
        except Exception:
            return False
        return name.startswith("QgsMeasureTool") or name.startswith(
            "QgsMapToolMeasure"
        )

    @staticmethod
    def _is_identify_tool(tool):
        if tool is None:
            return False
        try:
            name = tool.metaObject().className()
        except Exception:
            return False
        return name.startswith("QgsMapToolIdentify")

    def _close_identify_results(self):
        """Закрывает панель QGIS «Результат определения».

        Панель остаётся висеть после того, как с инструмента определения
        переключились на другой: она занимает место и относится к уже
        неактивному инструменту.
        """
        if self.iface is None:
            return
        try:
            window = self.iface.mainWindow()
        except Exception:
            return
        dock = window.findChild(QDockWidget, "IdentifyResultsDock")
        if dock is None:
            return
        try:
            dock.close()
        except Exception:
            pass

    def eventFilter(self, obj, event):
        if (
            obj in getattr(self, "_canvas_filter_widgets", ())
            and event.type() == _enum(QEvent, "Type", "KeyPress")
            and event.key() == _enum(Qt, "Key", "Key_Escape")
            and self._cancel_sheet_tools()
        ):
            event.accept()
            return True
        if event.type() == QEvent.Close and self._is_measure_dialog(obj):
            # Инструмент снимается не сразу: проверяем холст, когда
            # обработка закрытия окна закончится.
            self._measure_dialog_timer.start(0)
        elif event.type() == QEvent.Show and self._is_measure_dialog(obj):
            # Окна измерения существуют с самого старта QGIS, но скрыты.
            # Включаем эллипсоид, только когда пользователь открыл окно.
            self._prefer_ellipsoid_measure(obj)
        return super().eventFilter(obj, event)

    def _cancel_sheet_tools(self):
        """Esc выключает «Добавить»/«Изменить» и возвращает прокрутку."""
        active = (
            self.add_sheet_button.isChecked()
            or self.edit_sheet_button.isChecked()
        )
        if not active:
            return False
        if self.add_sheet_button.isChecked():
            self.add_sheet_button.setChecked(False)
        if self.edit_sheet_button.isChecked():
            self.edit_sheet_button.setChecked(False)
        self._activate_pan()
        return True

    def _measure_dialog_closed(self):
        """Возвращает перетаскивание после закрытия окна «Измерение»."""
        canvas = self._canvas()
        if canvas is None:
            return
        try:
            tool = canvas.mapTool()
        except Exception:
            return
        if not self._is_measure_tool(tool):
            return
        self._activate_pan()

    def _trigger_qgis_action(self, object_name):
        """Включает штатный инструмент QGIS по имени его действия.

        Инструменты измерения и определения объектов живут в самом QGIS
        (QgsMapToolMeasure, QgsMapToolIdentify) и в Python-обёртках QGIS
        3.44 недоступны, поэтому вызывается готовое действие главного
        окна: пользователь получает ровно инструмент QGIS.
        """
        if object_name.startswith("mActionMeasure"):
            self._connect_measure_dialogs()
        iface = self.iface
        if iface is None:
            return False
        try:
            window = iface.mainWindow()
        except Exception:
            return False
        for action in window.findChildren(QAction):
            if action.objectName() == object_name:
                action.trigger()
                if object_name.startswith("mActionMeasure"):
                    # Окно измерения создаётся внутри trigger(); включаем
                    # эллипсоид после возврата в цикл событий.
                    QTimer.singleShot(0, self._prefer_ellipsoid_measure)
                return True
        return False

    def fit_to_screen(self):
        canvas = self._canvas()
        if canvas is None:
            return
        if not fit_project_extent(self.iface, zoom=1.0) and hasattr(self.iface, "zoomFull"):
            try:
                self.iface.zoomFull()
            except Exception:
                pass

    def _toggle_pan(self, checked):
        if self._tool_syncing:
            return
        canvas = self._canvas()
        if canvas is None:
            return
        if checked:
            if self._pan_tool is None:
                self._pan_tool = QgsMapToolPan(canvas)
            canvas.setMapTool(self._pan_tool)
        elif self._pan_tool is not None:
            canvas.unsetMapTool(self._pan_tool)

    def _activate_pan(self):
        """Принудительно включает «Перетаскивание карты».

        Нужно там, где инструмент остался без управления: после очистки
        листов атласа и после закрытия окна «Измерение» карта иначе
        остаётся без прокрутки. Возвращаем штатное перетаскивание.
        """
        canvas = self._canvas()
        if canvas is None:
            return
        if self._pan_tool is None:
            self._pan_tool = QgsMapToolPan(canvas)
        # Галочку ставим без обработчика: инструмент назначаем сами.
        self._tool_syncing = True
        try:
            self.pan_action.setChecked(True)
        finally:
            self._tool_syncing = False
        canvas.setMapTool(self._pan_tool)

    def _map_tool_changed(self, new_tool, old_tool):
        if self._is_identify_tool(old_tool) and not self._is_identify_tool(
            new_tool
        ):
            self._close_identify_results()
        if (
            self._pan_tool is not None
            and new_tool is not self._pan_tool
            and self.pan_action.isChecked()
        ):
            self._tool_syncing = True
            self.pan_action.setChecked(False)
            self._tool_syncing = False
        if (
            self._sheet_tool is not None
            and new_tool is not self._sheet_tool
            and self.add_sheet_button.isChecked()
        ):
            self._tool_syncing = True
            self.add_sheet_button.setChecked(False)
            self._tool_syncing = False
        if (
            self._edit_sheet_tool is not None
            and new_tool is not self._edit_sheet_tool
            and self.edit_sheet_button.isChecked()
        ):
            self._tool_syncing = True
            self.edit_sheet_button.setChecked(False)
            self._tool_syncing = False
            self._set_active_sheet(None)

    def _connect_root(self):
        root = QgsProject.instance().layerTreeRoot()
        if root is self._root:
            return
        if self._root is not None:
            try:
                self._root.visibilityChanged.disconnect(
                    self._on_tree_visibility
                )
            except Exception:
                pass
        self._root = root
        if root is not None:
            root.visibilityChanged.connect(self._on_tree_visibility)

    def _connect_style_layer(self):
        layer = self._layer(ISOLINES_LAYER)
        if layer is self._style_layer:
            return
        if self._style_layer is not None:
            try:
                for name in ("rendererChanged", "styleChanged"):
                    signal = getattr(self._style_layer, name, None)
                    if signal is None:
                        continue
                    try:
                        signal.disconnect(self._on_layer_style_changed)
                    except Exception:
                        pass
            except RuntimeError:
                pass
        self._style_layer = layer
        if layer is None:
            return
        for name in ("rendererChanged", "styleChanged"):
            signal = getattr(layer, name, None)
            if signal is None:
                continue
            try:
                signal.connect(self._on_layer_style_changed)
            except Exception:
                pass

    def _on_tree_visibility(self, _node):
        self._sync_from_project()

    def _on_layer_style_changed(self, *_args):
        self._sync_from_project()

    def _layer(self, name):
        for layer in QgsProject.instance().mapLayersByName(name):
            if layer is not None:
                return layer
        return None

    def _isoline_source_layer(self):
        """Слой, с которого читаются правила кратностей.

        Подробный слой — основной; если в старом проекте его нет,
        берётся обзорный или ледниковый.
        """
        for name in ALL_ISOLINE_LAYERS:
            layer = self._layer(name)
            if layer is not None:
                return layer
        return None

    def _layer_node(self, layer):
        root = QgsProject.instance().layerTreeRoot()
        return root.findLayer(layer.id()) if root is not None else None

    def _layer_visible(self, name):
        layer = self._layer(name)
        if layer is None:
            return False
        node = self._layer_node(layer)
        if node is not None:
            return node.itemVisibilityChecked()
        return False

    def _set_layer_visible(self, name, visible):
        layer = self._layer(name)
        if layer is None:
            return
        node = self._layer_node(layer)
        if node is not None:
            node.setItemVisibilityChecked(bool(visible))

    def _sync_from_project(self):
        if self._syncing:
            return
        self._syncing = True
        try:
            self._update_steep_variants()
            self._update_hillshade_variants()
            available = {name: self._layer(name) is not None for name in LAYER_NAMES}
            visible = {name: self._layer_visible(name) for name in LAYER_NAMES}
            # Раскраска уклонов — семейство слоёв: в проекте может быть
            # несколько вариантов окраски, показывается только один.
            steep_names = self._steep_variant_names()
            available[STEEP_LAYER] = bool(steep_names)
            self._sync_steep_state()
            active = self._active_steep_layer()
            visible[STEEP_LAYER] = (
                self._layer_visible(active) if active else False
            )
            # Отмывка рельефа — тоже семейство слоёв с общей подложкой.
            hillshade_names = self._hillshade_variant_names()
            available[HILLSHADE_LAYER] = bool(hillshade_names)
            self._sync_hillshade_state()
            active_hillshade = self._active_hillshade_layer()
            visible[HILLSHADE_LAYER] = (
                self._layer_visible(active_hillshade)
                if active_hillshade else False
            )
            for box, name in self._layer_boxes:
                box.setEnabled(available[name])
                box.setChecked(visible[name])
            isolines_available = any(
                self._layer(name) is not None
                for name in ALL_ISOLINE_LAYERS
            )
            isolines_visible = any(
                self._layer_visible(name)
                for name in ALL_ISOLINE_LAYERS
            )
            self.isolines_check.setEnabled(isolines_available)
            self.isolines_check.setChecked(isolines_visible)
            nature = self._layer(NATURE_RESERVE_LAYER)
            self.nature_reserve_labels_check.setEnabled(
                nature is not None
                and nature.labeling() is not None
                and self.nature_reserve_check.isChecked()
            )
            self.nature_reserve_labels_check.setChecked(
                nature is not None and nature.labelsEnabled()
            )
            self._sync_opacity_sliders()
            self._update_steep_variant_state()
            self._update_hillshade_variant_state()
            self._update_rule_checks(any(
                self._layer(name) is not None for name in ISOLINE_LAYERS
            ))
            self._sync_isoline_rules()
            self._sync_isoline_density()
            self._update_isoline_controls()
            # Подложка запрещает отмывку и раскраску уклонов: галки нельзя
            # включить, пока подложка стоит.
            self._update_hillshade_block()
            self._update_slope_block()
            self.access_check.blockSignals(True)
            self.access_check.setChecked(access_restrictions_visible())
            self.access_check.blockSignals(False)
            self.surface_integrity_check.blockSignals(True)
            self.surface_integrity_check.setChecked(
                surface_integrity_coloring()
            )
            self.surface_integrity_check.blockSignals(False)
        finally:
            self._syncing = False

    def _update_rule_checks(self, layer_available):
        active = self._rule_states()
        enabled = layer_available and self.isolines_check.isChecked()
        for box, label in self._rule_checks:
            box.setEnabled(
                enabled and self._rule_available.get(label, True)
            )
            if label in active:
                box.setChecked(active[label])

    def _fill_isoline_density_combo(self):
        """Заполняет список плотности, сохраняя текущий режим."""
        combo = self.isolines_density_combo
        current = combo.currentData() or isoline_density.DEFAULT
        combo.blockSignals(True)
        try:
            combo.clear()
            for name in isoline_density.DENSITIES:
                combo.addItem(i18n.tr(isoline_density.LABELS[name]), name)
            index = combo.findData(current)
            combo.setCurrentIndex(max(0, index))
        finally:
            combo.blockSignals(False)
        combo.setToolTip(
            i18n.tr(
                "Плотность изолиний: как долго подробные горизонтали "
                "остаются на карте при уменьшении масштаба. На равнинах "
                "выбирается автоматически по крутизне склонов; выбор "
                "можно изменить"
            )
        )
        metrics = combo.fontMetrics()
        width = max(
            (metrics.horizontalAdvance(combo.itemText(i))
             for i in range(combo.count())),
            default=0,
        )
        combo.setFixedWidth(max(90, width + 34))
        combo.setFixedHeight(22)

    def _isoline_density_scales(self):
        """Текущие верхние пороги уровней из основного слоя изолиний."""
        layer = self._isoline_source_layer()
        renderer = layer.renderer() if layer is not None else None
        if not isinstance(renderer, QgsRuleBasedRenderer):
            return {}
        scales = {}
        for rule in renderer.rootRule().children():
            try:
                level = int(rule.label().strip())
            except ValueError:
                continue
            if level in isoline_density.RENDER_SCALE:
                scales[level] = rule.minimumScale()
        return scales

    def _sync_isoline_density(self):
        """Показывает сохранённый или вычисленный режим плотности."""
        value = isoline_density.project_density()
        if value is None:
            value = isoline_density.density_from_scales(
                self._isoline_density_scales()
            )
        value = value or isoline_density.DEFAULT
        combo = self.isolines_density_combo
        if combo.currentData() != value:
            combo.blockSignals(True)
            try:
                combo.setCurrentIndex(max(0, combo.findData(value)))
            finally:
                combo.blockSignals(False)

    def _isolines_at_template_scales(self):
        """Правила ещё совпадают с шаблоном, а не настроены вручную."""
        layers = [
            self._layer(name) for name in ALL_ISOLINE_LAYERS
        ]
        layers = [layer for layer in layers if layer is not None]
        if not layers:
            return False
        for layer in layers:
            renderer = layer.renderer()
            if not isinstance(renderer, QgsRuleBasedRenderer):
                return False
            for rule in renderer.rootRule().children():
                try:
                    level = int(rule.label().strip())
                except ValueError:
                    continue
                if level == 200:
                    if int(round(rule.minimumScale())) != 0:
                        return False
                    continue
                base = isoline_density.RENDER_SCALE.get(level)
                if base and int(round(rule.minimumScale())) != base:
                    return False
            labeling = layer.labeling()
            if isinstance(labeling, QgsRuleBasedLabeling):
                for rule in labeling.rootRule().children():
                    try:
                        level = int(rule.description().strip())
                    except ValueError:
                        continue
                    base = isoline_density.LABEL_SCALE.get(level)
                    if base and int(round(rule.minimumScale())) != base:
                        return False
        return True

    def _apply_isoline_density(self, value, persist=True):
        """Меняет верхние масштабные пороги правил всех слоёв изолиний."""
        name = isoline_density.normalize(value) or isoline_density.DEFAULT
        changed_layers = []
        for layer_name in ALL_ISOLINE_LAYERS:
            layer = self._layer(layer_name)
            if layer is None:
                continue
            changed = False
            renderer = layer.renderer()
            if isinstance(renderer, QgsRuleBasedRenderer):
                for rule in renderer.rootRule().children():
                    try:
                        level = int(rule.label().strip())
                    except ValueError:
                        continue
                    if level == 200:
                        # В «Очень редко» 200-е остаются только до 1:600000,
                        # на самом обзорном диапазоне — лишь 1000-е.
                        enabled = (
                            rule.active()
                            and rule.maximumScale()
                            < isoline_density.VERY_SPARSE_200_SCALE
                        )
                        limit = isoline_density.VERY_SPARSE_200_SCALE
                        if name == isoline_density.VERY_SPARSE:
                            target = (enabled, limit, 0)
                        else:
                            target = (
                                True,
                                0,
                                0 if enabled else limit,
                            )
                        current = (
                            rule.active(),
                            int(round(rule.minimumScale())),
                            int(round(rule.maximumScale())),
                        )
                        if current != target:
                            rule.setActive(target[0])
                            rule.setMinimumScale(float(target[1]))
                            rule.setMaximumScale(float(target[2]))
                            changed = True
                        continue
                    base = isoline_density.RENDER_SCALE.get(level)
                    if not base:
                        continue
                    target = isoline_density.scaled(base, name)
                    if int(round(rule.minimumScale())) != target:
                        rule.setMinimumScale(float(target))
                        changed = True
            labeling = layer.labeling()
            if isinstance(labeling, QgsRuleBasedLabeling):
                for rule in labeling.rootRule().children():
                    try:
                        level = int(rule.description().strip())
                    except ValueError:
                        continue
                    base = isoline_density.LABEL_SCALE.get(level)
                    if not base:
                        continue
                    target = isoline_density.scaled(base, name)
                    if int(round(rule.minimumScale())) != target:
                        rule.setMinimumScale(float(target))
                        changed = True
            if changed:
                changed_layers.append(layer)
        if persist:
            isoline_density.set_project_density(name)
        combo = self.isolines_density_combo
        if combo.currentData() != name:
            combo.blockSignals(True)
            try:
                combo.setCurrentIndex(max(0, combo.findData(name)))
            finally:
                combo.blockSignals(False)
        for layer in changed_layers:
            _repaint_layer(layer)
        return bool(changed_layers)

    def _isoline_density_changed(self, _index=None):
        if self._syncing:
            return
        value = self.isolines_density_combo.currentData()
        if not value:
            return
        self._syncing = True
        try:
            self._apply_isoline_density(value)
            self._sync_isoline_density()
            self._update_isoline_controls()
        finally:
            self._syncing = False

    def _auto_isoline_density(self, variant):
        """Один раз при открытии проекта выбирает плотность по рельефу."""
        if variant is None:
            return
        if isoline_density.project_density() is not None:
            return
        if not self._isolines_at_template_scales():
            return
        value = isoline_density.choose_density(variant)
        if value is None:
            return
        self._keep_project_clean(
            lambda: self._apply_isoline_density(value)
        )

    def _rule_states(self):
        layer = self._isoline_source_layer()
        if layer is None:
            return {}
        renderer = layer.renderer()
        if not isinstance(renderer, QgsRuleBasedRenderer):
            return {}
        return {
            rule.label().strip(): self._rule_state(rule)
            for rule in renderer.rootRule().children()
        }

    @staticmethod
    def _rule_state(rule):
        """Состояние галочки кратности.

        Правило 200 м остаётся активным и при снятой галочке: на масштабе
        мельче 1:600 000 200-е изолинии показываются принудительно.
        Поэтому для него состояние читается по верхней границе масштаба,
        а не по active().
        """
        try:
            value = int(rule.label().strip())
        except ValueError:
            return rule.active()
        if value == 200:
            return rule.active() and rule.maximumScale() < 600000
        return rule.active()

    def _rebuild_rules(self):
        while self.rules_layout.count():
            item = self.rules_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._rule_checks = []
        layer = self._isoline_source_layer()
        renderer = layer.renderer() if layer is not None else None
        if not isinstance(renderer, QgsRuleBasedRenderer):
            self.rules_container.setVisible(False)
            self.rules_title.setVisible(False)
            self.isolines_density_row.setVisible(False)
            return
        self.isolines_density_row.setVisible(True)
        rules = []
        for rule in renderer.rootRule().children():
            label = rule.label().strip()
            try:
                value = int(label)
            except ValueError:
                continue
            rules.append((value, label, self._rule_state(rule)))
        if not rules:
            self.rules_container.setVisible(False)
            self.rules_title.setVisible(False)
            self.isolines_density_row.setVisible(False)
            return
        rules.sort()
        self._rule_available = self._available_rule_labels(layer, rules)
        for index, (value, label, active) in enumerate(rules):
            box = QCheckBox(f"{value} м", self.rules_container)
            box.setChecked(active)
            box.toggled.connect(
                lambda checked, rule_label=label: self._rule_toggled(
                    rule_label, checked
                )
            )
            self.rules_layout.addWidget(box, index // 4, index % 4)
            self._rule_checks.append((box, label))
        self.rules_title.setVisible(True)
        self.rules_container.setVisible(True)

    def _available_rule_labels(self, layer, rules):
        """Уровни изолиний, для которых в данных есть объекты.

        Проверка идёт через фильтр провайдера: объекты отбираются в самом
        слое, без обхода в Python.  Раньше слой читался целиком, если
        какого-то уровня в данных нет (1000 м на равнине) — это секунды
        зависания в GUI-потоке при открытии проекта.
        """
        labels = [label for _value, label, _active in rules]
        root = layer.renderer().rootRule()
        expressions = {}
        for rule in root.children():
            label = rule.label().strip()
            if label not in labels:
                continue
            text = rule.filterExpression().strip()
            if not text:
                expressions[label] = None
                continue
            expression = QgsExpression(text)
            if expression.hasParserError():
                expressions[label] = None
                continue
            expressions[label] = expression
        found = {
            label: expressions.get(label, None) is None for label in labels
        }
        for label, expression in expressions.items():
            if expression is None:
                continue
            found[label] = self._rule_has_features(layer, expression)
        return found

    def _rule_has_features(self, layer, expression):
        """Есть ли в слое объекты, подходящие под фильтр правила."""
        request = QgsFeatureRequest()
        request.setFilterExpression(expression.expression())
        # Одного объекта достаточно: уровень есть в данных или нет.
        request.setLimit(1)
        try:
            for _feature in layer.getFeatures(request):
                return True
        except Exception:
            # Провайдер не понял выражение: ищем сами, но не дольше
            # предела — иначе слой читается целиком.
            return self._rule_has_features_slow(layer, expression)
        return False

    def _rule_has_features_slow(self, layer, expression):
        """Поиск объекта по выражению в обход слоя (с пределом)."""
        request = QgsFeatureRequest()
        context = layer.createExpressionContext()
        started = time.monotonic()
        for index, feature in enumerate(layer.getFeatures(request)):
            if index >= RULE_SCAN_LIMIT:
                return False
            if time.monotonic() - started > RULE_SCAN_SECONDS:
                return False
            context.setFeature(feature)
            try:
                if bool(expression.evaluate(context)):
                    return True
            except Exception:
                return False
        return False

    def _rule_toggled(self, label, checked):
        if self._syncing:
            return
        layer = self._isoline_source_layer()
        if layer is None:
            return
        renderer = layer.renderer()
        if not isinstance(renderer, QgsRuleBasedRenderer):
            return
        values = self._rule_values()
        if not values:
            return
        try:
            value = int(label)
        except ValueError:
            return
        states = self._rule_states()
        current = {
            item for item, name in values.items() if states.get(name)
        }
        target = self._rule_target(checked, value, current)
        self._syncing = True
        try:
            self._set_rule_states(renderer, values, target)
            self._sync_isoline_rules()
            self._update_rule_checks(True)
        finally:
            self._syncing = False

    def _sync_isoline_rules(self):
        """Приводит правила всех слоёв изолиний к одному состоянию.

        Галочки «Кратность» относятся к подробным, обзорным и ледниковым
        слоям: они рисуются одинаковыми интервалами.
        """
        states = self._rule_states()
        if not states:
            return False
        changed_layers = []
        for name in ALL_ISOLINE_LAYERS:
            layer = self._layer(name)
            renderer = layer.renderer() if layer is not None else None
            if not isinstance(renderer, QgsRuleBasedRenderer):
                continue
            changed = False
            for rule in renderer.rootRule().children():
                label = rule.label().strip()
                if label not in states:
                    continue
                if self._rule_state(rule) != states[label]:
                    self._apply_rule_state(rule, states[label])
                    changed = True
            if changed:
                changed_layers.append(layer)
        for layer in changed_layers:
            layer.triggerRepaint()
            try:
                layer.emitStyleChanged()
            except Exception:
                pass
        return bool(changed_layers)

    def _rule_values(self):
        """Кратности, доступные в слое изолиний: {значение: подпись правила}."""
        layer = self._isoline_source_layer()
        renderer = layer.renderer() if layer is not None else None
        if not isinstance(renderer, QgsRuleBasedRenderer):
            return {}
        values = {}
        for rule in renderer.rootRule().children():
            label = rule.label().strip()
            try:
                values[int(label)] = label
            except ValueError:
                continue
        return values

    def _rule_target(self, checked, value, current):
        """Набор включённых кратностей после действия пользователя.

        Уровни независимы: включение 5 не трогает 10 и 50, выключение
        убирает только этот уровень. Видимость по масштабам задают
        правила, а не набор галочек.
        """
        target = set(current)
        if checked:
            target.add(value)
        else:
            target.discard(value)
        return target

    @staticmethod
    def _apply_rule_state(rule, enabled):
        """Включить или выключить кратность.

        Правило 200 м не выключается: на масштабе мельче 1:600 000
        200-е изолинии показываются принудительно, даже если галочка
        снята. Снятая галочка лишь ограничивает правило этим диапазоном.
        """
        try:
            value = int(rule.label().strip())
        except ValueError:
            value = None
        if value == 200:
            if (
                isoline_density.project_density()
                == isoline_density.VERY_SPARSE
            ):
                rule.setActive(enabled)
                rule.setMinimumScale(
                    float(isoline_density.VERY_SPARSE_200_SCALE)
                    if enabled
                    else 0.0
                )
                rule.setMaximumScale(0.0)
                return
            rule.setActive(True)
            rule.setMinimumScale(0.0)
            rule.setMaximumScale(0.0 if enabled else 600000.0)
        else:
            rule.setActive(enabled)

    def _set_rule_states(self, renderer, values, target):
        labels = {values[value] for value in target}
        for rule in renderer.rootRule().children():
            label = rule.label().strip()
            if label not in values.values():
                continue
            self._apply_rule_state(rule, label in labels)
        layer = self._layer(ISOLINES_LAYER)
        if layer is not None:
            layer.triggerRepaint()
            try:
                layer.emitStyleChanged()
            except Exception:
                pass

    def _steep_variant_hint(self, name):
        """Порог уклона, с которого показывается вариант окраски.

        У каждого варианта своя классификация: «Горы» показывает крутые
        склоны, «Предгорья» — более пологие. Подсказка объясняет, почему
        на равнинной карте «Горы» могут выглядеть почти пустыми.

        Возвращает градусы (число) или None, если порог неизвестен.
        """
        layer = self._layer(name)
        if layer is None:
            return None
        try:
            renderer = layer.renderer()
            items = renderer.shader().rasterShaderFunction().colorRampItemList()
            minimum = float(items[0].value)
        except Exception:
            return None
        return int(round(minimum))

    def _steep_variant_hint_text(self, name):
        """Подсказка о пороге уклона на языке интерфейса."""
        minimum = self._steep_variant_hint(name)
        if minimum is None:
            return ""
        return i18n.trf("склоны круче {}°", minimum)

    def _steep_variant_names(self):
        """Слои-варианты крутых склонов, присутствующие в проекте.

        Сопоставление строго по полному имени слоя: в проекте встречаются
        и другие слои с суффиксом «var1», они вариантами не являются.
        """
        known = dict(STEEP_VARIANTS)
        known[STEEP_LAYER] = ""
        names = []
        try:
            layers = list(QgsProject.instance().mapLayers().values())
        except Exception:
            layers = []
        for layer in layers:
            name = layer.name()
            if name in known:
                names.append(name)
        order = {
            name: index for index, (name, _) in enumerate(STEEP_VARIANTS)
        }
        names.sort(key=lambda name: (order.get(name, len(order)), name))
        return names

    def _steep_variant_label(self, name):
        """Подпись варианта уклонов."""
        for layer_name, label in STEEP_VARIANTS:
            if layer_name == name:
                return label
        if name == STEEP_LAYER:
            return "Общий"
        return name

    def _active_steep_layer(self):
        """Выбранный вариант крутых склонов (имя слоя)."""
        names = self._steep_variant_names()
        if not names:
            return None
        if self._steep_variant_name in names:
            return self._steep_variant_name
        return names[0]

    def _auto_steep_variant(self, variant):
        """Ставит вариант уклонов по типу рельефа, не меняя саму опцию.

        Видимость слоёв не трогаем: в подготовленном проекте все варианты
        скрыты, а выбор применяется, когда пользователь включает раскраску.
        Номера 1–3 — горы, предгорья и равнины; шкала «Лавины» по
        рельефу не ставится, её выбирают вручную.
        """
        if variant is None:
            return
        name = STEEP_VARIANTS[variant - 1][0]
        if name in self._steep_variant_names():
            self._steep_variant_name = name

    def _update_steep_variants(self, force=False):
        """Приводит список вариантов уклонов в соответствие с проектом.

        Меню пересобирается только при смене набора слоёв: переключение
        видимости слоя в QGIS вызывает синхронизацию панели, и каждый раз
        заново создавать действия с лямбдами — лишняя работа.
        """
        names = self._steep_variant_names()
        current = self._steep_variant_name
        if current not in names:
            current = names[0] if names else None
        self._steep_variant_name = current
        if force or names != self._steep_variant_menu_names:
            self._steep_variant_menu_names = list(names)
            self.steep_variant_menu.clear()
            for name in names:
                label = self._steep_variant_label(name)
                action = self.steep_variant_menu.addAction(i18n.tr(label))
                action.setData(name)
                action.setCheckable(True)
                action.setChecked(name == current)
                hint = self._steep_variant_hint_text(name)
                if hint:
                    action.setToolTip(f"{i18n.tr(label)}: {hint}")
                action.triggered.connect(
                    lambda checked=False, layer_name=name:
                    self._steep_variant_changed(layer_name)
                )
        else:
            for action in self.steep_variant_menu.actions():
                action.setChecked(action.data() == current)
        self._update_steep_variant_button()
        self._update_steep_variant_state()

    def _update_steep_variant_button(self):
        """Текст кнопки: первая буква выбранного варианта."""
        name = self._steep_variant_name
        if not name:
            self.steep_variant_button.setText("")
            return
        label = self._steep_variant_label(name)
        # Стрелка вниз — крупным глифом прямо в тексте: штатный
        # индикатор меню у QToolButton слишком мелкий и в узкой панели
        # его почти не видно.
        self.steep_variant_button.setText(
            "(%s) ▼" % i18n.tr(label)[:1].upper()
        )
        hint = self._steep_variant_hint_text(name)
        tooltip = i18n.tr(
            "Вариант окраски уклонов: для гор, предгорий, равнин или "
            "лавинной опасности. Одновременно показывается только один "
            "вариант."
        )
        if hint:
            tooltip += " " + i18n.trf("Выбрано: {} — {}.", i18n.tr(label), hint)
        self.steep_variant_button.setToolTip(tooltip)

    def _update_steep_variant_state(self):
        """Вариант окраски уклонов доступен только при включённой опции.

        Пока «Раскр. уклонов» выключено, выбор заблокирован:
        выбирать окраску, которая не показывается, бессмысленно.
        """
        enabled = (
            self.steep_check.isChecked()
            and len(self._steep_variant_names()) > 1
        )
        self.steep_variant_button.setEnabled(enabled)
        self.steep_variant_button.setVisible(
            bool(self._steep_variant_names())
        )

    def _apply_steep_visibility(self, checked):
        """Показывает выбранный вариант уклонов, остальные скрывает."""
        active = self._active_steep_layer()
        for name in self._steep_variant_names():
            self._set_layer_visible(name, bool(checked) and name == active)

    def _set_steep_variant(self, name):
        """Выбирает вариант уклонов без обработчика (по состоянию проекта)."""
        if name not in self._steep_variant_names():
            return
        self._steep_variant_name = name
        for action in self.steep_variant_menu.actions():
            action.setChecked(action.data() == name)
        self._update_steep_variant_button()

    def _sync_steep_state(self):
        """Держит включённым только один вариант окраски уклонов."""
        names = self._steep_variant_names()
        if not names:
            return
        active = self._active_steep_layer()
        visible = [name for name in names if self._layer_visible(name)]
        if active is not None and active not in visible and len(visible) == 1:
            # Другой вариант включили в дереве слоёв QGIS — он и выбран.
            active = visible[0]
            self._set_steep_variant(active)
            self._apply_steep_opacity()
        if len(visible) > 1:
            for name in visible:
                if name != active:
                    self._set_layer_visible(name, False)

    def _apply_steep_opacity(self):
        """Переносит прозрачность со шкалы на выбранный вариант уклонов."""
        widget = self._opacity_widgets.get(STEEP_LAYER)
        slider = widget.property("slider") if widget is not None else None
        active = self._active_steep_layer()
        layer = self._layer(active) if active else None
        if slider is None or layer is None:
            return
        try:
            layer.setOpacity(slider.value() / 100.0)
        except Exception:
            return
        layer.triggerRepaint()
        try:
            layer.emitStyleChanged()
        except Exception:
            pass

    def _steep_toggled(self, checked):
        """Галочка «Раскр. уклонов» управляет выбранным вариантом."""
        if self._syncing:
            return
        self._syncing = True
        try:
            self._apply_steep_visibility(checked)
        finally:
            self._syncing = False
        self._update_steep_variant_state()
        self._sync_from_project()

    def _steep_variant_changed(self, name):
        """Выбор варианта уклонов из меню: показываем новый, остальные прячем."""
        if self._syncing:
            return
        self._steep_variant_name = name
        self._update_steep_variant_button()
        self._syncing = True
        try:
            self._apply_steep_visibility(self.steep_check.isChecked())
        finally:
            self._syncing = False
        self._apply_steep_opacity()
        self._sync_from_project()

    def _hillshade_variant_names(self):
        """Слои-варианты отмывки рельефа, присутствующие в проекте."""
        known = dict(HILLSHADE_VARIANTS)
        known[HILLSHADE_LAYER] = ""
        names = []
        try:
            layers = list(QgsProject.instance().mapLayers().values())
        except Exception:
            layers = []
        for layer in layers:
            name = layer.name()
            if name in known:
                names.append(name)
        order = {
            name: index for index, (name, _) in enumerate(HILLSHADE_VARIANTS)
        }
        names.sort(key=lambda name: (order.get(name, len(order)), name))
        return names

    def _hillshade_variant_label(self, name):
        """Подпись варианта отмывки."""
        for layer_name, label in HILLSHADE_VARIANTS:
            if layer_name == name:
                return label
        if name == HILLSHADE_LAYER:
            # Старый шаблон: единственный слой с текущей отмывкой.
            return "Вариант 2 (горы)"
        return name

    def _active_hillshade_layer(self):
        """Выбранный вариант отмывки (имя слоя)."""
        names = self._hillshade_variant_names()
        if not names:
            return None
        if self._hillshade_variant_name in names:
            return self._hillshade_variant_name
        return names[0]

    def _update_hillshade_variants(self, force=False):
        """Приводит список вариантов отмывки в соответствие с проектом.

        Как и у вариантов уклонов, меню пересобирается только при смене
        набора слоёв.
        """
        names = self._hillshade_variant_names()
        current = self._hillshade_variant_name
        if current not in names:
            current = names[0] if names else None
        self._hillshade_variant_name = current
        if force or names != self._hillshade_variant_menu_names:
            self._hillshade_variant_menu_names = list(names)
            self.hillshade_variant_menu.clear()
            for name in names:
                label = self._hillshade_variant_label(name)
                action = self.hillshade_variant_menu.addAction(i18n.tr(label))
                action.setData(name)
                action.setCheckable(True)
                action.setChecked(name == current)
                action.triggered.connect(
                    lambda checked=False, layer_name=name:
                    self._hillshade_variant_changed(layer_name)
                )
        else:
            for action in self.hillshade_variant_menu.actions():
                action.setChecked(action.data() == current)
        self._update_hillshade_variant_button()
        self._update_hillshade_variant_state()

    def _update_hillshade_variant_button(self):
        """Текст кнопки: номер выбранного варианта."""
        name = self._hillshade_variant_name
        if not name:
            self.hillshade_variant_button.setText("")
            return
        label = i18n.tr(self._hillshade_variant_label(name))
        digit = next((char for char in label if char.isdigit()), "")
        self.hillshade_variant_button.setText(
            f"({digit}) ▼" if digit else "▼"
        )
        tooltip = i18n.tr(
            "Вариант отмывки рельефа: равнины или горы. "
            "Одновременно показывается только один вариант."
        )
        tooltip += " " + i18n.trf("Выбрано: {}.", label)
        self.hillshade_variant_button.setToolTip(tooltip)

    def _update_hillshade_variant_state(self):
        """Вариант отмывки доступен только при включённой опции."""
        enabled = (
            self.hillshade_check.isChecked()
            and len(self._hillshade_variant_names()) > 1
        )
        self.hillshade_variant_button.setEnabled(enabled)
        self.hillshade_variant_button.setVisible(
            bool(self._hillshade_variant_names())
        )

    def _apply_hillshade_visibility(self, checked):
        """Показывает выбранный вариант отмывки, остальные скрывает."""
        active = self._active_hillshade_layer()
        for name in self._hillshade_variant_names():
            self._set_layer_visible(name, bool(checked) and name == active)

    def _set_hillshade_variant(self, name):
        """Выбирает вариант отмывки без обработчика (по состоянию проекта)."""
        if name not in self._hillshade_variant_names():
            return
        self._hillshade_variant_name = name
        for action in self.hillshade_variant_menu.actions():
            action.setChecked(action.data() == name)
        self._update_hillshade_variant_button()

    def _sync_hillshade_state(self):
        """Держит включённым только один вариант отмывки."""
        names = self._hillshade_variant_names()
        if not names:
            return
        active = self._active_hillshade_layer()
        visible = [name for name in names if self._layer_visible(name)]
        if active is not None and active not in visible and len(visible) == 1:
            # Другой вариант включили в дереве слоёв QGIS — он и выбран.
            active = visible[0]
            self._set_hillshade_variant(active)
        if len(visible) > 1:
            for name in visible:
                if name != active:
                    self._set_layer_visible(name, False)
        if active is not None and active not in self._hillshade_baseline:
            self._capture_hillshade_baseline()

    def _hillshade_toggled(self, checked):
        """Галочка «Затенение рельефа» управляет выбранным вариантом."""
        if self._syncing:
            return
        self._syncing = True
        try:
            self._apply_hillshade_visibility(checked)
        finally:
            self._syncing = False
        self._update_hillshade_variant_state()
        self._sync_from_project()

    def _hillshade_variant_changed(self, name):
        """Выбор варианта отмывки из меню."""
        if self._syncing:
            return
        self._hillshade_variant_name = name
        self._update_hillshade_variant_button()
        self._syncing = True
        try:
            self._apply_hillshade_visibility(self.hillshade_check.isChecked())
        finally:
            self._syncing = False
        if name not in self._hillshade_baseline:
            self._capture_hillshade_baseline()
        widget = self._opacity_widgets.get(HILLSHADE_LAYER)
        slider = widget.property("slider") if widget is not None else None
        if slider is not None:
            self._apply_hillshade_transparency(slider.value())
        self._sync_from_project()

    def _layer_box_toggled(self, name, checked):
        if self._syncing:
            return
        self._syncing = True
        try:
            self._set_layer_visible(name, checked)
            if name == ISOLINES_LAYER:
                # Контуры высот управляют подробными, обзорными
                # и ледниковыми изолиниями.
                for isolines_name in ALL_ISOLINE_LAYERS:
                    self._set_layer_visible(isolines_name, checked)
        finally:
            self._syncing = False
        self._sync_from_project()

    def _nature_reserve_labels_toggled(self, checked):
        if self._syncing:
            return
        layer = self._layer(NATURE_RESERVE_LAYER)
        if layer is None:
            return
        layer.setLabelsEnabled(bool(checked))
        layer.triggerRepaint()
        try:
            layer.emitStyleChanged()
        except Exception:
            pass
        self._sync_from_project()

    def _opacity_changed(self, layer_name, number, label):
        """Шкала прозрачности слоя рельефа."""
        label.setText(f"{number}%")
        if self._syncing:
            return
        if layer_name == HILLSHADE_LAYER:
            self._apply_hillshade_transparency(number)
            return
        target = self._opacity_target(layer_name)
        layer = self._layer(target) if target else None
        if layer is None:
            return
        try:
            layer.setOpacity(number / 100.0)
        except Exception:
            return
        layer.triggerRepaint()
        try:
            layer.emitStyleChanged()
        except Exception:
            pass

    def _opacity_target(self, layer_name):
        """Слой, к которому применяется прозрачность.

        Для крутых склонов это выбранный вариант окраски.
        """
        if layer_name == STEEP_LAYER:
            return self._active_steep_layer()
        if layer_name == HILLSHADE_LAYER:
            return self._active_hillshade_layer()
        return layer_name

    def _reset_opacity(self, layer_name):
        """Возвращает слою прозрачность из шаблона проекта."""
        widget = self._opacity_widgets.get(layer_name)
        slider = widget.property("slider") if widget is not None else None
        if slider is None:
            return
        if layer_name == HILLSHADE_LAYER:
            slider.setValue(HILLSHADE_DEFAULT)
            return
        target = self._opacity_target(layer_name)
        value = self._opacity_baseline.get(target)
        if value is None:
            value = self._opacity_baseline.get(layer_name)
        if value is None:
            return
        slider.setValue(value)

    def _capture_isoline_baseline(self):
        """Запоминает цвета линий и подписей изогипс из шаблона."""
        for name in ALL_ISOLINE_LAYERS:
            if name in self._isoline_baseline:
                continue
            layer = self._layer(name)
            if layer is None:
                continue
            self._isoline_baseline[name] = (
                _isoline_symbol_colors(layer),
                _isoline_label_styles(layer),
            )

    def _template_isoline_color(self):
        """Исходный цвет линий изогипс из шаблона automap.qgz."""
        styles = template_isoline_styles(ISOLINES_LAYER)
        colors = styles[0] if styles is not None else []
        if not colors:
            data = self._isoline_baseline.get(ISOLINES_LAYER)
            colors = data[0] if data else []
        for color in colors:
            if color is not None and color.alpha() > 0:
                return QColor(color)
        return None

    def _isoline_swatch_color(self):
        if self._isoline_color is not None:
            return QColor(self._isoline_color)
        layer = self._layer(ISOLINES_LAYER)
        if layer is not None:
            for color in _isoline_symbol_colors(layer):
                if color is not None and color.alpha() > 0:
                    return QColor(color)
        template = self._template_isoline_color()
        return template if template is not None else QColor(64, 64, 64)

    def _reset_available(self, enabled):
        """Сброс нужен, если цвет выбран или проект уже перекрашен."""
        if not enabled:
            return False
        if self._isoline_color is not None:
            return True
        layer = self._layer(ISOLINES_LAYER)
        return layer is not None and isoline_styles_differ(layer)

    def _basemap_isoline_layers(self):
        layers = []
        for name in ALL_ISOLINE_LAYERS:
            layer = self._layer(name)
            if layer is not None:
                layers.append(layer)
        return layers

    def _basemap_state(self, key):
        for layer in self._basemap_isoline_layers():
            value = layer.customProperty(key)
            if value is not None:
                return str(value)
        return None

    def _set_basemap_state(self, key, value):
        for layer in self._basemap_isoline_layers():
            layer.setCustomProperty(key, value)

    def _clear_basemap_state(self, key):
        for layer in self._basemap_isoline_layers():
            layer.removeCustomProperty(key)

    def _custom_isoline_color(self):
        """Цвет изогипс, который надо вернуть после подложки."""
        if self._isoline_color is not None:
            return QColor(self._isoline_color)
        for layer in self._basemap_isoline_layers():
            styles = template_isoline_styles(layer.name())
            colors = _isoline_symbol_colors(layer)
            if styles is not None and colors == styles[0]:
                continue
            if styles is None and not isoline_styles_differ(layer):
                continue
            for color in colors:
                if color is not None and color.alpha() > 0:
                    return QColor(color)
        return None

    def _capture_basemap_isoline_state(self):
        """Запоминает ширину и цвет изогипс до принудительной подложки."""
        if not self._basemap_isoline_layers():
            return
        if self._basemap_state(BASEMAP_WIDTH_PROPERTY) is None:
            self._set_basemap_state(
                BASEMAP_WIDTH_PROPERTY,
                "1" if isolines_width_doubled() else "0",
            )
        if self._basemap_state(BASEMAP_COLOR_PROPERTY) is None:
            color = self._custom_isoline_color()
            self._set_basemap_state(
                BASEMAP_COLOR_PROPERTY,
                color.name(QColor.HexArgb) if color is not None else "",
            )

    def _apply_basemap_isoline_style(self):
        """Зелёные изогипсы со светлыми подписями.

        Подложка переключает цвет автоматически, но выбор пользователя
        не отменяет: если цвет поменяли вручную, подложка его больше
        не трогает.  Ширину подложка не меняет вовсе — двойная ширина
        контуров остаётся выбором пользователя.
        """
        project = QgsProject.instance()
        if basemap.active_source(project) is None:
            return False
        layers = self._basemap_isoline_layers()
        if not layers:
            return False
        self._capture_basemap_isoline_state()
        forced = self._basemap_overrides()
        # Ширина изолиний — выбор пользователя: подложка её не трогает.
        bold = isolines_width_doubled(project)
        if "color" in forced:
            # Цвет выбрал пользователь: подложка его не меняет, но
            # подписи оставляем светлыми — на снимке тёмные не видно.
            color = QColor(self._basemap_state(BASEMAP_COLOR_PROPERTY) or "")
            if not color.isValid():
                color = self._isoline_color
            if color is None:
                color = self._custom_isoline_color()
        else:
            color = QColor(BASEMAP_ISOLINE_COLOR)
        if color is not None:
            for layer in layers:
                apply_isoline_color(layer, color, light=True, bold=bold)
        self._basemap_isoline_forced = True
        return True

    def _basemap_overrides(self):
        """Что из ширины и цвета изогипс поменял пользователь сам."""
        value = self._basemap_state(BASEMAP_OVERRIDE_PROPERTY) or ""
        return {part for part in value.split(",") if part}

    def _mark_isoline_override(self, part):
        """Помечает ширину или цвет изогипс изменёнными пользователем.

        Пометка живёт в свойстве слоя, поэтому переживает и выключение
        подложки, и перезагрузку проекта: подложка больше не переключает
        то, что пользователь выбрал сам.
        """
        forced = self._basemap_overrides()
        forced.add(part)
        self._set_basemap_state(
            BASEMAP_OVERRIDE_PROPERTY, ",".join(sorted(forced))
        )

    def _clear_isoline_override(self, part):
        """Снимает пометку ручного выбора: снова действует автоматика."""
        forced = self._basemap_overrides()
        forced.discard(part)
        self._set_basemap_state(
            BASEMAP_OVERRIDE_PROPERTY, ",".join(sorted(forced))
        )

    def _restore_isoline_style_after_basemap(self):
        """Возвращает цвет и ширину изогипс после выключения подложки."""
        if (
            not self._basemap_isoline_forced
            and self._basemap_state(BASEMAP_WIDTH_PROPERTY) is None
            and self._basemap_state(BASEMAP_COLOR_PROPERTY) is None
        ):
            return False
        project = QgsProject.instance()
        width = self._basemap_state(BASEMAP_WIDTH_PROPERTY)
        if width is not None:
            set_isolines_width_doubled(width == "1", project)
        saved = self._basemap_state(BASEMAP_COLOR_PROPERTY)
        color = QColor(saved) if saved else None
        bold = isolines_width_doubled(project)
        for layer in self._basemap_isoline_layers():
            if color is not None and color.isValid():
                apply_isoline_color(layer, color, light=False, bold=bold)
            else:
                captured = self._isoline_baseline.get(layer.name())
                if captured is None:
                    captured = (
                        _isoline_symbol_colors(layer),
                        _isoline_label_styles(layer),
                    )
                colors, labels = isoline_reset_styles(layer, captured)
                restore_isoline_style(layer, colors, labels)
                apply_isoline_label_bold(layer, bold)
        self._clear_basemap_state(BASEMAP_WIDTH_PROPERTY)
        self._clear_basemap_state(BASEMAP_COLOR_PROPERTY)
        # Пометки ручного выбора остаются: подложка больше не переключает
        # то, что пользователь выбрал сам.
        self._basemap_isoline_forced = False
        return True

    def _apply_isoline_bold(self, project=None):
        """Подписи изогипс жирные, когда включена двойная ширина."""
        project = project or QgsProject.instance()
        bold = isolines_width_doubled(project)
        for layer in self._basemap_isoline_layers():
            apply_isoline_label_bold(layer, bold)

    def _update_isoline_controls(self):
        """Образец цвета, кнопки сброса и двойной ширины."""
        if not self._isoline_baseline and self._isoline_color is None:
            self._capture_isoline_baseline()
        layer = self._isoline_source_layer()
        enabled = layer is not None and self.isolines_check.isChecked()
        doubled = isolines_width_doubled()
        self.isolines_density_combo.setEnabled(enabled)
        self.isolines_density_label.setEnabled(enabled)
        self.isolines_width_button.setEnabled(enabled)
        self.isolines_width_button.blockSignals(True)
        self.isolines_width_button.setChecked(doubled)
        self.isolines_width_button.blockSignals(False)
        self._style_isoline_width_button(doubled)
        self.isolines_color_button.setEnabled(enabled)
        self.isolines_color_button.setIcon(
            color_swatch_icon(self._isoline_swatch_color())
        )
        self.isolines_color_reset.setEnabled(self._reset_available(enabled))

    def _access_toggled(self, checked):
        """Пунктир запретов доступа через переменную проекта."""
        if self._syncing:
            return
        set_access_restrictions_visible(bool(checked))

    def _surface_integrity_toggled(self, checked):
        """Раскраска дорог по качеству поверхности через переменную."""
        if self._syncing:
            return
        set_surface_integrity_coloring(bool(checked))

    def _isoline_width_toggled(self, checked):
        """Двойная ширина линий изогипс через переменную проекта."""
        self._style_isoline_width_button(checked)
        if self._syncing:
            return
        set_isolines_width_doubled(bool(checked))
        self._apply_isoline_bold()
        # Ширину выбрал пользователь: подложка больше её не меняет.
        self._set_basemap_state(
            BASEMAP_WIDTH_PROPERTY, "1" if checked else "0"
        )
        self._mark_isoline_override("width")
        for name in ALL_ISOLINE_LAYERS:
            layer = self._layer(name)
            if layer is not None:
                _repaint_layer(layer)

    def _style_isoline_width_button(self, checked):
        """Жирная надпись «2×» — заметный признак включённой ширины."""
        font = self.isolines_width_button.font()
        if font.bold() == bool(checked):
            return
        font.setBold(bool(checked))
        self.isolines_width_button.setFont(font)

    def _pick_isoline_color(self):
        color = QColorDialog.getColor(
            self._isoline_swatch_color(), self, "Цвет изогипс"
        )
        if not color.isValid():
            return
        self._set_isoline_color(color)

    def _set_isoline_color(self, color):
        self._capture_isoline_baseline()
        self._isoline_color = QColor(color)
        for name in ALL_ISOLINE_LAYERS:
            apply_isoline_color(self._layer(name), self._isoline_color)
        # Цвет выбрал пользователь: подложка больше его не меняет.
        self._set_basemap_state(
            BASEMAP_COLOR_PROPERTY,
            self._isoline_color.name(QColor.HexArgb),
        )
        self._mark_isoline_override("color")
        self._update_isoline_controls()

    def _reset_isoline_color(self):
        self._isoline_color = None
        self._capture_isoline_baseline()
        # Сброс возвращает автоматический выбор: подложка снова сама
        # переключает цвет изогипс.
        self._clear_isoline_override("color")
        self._set_basemap_state(BASEMAP_COLOR_PROPERTY, "")
        if basemap.active_source() is not None:
            self._apply_basemap_isoline_style()
        else:
            for name, captured in self._isoline_baseline.items():
                layer = self._layer(name)
                if layer is None:
                    continue
                colors, labels = isoline_reset_styles(layer, captured)
                restore_isoline_style(layer, colors, labels)
        self._update_isoline_controls()

    def _sync_isoline_color(self):
        """Возвращает выбранный цвет после перезагрузки слоёв проекта."""
        self._capture_isoline_baseline()
        if self._isoline_color is not None:
            for name in ALL_ISOLINE_LAYERS:
                apply_isoline_color(self._layer(name), self._isoline_color)
        self._update_isoline_controls()

    def _hillshade_ramp(self, layer=None):
        """Отрисовщик, шейдер и цветовая шкала слоя затенения рельефа."""
        if layer is None:
            layer = self._layer(self._active_hillshade_layer() or "")
        if layer is None:
            return None, None, None
        try:
            renderer = layer.renderer()
            shader = renderer.shader()
            function = shader.rasterShaderFunction()
        except Exception:
            return None, None, None
        if not isinstance(function, QgsColorRampShader):
            return None, None, None
        return renderer, shader, function

    def _capture_hillshade_baseline(self):
        """Запоминает прозрачность теней варианта из шаблона проекта."""
        layer = self._layer(self._active_hillshade_layer() or "")
        _, _, function = self._hillshade_ramp(layer)
        if layer is None or function is None:
            return
        try:
            alphas = [item.color.alpha() for item in function.colorRampItemList()]
        except Exception:
            return
        if alphas:
            self._hillshade_baseline[layer.name()] = alphas

    def _apply_hillshade_transparency(self, number):
        """Затемняет или осветляет тени рельефа.

        Прозрачность слоя ограничена единицей, поэтому плотность теней
        задаётся прозрачностью цветовой шкалы: 50% — исходный вид,
        меньше — темнее, больше — светлее.
        """
        layer = self._layer(self._active_hillshade_layer() or "")
        renderer, shader, function = self._hillshade_ramp(layer)
        if layer is None or renderer is None:
            return False
        try:
            items = function.colorRampItemList()
        except Exception:
            return False
        baseline = self._hillshade_baseline.get(layer.name())
        if not baseline or len(baseline) != len(items):
            return False
        updated = _ramp_items(items, baseline, number)
        # Меняем цветовую шкалу на месте: шейдер и функция принадлежат
        # отрисовщику, повторная установка привела бы к двойному удалению.
        function.setColorRampItemList(updated)
        layer.triggerRepaint()
        try:
            layer.emitStyleChanged()
        except Exception:
            pass
        return True

    def _hillshade_transparency(self):
        """Текущая прозрачность теней по цветовой шкале слоя."""
        layer = self._layer(self._active_hillshade_layer() or "")
        _, _, function = self._hillshade_ramp(layer)
        if layer is None or function is None:
            return None
        baseline = self._hillshade_baseline.get(layer.name())
        try:
            items = function.colorRampItemList()
        except Exception:
            return None
        if not baseline or len(baseline) != len(items):
            return None
        ratios = [
            item.color.alpha() / base
            for item, base in zip(items, baseline)
            if base
        ]
        if not ratios:
            return None
        factor = sum(ratios) / len(ratios)
        value = int(round(100.0 - HILLSHADE_DEFAULT * factor))
        return max(0, min(100, value))

    def _sync_opacity_sliders(self):
        """Показывает в шкалах прозрачность слоёв из проекта."""
        for layer_name, widget in getattr(self, "_opacity_widgets", {}).items():
            slider = widget.property("slider")
            label = widget.property("value_label")
            check_box = widget.property("check_box")
            reset_button = widget.property("reset_button")
            if slider is None or label is None:
                continue
            layer = self._layer(self._opacity_target(layer_name) or "")
            value = 100
            if layer_name == HILLSHADE_LAYER:
                active = self._active_hillshade_layer()
                if active and active not in self._hillshade_baseline:
                    self._capture_hillshade_baseline()
                value = self._hillshade_transparency()
                if value is None:
                    value = HILLSHADE_DEFAULT
            elif layer is not None:
                try:
                    value = int(round(layer.opacity() * 100))
                except Exception:
                    value = 100
            target = self._opacity_target(layer_name) or layer_name
            self._opacity_baseline.setdefault(target, value)
            self._opacity_baseline.setdefault(layer_name, value)
            slider.blockSignals(True)
            slider.setValue(max(0, min(100, value)))
            slider.blockSignals(False)
            label.setText(f"{value}%")
            enabled = layer is not None and (
                check_box is None or check_box.isChecked()
            )
            slider.setEnabled(enabled)
            label.setEnabled(enabled)
            if reset_button is not None:
                reset_button.setEnabled(
                    enabled and layer_name in self._opacity_baseline
                )
