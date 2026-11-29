from qgis.core import *
from qgis.gui import *
import re

# Слова, обозначающие тип водного объекта, и их сокращения.
# Порядок важен: срабатывает первое подходящее правило.
WATER_TYPE_WORDS = (
    ("озёра", "оз."),
    ("озеро", "оз."),
    ("торфопредприятия", "торф."),
    ("торфопредприятие", "торф."),
    ("торфоразработки", "торф."),
    ("торфоболото", "торф-бол."),
    ("рыбопитомника", "рыб."),
    ("рыбопитомник", "рыб."),
    ("хозяйство", "хоз-во"),
    ("лиман", "лим."),
    ("заводь", "зав."),
    ("затон", "зат."),
    ("плотина", "пл."),
    ("запруда", ""),
    ("пруды", "пр."),
    ("пруда", "пр."),
    ("пруд", "пр."),
    ("водохранилище", "вдхр."),
    ("водоём", "вод."),
    ("водоема", "вод."),
    ("водоем", "вод."),
    # Балка стоит раньше ручья и речки: сокращается слово типа в начале
    # названия, а «балка Третья речка» читается как «б. Третья речка».
    ("балка", "б."),
    ("ручей", "руч."),
    ("речка", "р."),
    ("река", "р."),
    ("бассейн", "басс."),
    ("лагуна", "лаг."),
    ("залив", "зал."),
    ("протока", "прот."),
    ("воложка", "вол."),
    ("старица", "стар."),
    ("овраг", "овр."),
    ("водопады", "вдп."),
    ("водопад", "вдп."),
    ("болота", "бол."),
    ("болото", "бол."),
    ("урочище", "ур."),
    ("ерик", "ер."),
    ("карьеры", "кар."),
    ("карьера", "кар."),
    ("карьер", "кар."),
    ("канал", "кан."),
)

# Слова, из которых название состоит целиком: подпись не нужна.
WATER_EMPTY_NAMES = (
    "водопад", "родник", "бассейн", "водоем", "водоём", "водохранилище",
    "воложка", "дренажная канава", "дренажный канал", "залив", "заводь",
    "запруда", "затон", "канава", "канал", "рыбопитомник", "карьер",
    "карьеры", "лагуна", "овраг", "озеро", "протока", "пруд", "река",
    "речка", "ручей", "старица", "spring", "water", "stream", "river",
    "drain", "canal", "исток", "балка",
)

# Признаки слова: буквы и цифры, чтобы «Прудовая» не попало под «пруд».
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
# кадр тысячи, а правил в списке десятки.
TYPE_RULES = _RULES.build_rules(WATER_TYPE_WORDS)


def _shorten_type(text, low=None, folded=None):
    """Сокращает первое найденное слово типа водного объекта."""
    if low is None:
        low = text.lower()
    if folded is None:
        folded = text.casefold()
    for pattern, needle, short, _skip in TYPE_RULES:
        if needle not in folded:
            continue
        new = pattern.sub(short, text)
        if new != text:
            return new, new.lower(), new.casefold()
    return text, low, folded


@qgsfunction(args='auto', group='Custom')
def format_water_name(name, feature, parent):
    n = name
    low = n.lower()
    if low in WATER_EMPTY_NAMES: n = ''
    else:
        n, low, _folded = _shorten_type(n, low)

    if "карьер-" in low: n = ""
    elif "земснаряд " in low: n = ""

    low = n.lower()
    if "(залив)" in low: n = re.sub("(залив)","",n, flags=re.IGNORECASE)
    if "(пролив)" in low: n = re.sub("(пролив)","",n, flags=re.IGNORECASE)

    low = n.lower()
    if low.startswith('большой') and " " in n and len(n) > 13:
        n = re.sub("большой","Бол.", n, flags=re.IGNORECASE)
        low = n.lower()
    if low.startswith('большие') and " " in n and len(n) > 13:
        n = re.sub("большие","Бол.", n, flags=re.IGNORECASE)
        low = n.lower()
    if low.startswith('большое') and " " in n and len(n) > 13:
        n = re.sub("большое","Бол.", n, flags=re.IGNORECASE)
        low = n.lower()
    if low.startswith('большая') and " " in n and len(n) > 13: n = re.sub("большая","Бол.", n, flags=re.IGNORECASE)
    elif "малая" in low and " " in n and len(n) > 13: n = re.sub("малая","Мал.",n, flags=re.IGNORECASE)
    elif "малый" in low and " " in n and len(n) > 13: n = re.sub("малый","Мал.",n, flags=re.IGNORECASE)
    elif "малые" in low and " " in n and len(n) > 13: n = re.sub("малые","Мал.",n, flags=re.IGNORECASE)
    elif "малое" in low and " " in n and len(n) > 13: n = re.sub("малое","Мал.",n, flags=re.IGNORECASE)
    elif "старая" in low and " " in n and len(n) > 13: n = re.sub("старая","Стар.",n, flags=re.IGNORECASE)
    elif "старый" in low and " " in n and len(n) > 13: n = re.sub("старый","Стар.",n, flags=re.IGNORECASE)
    elif "старые" in low and " " in n and len(n) > 13: n = re.sub("старые","Стар.",n, flags=re.IGNORECASE)
    elif "старое" in low and " " in n and len(n) > 13: n = re.sub("старое","Стар.",n, flags=re.IGNORECASE)
    elif low.startswith('новая ') and len(n) > 13: n = re.sub("^новая ","Нов. ", n, flags=re.IGNORECASE)
    elif low.startswith('новый ') and len(n) > 13: n = re.sub("^новый ","Нов. ", n, flags=re.IGNORECASE)
    elif low.startswith('новые ') and len(n) > 13: n = re.sub("^новые ","Нов. ", n, flags=re.IGNORECASE)
    elif low.startswith('новое ') and len(n) > 13: n = re.sub("^новое ","Нов. ", n, flags=re.IGNORECASE)
    elif low.endswith(' новая') and len(n) > 13: n = re.sub(" новая$"," Нов.", n, flags=re.IGNORECASE)
    elif low.endswith(' новый') and len(n) > 13: n = re.sub(" новый$"," Нов.", n, flags=re.IGNORECASE)
    elif low.endswith(' новые') and len(n) > 13: n = re.sub(" новые$"," Нов.", n, flags=re.IGNORECASE)
    elif low.endswith(' новое') and len(n) > 13: n = re.sub(" новое$", "Нов.", n, flags=re.IGNORECASE)
    elif "нижняя" in low and " " in n and len(n) > 13: n = re.sub("нижняя","Ниж.",n, flags=re.IGNORECASE)
    elif "нижний" in low and " " in n and len(n) > 13: n = re.sub("нижний","Ниж.",n, flags=re.IGNORECASE)
    elif "нижние" in low and " " in n and len(n) > 13: n = re.sub("нижние","Ниж.",n, flags=re.IGNORECASE)
    elif "нижнее" in low and " " in n and len(n) > 13: n = re.sub("нижнее","Ниж.",n, flags=re.IGNORECASE)
    elif "верхняя" in low and " " in n and len(n) > 13: n = re.sub("верхняя","Верх.",n, flags=re.IGNORECASE)
    elif "верхний" in low and " " in n and len(n) > 13: n = re.sub("верхний","Верх.",n, flags=re.IGNORECASE)
    elif "верхние" in low and " " in n and len(n) > 13: n = re.sub("верхние","Верх.",n, flags=re.IGNORECASE)
    elif "верхнее" in low and " " in n and len(n) > 13: n = re.sub("верхнее","Верх.",n, flags=re.IGNORECASE)

    elif "красная" in low and " " in n and len(n) > 13: n = re.sub("красная","Кр.",n, flags=re.IGNORECASE)
    elif "красный" in low and " " in n and len(n) > 13: n = re.sub("красный","Кр.",n, flags=re.IGNORECASE)
    elif "красные" in low and " " in n and len(n) > 13: n = re.sub("красные","Кр.",n, flags=re.IGNORECASE)
    elif "красное" in low and " " in n and len(n) > 13: n = re.sub("красное","Кр.",n, flags=re.IGNORECASE)
    elif "черное" in low and " " in n and len(n) > 13: n = re.sub("черное","Чёрн.",n, flags=re.IGNORECASE)
    elif "чёрное" in low and " " in n and len(n) > 13: n = re.sub("чёрное","Чёрн.",n, flags=re.IGNORECASE)
    elif "черная" in low and " " in n and len(n) > 13: n = re.sub("черная","Чёрн.",n, flags=re.IGNORECASE)
    elif "чёрная" in low and " " in n and len(n) > 13: n = re.sub("чёрная","Чёрн.",n, flags=re.IGNORECASE)
    elif "черный" in low and " " in n and len(n) > 13: n = re.sub("черный","Чёрн.",n, flags=re.IGNORECASE)
    elif "чёрный" in low and " " in n and len(n) > 13: n = re.sub("чёрный","Чёрн.",n, flags=re.IGNORECASE)
    elif "черные" in low and " " in n and len(n) > 13: n = re.sub("черные","Чёрн.",n, flags=re.IGNORECASE)
    elif "чёрные" in low and " " in n and len(n) > 13: n = re.sub("чёрные","Чёрн.",n, flags=re.IGNORECASE)
    elif "белая" in low and " " in n and len(n) > 13: n = re.sub("белая","Бел.",n, flags=re.IGNORECASE)
    elif "белый" in low and " " in n and len(n) > 13: n = re.sub("белый","Бел.",n, flags=re.IGNORECASE)
    elif "белые" in low and " " in n and len(n) > 13: n = re.sub("белые","Бел.",n, flags=re.IGNORECASE)
    elif "белое" in low and " " in n and len(n) > 13: n = re.sub("белое","Бел.",n, flags=re.IGNORECASE)

    if n.lower().startswith("неизвестный"): n = re.sub("неизвестный","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестный"): n = re.sub("неизвестный","неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().startswith("неизвестное"): n = re.sub("неизвестное","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестное"): n = re.sub("неизвестное","неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().startswith("неизвестная"): n = re.sub("неизвестная","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестная"): n = re.sub("неизвестная","неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().startswith("неизвестные"): n = re.sub("неизвестные","Неизвестн.",n, flags=re.IGNORECASE)
    if n.lower().endswith("неизвестные"): n = re.sub("неизвестные","неизвестн.",n, flags=re.IGNORECASE)

    if "uvala" in n.lower() and " " in n: n = re.sub("uvala","Uv.",n, flags=re.IGNORECASE)
    elif "zaliv" in n.lower() and " " in n: n = re.sub("zaliv","zal.",n, flags=re.IGNORECASE)

    if " исток" in n.lower() and "." not in n: n = re.sub(" исток"," ист.",n, flags=re.IGNORECASE)
    if "исток " in n.lower() and "." not in n: n = re.sub("исток ","ист. ",n, flags=re.IGNORECASE)

    return " ".join(n.split())
