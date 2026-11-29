from qgis.core import *
from qgis.gui import *
import re

# Число мест под палатки берётся из тега, а не из текста имени: при
# отрисовке подписи разбирать текст не нужно.
CAPACITY_FIELD = "capacity:tents"
# Значение количества мест: «10», «1-2», «5+».
CAPACITY_VALUE_RE = re.compile(r"^\d+(?:-\d+)?\+?$")


def _capacity(feature):
    """Количество мест из тега ``capacity:tents``; None — тега нет.

    Значение берётся как есть: диапазон («1-2») и «плюс» («5+»)
    показываются в подписи так же, как записаны в теге.
    """
    if feature is None:
        return None
    try:
        value = feature[CAPACITY_FIELD]
    except Exception:
        return None
    if value is None:
        return None
    text = str(value).strip()
    if not CAPACITY_VALUE_RE.match(text):
        return None
    return text


@qgsfunction(args='auto', group='Custom', handlesnull=True)
def format_camp_site_capacity(name, feature, parent):
    """Подпись кемпинга: «x5 (Название)», без названия — «x5»."""
    text = " ".join(str(name or "").split())
    count = _capacity(feature)
    if count is None:
        return text
    if not text:
        return "x%s" % count
    return "x%s (%s)" % (count, text)
