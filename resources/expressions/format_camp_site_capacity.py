from qgis.core import *
from qgis.gui import *
import re

# Число мест под палатки берётся из тега, а не из текста имени: при
# отрисовке подписи разбирать текст не нужно.
CAPACITY_FIELD = "capacity:tents"


def _capacity(feature):
    """Число мест из тега ``capacity:tents``; None — тега нет."""
    if feature is None:
        return None
    try:
        value = feature[CAPACITY_FIELD]
    except Exception:
        return None
    if value is None:
        return None
    digits = re.search(r"\d+", str(value))
    if not digits:
        return None
    count = int(digits.group(0))
    return count if count > 0 else None


@qgsfunction(args='auto', group='Custom', handlesnull=True)
def format_camp_site_capacity(name, feature, parent):
    """Подпись кемпинга: «x5 (Название)», без названия — «x5»."""
    text = " ".join(str(name or "").split())
    count = _capacity(feature)
    if count is None:
        return text
    if not text:
        return "x%d" % count
    return "x%d (%s)" % (count, text)
