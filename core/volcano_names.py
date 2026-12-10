"""Правила распознавания и чистки названий грязевых вулканов.

Модуль не зависит от QGIS и файлов карты: по строке имени решает,
описывает ли она грязевой вулкан, и умеет убирать из подписи типовые
обороты («грязевой вулкан», «mud volcano», «palçıq vulkanı» и т.п.).

Оборот удаляется не всегда: если рядом с ним стоит зависимое
прилагательное или числительное («Малый грязевой вулкан Пугачево»),
он остаётся частью названия.  Это же правило использует выражение
подписи ``format_volcano_dirt_name``.
"""

import re
import unicodedata

MAIN_MUD_TYPE = "mud_volcano"
MUD_TYPE_VALUES = frozenset({"mud_volcano", "dirt", "mud"})

# Прилагательные и числительные, от которых зависит типовой оборот.
# Если такое слово стоит вплотную к обороту, оборот не вырезается.
DEPENDENT_WORDS = frozenset("""
малый малая малое малые малого малой малому малым малыми малых
большой большая большое большие большого большому большим большими больших
средний средняя среднее средние среднего средней среднему средним средними средних
верхний верхняя верхнее верхние верхнего верхней верхнему верхним верхними верхних
нижний нижняя нижнее нижние нижнего нижней нижнему нижним нижними нижних
первый первая первое первые первого первой первому первым первыми первых
второй вторая второе вторые второго второй второму вторым вторыми вторых
третий третья третье третьи третьего третьей третьему третьим третьими третьих
северный северная северное северные северного северной северному северным северными северных
южный южная южное южные южного южной южному южным южными южных
западный западная западное западные западного западной западному западным западными западных
восточный восточная восточное восточные восточного восточной восточному восточным восточными восточных
главный главная главное главные главного главной главному главным главными главных
новый новая новое новые нового новой новому новым новыми новых
старый старая старое старые старого старой старому старым старыми старых
little small big large great upper lower north south east west main new old
first second third
petit petite petits petites grand grande grands grandes haut haute hauts hautes
nord sud est ouest premier premiere premiers premieres
klein kleine kleinen kleiner kleines gross grosse grosser grosses
hoch hohe hoher hohes niedrig niedrige alter alte altes neu neue neues
pequeno pequena pequenos pequenas gran grande grandes alto alta altos altas
bajo baja bajos bajas norte sur este oeste primero primera
piccolo piccola piccoli piccole grande grandi alto alta alti alte
basso bassa bassi basse vecchio vecchia nuovi nuovo nuova
mic mare mari inalt inalta vechi veche nou noua
kucuk buyuk eski yeni kicik boyuk
kecil besar tua baru utama
""".split())

# Основы русских прилагательных, у которых много падежных форм.
DEPENDENT_STEMS = (
    "мал", "больш", "средн", "верхн", "нижн",
    "перв", "втор", "трет",
)

# Связки, которые убираются с края, если остались без типового оборота.
CONNECTORS = frozenset("""
на с со и в во к у от до для под над при по а но о об из за перед между через
около возле рядом после про
the a an of in on at to for with and or but from by near
de di del della dei des du la le les au aux et ou
am an auf bei im von zu
ve ile
""".split())

# Одиночные региональные термины.  Для распознавания они значат
# «грязевой вулкан», но из длинного имени их не вырезаем: «Bledug Kuwu»
# и «Salsa della Centora» — названия, а не описание.
STRONG_TERMS = frozenset({"salsa", "maccaluba", "macaluba", "bledug"})

# Описательные уточнения в скобках: «Mud volcano (active)» — не имя.
QUALIFIERS = frozenset("""
active extinct dormant intermittent bubbling dry wet small large big little
periodic permanent old new destroyed eroded
действующий потухший спящий временный постоянный сухой мокрый большой
малый средний нефтяной газовый разрушенный
""".split())

NAME_FIELD_BASES = frozenset({
    "alt_name", "int_name", "old_name", "official_name", "loc_name",
    "short_name",
})

# Продуктивные обороты «грязевой + вулкан» на разных языках.  Шаблоны
# применяются к сложенному (folded) тексту, поэтому диакритика уже снята.
_TYPE_PATTERNS = tuple(re.compile(pattern, re.UNICODE) for pattern in (
    # Русский, украинский, белорусский.
    r"грязев\w*[\s-]+вулкан\w*",
    r"грязев\w*[\s-]+сопк\w*",
    r"вулкан\w*[\s-]+грязев\w*",
    r"грязьов\w*[\s-]+вулкан\w*",
    r"грязьов\w*[\s-]+сопк\w*",
    r"гразев\w*[\s-]+вулкан\w*",
    # Английский.
    r"(?:mud|muddy)[\s-]+(?:volcano|dome|pot|spring|pool|lump)\w*",
    # Испанский, португальский.
    r"volcan(?:es)?[\s-]+de[\s-]+(?:lodo|barro)",
    r"vulc(?:ao|oes)[\s-]+de[\s-]+lama",
    # Итальянский.
    r"vulcan(?:o|i)[\s-]+di[\s-]+fango",
    # Румынский.
    r"vulcan\w*[\s-]+(?:de[\s-]+)?noroi\w*",
    # Немецкий, французский.
    r"schlammvulkan\w*",
    r"volcan\w*[\s-]+de[\s-]+boue",
    # Тюркские.
    r"camur[\s-]+volkan\w*",
    r"camur[\s-]+dagi",
    r"palciq[\s-]+(?:vulkan\w*|dagi)",
    # Индонезийский.
    r"gunung[\s-]+lumpur",
    # Персидский, грузинский.
    r"گل\s*فشان",
    r"ტალახ\w*[\s-]+ვულკან\w*",
    # Китайский, корейский.
    r"泥火山",
    r"진흙\s*화산",
    # Польский, чешский, словацкий, венгерский.
    r"wulkan\w*[\s-]+blotn\w*",
    r"bahenn\w*[\s-]+vulkan\w*",
    r"blatn\w*[\s-]+vulkan\w*",
    r"sarvulkan\w*",
    # Нидерландский, скандинавские, финский.
    r"moddervulkaan\w*",
    r"lervulkan\w*",
    r"mutatulivuori",
    # Греческий, арабский, иврит.
    r"ηφαιστει\w*[\s-]+λασπ\w*",
    r"بركان[\s-]+(?:ال)?طين",
    r"הר[\s-]+געש[\s-]+בוץ",
))

# Замена специальных букв, которые не раскладываются NFKD.
_SPECIAL_FOLD = str.maketrans({
    "ı": "i", "ł": "l", "đ": "d", "ø": "o", "æ": "ae", "œ": "oe",
    "ș": "s", "ț": "t",
})


def _fold_char(char):
    """Складывает один символ: регистр, диакритика, специальные буквы."""
    if char in "\u200c\u200d":
        return ""
    text = unicodedata.normalize("NFKD", char)
    text = "".join(item for item in text if not unicodedata.combining(item))
    text = text.casefold()
    text = text.replace("ё", "е")
    return text.translate(_SPECIAL_FOLD)


def fold(text):
    """Складывает строку для сравнения: регистр, диакритика, спецбуквы."""
    return "".join(_fold_char(char) for char in str(text or ""))


def fold_with_map(text):
    """Складывает строку и запоминает исходный индекс каждого символа."""
    folded = []
    mapping = []
    for index, char in enumerate(str(text or "")):
        piece = _fold_char(char)
        for item in piece:
            folded.append(item)
            mapping.append(index)
    return "".join(folded), mapping


def is_name_field(name):
    """Поле с названием: ``name``, ``name:*`` и альтернативные имена."""
    base = str(name or "").casefold().split(":", 1)[0]
    return base == "name" or base in NAME_FIELD_BASES


def split_type_values(value):
    """Значения ``volcano:type`` через ``;`` в нижнем регистре."""
    return [
        part.strip().casefold()
        for part in str(value or "").split(";")
        if part.strip()
    ]


def is_mud_type(value):
    """Есть ли среди значений ``volcano:type`` грязевой тип."""
    return bool(set(split_type_values(value)) & MUD_TYPE_VALUES)


def normalize_mud_type(value):
    """Приводит ``dirt`` и ``mud`` к основному значению ``mud_volcano``."""
    result = []
    for part in split_type_values(value):
        if part in ("dirt", "mud"):
            part = MAIN_MUD_TYPE
        if part not in result:
            result.append(part)
    return ";".join(result)


def _strip_edges(text):
    return text.strip(" \t\r\n.,;:!?()[]{}«»\"'—–")


def _is_dependent(word):
    """Зависимое прилагательное или числительное перед оборотом."""
    word = _strip_edges(word).casefold()
    if not word:
        return False
    if word.isdigit():
        return True
    if word in DEPENDENT_WORDS:
        return True
    if "-" in word:
        return False
    return any(word.startswith(stem) for stem in DEPENDENT_STEMS)


def _word_before(folded, position):
    prefix = folded[:position].rstrip()
    match = re.search(
        r"([\w-]+)[\s({\[—–]*$", prefix, re.UNICODE
    )
    return match.group(1) if match else ""


def _word_after(folded, position):
    suffix = folded[position:].lstrip()
    match = re.match(
        r"[\s()\[\]{}—–]*([\w-]+)", suffix, re.UNICODE
    )
    return match.group(1) if match else ""


def _has_dependent_neighbor(folded, start, end):
    return (
        _is_dependent(_word_before(folded, start))
        or _is_dependent(_word_after(folded, end))
    )


def _contains_strong_term(folded):
    for term in STRONG_TERMS:
        if re.search(
            r"(?<!\w)" + re.escape(term) + r"(?!\w)", folded, re.UNICODE
        ):
            return True
    return False


def is_mud_volcano_name(value):
    """Похоже ли имя на название грязевого вулкана."""
    folded = fold(value)
    if not folded:
        return False
    if any(pattern.search(folded) for pattern in _TYPE_PATTERNS):
        return True
    return _contains_strong_term(folded)


def _merge_spans(spans):
    result = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result


def _remove_spans(text, mapping, spans):
    originals = []
    for start, end in _merge_spans(spans):
        if start >= len(mapping) or end <= 0:
            continue
        first = mapping[start]
        last = mapping[min(end, len(mapping)) - 1] + 1
        originals.append((first, last))
    result = text
    for start, end in reversed(_merge_spans(originals)):
        result = result[:start] + " " + result[end:]
    return result


def _is_connector(word):
    word = _strip_edges(fold(word))
    return bool(word) and word in CONNECTORS


def _clean_edges(text):
    text = " ".join(str(text or "").split())
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"\(\s*\)|\[\s*\]|\{\s*\}", " ", text)
        text = " ".join(text.split()).strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    text = text.strip(" \t,;:.!?—–()[]{}\"'«»")
    words = text.split()
    while words and _is_connector(words[0]):
        words.pop(0)
    while words and _is_connector(words[-1]):
        words.pop()
    text = " ".join(words).strip(" \t,;:.!?—–()[]{}\"'«»")
    if not re.search(r"[^\W_]", text, re.UNICODE):
        return ""
    if text.casefold() in QUALIFIERS or fold(text) in QUALIFIERS:
        return ""
    return text


def clean_mud_volcano_name(value):
    """Убирает типовой оборот из имени грязевого вулкана.

    Если после удаления ничего не осталось, возвращает пустую строку.
    Оборот сохраняется, когда от него зависит прилагательное или
    числительное: «Малый грязевой вулкан Пугачево» не меняется.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    folded, mapping = fold_with_map(text)
    if not folded:
        return ""
    if _strip_edges(folded) in STRONG_TERMS:
        return ""
    spans = []
    for pattern in _TYPE_PATTERNS:
        for match in pattern.finditer(folded):
            if _has_dependent_neighbor(folded, match.start(), match.end()):
                continue
            spans.append((match.start(), match.end()))
    if not spans:
        return text
    return _clean_edges(_remove_spans(text, mapping, spans))
