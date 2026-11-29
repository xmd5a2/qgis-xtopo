"""Очистка названий туристических объектов.

Имена смотровых площадок, кемпингов, пикников, информационных объектов,
водопадов, родников и точек питьевой воды в OSM часто не названия, а
описания: «Смотровая площадка на горе», «место для палатки», «10 tents»,
«куча палаток».  Шаг снимает такие описания, сохраняя исходное значение
в поле ``name_original*``, а родник или точку питьевой воды, про которую
написано «воды нет / сухой / плохая», удаляет из слоя целиком.

Правила и словари выведены на собранных данных ОSM: описание принципа,
словарей, статистики и примеров — ``docs/poi-name-cleaning.md``,
прототип движка — ``docs/poi-name-cleaning/clean_names.py``.  Движок
здесь тот же: ``clean_name(value, kind)`` и ``water_state(value)``;
словари нужно менять в обоих местах одновременно.
"""

import collections
import re
import sqlite3
from pathlib import Path

from osgeo import ogr

from . import gdal_log, sqlite_fields

# Слои подготовки и тип объекта для словарей.  Значок и подпись берутся
# из одного файла, поэтому полигоны и центроиды чистятся вместе.
LAYERS = {
    "camp_site": "camp_site",
    "camp_site_centroids": "camp_site",
    "picnic_site": "picnic_site",
    "picnic_site_centroids": "picnic_site",
    "tourism_viewpoint": "viewpoint",
    "tourism_viewpoint_centroids": "viewpoint",
    "tourism_information": "information",
    "tourism_information_centroids": "information",
    "waterfall": "waterfall",
    "waterfall_centroids": "waterfall",
    "waterfall_lines": "waterfall",
    "spring": "spring",
    "water_point": "drinking_water",
}
# Запросы шаблона, при которых слой вообще собирается.
QUERIES = {
    "camp_site": "camp_site",
    "picnic_site": "picnic_site",
    "tourism_viewpoint": "viewpoint",
    "tourism_information": "information",
    "waterfall": "waterfall",
    "spring": "spring",
    "water_point": "drinking_water",
}
NAME_FIELDS = frozenset({
    "alt_name", "int_name", "old_name", "official_name", "loc_name",
    "short_name",
})
ORIGINAL = "name_original"


def enabled(config):
    """Нужен ли шаг: запрошен хотя бы один слой с именами."""
    queries = set(getattr(config, "array_queries", None) or ())
    return bool(queries & set(QUERIES))


def _is_name_field(name):
    base = name.lower().split(":", 1)[0]
    return base == "name" or base in NAME_FIELDS


def _original_field(name):
    """``name`` → ``name_original``, ``name:ru`` → ``name_original:ru``."""
    return ORIGINAL + name[4:]


def _text(value):
    if value is None:
        return ""
    return str(value)


# Числа сами по себе имя не дают («Три сестры» держится на «сестры»).
NUMBERS = set("""
один одна одно одного одной два две двух три трёх трех четыре четырёх
четырех пять пяти шесть шести семь семи восемь восьми девять девяти
десять десяти
one two three four five six seven eight nine ten
bir iki üç dört beş altı yedi sekiz dokuz on
""".split())

# Служебные слова: связки, местоимения, частицы.
FILLER = set("""
в во на с со по и а но у от до для под над при без около возле рядом
после перед между через из к о об не нет ни да есть был была было были
будет можно нельзя нужно надо тут здесь там это этот эта эти тот та те вокруг
так такое как какой какая какие где куда откуда когда если потому очень
более менее самый самая самое лично пожалуйста спасибо привет его её их
мой наш ваш свой своих них ней нему также то же бы ещё еще уже только
совсем ничего что чтобы или даже вроде я ты вы мы он она оно они
turizm turismo turistik tourist tourism ücretsiz bedava
градус градусов degree degrees
the a an of in on at to for with and or but is are was were be it this
that there here from by as not no can could would should you we they i
my our their near without about after before between over under above
during all some any yes do does did have has had will may might
outside around nel di
pour dans avec sur du des le la les au aux et ou en
ve
""".split())

# Оценки и качества: не называют места.
QUALITY = set("""
маленький маленькая маленькое маленькие большой большая большое большие
огромный огромная огромное крошечный красивый красивая красивое красивые
хороший хорошая хорошее хорошие отличный отличная лучший лучшая прекрасный
прекрасная великолепный великолепная невероятный невероятная замечательный
потрясающий потрясающая шикарный классный приятный тихий тихая тихое
уединённый уединенная удобный удобная удобно ровный ровная ровное неровный
неровная небольшой небольшая чистый чистая чистое грязный грязная
бесплатный бесплатная платный платная дикий дикая дикое старый старая
старые новый новая новые летний летняя зимний зимняя весенний осенний
зимой летом весной осенью всегда иногда временный временная свободный
свободная примерно рядом около возле здесь там наверху внизу далеко близко
недалеко
высоко низко много мало несколько сколько весь вся все всё
природный природная лесной лесная речной речная горный горная морской
морская античный античная старинный старинная древний древняя
нижний нижняя верхний верхняя южный южная северный северная восточный
западный дальний ближний средний
одиноким одинокого одинокой одиноком
nice good beautiful great best wonderful lovely amazing fantastic superb
real
parfait parfaite parfaits sauvage sauvages serbest schön schöne
perfect small big large little tiny huge quiet secluded convenient flat
clean dirty free paid wild little plenty natural antique possible
bad
""".split())

# Обычные глаголы и обстоятельства: описывают действие, а не место.
ACTION = set("""
слышно видно набрать налить взять оставить ставить поставить разбить
разложить пить купаться мыться умываться переночевать ночевать спать
сидеть стоять лежать дышать подойти зайти выйти спуститься подняться
пройти доехать добраться открыт закрыт свободно занято запрещено
запрещена запрещены разрешено разрешена штраф ночевка ночёвка
внимание осторожно заметка примечание справка
strictly forbidden sign allowed make fire fires open closed here there
now today attention warning note notice
""".split())

# Общие слова о местах и объектах (с падежными формами).
GEO_WORDS = set("""
река реку рекой рекой реки речке речка речку ручей ручья ручью ручке
водопад водопада водопаду водопады
вода воды воде водой водоём водоема озеро озера озеру озере
море моря морю морем гора горы гору горе горой
холм холма холму холме скала скалы скале скалу утёс утес утеса утесу
каньон каньона пляж пляжа пляже долина долины долине перевал перевала
лес леса лесу чаща ущелье ущелья мост моста мосту мосты
башня крепость замок маяк место места площадь площади
берег коса мыс бухта залив пролив протока исток истока ключ ключи ключа
стол стола столу столы столик беседка беседки навес навеса
кострище костёр мангал дуб сосна берёза
дерево дерева дереву деревом деревья деревьев деревьям деревьями
древо древа древу древом древе
настил настила настилу настилом настиле
природа панорама панорамы вид вида виду видом виды обзор смотр
зона zone пещера пещеры пещер cave caves
склон спуск подъём подъем овраг балка ложбина перекат порог
водосброс канал труба остановка станция парковка вершина вершину вершины
пик пика пиком хребет гряда просвет лужа тропа тропы тропе тропинка
дорога дороги дороге поляна поляны поляне луг луга лугу
источник источника источнику родник родника роднику
колодец колодца колодцу фонтан фонтана фонтану фонтанчик
питьевой питьевая питьевых питьевым вода воду
тень тени тенью тенёк теньке галька гальке крыша крыши крышей
цистерна цистерны цистерне цистерной цистерн
водопроводный водопроводная водопроводные водопровод
автомат автомата автомате
трава траве земля земли земле землю землёй землею песок песке
дом доме дома
river stream creek spring source well fountain waterfall falls view views
viewpoint observation panorama place places spot spots area areas
water drinking potable sign board marker panel
tourist picnicking picnick campsite campground tent tents camping
sea ocean beach mountain mountains valley lake gorge canyon cliff cliffs
bridge forest city town village road trail hill rocks ruins church
monastery castle tower sun sunset sunrise coast countryside harbour harbor
bay nature landscape point
grass pines pine trees tree shade platform top
hammock hammocks oasis cistern cisterns camp camps
lieu lieux endroit endroits bivouac bivouacs aire aires platz
culture religious luogo cultura campeggio gratuita potabile fonte acqua
""".split())

# Слова-типы объекта: значимы только в своём типе. Турецкие слова-типы
# сюда не входят: «Çeşme» — имя родника, «Piknik Alanı» режется фразой.
TYPE_WORDS = {
    "viewpoint": set("""
площадка площадки площадке смотровая обзорная видовая панорамная точка
точки точке обзор viewpoint teras
""".split()),
    "camp_site": set("""
кемпинг кемпинга кемпы лагерь лагеря лагерю лагере палаточный палаточная
палаточных палатка палатки палаток палатку стоянка зона отдыха поляна
camping camp campsite campground tent tents tenting spot
bivouac bivouacs kamp zeltplatz zeltplätze campingplatz
""".split()),
    "picnic_site": set("""
пикник пикника пикнику пикничный пикничная столик столы стол беседка
навес мангал кострище picnic picnicking tables
""".split()),
    "information": set("""
информация информационный информационная центр information center centre
щит табличка указатель info guidepost map
""".split()),
    "waterfall": set("""
водопад водопада водопады водосброс шум waterfall falls
""".split()),
    "spring": set("""
родник родника роднику источник источника источнику колодец колодца
колодцу spring springs source well pipe tube access point spot
кран крана краны tap taps drinkable
""".split()),
    "drinking_water": set("""
фонтан фонтана фонтану кран крана краны fountain tap taps pipe tube
автомат автомата spring springs source fonte drinkable
""".split()),
    "peak": set("""
площадка обзорная смотровая
""".split()),
}

# Обороты, описывающие вид из точки обзора.  Имя, построенное как описание
# («с видом на вулкан», «view of Tahtali», «Kabak Valley viewpoint»),
# — это не имя точки, а описание её; подпись убирается целиком, вместе с
# объектом вида: «вулкан», «Tahtali», «Kabak Valley» — не имя точки обзора.
VIEW_DESCRIPTOR = [
    r"с\s+вид\w*\s+на\b", r"с\s+вид\w*\b",
    r"вид\w*\s+на\b", r"вид\w*\s+с\b", r"вид\w*\s+из\b",
    r"view\s+on\b", r"view\s+of\b", r"view\s+from\b", r"panorama\s+view\s+of",
    r"view\s*point", r"observation\s+point", r"panorama\s+point",
    r"смотров\w*\s+площадк\w*", r"обзорн\w*\s+площадк\w*", r"видов\w*\s+площадк\w*",
    r"панорамн\w*\s+площадк\w*", r"наблюдательн\w*\s+площадк\w*",
    r"смотров\w*\s+точк\w*", r"точк\w*\s+обзор\w*",
    r"manzara\s+noktası", r"bakış\s+noktası", r"seyir\s+terası",
]
VIEW_DESCRIPTOR_RE = re.compile("|".join(VIEW_DESCRIPTOR), re.IGNORECASE)
# Типы объектов, для которых описание вида означает «имени нет».
VIEW_DESCRIPTOR_KINDS = ("viewpoint", "peak")

# Обороты-мусор: вырезаются из имени целиком.
JUNK_PHRASES = {
    "viewpoint": [
        r"смотров\w*\s+площадк\w*", r"обзорн\w*\s+площадк\w*",
        r"видов\w*\s+площадк\w*", r"панорамн\w*\s+площадк\w*",
        r"наблюдательн\w*\s+площадк\w*", r"смотров\w*\s+точк\w*",
        r"точк\w*\s+обзор\w*", r"смотровка",
        r"красив\w*\s+вид\w*", r"хорош\w*\s+вид\w*", r"отличн\w*\s+вид\w*",
        r"лучш\w*\s+вид\w*", r"прекрасн\w*\s+вид\w*", r"великолепн\w*\s+вид\w*",
        r"замечательн\w*\s+вид\w*", r"шикарн\w*\s+вид\w*", r"потрясающ\w*\s+вид\w*",
        r"невероятно\s+красив\w*\s+вид\w*", r"панорамн\w*\s+вид\w*",
        r"с\s+вид\w*\s+на\b",
        r"вид\w*\s+на\b", r"вид\w*\s+с\b", r"вид\w*\s+из\b",
        r"на\s+гор\w+", r"на\s+вершин\w+",
        r"view\s*point", r"observation\s+point", r"scenic\s+views?",
        r"panorama\s+point", r"view\s+on\b", r"view\s+of\b", r"nice\s+views?",
        r"good\s+views?", r"beautiful\s+views?", r"sea\s+views?",
        r"sunset\s+views?",
        r"manzara\s+noktası", r"bakış\s+noktası", r"seyir\s+terası",
    ],
    "camp_site": [
        r"мест\w*\s+для\s+(?:одной\s+|одну\s+|двух\s+|трех\s+)?палат\w*",
        r"мест\w*\s+под\s+палат\w*",
        r"мест\w*\s+для\s+кемпинг\w*", r"мест\w*\s+для\s+ночевк\w*",
        r"мест\w*\s+для\s+ночёвк\w*", r"мест\w*\s+для\s+отдых\w*",
        r"мест\w*\s+для\s+пикник\w*",
        r"палаточн\w*\s+лагер\w*", r"палаточн\w*\s+городок\w*",
        r"place\s+for\s+(?:a\s+|an\s+|one\s+|two\s+|three\s+|\d+\s+)?tents?",
        r"camping\s+spots?", r"wild\s+camp(ing)?", r"free\s+camp(ing)?",
        r"(?:с\s+)?(?:небол\w*|маленьк\w*|лёгк\w*|легк\w*)\s+уклон\w*",
        r"kamp\s+alan(?:ı|ları|lar|ı)?\b",
    ],
    "picnic_site": [
        r"мест\w*\s+для\s+пикник\w*", r"пикников\w*\s+зон\w*",
        r"picnic\s+(area|site|spot|ground)s?",
        r"piknik\s+alan(?:ı|ları|lar|ı)?\b", r"mesire\s+yeri",
    ],
    "information": [
        r"туристическ\w*\s+(?=информационн\w*\s+центр)",
        r"туристическ\w*\s+информаци\w*",
        r"информационн\w*\s+щит\w*", r"информационн\w*\s+табличк\w*",
        r"touris\w*\s+information\b(?!\s+(?:cent|office|ofis|büro))",
        r"touris\w*\s+(?=informations?\s+(?:cent|office|ofis|büro))",
        r"bilgi\s+noktası", r"bilgi\s+paneli",
    ],
    "waterfall": [
        r"маленьк\w*\s+водопад\w*", r"небольш\w*\s+водопад\w*",
        r"маленьк\w*\s+горн\w*\s+водопад\w*",
        r"small\s+waterfall", r"mini\s+waterfall", r"little\s+waterfall",
    ],
    "spring": [
        r"питьев\w*\s+фонтан\w*", r"питьев\w*\s+вод\w*",
        r"кран\w*\s+с\s+водой", r"автомат\w*\s+холодной\s+вод\w*",
        r"water\s+fountain", r"drinking\s+water", r"free\s+taps?",
        r"small\s+clean\s+spring",
    ],
    "drinking_water": [
        r"питьев\w*\s+фонтан\w*", r"питьев\w*\s+вод\w*",
        r"кран\w*\s+с\s+водой", r"автомат\w*\s+холодной\s+вод\w*",
        r"water\s+fountains?", r"drinking\s+water", r"free\s+taps?",
        r"drinking\s+fountains?", r"water\s+taps?", r"water\s+sources?",
    ],
    "peak": [
        r"смотров\w*\s+площадк\w*", r"обзорн\w*\s+площадк\w*",
        r"смотров\w*\s+точк\w*", r"точк\w*\s+обзор\w*",
        r"красив\w*\s+вид\w*", r"хорош\w*\s+вид\w*", r"отличн\w*\s+вид\w*",
        r"прекрасн\w*\s+вид\w*", r"великолепн\w*\s+вид\w*",
        r"вид\w*\s+на\b", r"вид\w*\s+с\b", r"вид\w*\s+из\b",
        r"на\s+гор\w+", r"на\s+вершин\w+",
        r"view\s*point", r"view\s+on\b", r"view\s+of\b",
    ],
}

# Обороты, которые несут полезную информацию и остаются всегда.
KEEP_PHRASES = [
    r"information\s+cent(?:er|re)",
    r"informations?\s+cent(?:er|re)",
    r"information\s+(?:office|ofis|büro|офис)",
    r"информационн\w*\s+центр\w*",
    r"информационн\w*\s+офис\w*",
    r"rangers?\s+post", r"guard\s+post",
    r"рейнджер\w*\s+пост\w*", r"охранн\w*\s+пост\w*",
    r"no\s+camping", r"no\s+swimming", r"no\s+fire",
    r"camping\s+(?:is\s+|are\s+)?(?:allowed|forbidden|prohibited|not\s+allowed|strictly\s+forbidden)",
    r"strictly\s+forbidden",
    r"camping\s+is\s+forbidden",
    r"кемпинг\w*\s+(?:разреш|запрещ)",
    r"ночёвк\w*\s+запрещ", r"ночевк\w*\s+запрещ",
]

# Слова, которые нельзя отбрасывать: они меняют смысл.
NEGATION = set("""
no not none never nothing without don't dont cannot can't
нет не ни никогда без запрещён запрещен prohibit prohibited forbidden
""".split())

# Слова-связки: убираются с края части, если они осиротели после
# удаления мусорного оборота.
CONNECTORS = set("""
на с и в к у от до для под над при по со а но о об из за перед между через
около возле рядом после про
the a an on in at to for with near by from of and or but into onto over under
around beside along across through behind beyond via
ve ile
""".split())

# Предлоги положения.  Имя «предлог + ориентир» («Над водопадом»,
# «У древа жизни», «На ручье») описывает, где стоит объект, а не называет
# его; исключение — собственное имя после предлога («У Лёмы»,
# «Под Укю-кошем»).  В слое информации такие имена — направления указателей
# («На Оштен»), они остаются.
POSITION_PREPOSITIONS = set("""
у под над за на в во между около возле перед после через к от до из с со по при про
""".split())
POSITION_PHRASE_KINDS = (
    "camp_site", "picnic_site", "viewpoint", "spring", "drinking_water",
    "waterfall",
)
# Значимые характеристики: «с большим уклоном» — предупреждение, а не
# описание положения; «с небольшим уклоном» — наоборот, мусор.
IMPORTANT_WORDS = set("""
большой большая большое большие большого большую большим большими
крутой крутая крутое крутые крутого крутую крутым крутыми
сильный сильная сильное сильные сильного сильную сильным
глубокий глубокая глубокое глубокого глубоким
опасный опасная опасно опасного опасным
скользкий скользко скользкая
узкий узкая узкое узким
""".split())

# Слова времени: «в засуху капель» — сведения о роднике, а не положение.
TIME_WORDS = set("""
засуху засуха летом зимой весной осенью августе июле июне мае апреле марте
сентябре октябре ноябре декабре утром вечером ночью днём днем сейчас
""".split())

# Слова-числа: не дают имени, но входят в количество мест.
NUMBER_WORDS_RE = (
    r"одна|одну|один|одного|одной|две|двух|три|трёх|трех|четыре|четырёх|"
    r"четырех|пять|пяти|шесть|шести|семь|семи|восемь|восьми|девять|"
    r"девяти|десять|десяти|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|"
    r"zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn|eins|"
    r"deux|trois|quatre|cinq|sept|huit|neuf|dix|"
    r"bir|iki|üç|dört|beş|altı|yedi|sekiz|dokuz|on"
)
TENT_WORD = (
    r"мест\w*\s+для\s+палаток|мест\w*\s+под\s+палаток|мест\w*\s+для\s+лагеря|"
    r"палаточн\w*\s+мест|палаток|палатки|палатку|палатка|мест\w*|"
    r"pitches|places|tents|spots|tent|pitch|spot|place|"
    r"zeltplätze|zeltplatz|zelten|zelte|zelt|"
    r"stellplätze|stellplatz|stellen|stelle|"
    r"campingplätze|campingplatz|plätze|platz|"
    r"emplacements|emplacement|tentes|tente|"
    r"çadırlar|çadır\s+yeri|çadır|cadırlar|cadır\s+yeri|cadır|"
    r"yer"
)
CAPACITY_RE = re.compile(
    rf"(?P<num>\d+\+?(?:\s*(?:[-–—]|or|или|\+)\s*\d+\+?)?)\s*"
    rf"(?:(?!\d)\w+\s+){{0,2}}(?P<unit>{TENT_WORD})\b"
    rf"|\b(?P<word_num>{NUMBER_WORDS_RE})\b\s+(?:(?!\d)\w+\s+){{0,2}}"
    rf"(?P<word_unit>{TENT_WORD})\b",
    re.IGNORECASE,
)

# «Куча палаток» — это «5+ палаток»: число не названо, но мест много.
CAPACITY_MANY_RE = re.compile(
    rf"\b(?P<many>куч\w*|много|множество|a\s+lot\s+of|lots\s+of|many|"
    rf"plenty\s+of)\s+(?P<many_unit>{TENT_WORD})\b",
    re.IGNORECASE,
)
CAPACITY_MANY = 5

# Сведения о воде в описании родника/питьевой воды.  «Вода есть» — подпись
# снимается, значок остаётся; «воды нет / сухой / плохая» — объект убирается
# вместе с подписью: источник, из которого нельзя набрать воды, на карте
# только мешает.
WATER_NOT_DRY_RE = re.compile(r"не\s+пересыха\w*", re.IGNORECASE)
WATER_ABSENT_RE = re.compile(
    r"нет\s+(?:воды|вод)\b|воды\s+нет\b|без\s+воды\b|\bсух(?:ой|ая|ое|ие|о)?\b"
    r"|пересох\w*|пересыха\w*|высох\w*|не\s+теч\w*|не\s+работа\w*|недейств\w*"
    r"|плоха\w*\s+вод\w*|вод\w*\s+плоха\w*|грязн\w*\s+вод\w*|не\s*питьев\w*"
    r"|no\s+water\b|\bdry\b|\bdried\b|\bempty\b|bad\s+water\b"
    r"|\bnot\s+drinkable\b",
    re.IGNORECASE,
)
WATER_PRESENT_RE = re.compile(
    r"вода\s+есть|есть\s+вода|вод\w*\s+есть|течёт|течет|работает"
    r"|чист\w*\s+вод\w*|питьев\w*\s+вод\w*|хорош\w*\s+вод\w*"
    r"|drinkable|good\s+water|water\s+(?:is\s+)?(?:there|available|flowing)",
    re.IGNORECASE,
)
WATER_KINDS = ("spring", "drinking_water")


def water_state(value):
    """Сведения о воде из описания: «absent», «present» или пусто.

    «absent» — воды нет, источник сухой или вода плохая: объект не нужен.
    «present» — вода есть: подпись не нужна, значок остаётся.
    """
    text = " ".join(str(value).split())
    if not text:
        return ""
    if WATER_NOT_DRY_RE.search(text):
        return "present"
    if WATER_ABSENT_RE.search(text):
        return "absent"
    if WATER_PRESENT_RE.search(text):
        return "present"
    return ""


# Числа словами: все становятся цифрами («one tent» → «1 палатка»).
# Артикли «ein/eine/un/une» не входят: «ein Zeltplatz» — это не «1 палатка».
WORD_NUMBERS = {
    "одна": 1, "одну": 1, "один": 1, "одного": 1, "одной": 1,
    "две": 2, "двух": 2, "три": 3, "трёх": 3, "трех": 3,
    "четыре": 4, "четырёх": 4, "четырех": 4,
    "пять": 5, "пяти": 5, "шесть": 6, "шести": 6, "семь": 7, "семи": 7,
    "восемь": 8, "восьми": 8, "девять": 9, "девяти": 9,
    "десять": 10, "десяти": 10,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eins": 1, "zwei": 2, "drei": 3, "vier": 4,
    "fünf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9, "zehn": 10,
    "deux": 2, "trois": 3, "quatre": 4, "cinq": 5,
    "sept": 7, "huit": 8, "neuf": 9, "dix": 10,
    "bir": 1, "iki": 2, "üç": 3, "dört": 4, "beş": 5, "altı": 6,
    "yedi": 7, "sekiz": 8, "dokuz": 9, "on": 10,
}

# Русские формы единицы количества мест.
CAPACITY_FORMS = {
    "палатка": ("палатка", "палатки", "палаток"),
    "место": ("место", "места", "мест"),
}

# Слова, после которых номер означает имя объекта («Camp 2», «Лагерь 3»).
NUMBERED_TYPE_WORDS = {
    "viewpoint": "площадка viewpoint",
    "camp_site": "кемпинг лагерь лагеря camp campsite campground tent",
    "picnic_site": "пикник picnic",
    "information": "информация info",
    "waterfall": "водопад waterfall",
    "spring": "родник источник spring springs source",
    "drinking_water": "фонтан кран fountain tap spring springs source родник источник",
    "peak": "площадка",
}

ABBREV = set("""
st st. mr mr. mrs mrs. ms ms. dr dr. prof prof. sr sr. jr jr.
ltd ltd. inc inc. co co. corp corp.
ул ул. им им. обл обл. пос пос. пр пр. д д. стр стр. рис рис.
n no
""".split())

TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
DIGIT_RE = re.compile(r"\d")
SENT_BOUNDARY_RE = re.compile(r"(?<=[.!?])[ \t]+(?=[A-ZЁA-Z])")
TRAILING_ABBREV_RE = re.compile(r"(?:^|\s)([^\W\d_]{1,12})\.[ \t]*$", re.UNICODE)


def _words(text):
    return TOKEN_RE.findall(text)


def _is_generic_word(word, kind):
    lowered = word.lower()
    if lowered in FILLER or lowered in QUALITY or lowered in ACTION:
        return True
    if lowered in NUMBERS:
        return True
    if lowered in GEO_WORDS:
        return True
    return lowered in TYPE_WORDS.get(kind, ())


def _drop_connectors(text, edge):
    """Убирает связки с края текста: ``edge`` — ``"left"`` или ``"right"``.

    Связки убираются только там, где они осиротели после удаления
    мусорного оборота: ``Девушка с питьевой водой`` → ``Девушка``.
    """
    words = text.split()
    while words:
        word = (words[0] if edge == "left" else words[-1]).strip(".,;:!?()\"'")
        if not word or word.lower() not in CONNECTORS:
            break
        if edge == "left":
            words.pop(0)
        else:
            words.pop()
    return " ".join(words)


def _sub_junk(text, phrase):
    """Убирает мусорный оборот.

    Если оборот стоял в начале или в конце части, рядом с ним могла
    остаться осиротевшая связка (``… и обзорная площадка`` → ``… и``);
    она убирается вместе с оборотом.
    """
    edges = set()

    def replace(match):
        start, end = match.span()
        if not match.string[:start].strip():
            edges.add("left")
        if not match.string[end:].strip():
            edges.add("right")
        return " "

    result = re.sub(phrase, replace, text, flags=re.IGNORECASE)
    for edge in ("left", "right"):
        if edge in edges:
            result = _drop_connectors(result, edge)
    return result


def _split_sentences(clause):
    """Делит часть на предложения, не разрывая сокращения и инициалы."""
    result = []
    start = 0
    depth = 0
    scanned = 0
    for match in SENT_BOUNDARY_RE.finditer(clause):
        chunk = clause[scanned:match.start()]
        depth += chunk.count("(") - chunk.count(")")
        scanned = match.start()
        if depth > 0:
            # Точка внутри скобок: «View (inc. Caucasus chain)».
            continue
        head = clause[start:match.start()]
        tail = TRAILING_ABBREV_RE.search(head)
        if tail and (
            tail.group(1).lower() in ABBREV or len(tail.group(1)) == 1
        ):
            continue
        result.append((head, clause[match.start():match.end()]))
        start = match.end()
    result.append((clause[start:], ""))
    return result


def _split_outside(text, pattern):
    """``re.split`` с разделителями, но не внутри скобок."""
    pieces = []
    depth = 0
    last = 0
    scanned = 0
    for match in pattern.finditer(text):
        chunk = text[scanned:match.start()]
        depth += chunk.count("(") - chunk.count(")")
        scanned = match.start()
        if depth > 0:
            continue
        pieces.append(text[last:match.start()])
        pieces.append(match.group(0))
        last = match.end()
        scanned = match.end()
    pieces.append(text[last:])
    return pieces


def _segments(text):
    """Части имени с разделителем перед каждой частью."""
    raw = []
    chunks = _split_outside(text, re.compile(r"[,;]\s+|\n"))
    for index in range(0, len(chunks), 2):
        chunk = chunks[index]
        separator = chunks[index + 1] if index + 1 < len(chunks) else ""
        pieces = _split_sentences(chunk)
        for position, (piece, piece_sep) in enumerate(pieces):
            last = position == len(pieces) - 1
            raw.append((piece, separator if last else piece_sep))
    segments = []
    previous = ""
    for piece, sep_after in raw:
        segments.append((piece, previous))
        previous = sep_after
    return segments


def _is_numbered_name(text, kind):
    """«Camp 2», «Лагерь 3», «Seven Springs» — имя объекта, а не описание."""
    if not DIGIT_RE.search(text) and not re.search(
        r"\b(?:" + NUMBER_WORDS_RE + r")\b", text, re.IGNORECASE
    ):
        return False
    numbered = NUMBERED_TYPE_WORDS.get(kind, "")
    if not numbered:
        return False
    types = numbered.replace(" ", "|")
    pattern = (
        r"(?:\b(?:" + types + r")\b[\s\-–]*\d"
        r"|\d[\s\-–]*\b(?:" + types + r")\b"
        r"|\b(?:" + NUMBER_WORDS_RE + r")\s+\b(?:" + types + r")\b)"
    )
    return bool(re.search(pattern, text, re.IGNORECASE))


def _has_content(text, kind, whole=False):
    """Есть ли в части слово, не относящееся к общим словам.

    ``whole`` — часть не обрезана: одиночное имя целиком («Девяти») может
    быть собственным, а одиночный остаток после снятия мусора («Два
    водопада» → «Два») — нет.
    """
    words = _words(text)
    for position, word in enumerate(words):
        if ((position or (whole and len(words) == 1))
                and word != word.lower() and not word.isupper()
                and word.lower() in NUMBERS):
            # «Пик Четырёх», «Родник Четырёх», «Девяти» — имя, а не
            # количество: заглавная буква делает слово-число собственным.
            # Заглавная в начале фразы («Два водопада») — просто начало.
            return True
        if not _is_generic_word(word, kind):
            return True
    return False


def _has_keep_phrase(text):
    for phrase in KEEP_PHRASES:
        if re.search(phrase, text, re.IGNORECASE):
            return True
    return False


def _is_position_phrase(text):
    """«Над водопадом», «У древа жизни» — описание положения, не имя.

    Правило действует только на короткую фразу (2–3 слова): длинная фраза
    обычно несёт сведения («На мотоцикле не проехать!», «возле каждой есть
    кран с водой»).  Имя остаётся, если после предлога стоит собственное
    имя («У Лёмы», «Под Укю-кошем») или в фразе есть отрицание.
    """
    words = text.split()
    if not 2 <= len(words) <= 3:
        return False
    if words[0].lower().strip(".,;:!?()") not in POSITION_PREPOSITIONS:
        return False
    for word in words:
        lowered = word.lower().strip(".,;:!?()")
        if (lowered in NEGATION or lowered in TIME_WORDS
                or lowered in IMPORTANT_WORDS):
            return False
    for word in words[1:]:
        clean = word.strip(".,;:!?()«»\"'")
        if len(clean) > 1 and clean[0].isupper() and not clean.isupper():
            return False
    return True


def _is_orphan_landmark(text, cleaned):
    """«кран с водой при мечети» → «мечети»: ориентир без объекта.

    Описание положения режется целиком, только когда фраза короткая.
    Если мусорный оборот («кран с водой») убран раньше, от «при мечети»
    остаётся голый ориентир; такая подпись тоже не нужна.  Собственное
    имя после предлога («У Лёмы») остаётся.
    """
    words = cleaned.split()
    if not 1 <= len(words) <= 2:
        return False
    for word in words:
        clean = word.strip(".,;:!?()«»\"'")
        if not clean or clean[0].isupper():
            return False
    pattern = r"\b(?:%s)\s+%s\b" % (
        "|".join(POSITION_PREPOSITIONS),
        r"\s+".join(re.escape(word.lower()) for word in words),
    )
    return re.search(pattern, text.lower()) is not None


def _plural_ru(count, forms):
    """Русская форма после числа: 1 палатка, 2 палатки, 5 палаток."""
    if count % 100 in (11, 12, 13, 14):
        return forms[2]
    digit = count % 10
    if digit == 1:
        return forms[0]
    if digit in (2, 3, 4):
        return forms[1]
    return forms[2]


def _unit_noun(word):
    """Русское слово единицы количества мест: «палатка» или «место»."""
    lowered = word.lower()
    if lowered.startswith(("мест", "stell")):
        return "место"
    if lowered in ("place", "places", "spot", "spots", "stelle", "stellen",
                   "platz", "plätze", "emplacement", "emplacements", "yer"):
        return "место"
    return "палатка"


def _ru_capacity(number, unit):
    """Количество мест по-русски: «10 tents» → «10 палаток».

    Числа остаются в исходном виде (цифры, диапазон, «+»), кроме чисел
    словами: они переводятся в цифры («one tent» → «1 палатка»).  Форма
    единицы согласуется с последним числом: «1-2 палатки», «5+ палаток».
    """
    text = re.sub(r"\s*([-–—+])\s*", r"\1", number)
    text = re.sub(r"\bor\b", "или", text, flags=re.IGNORECASE)
    words = []
    for word in text.split():
        value = WORD_NUMBERS.get(word.lower().strip("+"))
        words.append(str(value) if value else word)
    text = " ".join(words)
    digits = re.findall(r"\d+", text)
    count = int(digits[-1]) if digits else 1
    return f"{text} {_plural_ru(count, CAPACITY_FORMS[_unit_noun(unit)])}"


def _clean_segment(text, kind):
    """Чистит одну часть имени; пустая строка — часть не нужна."""
    text = text.strip()
    if not text:
        return ""
    capacity = []
    for match in CAPACITY_MANY_RE.finditer(text):
        unit = match.group("many_unit")
        item = f"{CAPACITY_MANY}+ {_plural_ru(CAPACITY_MANY, CAPACITY_FORMS[_unit_noun(unit)])}"
        if item.lower() not in [x.lower() for x in capacity]:
            capacity.append(item)
    for match in CAPACITY_RE.finditer(text):
        number = match.group("num") or match.group("word_num")
        unit = match.group("unit") or match.group("word_unit")
        item = _ru_capacity(number, unit)
        if item.lower() not in [x.lower() for x in capacity]:
            capacity.append(item)
    if capacity:
        return ", ".join(capacity)
    cleaned = text
    for phrase in JUNK_PHRASES.get(kind, ()):
        cleaned = _sub_junk(cleaned, phrase)
    cleaned = " ".join(cleaned.split()).strip(" ,;:-–—/")
    # Скобки после снятия мусора: пустые убираются, непарная (от срезанной
    # половины оборота) — тоже, парные остаются частью имени.
    cleaned = re.sub(r"\(\s*\)", " ", cleaned)
    cleaned = " ".join(cleaned.split())
    while cleaned.count("(") > cleaned.count(")") and "(" in cleaned:
        index = cleaned.index("(")
        cleaned = cleaned[:index] + cleaned[index + 1:]
    while cleaned.count(")") > cleaned.count("(") and ")" in cleaned:
        index = cleaned.rindex(")")
        cleaned = cleaned[:index] + cleaned[index + 1:]
    cleaned = cleaned.strip(" ,;:-–—/")
    if (cleaned.startswith("(") and cleaned.endswith(")")
            and not text.startswith("(")):
        # Скобка стала внешней после снятия оборота: «Место под палатку
        # (LTE, рядом вода)» → «LTE, рядом вода».
        cleaned = cleaned[1:-1].strip(" ,;:-–—/")
    if not cleaned:
        return ""
    if _is_numbered_name(cleaned, kind):
        return cleaned
    if _has_keep_phrase(cleaned):
        # Оборот с полезной информацией («information center», «no camping»)
        # не обрезаем: иначе потеряем сам оборот.
        return cleaned
    if kind in POSITION_PHRASE_KINDS and _is_position_phrase(cleaned):
        return ""
    if not _has_content(cleaned, kind, whole=cleaned == text):
        return ""
    if kind in POSITION_PHRASE_KINDS and _is_orphan_landmark(text, cleaned):
        return ""
    return cleaned


def clean_name(value, kind):
    """Чистит имя; пустая строка — имя нужно убрать."""
    text = " ".join(str(value).split())
    if not text:
        return ""
    if kind in VIEW_DESCRIPTOR_KINDS and VIEW_DESCRIPTOR_RE.search(text):
        # Имя описывает вид, а не называет точку: подписи у точки нет.
        return ""
    kept = []
    for piece, separator in _segments(text):
        cleaned = _clean_segment(piece, kind)
        if not cleaned:
            continue
        if kept:
            kept.append(separator if separator.strip() else " ")
        kept.append(cleaned)
    return "".join(kept).strip(" ,;")

def _clean_layer(path, kind, stats, cancel=None):
    """Чистит один файл слоя: имена, ``name_original`` и удаление без воды."""
    connection = sqlite_fields.connect(path)
    try:
        table = sqlite_fields.table_name(connection, path)
        columns = {
            row[1].lower(): row[1]
            for row in connection.execute(f'PRAGMA table_info("{table}")')
        }
        names = [
            (key, value) for key, value in sorted(columns.items())
            if _is_name_field(value)
        ]
        if not names:
            return
        table = f'"{table}"'
        for _key, value in names:
            original = _original_field(value)
            if original.lower() in columns:
                continue
            try:
                connection.execute(
                    f'ALTER TABLE {table} ADD COLUMN "{original}" TEXT'
                )
            except sqlite3.DatabaseError:
                # Поле с другим регистром уже есть: пишем в него.
                pass
            columns[original.lower()] = original
        reads = ", ".join(f'"{value}"' for _key, value in names)
        rows = connection.execute(
            f'SELECT rowid, {reads} FROM {table}'
        ).fetchall()
        updates = []
        removed = []
        for position, row in enumerate(rows):
            if cancel is not None and position % 2000 == 0 and cancel.is_set():
                raise InterruptedError("POI names cancelled")
            row_id, values = row[0], row[1:]
            changed = []
            for (field, name), value in zip(names, values):
                if value is None or not str(value).strip():
                    continue
                result = clean_name(value, kind)
                if result == str(value):
                    continue
                changed.append((name, result, value))
            if not changed:
                stats["same"] += 1
            else:
                stats["changed"] += 1
                if all(not result for _name, result, _value in changed):
                    stats["cleared"] += 1
                else:
                    stats["shortened"] += 1
            if kind in WATER_KINDS:
                states = {water_state(value) for value in values
                          if value is not None and str(value).strip()}
                if "absent" in states:
                    removed.append(row_id)
                    stats["water_absent"] += 1
                    continue
                if "present" in states:
                    stats["water_present"] += 1
            if changed:
                assignments = []
                arguments = []
                for name, result, value in changed:
                    assignments.append(f'"{name}" = ?')
                    arguments.append(result or None)
                    assignments.append(f'"{_original_field(name)}" = ?')
                    arguments.append(value)
                arguments.append(row_id)
                updates.append(
                    (f'UPDATE {table} SET ' + ", ".join(assignments)
                     + " WHERE rowid = ?", arguments)
                )
        for statement, arguments in updates:
            connection.execute(statement, arguments)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    if removed:
        _delete_rows(path, removed)


def _delete_rows(path, row_ids):
    """Удаляет объекты по идентификаторам через OGR.

    Родник, из которого нельзя набрать воды, на карте не нужен.  Удаление
    идёт через драйвер, чтобы он сам поправил пространственный индекс.
    """
    dataset = ogr.Open(str(path), 1)
    if dataset is None:
        return
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return
        layer.StartTransaction()
        for row_id in row_ids:
            layer.DeleteFeature(int(row_id))
        layer.CommitTransaction()
    finally:
        dataset = None


def apply(vector_dir, cancel=None):
    """Чистит имена всех слоёв с туристическими объектами.

    Возвращает счётчики: ``changed`` — сколько объектов изменено,
    ``cleared`` — у скольких имя убрано целиком, ``shortened`` — у
    скольких осталось часть имени, ``water_absent`` — сколько объектов
    удалено как источники без воды.
    """
    ogr.UseExceptions()
    stats = collections.Counter({
        "layers": 0, "changed": 0, "cleared": 0, "shortened": 0,
        "same": 0, "water_present": 0, "water_absent": 0,
    })
    for stem, kind in sorted(LAYERS.items()):
        path = Path(vector_dir) / f"{stem}.sqlite"
        if not path.exists():
            continue
        stats["layers"] += 1
        _clean_layer(path, kind, stats, cancel=cancel)
    return dict(stats)
