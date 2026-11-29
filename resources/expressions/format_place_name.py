from qgis.core import *
from qgis.gui import *
import re

# Переменная проекта: 1 для «Местных названий», 0 для русского языка.
LOCAL_VARIABLE = "name_local"


def _has_cyrillic(text):
    """Есть ли в названии кириллические буквы."""
    return bool(re.search(r"[А-Яа-яЁё]", text or ""))


def _project_variable(name):
    try:
        scope = QgsExpressionContextUtils.projectScope(QgsProject.instance())
        return scope.variable(name)
    except Exception:
        return None


def _map_language_is_ru(name_pref_suf_lang, name_local=None):
    """Язык карты именно русский, а не «Местные названия».

    ``@name_pref_suf_lang`` равен ``ru`` и для местных названий: типовые
    слова сокращаются по-русски всегда. Отличить русскую карту от местной
    позволяет переменная ``@name_local``.
    """
    if str(name_pref_suf_lang or "").strip().lower() != "ru":
        return False
    if name_local is None:
        name_local = _project_variable(LOCAL_VARIABLE)
    local = str(name_local).strip().lower()
    return local not in ("1", "true")


# Типовые слова в названиях населённых пунктов и их сокращения.
# Правила применяются по очереди, каждое — только к границам слова,
# поэтому «Островского» не превращается в «о.ского».
PLACE_TYPE_WORDS = (
    ("санатория", "сан."),
    ("санаторий", "сан."),
    ("лесничества", "леснич."),
    ("лесничество", "леснич."),
    ("кордон", "корд."),
    ("участка", "уч."),
    ("участок", "уч."),
    ("имени", "им."),
    ("торфопредприятия", "торф."),
    ("торфопредприятие", "торф."),
    ("рыбопитомника", "рыб."),
    ("рыбопитомник", "рыб."),
    ("питомника", "пит."),
    ("питомник", "пит."),
    ("охотхозяйство", "охот."),
    ("охотхозяйства", "охот."),
    ("хозяйство", "хоз-во"),
    ("микрорайона", "мкр."),
    ("микрорайон", "мкр."),
    ("квартала", "кв."),
    ("квартал", "кв."),
    ("кутан", "кут."),
    ("район", "р-н"),
    ("станция", "ст."),
    ("полуостров", "п-ов."),
    ("пристань", "прист."),
    ("посёлок", "пос."),
    ("поселок", "пос."),
    ("урочища", "ур."),
    ("урочище", "ур."),
    ("долина", "дол."),
    ("поляна", "пол."),
    ("ущелье", "ущ."),
    ("застава", "заст."),
    ("озеро", "оз."),
    ("острова", "о-ва"),
    ("остров", "о."),
    ("болото", "бол."),
    ("зимник", "зим."),
    ("зимовка", "зим."),
    ("летник", "лет."),
    ("балка", "б."),
    ("овраг", "овр."),
    ("монастырь", "мон."),
    ("женский", "жен."),
    ("женская", "жен."),
    ("мужской", "муж."),
    ("мужская", "муж."),
    ("святой", "св."),
    ("святого", "св."),
    ("мыс", "м."),
    ("лагерь", "лаг."),
)

# Многословные названия: сокращаются целиком.
PLACE_PHRASES = (
    ("рабочий поселок", "раб. пос."),
    ("рабочий посёлок", "раб. пос."),
    ("жилой комплекс", "Ж/к"),
    ("дом отдыха", "д.о."),
    ("база отдыха", "б.о."),
    ("турбаза", "т/б"),
    ("турбазы", "т/б"),
    ("пионерлагерь", "пионерлаг."),
    ("альплагерь", "а/л"),
    ("садоводческое товарищество", "СТ"),
    ("коттеджный поселок", "КП"),
    ("коттеджный посёлок", "КП"),
)

# Признаки слова: буквы и цифры.
WORD_EDGE = r"0-9A-Za-zА-Яа-яЁё-"


def _word_rules():
    """Модуль ядра с общими правилами замены слов."""
    try:
        from qgis_xtopo.core import word_rules

        return word_rules
    except Exception:
        pass
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "core" / "word_rules.py"
    spec = importlib.util.spec_from_file_location(
        "qgis_xtopo_word_rules", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_RULES = _word_rules()

# Правила собраны один раз при загрузке модуля: выражений подписей на
# кадр тысячи, а правил в списках десятки.
PHRASE_RULES = _RULES.build_rules(PLACE_PHRASES)
TYPE_RULES = _RULES.build_rules(PLACE_TYPE_WORDS, skip_whole=True)


@qgsfunction(args='auto', group='Custom')
def format_place_name(name, population, name_pref_suf_lang, feature, parent):
    n = name

    if "name" == n.lower(): n = ""
    if "name ?" == n.lower(): n = ""

    low = n.lower()
    n, low, _folded = _RULES.apply_rules(n, PHRASE_RULES, low)
    n, low, _folded = _RULES.apply_rules(n, TYPE_RULES, low)

    if "верхняя" in low and " " in n and "." not in low: n = re.sub("верхняя","Верх.", n, flags=re.IGNORECASE)
    elif "верхний" in low and " " in n and "." not in low: n = re.sub("верхний","Верх.", n, flags=re.IGNORECASE)
    elif "верхние" in low and " " in n and "." not in low: n = re.sub("верхние","Верх.", n, flags=re.IGNORECASE)
    elif "верхнее" in low and " " in n and "." not in low: n = re.sub("верхнее","Верх.", n, flags=re.IGNORECASE)
    elif "средняя" in low and " " in n and "." not in low: n = re.sub("средняя","Средн.", n, flags=re.IGNORECASE)
    elif "средний" in low and " " in n and "." not in low: n = re.sub("средний","Средн.", n, flags=re.IGNORECASE)
    elif "средние" in low and " " in n and "." not in low: n = re.sub("средние","Средн.", n, flags=re.IGNORECASE)
    elif "среднее" in low and " " in n and "." not in low: n = re.sub("среднее","Средн.", n, flags=re.IGNORECASE)
    elif "красная" in low and " " in n and "." not in low: n = re.sub("красная","Кр.", n, flags=re.IGNORECASE)
    elif "красный" in low and " " in n and "." not in low: n = re.sub("красный","Кр.", n, flags=re.IGNORECASE)
    elif "красные" in low and " " in n and "." not in low: n = re.sub("красные","Кр.", n, flags=re.IGNORECASE)
    elif "красное" in low and " " in n and "." not in low: n = re.sub("красное","Кр.", n, flags=re.IGNORECASE)
    elif "старая" in low and " " in n and "." not in low: n = re.sub("старая","Стар.", n, flags=re.IGNORECASE)
    elif "старый" in low and " " in n and "." not in low: n = re.sub("старый","Стар.", n, flags=re.IGNORECASE)
    elif "старые" in low and " " in n and "." not in low: n = re.sub("старые","Стар.", n, flags=re.IGNORECASE)
    elif "старое" in low and " " in n and "." not in low: n = re.sub("старое","Стар.", n, flags=re.IGNORECASE)
    elif "нижняя" in low and " " in n and "." not in low: n = re.sub("нижняя","Ниж.", n, flags=re.IGNORECASE)
    elif "нижний" in low and " " in n and "." not in low: n = re.sub("нижний","Ниж.", n, flags=re.IGNORECASE)
    elif "нижние" in low and " " in n and "." not in low: n = re.sub("нижние","Ниж.", n, flags=re.IGNORECASE)
    elif "нижнее" in low and " " in n and "." not in low: n = re.sub("нижнее","Ниж.", n, flags=re.IGNORECASE)

    elif low.startswith('левая '): n = re.sub("^левая ","Лев. ", n, flags=re.IGNORECASE)
    elif low.startswith('левый '): n = re.sub("^левый ","Лев. ", n, flags=re.IGNORECASE)
    elif low.startswith('левые '): n = re.sub("^левые ","Лев. ", n, flags=re.IGNORECASE)
    elif low.startswith('левое '): n = re.sub("^левое ","Лев. ", n, flags=re.IGNORECASE)
    elif low.endswith(' левая'): n = re.sub(" левая$"," лев.", n, flags=re.IGNORECASE)
    elif low.endswith(' левый'): n = re.sub(" левый$"," лев.", n, flags=re.IGNORECASE)
    elif low.endswith(' левые'): n = re.sub(" левые$"," лев.", n, flags=re.IGNORECASE)
    elif low.endswith(' левое'): n = re.sub(" левое$", "лев.", n, flags=re.IGNORECASE)
    elif low.startswith('правая '): n = re.sub("^правая ","Прав. ", n, flags=re.IGNORECASE)
    elif low.startswith('правый '): n = re.sub("^правый ","Прав. ", n, flags=re.IGNORECASE)
    elif low.startswith('правые '): n = re.sub("^правые ","Прав. ", n, flags=re.IGNORECASE)
    elif low.startswith('правое '): n = re.sub("^правое ","Прав. ", n, flags=re.IGNORECASE)
    elif low.endswith(' правая'): n = re.sub(" правая$"," прав.", n, flags=re.IGNORECASE)
    elif low.endswith(' правый'): n = re.sub(" правый$"," прав.", n, flags=re.IGNORECASE)
    elif low.endswith(' правые'): n = re.sub(" правые$"," прав.", n, flags=re.IGNORECASE)
    elif low.endswith(' правое'): n = re.sub(" правое$", "прав.", n, flags=re.IGNORECASE)

    elif "малая" in low and " " in n: n = re.sub("малая","Мал.", n, flags=re.IGNORECASE)
    elif "малый" in low and " " in n: n = re.sub("малый","Мал.", n, flags=re.IGNORECASE)
    elif "малые" in low and " " in n and 'о-ва' not in n: n = re.sub("малые","Мал.", n, flags=re.IGNORECASE)
    elif "малое" in low and " " in n: n = re.sub("малое","Мал.", n, flags=re.IGNORECASE)
    elif "большая" in low and " " in n: n = re.sub("большая","Бол.", n, flags=re.IGNORECASE)
    elif "большой" in low and " " in n: n = re.sub("большой","Бол.", n, flags=re.IGNORECASE)
    elif "большие" in low and " " in n and 'о-ва' not in n: n = re.sub("большие","Бол.", n, flags=re.IGNORECASE)
    elif "большое" in low and " " in n and 'торф' not in n and 'ебольшое' not in n and "." not in low: n = re.sub("большое","Бол.", n, flags=re.IGNORECASE)
    elif low.startswith('новая '): n = re.sub("^новая ","Нов. ", n, flags=re.IGNORECASE)
    elif low.startswith('новый '): n = re.sub("^новый ","Нов. ", n, flags=re.IGNORECASE)
    elif low.startswith('новые '): n = re.sub("^новые ","Нов. ", n, flags=re.IGNORECASE)
    elif low.startswith('новое '): n = re.sub("^новое ","Нов. ", n, flags=re.IGNORECASE)
    elif low.endswith(' новая'): n = re.sub(" новая$"," Нов.", n, flags=re.IGNORECASE)
    elif low.endswith(' новый'): n = re.sub(" новый$"," Нов.", n, flags=re.IGNORECASE)
    elif low.endswith(' новые'): n = re.sub(" новые$"," Нов.", n, flags=re.IGNORECASE)
    elif low.endswith(' новое'): n = re.sub(" новое$", "Нов.", n, flags=re.IGNORECASE)

    if n.lower().startswith("неизвестный"): n = re.sub("неизвестный","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестный"): n = re.sub("неизвестный","неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().startswith("неизвестное"): n = re.sub("неизвестное","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестное"): n = re.sub("неизвестное","неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().startswith("неизвестная"): n = re.sub("неизвестная","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестная"): n = re.sub("неизвестная","неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().startswith("неизвестные"): n = re.sub("неизвестные","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестные"): n = re.sub("неизвестные","неизвестн.",n, flags=re.IGNORECASE)

    if n.lower().startswith("заброшенный "): n = re.sub("заброшенный ","забр. ",n, flags=re.IGNORECASE)
    if n.lower().startswith("заброшенная "): n = re.sub("заброшенная ","забр. ",n, flags=re.IGNORECASE)
    if n.lower().startswith("заброшенное "): n = re.sub("заброшенное ","забр. ",n, flags=re.IGNORECASE)
    if n.lower().startswith("заброшенные "): n = re.sub("заброшенные ","забр. ",n, flags=re.IGNORECASE)

    if "перевал " in n.lower(): n = re.sub("перевал ","пер. ", n, flags=re.IGNORECASE)

    # «(неж.)» — русская пометка, как и категория перевала: имени не
    # кириллицей на нерусской карте (включая «Местные названия») она не
    # приписывается. На русской карте и для кириллических имён остаётся.
    if population == "0" and (
            not (name or "").strip()
            or _has_cyrillic(name)
            or _map_language_is_ru(name_pref_suf_lang)):
        n = n + "\n(неж.)"

    return " ".join(n.split())
