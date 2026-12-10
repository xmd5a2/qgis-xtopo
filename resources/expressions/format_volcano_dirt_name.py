from qgis.core import *
from qgis.gui import *

try:
    from qgis_xtopo.core.volcano_names import clean_mud_volcano_name
except Exception:  # noqa: BLE001 - выражение не должно ломать шаблон
    def clean_mud_volcano_name(value):
        return "" if value is None else value


@qgsfunction(args='auto', group='Custom')
def format_volcano_dirt_name(name, feature, parent):
    """Подпись грязевого вулкана без типового оборота.

    Основная чистка выполняется при подготовке данных; выражение
    остаётся страховкой для уже собранных проектов и повторяет те же
    правила, включая исключение для «Малый грязевой вулкан Пугачево».
    """
    return clean_mud_volcano_name(name)
