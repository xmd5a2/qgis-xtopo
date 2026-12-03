import bz2
import gzip
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import i18n, osmium_prefilter, osmium_tool
from .osm_convert import (
    AREA_MAN_MADE, AREA_POWER, FieldNames, relation_is_sea_archipelago,
)


# Порядок слоёв драйвера OSM: драйвер читает файл потоково
# (nodes -> ways -> relations) и раскладывает объекты по этим слоям.
INTERLEAVED_LAYER_ORDER = (
    "points", "lines", "multilinestrings", "multipolygons", "other_relations",
)

# Запас вокруг bbox при грубом фильтре GDAL (в градусах и доля от размера
# области).  Фильтр драйвера — пост-фильтр: он уменьшает число
# построенных геометрий линий и полигонов, но блоки файла выбираются по
# слою точек.  Основное ускорение даёт вырезка osmium.
FILTER_MARGIN_DEGREES = 0.05
FILTER_MARGIN_RATIO = 0.1

# До какого размера выгрузки way-члены отношений читаются osmium-ом
# параллельно основному проходу.  На больших файлах словари членов
# занимают слишком много памяти, и восстановление идёт после чтения.
EARLY_SOURCE_BYTES = 64 * 1024 * 1024

INTERNAL_FIELDS = {
    "osm_id", "osm_way_id", "z_order", "land_area", "all_tags", "other_tags",
}
HSTORE_PATTERN = re.compile(r'"((?:\\.|[^"\\])*)"\s*=>\s*"((?:\\.|[^"\\])*)"')
OPL_ESCAPE = re.compile(r"%([0-9a-fA-F]+)%")

# Слои, где восстанавливаются way-члены отношений.  Драйвер GDAL не
# отдаёт отдельным объектом замкнутый внешний член мультиполигона: он
# входит в геометрию отношения.  Если у самого way есть собственные теги
# (постоянная вода внутри пересыхающего водохранилища, граница с
# admin_level), эти теги теряются и объект пропадает из слоя.  osmium
# достаёт такие члены по тегам отношений; совпадающие по слою с полным
# отношением не добавляются, чтобы не плодить дубликаты.
RELATION_MEMBER_LAYERS = (
    "water", "water_intermittent", "admin_level_2", "admin_level_4",
)

# Для этих слоёв osmium ищет ещё и сами way: граница может быть внешним
# членом отношения другого уровня (город, admin_level=7), и тогда GDAL
# забирает её в геометрию этого отношения, хотя собственный тег way
# относится к стране или региону.
RELATION_MEMBER_WAY_LAYERS = ("admin_level_2", "admin_level_4")


class PbfError(RuntimeError):
    pass


# Год GDAL, в котором появилось датасетное чтение с указанием слоя.
MINIMAL_GDAL = 3060000


def _gdal():
    from osgeo import gdal, ogr

    from .memory import gdal_cache_mb

    gdal.UseExceptions()
    ogr.UseExceptions()
    gdal.SetConfigOption("GDAL_CACHEMAX", str(gdal_cache_mb()))
    return gdal, ogr


_OGR_BINDINGS = None
_OGR_FEATURE_TYPE = None


def _ogr_bindings():
    """Сырые SWIG-функции OGR без обёрток osgeo.ogr.

    Обёртки ``Feature.GetFieldAsString`` и ``Feature.GetField`` проверяют
    тип поля и оборачивают геометрию в weakref на каждом вызове.  На
    миллионах объектов это несколько секунд, а все поля OSM-слоёв
    читаются как строки.
    """
    global _OGR_BINDINGS
    if _OGR_BINDINGS is None:
        try:
            from osgeo import _ogr as bindings
        except ImportError:  # pragma: no cover - старые сборки GDAL
            bindings = False
        _OGR_BINDINGS = bindings
    return _OGR_BINDINGS


def _swig_feature(feature):
    """Настоящий объект GDAL, а не подделка из тестов."""
    global _OGR_FEATURE_TYPE
    if _OGR_FEATURE_TYPE is None:
        try:
            from osgeo import ogr
        except ImportError:  # pragma: no cover - старые сборки GDAL
            _OGR_FEATURE_TYPE = False
        else:
            _OGR_FEATURE_TYPE = ogr.Feature
    return (
        _OGR_FEATURE_TYPE is not False
        and isinstance(feature, _OGR_FEATURE_TYPE)
    )


# Запасной конфиг OSM-драйвера, если системный osmconf.ini не найден.
# Секции повторяют стандартный файл: без [lines]/[multipolygons] драйвер
# не отдаёт osm_id/osm_way_id, и линии с полигонами теряются целиком.
_FALLBACK_OSM_CONFIG = """[points]
osm_id=yes
attributes=name,barrier,highway,ref,address,is_in,place,man_made
unsignificant=created_by,converted_by,source,time,ele,attribution
ignore=created_by,converted_by,source,time,note,todo,openGeoDB
other_tags=yes

[lines]
osm_id=yes
attributes=name,highway,waterway,aerialway,barrier,man_made,railway
ignore=created_by,converted_by,source,time,note,todo,openGeoDB
other_tags=yes

[multipolygons]
osm_id=yes
attributes=name,type,aeroway,amenity,admin_level,barrier,boundary,building,craft,geological,historic,land_area,landuse,leisure,man_made,military,natural,office,place,shop,sport,tourism
ignore=created_by,converted_by,source,time,note,todo,openGeoDB
other_tags=yes

[multilinestrings]
osm_id=yes
attributes=name,type
ignore=created_by,converted_by,source,time,note,todo,openGeoDB
other_tags=yes

[other_relations]
osm_id=yes
attributes=name,type
ignore=created_by,converted_by,source,time,note,todo,openGeoDB
other_tags=yes
"""

# Ключи, которые должны попадать в other_tags: их читают запросы и
# правила.  ``area`` и ``fixme`` стандартный osmconf.ini выбрасывает,
# из-за чего условия area=yes и fixme!~".*" не срабатывали.
_IGNORED_KEYS = frozenset({"ele", "area", "fixme"})

# Стандартный список closed_ways_are_polygons из osmconf.ini.  Нужен,
# только если строки в конфиге нет вовсе: создавать её надо целиком,
# иначе GDAL потеряет площадные ключи по умолчанию.
_DEFAULT_POLYGON_KEYS = (
    "aeroway", "amenity", "boundary", "building", "craft", "geological",
    "historic", "landuse", "leisure", "military", "natural", "office", "place",
    "shop", "sport", "tourism", "highway=platform", "public_transport=platform",
)


def _system_osm_config():
    """Путь к системному osmconf.ini, если он доступен."""
    from osgeo import gdal

    candidates = []
    for name in ("OSM_CONFIG_FILE", "GDAL_DATA"):
        value = gdal.GetConfigOption(name) or os.environ.get(name)
        if value:
            path = Path(value)
            candidates.append(
                path if path.name == "osmconf.ini" else path / "osmconf.ini"
            )
    candidates.extend([
        Path(sys.prefix) / "share" / "gdal" / "osmconf.ini",
        Path("/usr/share/gdal/osmconf.ini"),
        Path("/usr/local/share/gdal/osmconf.ini"),
    ])
    try:
        import qgis

        prefix = Path(qgis.__file__).resolve().parent.parent
        candidates.append(prefix / "share" / "gdal" / "osmconf.ini")
    except Exception:
        pass
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def ensure_osm_config(config):
    """Готовит osmconf.ini для чтения PBF.

    Копия системного конфига без ``ele``/``area``/``fixme`` в ``ignore``
    возвращает высоту пиков и теги, по которым фильтруют запросы.
    В ``closed_ways_are_polygons`` дописываются площадные ``man_made``,
    ``power`` и ``waterway``: без них замкнутые резервуары, силосы,
    электростанции и речные русла приходили линиями и пропадали в
    полигональных слоях.
    """
    source = _system_osm_config()
    if source is not None:
        text = source.read_text(encoding="utf-8", errors="replace")
    else:
        text = _FALLBACK_OSM_CONFIG
    additions = [f"man_made={value}" for value in sorted(AREA_MAN_MADE)]
    additions.extend(f"power={value}" for value in sorted(AREA_POWER))
    additions.extend((
        "waterway=riverbank", "waterway=dock", "building:part",
    ))
    present = any(
        line.strip().startswith("closed_ways_are_polygons=")
        for line in text.splitlines()
    )
    inserted = present
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and not inserted:
            # Строки нет в конфиге: создаём её в общей секции, иначе
            # GDAL останется без площадных ключей по умолчанию.
            lines.append(
                "closed_ways_are_polygons="
                + ",".join(_DEFAULT_POLYGON_KEYS + tuple(additions))
            )
            inserted = True
        if stripped.startswith("closed_ways_are_polygons="):
            tokens = [
                token.strip()
                for token in stripped.split("=", 1)[1].split(",")
                if token.strip()
            ]
            for pair in additions:
                if pair not in tokens:
                    tokens.append(pair)
            line = "closed_ways_are_polygons=" + ",".join(tokens)
            inserted = True
        if stripped.startswith("ignore="):
            keys = [
                key for key in stripped[len("ignore="):].split(",")
                if key.strip().lower() not in _IGNORED_KEYS
            ]
            line = "ignore=" + ",".join(keys)
        lines.append(line)
    if not inserted:
        lines.append(
            "closed_ways_are_polygons="
            + ",".join(_DEFAULT_POLYGON_KEYS + tuple(additions))
        )
    content = "\n".join(lines) + "\n"
    target = Path(config.config_dir) / "osmconf.ini"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.read_text(encoding="utf-8") != content:
        target.write_text(content, encoding="utf-8")
    return target


def _set_osm_config(path):
    from osgeo import gdal

    gdal.SetConfigOption(
        "OSM_CONFIG_FILE", str(path) if path is not None else None
    )


def _unescape(value):
    return (
        value.replace('\\"', '"')
        .replace("\\'", "'")
        .replace("\\\\", "\\")
    )


def parse_tags(value):
    if not value:
        return {}
    text = str(value).strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
            return {str(key): str(item) for key, item in data.items()}
        except (ValueError, TypeError):
            return {}
    result = {}
    for key, item in HSTORE_PATTERN.findall(text):
        result[_unescape(key)] = _unescape(item)
    return result


@dataclass
class QueryFilter:
    kind: str
    conditions: list
    special: str = ""


def parse_query(query_text):
    filters = []
    pattern = re.compile(r"(node|way|relation)\s*((?:\[[^\]]*\]\s*)+)")
    for match in pattern.finditer(query_text):
        kind = match.group(1)
        conditions = []
        for raw in re.findall(r"\[([^\]]*)\]", match.group(2)):
            raw = raw.strip()
            missing = re.match(r'^!\s*"([^"]+)"$', raw)
            if missing:
                # [!"key"] — тега нет; в отличие от [key!="value"],
                # отсутствие тега здесь как раз и требуется.
                conditions.append((missing.group(1), "!", None, None, None))
                continue
            condition = re.match(
                r'^"([^"]+)"\s*(?:(!?=)\s*"([^"]*)"|(!?~)\s*"([^"]*)")?$',
                raw,
            )
            if condition:
                key, operator, value, regex_operator, regex = condition.groups()
                conditions.append((key, operator, value, regex_operator, regex))
            else:
                conditions.append((raw.strip('"'), None, None, None, None))
        filters.append(QueryFilter(kind, conditions))
    if re.search(r"node\s*\(\s*r\.relations", query_text):
        filters.append(QueryFilter("node", [], special="relation_member"))
    return filters


def _condition_matches(properties, condition):
    key, operator, value, regex_operator, regex = condition
    if operator == "!":
        return key not in properties
    if key not in properties:
        return operator == "!=" or regex_operator == "!~"
    actual = str(properties[key])
    if operator == "=":
        return actual == value
    if operator == "!=":
        return actual != value
    if regex_operator == "~":
        return re.search(regex or "", actual) is not None
    if regex_operator == "!~":
        return re.search(regex or "", actual) is None
    return True


def _matches_properties(kind, properties, query_filter):
    if kind != query_filter.kind:
        return False
    return all(_condition_matches(properties, condition) for condition in query_filter.conditions)


def _feature_kind(feature):
    properties = feature.get("properties") or {}
    kind = properties.get("@type")
    if kind in ("node", "way", "relation"):
        return kind
    osm_id = str(properties.get("@id", ""))
    if "/" in osm_id:
        return osm_id.split("/", 1)[0]
    geometry = feature.get("geometry") or {}
    if geometry.get("type") == "Point":
        return "node"
    return "way"


def matches(feature, query_filter):
    return _matches_properties(
        _feature_kind(feature), feature.get("properties") or {}, query_filter
    )


def filter_features(features, query_text):
    filters = [item for item in parse_query(query_text) if not item.special]
    if not filters:
        return []
    return [
        feature for feature in features
        if any(matches(feature, query_filter) for query_filter in filters)
    ]


@dataclass
class QuerySpec:
    name: str
    filters: list


class QueryIndex:
    def __init__(self, query_texts):
        self.specs = []
        self.by_key = {}
        self.keys_by_kind = {}
        self.other = []
        # Разобранные запросы по видам объектов.  Подбор идёт по этим
        # таблицам: здесь нет кортежей-ключей и проверок под условие,
        # которые индекс уже решил.
        self._eq_tables = {}
        self._exists_tables = {}
        self._other_by_kind = {}
        # Запросы, которым нужны члены отношений: драйвер PBF их не
        # отдаёт.  Это ограничение режима, а не ошибка данных, поэтому
        # список попадает в информационные заметки.
        self.unsupported = []
        for name, text in query_texts.items():
            filters = [item for item in parse_query(text) if not item.special]
            if not filters:
                if "r.relations" in text:
                    self.unsupported.append(name)
                continue
            spec = QuerySpec(name, filters)
            self.specs.append(spec)
            for query_filter in filters:
                if not query_filter.conditions:
                    self.other.append((spec, query_filter))
                    self._add_other(query_filter.kind, spec, query_filter)
                    continue
                key, operator, value, regex_operator, regex = query_filter.conditions[0]
                if operator == "=":
                    index = (query_filter.kind, key, "eq", value)
                elif operator is None and regex_operator is None:
                    index = (query_filter.kind, key, "exists", None)
                else:
                    self.other.append((spec, query_filter))
                    self._add_other(query_filter.kind, spec, query_filter)
                    continue
                self.by_key.setdefault(index, []).append((spec, query_filter))
                self.keys_by_kind.setdefault(query_filter.kind, set()).add(key)
                self._add_indexed(
                    query_filter, spec, index, key, value,
                )

    def _add_indexed(self, query_filter, spec, index, key, value):
        """Запомнить запрос в таблице по виду объекта.

        Простые запросы (одно условие) проверять при подборе не нужно:
        условие уже выполнено — объект попал в таблицу по самому
        значению поля.  Остальные проверяются как раньше.
        """
        simple = len(query_filter.conditions) == 1
        item = (spec, query_filter, simple)
        kind = query_filter.kind
        if index[2] == "eq":
            table = self._eq_tables.setdefault(kind, {}).setdefault(key, {})
            table.setdefault(value, []).append(item)
        else:
            table = self._exists_tables.setdefault(kind, {}).setdefault(key, [])
            table.append(item)

    def _add_other(self, kind, spec, query_filter):
        """Запрос без условия по значению: проверяется целиком."""
        self._other_by_kind.setdefault(kind, []).append(
            (spec, query_filter, False)
        )

    def matching_names(self, kind, properties):
        """Слои, в которые попадает объект с такими свойствами.

        Объектов в выгрузке миллионы, а запросов — сотни, поэтому
        подбор идёт по индексу: сначала по значению поля, потом по
        наличию поля.  Условие, по которому объект попал в таблицу,
        выполняется по построению, поэтому простые запросы (с одним
        условием) не проверяются повторно.
        """
        names = set()
        eq_tables = self._eq_tables.get(kind)
        if eq_tables:
            for key, value in properties.items():
                table = eq_tables.get(key)
                if not table:
                    continue
                items = table.get(value)
                if not items:
                    continue
                for spec, query_filter, simple in items:
                    if spec.name in names:
                        continue
                    if simple or _matches_properties(
                        kind, properties, query_filter
                    ):
                        names.add(spec.name)
        exists_tables = self._exists_tables.get(kind)
        if exists_tables:
            for key, items in exists_tables.items():
                if properties.get(key) is None:
                    continue
                for spec, query_filter, simple in items:
                    if spec.name in names:
                        continue
                    if simple or _matches_properties(
                        kind, properties, query_filter
                    ):
                        names.add(spec.name)
        for spec, query_filter, simple in self._other_by_kind.get(kind, ()):
            if spec.name in names:
                continue
            if _matches_properties(kind, properties, query_filter):
                names.add(spec.name)
        return names


@dataclass
class PbfProbe:
    total: int
    in_bbox: int
    matched: int
    elapsed: float


@dataclass
class PbfDataset:
    feature_files: dict
    warnings: list = field(default_factory=list)
    # Ожидаемые особенности режима PBF: это не предупреждения, а пояснения
    # к журналу (грубый фильтр, объединение выгрузок).
    notes: list = field(default_factory=list)
    dataset: object = None
    temp_files: list = field(default_factory=list)
    # Исходные PBF: по ним fallback названий границ читает теги отношений,
    # которые драйвер GDAL выбрасывает вместе с неполной геометрией.
    source_paths: list = field(default_factory=list)
    # Отношения admin_level из тех же PBF.  Обычное чтение их уже разбирает
    # для восстановления way-членов, поэтому fallback названий не сканирует
    # файл второй раз: ``уровень -> {id: (члены, теги)}``.
    admin_relations: dict = field(default_factory=dict)
    # Счётчики для журнала: просмотрено объектов и записано совпадений.
    # Параллельное чтение складывает их по частям.
    seen_count: int = 0
    written_count: int = 0

    def close(self):
        self.dataset = None
        for path in self.temp_files:
            Path(path).unlink(missing_ok=True)
        self.temp_files = []


def _decompress(source, temp_dir, stem="source", cancel=None):
    suffix = source.suffix.lower()
    if suffix in (".bz2", ".gz"):
        opener = bz2.open if suffix == ".bz2" else gzip.open
        destination = Path(temp_dir) / f"{stem}.osm"
        try:
            with opener(source, "rb") as reader, destination.open("wb") as writer:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise InterruptedError("PBF decompression cancelled")
                    chunk = reader.read(1024 * 1024)
                    if not chunk:
                        break
                    writer.write(chunk)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return destination, [destination]
    if suffix == ".o5m":
        raise PbfError("The .o5m format is not supported without osmium; use .pbf or .osm.")
    return source, []


def _bbox_geometry(ogr, bbox):
    wkt = (
        "POLYGON (("
        f"{bbox.lon_min} {bbox.lat_min},"
        f"{bbox.lon_max} {bbox.lat_min},"
        f"{bbox.lon_max} {bbox.lat_max},"
        f"{bbox.lon_min} {bbox.lat_max},"
        f"{bbox.lon_min} {bbox.lat_min}"
        "))"
    )
    return ogr.CreateGeometryFromWkt(wkt)


def _kind_for_layer(layer_name, feature, internal=None):
    """Вид объекта слоя: точка, линия или отношение.

    ``internal`` — индексы служебных полей слоя: индекс поля берётся из
    кэша, а не ищется по имени на каждом объекте.
    """
    if layer_name == "points":
        return "node"
    if layer_name == "lines":
        return "way"
    if layer_name == "multipolygons":
        index = None if internal is None else internal.get("osm_way_id")
        if index is None:
            # Поле может отсутствовать в пользовательском osmconf.ini:
            # GetField по имени тогда бросает KeyError.
            index = feature.GetFieldIndex("osm_way_id")
        if index is not None and index >= 0:
            bindings = _ogr_bindings()
            if bindings and _swig_feature(feature):
                way_id = bindings.Feature_GetFieldAsString(feature, index)
            else:
                way_id = feature.GetField(index)
        else:
            way_id = None
        if way_id not in (None, "", 0, "0"):
            return "way"
        return "relation"
    return "relation"


def _source_properties(properties, allowed):
    """Свойства для записи в источник: только нужные рецепту.

    ``allowed`` — точные имена полей; названия (``name``, ``name:*``)
    сохраняются всегда: от них зависит переключение языка карты.
    """
    if allowed is None:
        return properties
    return {
        key: value for key, value in properties.items()
        if key in allowed or key.lower().startswith("name")
    }


def _write_matches(handles, feature_files, field_names, pbf_dir, matched,
                   properties, geometry, field_sets, resolve_names=True):
    """Записывает объект в NDJSON всех подходящих запросов.

    ``resolve_names`` выключается у частей параллельного чтения: общее
    разрешение имён строит проход порядка по целой выгрузке, и склейка
    применяет его уже к готовым строкам.
    """
    base_json = None
    for name in matched:
        handle = handles.get(name)
        if handle is None:
            path = pbf_dir / f"{name}.ndjson"
            # Файл открыт в двоичном режиме: позиция записи нужна
            # побайтовая, чтобы при откате обрезать файл до нужного
            # места.
            handle = path.open("wb")
            handles[name] = handle
            feature_files[name] = path
        # В источник пишем только поля, которые нужны рецепту:
        # GeoJSON-драйвер разбирает все свойства, и сотни лишних тегов
        # стоили десятки секунд на каждом сохранении.
        allowed = field_sets.get(name)
        if allowed is None:
            source_properties = properties
            if base_json is None:
                base_json = json.dumps(
                    properties, ensure_ascii=False, separators=(",", ":"),
                )
            source_json = base_json
        else:
            source_properties = _source_properties(properties, allowed)
            source_json = json.dumps(
                source_properties, ensure_ascii=False,
                separators=(",", ":"),
            )
        # Имена полей приводятся к уникальным без учёта регистра: иначе
        # SQLite не создаёт таблицу.
        if resolve_names:
            resolved = field_names[name].apply(source_properties)
        else:
            resolved = source_properties
        properties_json = (
            source_json
            if resolved is source_properties
            else json.dumps(
                resolved, ensure_ascii=False, separators=(",", ":"),
            )
        )
        handle.write(
            (
                '{"type":"Feature","properties":'
                + properties_json
                + ',"geometry":'
                + geometry
                + "}\n"
            ).encode("utf-8")
        )


def _unescape_opl(value):
    """Декодирует значение OPL (``%<hex>%``, включая не-ASCII)."""
    def decode(match):
        try:
            return chr(int(match.group(1), 16))
        except (ValueError, OverflowError):
            return match.group(0)

    return OPL_ESCAPE.sub(decode, value)


def _opl_tags(token):
    """Теги из поля OPL, начинающегося с ``T``."""
    tags = {}
    for item in token[1:].split(","):
        key, separator, value = item.partition("=")
        if separator and key:
            tags[_unescape_opl(key)] = _unescape_opl(value)
    return tags


def _parse_opl_objects(text):
    """Узлы, way и отношения из вывода ``osmium ... -f opl``.

    Принимает строку или итерируемое из строк: файл может быть большим,
    а разбор потоковый.  Возвращает три словаря: координаты узлов,
    контуры и теги way, участников и теги отношений.
    """
    if isinstance(text, str):
        text = text.splitlines()
    nodes = {}
    ways = {}
    relations = {}
    for line in text:
        line = line.rstrip("\r\n")
        if line.startswith("n"):
            match = re.match(r"n(\d+)", line)
            if not match:
                continue
            lon = lat = None
            for token in line.split(" ")[1:]:
                if token.startswith("x"):
                    try:
                        lon = float(token[1:])
                    except ValueError:
                        lon = None
                elif token.startswith("y"):
                    try:
                        lat = float(token[1:])
                    except ValueError:
                        lat = None
            if lon is not None and lat is not None:
                nodes[int(match.group(1))] = (lon, lat)
        elif line.startswith("w"):
            match = re.match(r"w(\d+)", line)
            if not match:
                continue
            refs = []
            tags = {}
            for token in line.split(" ")[1:]:
                if token.startswith("N"):
                    refs = [
                        int(item[1:]) for item in token[1:].split(",")
                        if item.startswith("n") and item[1:].isdigit()
                    ]
                elif token.startswith("T"):
                    tags = _opl_tags(token)
            ways[int(match.group(1))] = (refs, tags)
        elif line.startswith("r"):
            match = re.match(r"r(\d+)", line)
            if not match:
                continue
            members = []
            tags = {}
            for token in line.split(" ")[1:]:
                if token.startswith("M"):
                    for item in token[1:].split(","):
                        member = re.match(
                            r"^([nwr])(\d+)(?:@(\S*))?$", item
                        )
                        if member:
                            members.append((
                                member.group(1),
                                int(member.group(2)),
                                member.group(3) or "",
                            ))
                elif token.startswith("T"):
                    tags = _opl_tags(token)
            relations[int(match.group(1))] = (members, tags)
    return nodes, ways, relations


def _member_filters(index, names, kind):
    """Фильтры osmium для объектов указанного вида, у которых нужны члены.

    Берутся только положительные условия ``[key="value"]``: они дают
    надмножество объектов запроса, а точное совпадение (включая
    ``intermittent``) проверяется тем же ``QueryIndex``, что и при
    обычном чтении PBF.
    """
    specs = {spec.name: spec for spec in index.specs}
    expressions = []
    for name in names:
        spec = specs.get(name)
        if spec is None:
            continue
        for query_filter in spec.filters:
            if query_filter.kind != kind:
                continue
            parts = []
            for key, operator, value, _regex_operator, _regex in (
                query_filter.conditions
            ):
                if operator != "=" or not value:
                    continue
                if any(item in key or item in value for item in (",", "=")):
                    continue
                parts.append(f"{key}={value}")
            expression = f"{kind[:1]}/" + ",".join(parts)
            if parts and expression not in expressions:
                expressions.append(expression)
    return expressions


def _relation_member_filters(index, names):
    return _member_filters(index, names, "relation")


def _way_member_filters(index, names):
    return _member_filters(index, names, "way")


def _marine_archipelago_ids(relations, ways):
    """Id отношений-архипелагов, которые описывают море, а не сушу."""
    result = set()
    for relation_id, (members, tags) in relations.items():
        if tags.get("place") != "archipelago":
            continue
        member_tags = [
            ways[ref][1]
            for kind, ref, _role in members
            if kind == "w" and ref in ways
        ]
        if relation_is_sea_archipelago(tags, member_tags):
            result.add(f"relation/{relation_id}")
    return result


def _read_marine_archipelagos(executable, source, pbf_dir, position,
                              cancel=None, warnings=None):
    """Отношения-архипелаги, которые на самом деле описывают море.

    osmium достаёт ``place=archipelago`` вместе с членами: только по
    тегам членов видно, собран архипелаг из береговых линий или из
    морских административных границ.  Без osmium или при ошибке
    возвращается пустой набор: основной путь чтения PBF от фильтра не
    зависит.
    """
    dump = pbf_dir / f"archipelago_{position}.opl"
    command = [
        str(executable), "tags-filter", "--no-progress", "-f", "opl",
        "-o", str(dump), str(source), "r/place=archipelago",
    ]
    try:
        code, _stdout, stderr = osmium_tool.run_process(
            command, cancel=cancel
        )
        if code != 0:
            message = stderr.decode("utf-8", "replace").strip()
            if message and warnings is not None:
                warnings.append(f"PBF: osmium tags-filter: {message}")
            return set()
        with dump.open("r", encoding="utf-8", errors="replace") as reader:
            _nodes, ways, relations = _parse_opl_objects(reader)
        return _marine_archipelago_ids(relations, ways)
    except InterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001 - фильтр не критичен
        if warnings is not None:
            warnings.append(
                f"PBF: морские архипелаги не прочитаны: {exc}"
            )
        return set()
    finally:
        dump.unlink(missing_ok=True)


def _ring_geometry(points):
    """Полигон из замкнутого кольца координат; None, если он вырожден."""
    from osgeo import ogr

    if len(points) < 4 or points[0] != points[-1]:
        return None
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for lon, lat in points:
        ring.AddPoint_2D(lon, lat)
    polygon = ogr.Geometry(ogr.wkbPolygon)
    polygon.AddGeometry(ring)
    if polygon.IsEmpty() or polygon.GetArea() <= 0:
        return None
    return polygon


def _way_bounds(refs, nodes):
    """Габариты way по узлам: (запад, восток, юг, север)."""
    min_lon = min_lat = float("inf")
    max_lon = max_lat = float("-inf")
    for node_id in refs:
        position = nodes.get(node_id)
        if position is None:
            continue
        lon, lat = position
        if lon < min_lon:
            min_lon = lon
        if lon > max_lon:
            max_lon = lon
        if lat < min_lat:
            min_lat = lat
        if lat > max_lat:
            max_lat = lat
    if min_lon > max_lon:
        return None
    return min_lon, max_lon, min_lat, max_lat


def _relation_bbox_members(relation, ways, nodes, bbox_geometry):
    """Члены отношения, которые могут попасть в вырез.

    Возвращает ``(members, touches)``: way-члены, чьи габариты задевают
    рамку (или узлы которых неизвестны), и признак того, что отношение
    вообще может дать объект в вырезе.  Члены за пределами выгрузки
    пропускаются: ``osmium getid`` их всё равно не найдёт.
    """
    members, _tags = relation
    if bbox_geometry is None:
        return list(members), True
    min_lon, max_lon, min_lat, max_lat = bbox_geometry.GetEnvelope()
    selected = []
    touches = False
    saw_way = False
    for member in members:
        kind, ref, _role = member
        if kind != "w":
            selected.append(member)
            continue
        saw_way = True
        if ref not in ways:
            # Член за пределами выгрузки: в вырез он всё равно не
            # попадёт.
            continue
        refs, _way_tags = ways[ref]
        bounds = _way_bounds(refs, nodes)
        if bounds is None:
            # Габариты не определить: оставляем, чтобы не потерять
            # участок, который может оказаться в охвате.
            selected.append(member)
            touches = True
            continue
        way_min_lon, way_max_lon, way_min_lat, way_max_lat = bounds
        if (
            way_min_lon <= max_lon and way_max_lon >= min_lon
            and way_min_lat <= max_lat and way_max_lat >= min_lat
        ):
            selected.append(member)
            touches = True
    # Отношение без way-членов (одни подотношения) оценить нечем:
    # оставляем его целиком.
    return selected, touches or not saw_way


def _relation_member_inputs(index, field_sets):
    """Слои и выражения osmium для восстановления way-членов."""
    names = [name for name in RELATION_MEMBER_LAYERS if name in field_sets]
    if not names:
        return [], []
    expressions = _relation_member_filters(index, names)
    way_names = [
        name for name in names if name in RELATION_MEMBER_WAY_LAYERS
    ]
    expressions += _way_member_filters(index, way_names)
    return names, expressions


def _read_relation_member_ways(config, index, pbf_dir, field_sets, paths,
                               cancel):
    """Читает osmium-ом way-члены отношений и их узлы.

    Возвращает ``(nodes, ways, relations, warnings)``.  Тяжёлая часть не
    зависит от основного прохода по PBF, поэтому её можно вести
    отдельным потоком.
    """
    _names, expressions = _relation_member_inputs(index, field_sets)
    warnings = []
    if not expressions:
        return {}, {}, {}, warnings
    executable = osmium_tool.find_osmium(config.temp_dir)
    if not executable:
        return {}, {}, {}, warnings
    nodes = {}
    ways = {}
    relations = {}
    for position, source in enumerate(paths, 1):
        # OPL пишется в файл: у большой выгрузки вывод в память занял бы
        # сотни мегабайт, хотя разбор всё равно потоковый.
        dump = pbf_dir / f"member_ways_{position}.opl"
        command = [
            str(executable), "tags-filter", "--no-progress", "-f", "opl",
            "-o", str(dump), str(source), *expressions,
        ]
        try:
            code, _stdout, stderr = osmium_tool.run_process(
                command, cancel=cancel
            )
            if code != 0:
                message = stderr.decode("utf-8", "replace").strip()
                if message:
                    warnings.append(f"PBF: osmium tags-filter: {message}")
                continue
            with dump.open("r", encoding="utf-8", errors="replace") as reader:
                part_nodes, part_ways, part_relations = _parse_opl_objects(
                    reader
                )
        except InterruptedError:
            raise
        except Exception as exc:  # noqa: BLE001 - восстановление не критично
            warnings.append(
                f"PBF: way-члены отношений не прочитаны: {exc}"
            )
            continue
        finally:
            dump.unlink(missing_ok=True)
        nodes.update(part_nodes)
        ways.update(part_ways)
        relations.update(part_relations)
    return nodes, ways, relations, warnings


def _write_relation_member_ways(index, handles, feature_files, field_names,
                                pbf_dir, field_sets, seen, bbox_geometry,
                                nodes, ways, relations, progress,
                                admin_relations=None):
    """Дописывает в слои прочитанные way-члены отношений."""
    names, _expressions = _relation_member_inputs(index, field_sets)
    if admin_relations is not None:
        # Теги нужны fallback подписей: драйвер GDAL выбрасывает отношение
        # целиком, если в вырез попала только часть его членов.  Здесь они
        # уже прочитаны, поэтому второй проход osmium не нужен.
        for relation_id, (members, tags) in relations.items():
            level = tags.get("admin_level", "")
            if level not in ("2", "4"):
                continue
            members, touches = _relation_bbox_members(
                (members, tags), ways, nodes, bbox_geometry
            )
            if not touches:
                continue
            admin_relations.setdefault(level, {}).setdefault(
                relation_id, (members, tags)
            )
    if not ways:
        return 0

    # Слои, которые уже покрывают отношения-владельцы way: их повторно
    # добавлять не нужно.  Неполное отношение драйвер выбрасывает целиком,
    # поэтому его члены не считаются покрытыми.
    relation_layers = {}
    inner_layers = {}
    for members, tags in relations.values():
        properties = dict(tags)
        properties["@type"] = "relation"
        layers = set(index.matching_names("relation", properties))
        if not layers:
            continue
        if any(
            kind == "w" and ref not in ways
            for kind, ref, _role in members
        ):
            continue
        for kind, ref, role in members:
            if kind != "w":
                continue
            # Пустая роль у внешнего члена отношения — то же самое, что
            # outer: GDAL включает его в геометрию отношения.  Без этого
            # members-ways восстанавливались повторно и давали дубли.
            if role.lower() in ("", "outer"):
                relation_layers.setdefault(ref, set()).update(layers)
            elif role.lower() == "inner":
                # Внутренний член — часть отношения: отдельным полигоном
                # он не восстанавливается (в слоях отношения).
                inner_layers.setdefault(ref, set()).update(layers)

    written = 0
    for way_id, (refs, tags) in ways.items():
        if not tags or len(refs) < 4 or refs[0] != refs[-1]:
            continue
        properties = dict(tags)
        properties["@type"] = "way"
        properties["@id"] = f"way/{way_id}"
        matched = set(index.matching_names("way", properties)) & set(names)
        if not matched:
            continue
        # Way уже пришёл отдельным объектом: восстанавливать нечего.
        if any(
            (layer, properties["@id"]) in seen
            for layer in ("lines", "multipolygons")
        ):
            continue
        matched -= relation_layers.get(way_id, set())
        # Внутренний член отношения в слои отношения не попадает: он
        # часть геометрии отношения, а не отдельный объект.
        matched -= inner_layers.get(way_id, set())
        matched = {
            name for name in matched if (name, properties["@id"]) not in seen
        }
        if not matched:
            continue
        points = [nodes.get(ref) for ref in refs]
        if any(point is None for point in points):
            continue
        polygon = _ring_geometry(points)
        if polygon is None:
            continue
        if bbox_geometry is not None and not polygon.Intersects(bbox_geometry):
            continue
        geometry = _feature_geometry_json(polygon)
        if geometry is None:
            continue
        _write_matches(
            handles, feature_files, field_names, pbf_dir, matched,
            properties, geometry, field_sets,
        )
        for name in matched:
            seen.add((name, properties["@id"]))
        written += 1
    if written and progress:
        progress(
            f"PBF: восстановлены way-члены отношений: объектов {written}"
        )
    return written


def _recover_relation_member_ways(config, index, handles, feature_files,
                                  field_names, pbf_dir, field_sets, seen,
                                  paths, bbox_geometry, cancel, progress,
                                  warnings, admin_relations=None):
    nodes, ways, relations, read_warnings = _read_relation_member_ways(
        config, index, pbf_dir, field_sets, paths, cancel,
    )
    warnings.extend(read_warnings)
    return _write_relation_member_ways(
        index, handles, feature_files, field_names, pbf_dir, field_sets,
        seen, bbox_geometry, nodes, ways, relations, progress,
        admin_relations=admin_relations,
    )


def _field_entries(definition, cache=None):
    """Поля слоя без служебных, с кэшем на время чтения файла.

    ``definition.GetFieldDefn(index).GetName()`` — вызов SWIG на каждое
    поле каждого объекта.  На миллионе объектов это десятки секунд,
    хотя набор полей у слоя не меняется.
    """
    key = ("fields", getattr(definition, "GetName", lambda: id(definition))())
    entries = cache.get(key) if cache is not None else None
    if entries is None:
        entries = []
        for index in range(definition.GetFieldCount()):
            name = definition.GetFieldDefn(index).GetName()
            if name not in INTERNAL_FIELDS:
                entries.append((index, name))
        if cache is not None:
            cache[key] = entries
    return entries


def _internal_indexes(definition, cache=None):
    """Индексы служебных полей слоя, один раз на файл."""
    definition_key = getattr(definition, "GetName", lambda: id(definition))()
    key = ("internal", definition_key)
    indexes = cache.get(key) if cache is not None else None
    if indexes is None:
        indexes = {}
        for name in ("osm_id", "osm_way_id", "other_tags", "all_tags"):
            index = definition.GetFieldIndex(name)
            if index >= 0:
                indexes[name] = index
        if cache is not None:
            cache[key] = indexes
    return indexes


def _feature_properties(feature, definition, kind, fields=None, internal=None):
    if fields is None:
        fields = _field_entries(definition)
    if internal is None:
        internal = _internal_indexes(definition)
    # Сначала известные поля драйвера OSM: они важнее одноимённых тегов из
    # other_tags, иначе тег в другом регистре переименовал бы «name».
    bindings = _ogr_bindings() if _swig_feature(feature) else None
    properties = {}
    if bindings:
        get_string = bindings.Feature_GetFieldAsString
        for index, name in fields:
            value = get_string(feature, index)
            if value:
                properties[name] = value

        osm_id = _field_text(feature, internal.get("osm_id"))
        if kind == "way":
            osm_id = _field_text(feature, internal.get("osm_way_id")) or osm_id
        if osm_id in (None, "", 0, "0"):
            return {}
        properties["@id"] = f"{kind}/{osm_id}"
        properties["@type"] = kind
        # all_tags и other_tags взаимоисключающие: если в конфиге включён
        # all_tags, читать other_tags бессмысленно.
        raw_tags = _field_text(feature, internal.get("other_tags"))
        if not raw_tags:
            raw_tags = _field_text(feature, internal.get("all_tags"))
    else:  # pragma: no cover - старые сборки GDAL
        for index, name in fields:
            value = feature.GetFieldAsString(index)
            if value:
                properties[name] = value

        osm_id = _field_at(feature, internal.get("osm_id"))
        if kind == "way":
            osm_id = _field_at(feature, internal.get("osm_way_id")) or osm_id
        if osm_id in (None, "", 0, "0"):
            return {}
        properties["@id"] = f"{kind}/{osm_id}"
        properties["@type"] = kind
        raw_tags = _field_at(feature, internal.get("other_tags"))
        if not raw_tags:
            raw_tags = _field_at(feature, internal.get("all_tags"))
    for key, value in parse_tags(raw_tags).items():
        if key not in properties:
            properties[key] = value
    return properties


def _field_at(feature, index):
    return feature.GetField(index) if index is not None else None


def _field_text(feature, index):
    """Строковое значение служебного поля без обёртки osgeo.ogr."""
    if index is None:
        return None
    return _ogr_bindings().Feature_GetFieldAsString(feature, index)


def _feature_geometry(feature):
    """Геометрия без weakref-обёртки osgeo.ogr, если это возможно."""
    bindings = _ogr_bindings()
    if bindings and _swig_feature(feature):
        return bindings.Feature_GetGeometryRef(feature)
    return feature.GetGeometryRef()


def _point_count(geometry):
    """Число точек геометрии с учётом колец полигона.

    У полигона внутри GEOMETRYCOLLECTION GetPointCount() возвращает ноль,
    хотя кольца содержат точки, поэтому у полигонов считаем их иначе.
    """
    if geometry is None:
        return 0
    if geometry.GetGeometryName() not in ("POLYGON", "MULTIPOLYGON"):
        return geometry.GetPointCount()
    total = 0
    parts = (
        [geometry]
        if geometry.GetGeometryName() == "POLYGON"
        else [geometry.GetGeometryRef(index) for index in range(geometry.GetGeometryCount())]
    )
    for part in parts:
        if part is None:
            continue
        for ring in range(part.GetGeometryCount()):
            total += part.GetGeometryRef(ring).GetPointCount()
    return total


def _is_degenerate(geometry):
    """Часть без точек — рисовать её нечем.

    У полигона с пустым кольцом IsEmpty() возвращает False, хотя точек
    нет, поэтому emptiness проверяем по числу точек.
    """
    if geometry is None:
        return True
    if geometry.IsEmpty():
        return True
    return _point_count(geometry) == 0


def _clean_geometry(geometry):
    """Убрать вырожденные части составной геометрии.

    GDAL собирает отношения с разнородными членами в GEOMETRYCOLLECTION, куда
    попадают и полигоны без точек. Такие объекты бесполезны: часть без точек
    не рисуется, а коллекция целиком не совпадает с типом слоя и даёт
    предупреждение при записи. Вырожденные части отбрасываем, а если
    осталась одна часть — берём её.

    Остальные части оставляем коллекцией: собирать из них мультитип нельзя,
    слой ожидает свой тип, а мультитип в него не вставляется.
    """
    if geometry is None or geometry.IsEmpty():
        return None
    if geometry.GetGeometryName() != "GEOMETRYCOLLECTION":
        return geometry
    parts = []
    for index in range(geometry.GetGeometryCount()):
        part = geometry.GetGeometryRef(index)
        if _is_degenerate(part):
            continue
        parts.append(part)
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return geometry


def _feature_geometry_json(geometry):
    """Геометрия объекта в виде готового JSON.

    Строка берётся прямо из GDAL: разбирать и собирать JSON заново
    для каждой геометрии (особенно крупных полигонов) дорого.
    """
    geometry = _clean_geometry(geometry)
    if geometry is None:
        return None
    try:
        return geometry.ExportToJson()
    except Exception:
        return None


def _open_dataset(gdal, source, temp_dir, custom_indexing=True):
    """Открывает PBF драйвером OSM.

    ``custom_indexing`` — собственный индекс GDAL для узлов.  Он быстрее
    обычного, но требует строго возрастающих id узлов.  Карты, склеенные
    osmium из пересекающихся выгрузок, содержат повторяющиеся id (в
    пограничных объектах версии выгрузок различаются), и на таких файлах
    индекс падает с «Non increasing node id» — чтение прерывается.
    Тогда файл открывают заново без индекса.

    С включёнными исключениями GDAL бросает ошибку вместо ``None``,
    поэтому ошибка открытия переводится в понятное сообщение.
    """
    gdal.SetConfigOption("CPL_TMPDIR", str(temp_dir))
    options = [
        "INTERLEAVED_READING=YES",
        "USE_CUSTOM_INDEXING=YES" if custom_indexing else "USE_CUSTOM_INDEXING=NO",
        "MAX_TMPFILE_SIZE=100",
        "TAGS_FORMAT=JSON",
    ]
    dataset, error = _open_with_options(gdal, source, options)
    if dataset is not None:
        return dataset
    options = [option for option in options if not option.startswith("TAGS_FORMAT")]
    dataset, error = _open_with_options(gdal, source, options)
    if dataset is None:
        raise PbfError(
            f"GDAL could not open {Path(source).name}: {error}. "
            "Make sure the OSM/PBF driver is available in this QGIS build."
        )
    return dataset


def _open_with_options(gdal, source, options):
    """Открывает файл драйвером OSM; (None, причина) — открыть не удалось."""
    try:
        return gdal.OpenEx(str(source), gdal.OF_VECTOR, open_options=options), ""
    except Exception as exc:  # noqa: BLE001 - причина идёт в сообщение
        return None, str(exc).strip() or type(exc).__name__


def _filter_extent(bbox):
    """Область грубого фильтра: bbox с запасом вокруг.

    Запас нужен, чтобы объекты, пересекающие границу области, пришли с
    целой геометрией: иначе GDAL обрезает линии по фильтру, и полигоны
    relations собираются из незамкнутых колец.  Всё, что попало в запас,
    отсекается точным проверкой пересечения с самим bbox.

    Порядок углов — как у ``OGRLayer::SetSpatialFilterRect``
    (minx, miny, maxx, maxy): Python-обёртка GDAL принимает именно его,
    а ``GetEnvelope()`` отдаёт углы в порядке (minx, maxx, miny, maxy), и
    эти порядки нельзя смешивать.
    """
    width = bbox.lon_max - bbox.lon_min
    height = bbox.lat_max - bbox.lat_min
    margin = max(FILTER_MARGIN_DEGREES, FILTER_MARGIN_RATIO * max(width, height))
    return (
        bbox.lon_min - margin,
        bbox.lat_min - margin,
        bbox.lon_max + margin,
        bbox.lat_max + margin,
    )


def _extend_box(box, min_x, max_x, min_y, max_y):
    """Расширяет рамку прочитанных объектов.

    Аргументы — в порядке GetEnvelope, рамка хранится как
    (min_x, min_y, max_x, max_y).
    """
    if box is None:
        return (min_x, min_y, max_x, max_y)
    return (
        min(box[0], min_x),
        min(box[1], min_y),
        max(box[2], max_x),
        max(box[3], max_y),
    )


def _filter_delivered(read_box, area):
    """Доставил ли фильтр драйвера нужную область.

    Драйвер OSM выбирает блоки файла, пересекающиеся с областью фильтра,
    и отдаёт объекты целиком.  Поэтому рамка прочитанного должна
    пересекаться с самой областью.  В некоторых выгрузках индекс PBF
    битый, и драйвер отдаёт блоки из другого места файла: тогда такой
    фильтр только мешает, и файл нужно читать целиком.

    ``area`` — прямоугольник в порядке (слева, справа, снизу, сверху).
    """
    if read_box is None:
        return False
    left, right, bottom, top = area
    min_x, min_y, max_x, max_y = read_box
    return not (
        max_x < left or min_x > right or max_y < bottom or min_y > top
    )


def _is_index_error(exc):
    """Ошибка из-за повторяющихся идентификаторов в индексе PBF.

    Сообщение драйвера: «Non increasing node id. Use
    OSM_USE_CUSTOM_INDEXING=NO».  Только такой сбой лечится повторным
    чтением без индекса; остальные ошибки повторным чтением не лечатся.
    """
    text = str(exc).lower()
    return "non increasing" in text or "custom_indexing" in text


def _apply_spatial_filter(layers, source, bbox):
    """Включает грубый фильтр GDAL по области.

    Фильтр работает только для .pbf: драйвер OSM не умеет фильтровать
    XML-файлы .osm и с фильтром не отдаёт ни одного объекта.  Такие файлы
    читаются полностью, как и раньше.

    Слой ``points`` фильтровать нельзя: по документации драйвера OSM
    фильтр, заданный на нём, действует и на остальные слои, и у них
    «пропадают вершины».  Из-за этого теряются объекты, геометрия которых
    выходит далеко за пределы области: отношения с большим кольцом
    (границы регионов, заповедники) отбрасываются целиком, а линии,
    пересекающие край области, приходят обрезанными.  Поэтому фильтр
    ставится на остальные слои, а ``points`` читается без него — точная
    отсечка по самому bbox делается отдельно, при разборе объектов.

    Сам фильтр драйвера — пост-фильтр: блоки файла выбираются по слою
    ``points``, поэтому большую часть файла он не отсекает.  Ускорение
    даёт вырезка osmium, а фильтр уменьшает число построенных геометрий
    линий и полигонов.
    """
    if Path(source).suffix.lower() != ".pbf":
        return False
    min_x, min_y, max_x, max_y = _filter_extent(bbox)
    for layer in layers:
        if layer.GetName() == "points":
            continue
        layer.SetSpatialFilterRect(min_x, min_y, max_x, max_y)
    return True


def _dataset_reading_supported():
    """Есть ли в GDAL датасетное чтение с указанием слоя.

    ``Dataset.GetNextFeature(include_layer=True)`` появился в GDAL 3.6.
    Без него остаётся опрос слоёв по кругу, а на больших выгрузках он
    обрывается переполнением очередей слоёв.
    """
    try:
        from osgeo import gdal

        return int(gdal.VersionInfo("VERSION_NUM")) >= MINIMAL_GDAL
    except Exception:
        return False


def _require_dataset_reading():
    """Проверка версии GDAL перед чтением PBF.

    В GDAL старше 3.6 объекты приходится брать опросом слоёв по кругу:
    очередь слоя переполняется, чтение обрывается, и часть объектов
    теряется молча.  Лучше явная ошибка, чем тихая потеря данных.
    """
    if not _dataset_reading_supported():
        raise PbfError(
            "Чтение PBF требует GDAL 3.6 или новее: в старой версии "
            "опрос слоёв по кругу теряет объекты."
        )


def _iter_features(dataset, cancel=None):
    """Отдаёт пары (объект, имя слоя) при чтении PBF.

    Объекты забираются датасетным ``GetNextFeature``: драйвер сам
    переключает слои и разбирает файл потоково.  Опрос слоёв по кругу
    (по одному объекту из каждого) на больших файлах обрывается: очередь
    слоя переполняется — в GDAL она вмещает 100000 объектов, — и драйвер
    обрывает чтение ошибкой «Too many features have accumulated in
    points layer».  Дальше слои lines и multipolygons остаются пустыми:
    с выгрузки Румынии в проект попадало 316 записей леса вместо 6661.
    """
    getter = getattr(dataset, "GetNextFeature", None)
    if getter is None or not _dataset_reading_supported():
        raise PbfError(
            "Чтение PBF требует GDAL 3.6 или новее: в старой версии "
            "опрос слоёв по кругу теряет объекты."
        )
    count = 0
    last_layer = ""
    last_layer_object = None
    while True:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("PBF processing cancelled")
        try:
            result = getter(include_layer=True)
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            where = f" in layer {last_layer}" if last_layer else ""
            raise PbfError(
                "GDAL OSM driver failed after "
                f"{count} objects{where}: {detail}"
            ) from exc
        feature, layer = result[0], result[1]
        if feature is None:
            return
        count += 1
        if layer is not None:
            if layer is not last_layer_object:
                last_layer_object = layer
                last_layer = layer.GetName()
        else:
            last_layer = ""
        yield feature, last_layer


def _expected_objects(source, bbox):
    """Оценка числа объектов в той части файла, которая читается."""
    try:
        total = max(1, source.stat().st_size // 70)
    except OSError:
        return 1
    try:
        if Path(source).suffix.lower() != ".pbf":
            return total
        from .pbf_fast import _header_bbox

        with source.open("rb") as handle:
            box = _header_bbox(handle)
    except Exception:
        return total
    if not box:
        return total
    left, right, top, bottom = box
    file_area = max(1e-9, (right - left) * (top - bottom))
    extent = _filter_extent(bbox)
    area = max(0.0, (extent[2] - extent[0]) * (extent[3] - extent[1]))
    share = min(1.0, area / file_area)
    return max(1, int(total * share))


# Параллельное чтение источника: выгрузка делится на области, каждая
# читается своим процессом.  Процессы, а не потоки: разбор объектов и
# запись NDJSON держат GIL.  Небольшие файлы и машины без osmium читаются
# прежним путём: на малом вырезе резка osmium-ом и склейка дороже самого
# чтения (10 МБ — 6,5 с против 8,4 с, 31 МБ — 28,6 с против 28,4 с).
PARALLEL_MIN_BYTES = 32 * 1024 * 1024

# Локальный вырез и SliceOSM уже обрезаны по области: вырезка osmium
# только повторяет эту работу.  На файле 9,9 МБ чтение целиком заняло
# 5,7 с против 9,2 с с вырезкой, данные совпали; на 31 МБ — 27,8 против
# 31,3 с.  На 55 МБ вырезка снова выигрывает (31,1 против 39,6 с),
# поэтому есть предел размера.
DIRECT_READ_MODES = ("pbf", "slice", "local", "ssh")
DIRECT_READ_MAX_BYTES = 32 * 1024 * 1024


def _direct_source_read(config, paths, bbox):
    """Можно ли читать исходный PBF целиком, без вырезки osmium."""
    if getattr(config, "source_mode", "") not in DIRECT_READ_MODES:
        return False
    if not paths:
        return False
    if len(paths) != 1:
        # Несколько карт prefilter склеивает apply-changes: последняя
        # версия объекта важнее первой.  Прямое чтение сохранило бы
        # порядок файлов и могло бы взять другую версию.
        return False
    from .pbf_fast import _header_bbox

    padded = osmium_prefilter.padded_bbox(bbox)
    for source in paths:
        path = Path(source)
        if not path.name.lower().endswith(".pbf"):
            return False
        try:
            if path.stat().st_size > DIRECT_READ_MAX_BYTES:
                return False
            with path.open("rb") as handle:
                box = _header_bbox(handle)
        except OSError:
            return False
        if box is None:
            # У выреза, склеенного из extract и covering, заголовка с
            # рамкой нет; размер уже проверен выше.
            continue
        left, right, top, bottom = box
        # Порядок padded_bbox — (lon_min, lat_min, lon_max, lat_max).
        if not (
            left >= padded[0] - 1e-7
            and right <= padded[2] + 1e-7
            and bottom >= padded[1] - 1e-7
            and top <= padded[3] + 1e-7
        ):
            return False
    return True


PARALLEL_MAX_WORKERS = 4
PARALLEL_WORKER_BYTES = 1024 ** 3
_ID_PATTERN = re.compile(rb'"@id":"([^"]+)"')
_JSON_DECODER = json.JSONDecoder()


def _parallel_worker_count():
    """Сколько процессов читают части выгрузки."""
    from .memory import worker_cap

    cpus = os.cpu_count() or 2
    if cpus < 4:
        return 1
    limit = min(PARALLEL_MAX_WORKERS, max(2, cpus - 1))
    return worker_cap(PARALLEL_WORKER_BYTES, cpu_limit=limit)


def _cell_boxes(bbox, count):
    """Прямоугольники, на которые делится область."""
    from .bbox import BBox

    if count <= 1:
        return [bbox]
    columns = count if count <= 3 else 2
    rows = (count + columns - 1) // columns
    width = (bbox.lon_max - bbox.lon_min) / columns
    height = (bbox.lat_max - bbox.lat_min) / rows
    cells = []
    for row in range(rows):
        for column in range(columns):
            if len(cells) >= count:
                break
            cells.append(BBox(
                bbox.lon_min + width * column,
                bbox.lat_min + height * row,
                bbox.lon_min + width * (column + 1),
                bbox.lat_min + height * (row + 1),
            ))
    return cells


def _parallel_cell_boxes(bbox, count):
    """Ячейки параллельного чтения: делят область вырезки с запасом.

    osmium оставляет way, у которой хотя бы один узел попал в область.
    Если резать части ровно по запрошенному bbox, длинные линии и границы
    с узлами только в запасе исчезают из всех частей.  Ячейки покрывают
    ту же расширенную область, из которой сделана вырезка.
    """
    from .bbox import BBox

    west, south, east, north = osmium_prefilter.padded_bbox(bbox)
    extent = BBox(
        max(-180.0, west), max(-90.0, south),
        min(180.0, east), min(90.0, north),
    )
    return _cell_boxes(extent, count)


def _split_cells(executable, source, cells, directory, cancel):
    """Вырезает области osmium-ом; части независимы и режутся параллельно."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from .memory import osmium_extract_peak_bytes, worker_cap

    def extract(index, cell):
        osmium_tool.run(
            executable,
            [
                "extract", "-b", cell.as_osmium(),
                "--strategy=smart", "-S", "types=any",
                "-o", str(directory / f"cell_{index}.osm.pbf"),
                "--overwrite", str(source),
            ],
            cancel=cancel,
        )

    workers = min(
        len(cells),
        worker_cap(
            osmium_extract_peak_bytes(source), cpu_limit=len(cells),
        ),
    )
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [
            pool.submit(extract, index, cell)
            for index, cell in enumerate(cells)
        ]
        for future in as_completed(futures):
            future.result()


def _part_python():
    """Python с GDAL для процессов частей, или ``None``."""
    from .terrain import _worker_python

    return _worker_python()


def _read_worker_result(text):
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _run_part_workers(jobs, python, env, workers, progress, cancel):
    """Читает части процессов; возвращает результаты в порядке частей."""
    import subprocess

    script = Path(__file__).with_name("pbf_worker.py")
    pending = list(jobs)
    running = {}
    results = {}
    total = len(jobs)
    done = 0
    try:
        while pending or running:
            while pending and len(running) < workers:
                index, job_path, log_path = pending.pop(0)
                log_file = log_path.open("w", encoding="utf-8")
                process = subprocess.Popen(
                    [python, str(script), str(job_path)],
                    env=env,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                )
                running[index] = (process, log_path, log_file)
            finished = [
                index for index, (process, _log, _file) in running.items()
                if process.poll() is not None
            ]
            for index in finished:
                process, log_path, log_file = running.pop(index)
                log_file.close()
                try:
                    text = log_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    text = ""
                result = _read_worker_result(text)
                if process.returncode != 0 or result is None:
                    tail = "\n".join(text.splitlines()[-20:])
                    raise RuntimeError(
                        f"процесс части {index} не отработал: {tail}"
                    )
                results[index] = result
                done += 1
                if progress:
                    progress(i18n.trf(
                        "PBF: часть {}/{} прочитана", done, total,
                    ))
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if not finished:
                time.sleep(0.2)
    finally:
        for process, _log_path, log_file in running.values():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            log_file.close()
    return [results[index] for index in sorted(results)]


def _parallel_order_limit():
    """Сколько объектов порядка можно собрать без риска OOM.

    Словарь ``@id -> позиция`` на большой стране занимает сотни мегабайт.
    Ограничение заставляет параллельный путь откатиться на обычное чтение,
    если порядок не помещается в четверть доступной памяти.
    """
    from .memory import memory_state

    _total, available = memory_state()
    if available is None:
        return 2_000_000
    return max(200_000, int(available * 0.25) // 128)


def _source_order(config, bbox, query_names, query_texts, source,
                  cancel=None):
    """Порядок объектов в обычном чтении: ``@id -> номер``.

    GDAL отдаёт отношения сразу после того, как прочитан последний член,
    поэтому порядок не совпадает ни с сортировкой по id, ни с порядком
    частей.  От него зависят dissolve и упаковка линий, поэтому части
    склеиваются в этом порядке.  Геометрия и запись здесь не нужны —
    только теги и подбор запросов.
    """
    gdal, ogr = _gdal()
    try:
        dataset = _open_dataset(
            gdal, source, config.temp_dir, custom_indexing=True,
        )
    except Exception:
        return None
    try:
        layers = [
            layer for layer in (
                dataset.GetLayerByName(name)
                for name in INTERLEAVED_LAYER_ORDER
            )
            if layer is not None
        ]
        definitions = {
            layer.GetName(): layer.GetLayerDefn() for layer in layers
        }
        field_cache = {}
        layer_info = {
            name: (
                _field_entries(definition, field_cache),
                _internal_indexes(definition, field_cache),
            )
            for name, definition in definitions.items()
        }
        index = QueryIndex({
            name: query_texts[name] for name in query_names
            if query_texts and name in query_texts
        })
        bbox_geometry = _bbox_geometry(ogr, bbox)
        order = {}
        order_limit = _parallel_order_limit()
        position = 0
        previous_node = 0
        point_info = layer_info.get("points")
        point_id_index = point_info[1].get("osm_id") if point_info else None
        for feature, layer_name in _iter_features(dataset, cancel):
            position += 1
            if layer_name == "points":
                # Узлы идут по возрастанию id: их порядок восстанавливается
                # сортировкой, а теги и охват в проходе не нужны.  Если
                # возрастание нарушено, склеивать части нельзя.
                text = _field_text(feature, point_id_index)
                if text:
                    try:
                        node_id = int(text)
                    except (TypeError, ValueError):
                        node_id = None
                    if node_id is not None:
                        # Повтор id тоже нарушает порядок: склейка частей
                        # оставила бы не ту версию объекта, что обычное
                        # чтение, поэтому такой файл читается обычным путём.
                        if node_id <= previous_node:
                            return None
                        previous_node = node_id
                continue
            raw_geometry = _feature_geometry(feature)
            if raw_geometry is None or raw_geometry.IsEmpty():
                continue
            try:
                envelope = raw_geometry.GetEnvelope()
            except Exception:
                envelope = None
            if envelope is None or not (
                bbox.lon_min <= envelope[0]
                and envelope[1] <= bbox.lon_max
                and bbox.lat_min <= envelope[2]
                and envelope[3] <= bbox.lat_max
            ):
                try:
                    if not raw_geometry.Intersects(bbox_geometry):
                        continue
                except Exception:
                    continue
            info = layer_info.get(layer_name)
            if info is None:
                continue
            fields, internal = info
            kind = _kind_for_layer(layer_name, feature, internal)
            properties = _feature_properties(
                feature, definitions[layer_name], kind, fields, internal,
            )
            if not properties:
                continue
            if not index.matching_names(kind, properties):
                continue
            identifier = properties.get("@id")
            if identifier is not None:
                if identifier not in order:
                    if len(order) >= order_limit:
                        return None
                    order[identifier] = position
        return order
    finally:
        dataset = None


def _check_merge_resources(part_files, merged_dir, order):
    """Проверяет, что склейка помещается в память и на диск.

    Слой читается в память целиком: строки NDJSON, список и ключи
    сортировки вместе занимают примерно втрое больше файла.  Сквозные
    множества ``seen`` и ``written_ids`` растут со всеми слоями, поэтому
    к оценке добавляется половина суммарного объёма частей.  Если это не
    помещается в бюджет, лучше сразу вернуться к обычному чтению, чем
    получить OOM.  На диске одновременно лежат части и слитый файл.
    """
    from . import disk_space
    from .memory import memory_budget

    layer_bytes = {}
    for files in part_files:
        for name, path in files.items():
            try:
                size = Path(path).stat().st_size
            except OSError:
                continue
            layer_bytes[name] = layer_bytes.get(name, 0) + size
    total = sum(layer_bytes.values())
    if total:
        disk_space.require_space(
            merged_dir, total,
            i18n.tr(
                "Недостаточно места для склейки частей PBF: "
                "нужно ≈{}, свободно {}."
            ),
        )
    budget = memory_budget()
    order_bytes = len(order or {}) * 128
    shared_bytes = total // 2
    for name, size in sorted(layer_bytes.items()):
        estimate = size * 3 + shared_bytes + order_bytes
        if estimate > budget:
            raise RuntimeError(
                f"слой {name} не помещается в память при склейке: "
                f"нужно ~{estimate // (1024 * 1024)} МБ"
            )


def _merge_parts(part_files, merged_dir, marine_relations, cancel,
                 sorted_parts=None, order=None, layer_names=None):
    """Склеивает NDJSON частей, удаляя пограничные дубликаты.

    Объект, попавший в две области, записан в обе, но с одинаковыми
    тегами и геометрией: достаточно оставить первое вхождение.  Счётчик
    ``seen`` нужен восстановлению way-членов отношений.

    ``sorted_parts`` — сколько первых частей прочитано из выгрузки с
    порядком ``Type_then_ID``: их строки сортируются по типу и id, чтобы
    склейка совпала с обычным чтением.  Остальные части (файлы горных
    массивов) идут следом в собственном порядке.

    ``order`` — объекты, которые GDAL отдаёт в обычном чтении целой
    выгрузки.  Часть с ``types=any`` затягивает в область члены крупных
    отношений (например, моря).  Если собственное отношение такого way в
    части неполное, драйвер не подавляет его и выпускает отдельным
    полигоном — в обычном чтении этого объекта нет.  Такие полигоны
    отбрасываются: линии не трогаем, их добавляет проход закрытых
    береговых контуров.

    ``layer_names`` — все слои подготовки.  Таблица имён создаётся и для
    слоя без объектов: иначе восстановление way-членов отношений,
    дописывающее первый объект уже после склейки, падает на ``KeyError``.
    """
    merged_dir.mkdir(parents=True, exist_ok=True)
    names = sorted(
        {name for files in part_files for name in files}
        | set(layer_names or ())
    )
    _check_merge_resources(part_files, merged_dir, order)
    feature_files = {}
    field_names = {name: FieldNames() for name in names}
    seen = set()
    written_ids = set()
    marine_skipped = 0
    for name in names:
        target_path = merged_dir / f"{name}.ndjson"
        ids = set()
        main_entries = []
        extra_entries = []
        checked = 0
        for position, files in enumerate(part_files):
            source = files.get(name)
            if source is None or not Path(source).exists():
                continue
            check_order = (
                order is not None and sorted_parts is not None
                and position < sorted_parts
            )
            with Path(source).open("rb") as reader:
                for line in reader:
                    checked += 1
                    if checked % 65536 == 0 and cancel is not None:
                        if cancel.is_set():
                            raise InterruptedError(
                                "Preparation cancelled"
                            )
                    match = _ID_PATTERN.search(line)
                    key = match.group(1) if match is not None else None
                    identifier = (
                        key.decode("utf-8", "replace")
                        if key is not None else None
                    )
                    if (check_order and identifier is not None
                            and identifier.startswith("way/")
                            and identifier not in order
                            and b'"geometry"' in line
                            and b'"MultiPolygon"' in line.split(
                                b'"geometry"', 1)[1]):
                        continue
                    if key is not None:
                        if key in ids:
                            continue
                        if name == "island" and key in marine_relations:
                            # Объект мог попасть в две части: считаем
                            # его один раз, как при обычном чтении.
                            ids.add(key)
                            marine_skipped += 1
                            continue
                        ids.add(key)
                        written_ids.add(key)
                        if key.startswith(b"way/"):
                            seen.add((
                                "lines", key.decode("utf-8", "replace"),
                            ))
                        elif key.startswith(b"node/"):
                            seen.add((
                                "points", key.decode("utf-8", "replace"),
                            ))
                    if sorted_parts is None or position < sorted_parts:
                        rank = _order_key(key)
                        if (order is not None and key is not None
                                and not key.startswith(b"node/")):
                            rank = (
                                order.get(
                                    key.decode("utf-8", "replace"),
                                    1 << 60,
                                ),
                                rank[1],
                            )
                        main_entries.append(((rank, _order_key(key)), line))
                    else:
                        extra_entries.append(line)
        if main_entries:
            main_entries.sort(key=lambda item: item[0])
        table = field_names[name]
        with target_path.open("wb") as target:
            for _key, line in main_entries:
                target.write(_resolved_line(line, table))
            for line in extra_entries:
                target.write(_resolved_line(line, table))
        if not main_entries and not extra_entries:
            target_path.unlink(missing_ok=True)
        else:
            feature_files[name] = target_path
    if order is not None:
        missing = [
            key for key in order
            if key.encode("utf-8") not in written_ids
            and key.encode("utf-8") not in marine_relations
        ]
        if missing:
            sample = ", ".join(missing[:3])
            raise RuntimeError(
                "склейка частей потеряла объекты порядка: "
                f"{len(missing)} ({sample})"
            )
    return (
        feature_files, seen, len(written_ids), marine_skipped, field_names,
    )


_PROPERTIES_MARKER = b'"properties":'


def _resolved_line(line, table):
    """Разрешает имена полей строки так же, как обычная запись.

    Строки склеены в порядке обычного чтения, поэтому последовательность
    ``apply`` для каждого слоя совпадает с прежней.  Разбираются только
    свойства: геометрия в строке остаётся байт в байт.
    """
    start = line.find(_PROPERTIES_MARKER)
    if start < 0:
        return line
    start += len(_PROPERTIES_MARKER)
    try:
        text = line[start:].decode("utf-8")
        properties, end = _JSON_DECODER.raw_decode(text)
    except (UnicodeDecodeError, ValueError):
        return line
    if not isinstance(properties, dict):
        return line
    resolved = table.apply(properties)
    if resolved is properties:
        return line
    payload = json.dumps(
        resolved, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return line[:start] + payload + text[end:].encode("utf-8")


def _order_key(identifier):
    """Ключ порядка исходного PBF: узлы, линии, отношения по id."""
    if identifier is None:
        return (3, 0)
    try:
        if identifier.startswith(b"node/"):
            return (0, int(identifier[5:]))
        if identifier.startswith(b"way/"):
            return (1, int(identifier[4:]))
        if identifier.startswith(b"relation/"):
            return (2, int(identifier[9:]))
    except ValueError:
        pass
    return (3, 0)


def _prepare_parallel(config, bbox, query_names, query_texts, paths,
                      unfiltered, field_sets, progress, cancel):
    """Читает выгрузку частями в отдельных процессах.

    ``None`` — параллельное чтение неприменимо или не удалось: вызывающий
    читает файл обычным путём.  Ошибка не должна лишать проект данных.
    """
    if not paths:
        return None
    main = Path(paths[0]).expanduser()
    if main.suffix.lower() != ".pbf" or not main.exists():
        return None
    if str(main) in {
        str(Path(item).expanduser()) for item in (unfiltered or ())
    }:
        return None
    try:
        size = main.stat().st_size
    except OSError:
        return None
    if size < PARALLEL_MIN_BYTES:
        return None
    if not query_texts:
        return None
    extras = [Path(item).expanduser() for item in paths[1:]]
    if extras:
        try:
            extra_bytes = sum(item.stat().st_size for item in extras)
        except OSError:
            return None
        if extra_bytes > max(PARALLEL_MIN_BYTES, size // 4):
            return None
    from .pbf_fast import header_sorting

    if header_sorting(main) not in (None, "Type_then_ID"):
        # Порядок узлов проверяет проход _source_order; незнакомый
        # объявленный порядок означает, что на него нельзя положиться.
        return None
    from .memory import (
        RESERVE_BYTES, TERRAIN_RESERVE_BYTES, osmium_extract_fits,
    )

    reserve = RESERVE_BYTES
    if getattr(config, "generate_terrain", False):
        reserve += TERRAIN_RESERVE_BYTES
    if not osmium_extract_fits(main, reserve=reserve):
        return None
    executable = osmium_tool.find_osmium(config.temp_dir)
    if executable is None:
        return None
    workers = _parallel_worker_count()
    if workers < 2:
        return None
    python, env = _part_python()
    if python is None:
        return None
    import shutil

    part_root = config.temp_dir / "pbf_parts"
    shutil.rmtree(part_root, ignore_errors=True)
    cells_dir = part_root / "cells"
    cells_dir.mkdir(parents=True)
    cells = _parallel_cell_boxes(bbox, workers)
    if progress:
        progress(i18n.trf(
            "PBF: параллельное чтение {} частями", len(cells),
        ))
    try:
        _split_cells(executable, main, cells, cells_dir, cancel)
        marine_relations = set()
        warnings = []
        if "island" in field_sets:
            for position, path in enumerate(paths, 1):
                marine_relations.update(_read_marine_archipelagos(
                    executable, Path(path).expanduser(), part_root,
                    position, cancel=cancel, warnings=warnings,
                ))
        marine_bytes = {
            item.encode("utf-8") for item in marine_relations
        }
        from osgeo import gdal

        osm_config = gdal.GetConfigOption("OSM_CONFIG_FILE") or ""
        serial_sets = {
            name: None if fields is None else sorted(fields)
            for name, fields in field_sets.items()
        }
        jobs = []
        for index, cell in enumerate(cells):
            part_dir = part_root / f"part_{index}"
            part_dir.mkdir()
            job = {
                "cell_path": str(cells_dir / f"cell_{index}.osm.pbf"),
                "cell_bbox": cell.as_osmium(),
                "bbox": bbox.as_osmium(),
                "project_dir": str(part_dir / "project"),
                "query_names": list(query_names),
                "query_texts": query_texts or {},
                "field_sets": serial_sets,
                "osm_config": osm_config,
            }
            job_path = part_dir / "job.json"
            job_path.write_text(
                json.dumps(job, ensure_ascii=False), encoding="utf-8",
            )
            jobs.append((index, job_path, part_dir / "worker.log"))
        # Порядок строк обычного чтения восстанавливается отдельным
        # проходом без геометрии и записи: он идёт одновременно с
        # чтением частей и не удлиняет стадию.
        order_result = {}
        order_error = []

        def _order_worker():
            try:
                order_result["order"] = _source_order(
                    config, bbox, query_names, query_texts, main,
                    cancel=cancel,
                )
            except InterruptedError:
                pass  # отмену проверяет основной поток
            except Exception as exc:  # noqa: BLE001 - всплывёт после join
                order_error.append(exc)

        order_thread = threading.Thread(
            target=_order_worker, name="xtopo-pbf-order", daemon=True,
        )
        order_thread.start()
        try:
            results = _run_part_workers(
                jobs, python, env, min(workers, len(jobs)),
                progress, cancel,
            )
        finally:
            order_thread.join()
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        if order_error:
            raise order_error[0]
        order = order_result.get("order")
        if order is None:
            raise RuntimeError("порядок объектов источника не определён")
        for result in results:
            warnings.extend(result.get("warnings") or [])
        part_files = [
            {
                name: Path(path)
                for name, path in (result.get("files") or {}).items()
            }
            for result in results
        ]
        extra_dataset = None
        if extras:
            from .config import Config

            extra_config = Config(
                qgis_projects_dir=str(part_root),
                project_name="extra",
                bbox=bbox.as_osmium(),
                source_mode="pbf",
                pbf_path=str(extras[0]),
                array_queries=list(query_names),
                generate_terrain=False,
            )
            extra_config.ensure_directories()
            extra_dataset = _prepare_dataset(
                extra_config, bbox, query_names,
                query_texts=query_texts, sources=extras,
                unfiltered=unfiltered, field_sets=field_sets,
                partial=True,
            )
            warnings.extend(extra_dataset.warnings)
            part_files.append(extra_dataset.feature_files)
        merged_dir = config.temp_dir / "pbf"
        merged_dir.mkdir(parents=True, exist_ok=True)
        (feature_files, seen, written, marine_skipped,
         field_names) = _merge_parts(
            part_files, merged_dir, marine_bytes, cancel,
            sorted_parts=len(results), order=order,
            layer_names=field_sets,
        )
        index = QueryIndex({
            name: query_texts[name] for name in query_names
            if query_texts and name in query_texts
        })
        _, ogr = _gdal()
        bbox_geometry = _bbox_geometry(ogr, bbox)
        handles = {
            path.stem: path.open("ab")
            for path in feature_files.values()
        }
        admin_relations = {}
        try:
            written += _recover_relation_member_ways(
                config, index, handles, feature_files, field_names,
                merged_dir, field_sets, seen,
                [str(path) for path in paths], bbox_geometry,
                cancel, progress, warnings,
                admin_relations=admin_relations,
            )
        finally:
            for handle in handles.values():
                handle.close()
        notes = [
            "PBF: чтение идёт с грубым фильтром по области, "
            "остальные объекты файла пропускаются."
        ]
        if len(paths) > 1:
            notes.append("PBF: выгрузки объединены в один источник.")
        if index.unsupported:
            notes.append(
                "PBF: запросы по членам отношений не поддерживаются и "
                "пропущены: "
                + ", ".join(sorted(index.unsupported))
                + ". Для этих слоёв нужен источник Overpass."
            )
        if marine_skipped:
            notes.append(
                "PBF: морские архипелаги не считаются островами: "
                f"объектов {marine_skipped}"
            )
        seen_count = sum(
            int(result.get("seen") or 0) for result in results
        )
        if extra_dataset is not None:
            seen_count += extra_dataset.seen_count
        for result in results:
            for line in result.get("gdal") or ():
                if progress:
                    progress(line)
        if progress:
            progress(i18n.trf(
                "PBF: {} объектов, {} совпадений", seen_count, written,
            ))
        return PbfDataset(
            feature_files=feature_files,
            warnings=warnings,
            notes=notes,
            temp_files=[],
            source_paths=[str(path) for path in paths],
            admin_relations=admin_relations,
            seen_count=seen_count,
            written_count=written,
        )
    except InterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001 - обычное чтение надёжнее
        if progress:
            progress(i18n.trf(
                "WARNING: параллельное чтение PBF: {}; обычное чтение",
                exc,
            ))
        # Части склейки — в том же каталоге, куда пишет обычное чтение:
        # недописанные слои не должны смешаться с результатом отката.
        shutil.rmtree(config.temp_dir / "pbf", ignore_errors=True)
        return None
    finally:
        shutil.rmtree(part_root, ignore_errors=True)


def prepare_dataset(config, bbox, query_names, query_texts=None, cancel=None,
                    progress=None, sources=None, use_osmium=True,
                    field_sets=None):
    """Читает объекты OSM из PBF и раскладывает их по слоям.

    Собственный индекс GDAL для узлов требует строго возрастающих id.
    Карты, склеенные osmium из пересекающихся выгрузок, содержат
    повторяющиеся id (в пограничных объектах версии выгрузок различаются),
    и на таких файлах индекс падает — чтение прерывается.  Тогда всё
    читается заново без индекса: он медленнее, но работает.

    Если доступен osmium, область сначала вырезается из выгрузок:
    чтение большой карты целиком занимает минуты, а вырезка — секунды.
    """
    from osgeo import gdal

    _require_dataset_reading()
    previous = gdal.GetConfigOption("OSM_CONFIG_FILE")
    osm_config = ensure_osm_config(config)
    if osm_config is not None:
        _set_osm_config(osm_config)
    try:
        paths = [
            Path(item).expanduser()
            for item in (sources or [config.pbf_path])
        ]
        temporary = []
        direct_temporary = []
        unfiltered = set()
        if use_osmium and paths:
            if _direct_source_read(config, paths, bbox):
                if progress:
                    progress(
                        "PBF: локальный вырез читается целиком, "
                        "без osmium extract"
                    )
                covering, direct_temporary = (
                    osmium_prefilter.covering_sources(
                        paths, bbox, config, progress=progress,
                        cancel=cancel,
                    )
                )
                paths = list(paths) + [Path(item) for item in covering]
                unfiltered = {
                    str(Path(item).expanduser()) for item in covering
                }
            else:
                paths, temporary, covering = (
                    osmium_prefilter.prefilter_sources(
                        paths, bbox, config, progress=progress,
                        cancel=cancel,
                    )
                )
                unfiltered = {
                    str(Path(item).expanduser()) for item in covering
                }
        field_sets = _default_field_sets(query_names, field_sets)
        # Параллельное чтение режет уже вырезанный osmium-ом файл.  Если
        # вырезка не состоялась (нет osmium, не хватает памяти, откат
        # use_osmium=False), резать пришлось бы исходную выгрузку и снова
        # получить тот же OOM — идём обычным путём.
        dataset = None
        if temporary:
            dataset = _prepare_parallel(
                config, bbox, query_names, query_texts, paths, unfiltered,
                field_sets, progress, cancel,
            )
        if dataset is None:
            try:
                dataset = _prepare_dataset(
                    config, bbox, query_names, query_texts=query_texts,
                    cancel=cancel, progress=progress, sources=paths,
                    _custom_indexing=True, unfiltered=unfiltered,
                    field_sets=field_sets,
                )
            except RuntimeError as exc:
                # Откат к чтению без индекса нужен только для битого
                # индекса PBF («Non increasing node id»).  Любая другая
                # ошибка — обрыв файла, отказ драйвера — привела бы к
                # повторному чтению файла целиком и искажённому
                # сообщению.
                if not _is_index_error(exc):
                    raise
                if progress:
                    progress(
                        "PBF: индекс GDAL не справился с "
                        "повторяющимися id, файл читается заново без "
                        "индекса"
                    )
                dataset = _prepare_dataset(
                    config, bbox, query_names, query_texts=query_texts,
                    cancel=cancel, progress=progress, sources=paths,
                    _custom_indexing=False, unfiltered=unfiltered,
                    field_sets=field_sets,
                )
        dataset.temp_files.extend(temporary)
        dataset.temp_files.extend(direct_temporary)
        return dataset
    except Exception:
        for item in direct_temporary:
            Path(item).unlink(missing_ok=True)
        raise
    finally:
        _set_osm_config(previous)


def _default_field_sets(query_names, field_sets=None):
    """Поля источника для каждого запроса; None — не фильтровать."""
    if field_sets is not None:
        return field_sets
    from . import query_recipes

    return {
        name: query_recipes.source_fields(name) for name in query_names
    }


def _closed_coastline_osm_config(config):
    """osmconf.ini, где закрытые coastline-way остаются линиями.

    GDAL OSM не отдаёт закрытый контур ``natural=coastline`` ни в
    ``lines``, ни в ``multipolygons``, если way входит в отношение
    (например, в ``natural=beach``/``place=archipelago``): драйвер
    забирает его в геометрию отношения.  На Фиджи так пропали целые
    острова, и океан залил их.  Для дополнительного прохода убираем
    ``natural``/``place``/``boundary`` из ``closed_ways_are_polygons``:
    вырезанные osmium-ом контуры приходят линиями, а запрос
    ``way["natural"="coastline"]`` их принимает.
    """
    source = ensure_osm_config(config)
    if source is None:
        return None
    text = source.read_text(encoding="utf-8", errors="replace")
    lines = []
    # natural, place и boundary — все ключи, с которыми береговой контур
    # острова становится полигоном.  Остальные площадные ключи не
    # трогаем: иначе в lines попали бы все закрытые здания и леса.
    flatten = {"natural", "place", "boundary"}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("closed_ways_are_polygons="):
            tokens = [
                token.strip()
                for token in stripped.split("=", 1)[1].split(",")
                if token.strip() and token.strip() not in flatten
            ]
            line = "closed_ways_are_polygons=" + ",".join(tokens)
        lines.append(line)
    target = source.with_name("osmconf_no_natural_polygons.ini")
    content = "\n".join(lines) + "\n"
    if not target.exists() or target.read_text(
            encoding="utf-8", errors="replace") != content:
        target.write_text(content, encoding="utf-8")
    return target


def _supplement_closed_coastline(config, source, bbox, bbox_geometry, index,
                                 handles, feature_files, field_names,
                                 field_sets, seen, pbf_dir, position, partial,
                                 cancel):
    """Добавляет закрытые coastline-way, которые не отдал основной проход.

    Основной проход мог потерять закрытый береговой контур, если way
    входит в отношение.  Здесь из выгрузки osmium-ом вырезаются только
    ``natural=coastline`` (отношения в вырезку не попадают), а читаются
    они с конфигом без ``natural``/``place``/``boundary`` в площадных
    ключах, поэтому приходят линиями.  Уже прочитанные объекты
    отсеиваются по ``@id`` независимо от слоя: один и тот же контур мог
    прийти полигоном или линией.
    """
    from osgeo import gdal

    if "coastline" not in field_sets:
        return 0
    if Path(source).suffix.lower() != ".pbf":
        return 0
    variant = _closed_coastline_osm_config(config)
    if variant is None:
        return 0
    executable = osmium_tool.find_osmium(config.temp_dir)
    filtered = None
    read_source = source
    if executable is not None:
        filtered = pbf_dir / f"coastline_closed_{position}.osm.pbf"
        try:
            osmium_tool.run(
                executable,
                [
                    "tags-filter", "-o", str(filtered), "--overwrite",
                    str(source), "w/natural=coastline",
                ],
                cancel=cancel,
            )
            read_source = filtered
        except InterruptedError:
            raise
        except Exception:  # noqa: BLE001 - дополнительный проход не критичен
            filtered = None
            read_source = source
    existing = {
        value for _layer, value in seen if value
    }
    previous = gdal.GetConfigOption("OSM_CONFIG_FILE")
    dataset = None
    written = 0
    try:
        gdal.SetConfigOption("OSM_CONFIG_FILE", str(variant))
        options = [
            "INTERLEAVED_READING=NO" if filtered is not None
            else "INTERLEAVED_READING=YES",
            "USE_CUSTOM_INDEXING=YES",
            "MAX_TMPFILE_SIZE=100",
            "TAGS_FORMAT=JSON",
        ]
        dataset, _error = _open_with_options(gdal, read_source, options)
        if dataset is None:
            return 0
        layer = dataset.GetLayerByName("lines")
        if layer is None:
            return 0
        _apply_spatial_filter([layer], read_source, bbox)
        definition = layer.GetLayerDefn()
        field_cache = {}
        fields = _field_entries(definition, field_cache)
        internal = _internal_indexes(definition, field_cache)
        if filtered is not None:
            features = ((feature, "lines") for feature in layer)
        else:
            features = (
                (feature, layer_name)
                for feature, layer_name in _iter_features(dataset, cancel)
                if layer_name == "lines"
            )
        for feature, _layer_name in features:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("PBF processing cancelled")
            raw = _feature_geometry(feature)
            if raw is None or raw.IsEmpty():
                continue
            try:
                envelope = raw.GetEnvelope()
            except Exception:
                envelope = None
            if envelope is None or not (
                bbox.lon_min <= envelope[0]
                and envelope[1] <= bbox.lon_max
                and bbox.lat_min <= envelope[2]
                and envelope[3] <= bbox.lat_max
            ):
                try:
                    if not raw.Intersects(bbox_geometry):
                        continue
                except Exception:
                    continue
            properties = _feature_properties(
                feature, definition, "way", fields, internal,
            )
            if not properties:
                continue
            identity_id = properties.get("@id")
            if identity_id and identity_id in existing:
                continue
            if "coastline" not in index.matching_names("way", properties):
                continue
            geometry = _feature_geometry_json(raw)
            if geometry is None:
                continue
            if identity_id:
                existing.add(identity_id)
                seen.add(("lines", identity_id))
            _write_matches(
                handles, feature_files, field_names, pbf_dir,
                {"coastline"}, properties, geometry, field_sets,
                resolve_names=not partial,
            )
            written += 1
    finally:
        dataset = None
        gdal.SetConfigOption("OSM_CONFIG_FILE", previous)
        if filtered is not None:
            filtered.unlink(missing_ok=True)
    return written


def _prepare_dataset(config, bbox, query_names, query_texts=None, cancel=None,
                      progress=None, sources=None, _custom_indexing=True,
                      unfiltered=None, field_sets=None, partial=False):
    """Читает файлы в слои.

    ``partial`` — это одна часть параллельного чтения: морские архипелаги
    и way-члены отношений разбирает родительский процесс по целой
    выгрузке, иначе части дали бы разные ответы.
    """
    gdal, ogr = _gdal()
    paths = [Path(item).expanduser() for item in (sources or [config.pbf_path])]
    for source in paths:
        if not source.exists():
            raise FileNotFoundError(f"OSM extract not found: {source}")
    if not query_names:
        return PbfDataset({}, [])

    config.ensure_directories()
    query_texts = query_texts or {}
    field_sets = _default_field_sets(query_names, field_sets)
    index = QueryIndex({name: query_texts[name] for name in query_names if name in query_texts})
    bbox_geometry = _bbox_geometry(ogr, bbox)
    pbf_dir = config.temp_dir / "pbf"
    pbf_dir.mkdir(parents=True, exist_ok=True)
    handles = {}
    feature_files = {}
    field_names = {name: FieldNames() for name in query_names}
    admin_relations = {}
    temp_files = []
    features_written = 0
    features_seen = 0
    seen = set()
    warnings = []
    read_paths = []
    total_files = len(paths)
    # Морские архипелаги — отношения place=archipelago, собранные из
    # административных границ: их полигон покрывает море, а не острова.
    # В island они превращали океан в «остров» и вычитали из него воду.
    marine_relations = set()
    marine_skipped = 0
    archipelago_reader = (
        osmium_tool.find_osmium(config.temp_dir)
        if not partial and "island" in field_sets else None
    )
    # Файлы, которые читаются целиком: геометрия объектов в них лежит за
    # пределами области, и фильтр драйвера отбросил бы их целиком.
    unfiltered = {str(Path(item).expanduser()) for item in (unfiltered or ())}
    # Rough object density of OSM extracts (about 70 bytes per node, way and
    # relation).  It is only used to show a progress scale while GDAL decodes
    # the file, so a rough guess is enough.  With the spatial filter only the
    # objects of the filtered area are read, so the scale is taken for that
    # part of the file.
    expected = sum(_expected_objects(source, bbox) for source in paths)
    last_percent = 0

    # Все файлы распаковываются заранее: восстановление way-членов
    # отношений читает их osmium-ом параллельно основному проходу.
    sources = []
    for position, original in enumerate(paths, 1):
        source, temporary = _decompress(
            original, config.temp_dir, stem=f"source_{position}", cancel=cancel
        )
        read_paths.append(source)
        temp_files.extend(temporary)
        sources.append((position, source))

    recover_thread = None
    recover_ready = {}
    total_bytes = 0
    for source in read_paths:
        try:
            total_bytes += Path(source).stat().st_size
        except OSError:
            pass
    # На крупных выгрузках словари членов отношений занимают много
    # памяти; там восстановление идёт после чтения, как раньше.
    if not partial and read_paths and total_bytes <= EARLY_SOURCE_BYTES:
        def _read_members():
            try:
                recover_ready["data"] = _read_relation_member_ways(
                    config, index, pbf_dir, field_sets, read_paths, cancel,
                )
            except BaseException as exc:  # noqa: BLE001 - решается после join
                recover_ready["error"] = exc

        recover_thread = threading.Thread(
            target=_read_members, name="xtopo-relation-members",
            daemon=True,
        )
        recover_thread.start()

    try:
        for position, source in sources:
            if archipelago_reader is not None:
                marine_relations.update(_read_marine_archipelagos(
                    archipelago_reader, source, pbf_dir, position,
                    cancel=cancel, warnings=warnings,
                ))
            if progress:
                progress(
                    f"Opening {source.name} with GDAL OSM driver "
                    f"({position}/{total_files})"
                )

            area = (
                bbox.lon_min, bbox.lon_max, bbox.lat_min, bbox.lat_max
            )
            dataset = None
            filter_enabled = True
            # Файлы горных массивов читаются целиком: их вершины лежат за
            # пределами области, и фильтр драйвера их бы отбросил.
            whole_file = str(source) in unfiltered
            if whole_file and progress:
                progress(
                    f"{source.name}: файл читается целиком "
                    "(горные массивы, геометрия вне области)"
                )
            try:
                while True:
                    dataset = _open_dataset(
                        gdal, source, config.temp_dir,
                        custom_indexing=_custom_indexing,
                    )
                    layers = [
                        layer for layer in (
                            dataset.GetLayerByName(name)
                            for name in INTERLEAVED_LAYER_ORDER
                        )
                        if layer is not None
                    ]
                    definitions = {
                        layer.GetName(): layer.GetLayerDefn()
                        for layer in layers
                    }
                    field_cache = {}
                    # Поля и служебные индексы не меняются от объекта к
                    # объекту: берём их один раз на слой, а не на каждом
                    # объекте, где два вызова SWIG стоили секунды.
                    layer_info = {
                        name: (
                            _field_entries(definition, field_cache),
                            _internal_indexes(definition, field_cache),
                        )
                        for name, definition in definitions.items()
                    }
                    # Два прохода.  Первый — грубый фильтр GDAL по области
                    # с запасом: драйвер не строит геометрию объектов,
                    # которые заведомо далеко от bbox, и до файла в 500 МБ
                    # и больше дело не доходит целиком.  Второй — точная
                    # проверка пересечения с самим bbox: в выход попадают
                    # только кандидаты, реально пересекающие область.
                    use_filter = (
                        filter_enabled
                        and not whole_file
                        and _apply_spatial_filter(layers, source, bbox)
                    )
                    read_box = None
                    # Снимок состояния для отката: если фильтр драйвера
                    # не сработал, файл читается заново целиком, и запись
                    # текущего прохода надо отменить.  Откат затрагивает
                    # только текущий файл: результаты предыдущих файлов
                    # остаются в силе.
                    marks = {
                        name: handle.tell() for name, handle in handles.items()
                    }
                    file_ids = set()
                    seen_before = features_seen
                    written_before = features_written
                    # Объекты забираются датасетным API: драйвер сам
                    # переключает слои, иначе на больших файлах чтение
                    # обрывается переполнением очереди слоя points
                    # (см. _iter_features).
                    for feature, layer_name in _iter_features(dataset, cancel):
                        features_seen += 1
                        raw_geometry = _feature_geometry(feature)
                        if use_filter and layer_name != "points":
                            # Рамка прочитанного собирается только по
                            # отфильтрованным слоям: точки фильтра не
                            # имеют, и с их учётом проверка «доведена ли
                            # область» всегда считалась успешной.
                            if (raw_geometry is not None
                                    and not raw_geometry.IsEmpty()):
                                try:
                                    read_box = _extend_box(
                                        read_box, *raw_geometry.GetEnvelope()
                                    )
                                except Exception:
                                    pass
                        if features_seen % 10000 == 0 and progress:
                            percent = min(
                                99, features_seen * 100 // max(1, expected)
                            )
                            if percent - last_percent >= 5:
                                last_percent = percent
                                progress(
                                    f"PBF: processed {features_seen} "
                                    f"objects ({percent}%)"
                                )

                        if raw_geometry is None or raw_geometry.IsEmpty():
                            continue
                        # Рамка геометрии дешевле топологической проверки,
                        # а у 99% объектов она целиком лежит в области:
                        # пересечение тогда можно не считать.
                        try:
                            envelope = raw_geometry.GetEnvelope()
                        except Exception:
                            envelope = None
                        if envelope is None or not (
                            bbox.lon_min <= envelope[0]
                            and envelope[1] <= bbox.lon_max
                            and bbox.lat_min <= envelope[2]
                            and envelope[3] <= bbox.lat_max
                        ):
                            try:
                                if not raw_geometry.Intersects(bbox_geometry):
                                    continue
                            except Exception:
                                continue

                        info = layer_info.get(layer_name)
                        if info is None:
                            continue
                        fields, internal = info
                        kind = _kind_for_layer(
                            layer_name, feature, internal,
                        )
                        properties = _feature_properties(
                            feature, definitions[layer_name], kind,
                            fields, internal,
                        )
                        if not properties:
                            continue

                        matched = index.matching_names(kind, properties)
                        if (marine_relations and "island" in matched
                                and properties.get("@id") in marine_relations):
                            matched.discard("island")
                            marine_skipped += 1
                        if not matched:
                            continue
                        # Геометрию в JSON переводим только для объектов,
                        # которые действительно попадут в выход.
                        geometry = _feature_geometry_json(raw_geometry)
                        if geometry is None:
                            continue
                        identity = (layer_name, properties.get("@id"))
                        if identity[1]:
                            if identity in seen:
                                continue
                            seen.add(identity)
                            file_ids.add(identity)
                        _write_matches(
                            handles, feature_files, field_names, pbf_dir,
                            matched, properties, geometry, field_sets,
                            resolve_names=not partial,
                        )
                        features_written += 1
                    if (use_filter and not partial
                            and not _filter_delivered(read_box, area)):
                        # Фильтр драйвера не доставил нужную область: файл
                        # закрываем и читаем заново целиком.  Сбросить фильтр
                        # на том же датасете нельзя — драйвер продолжает
                        # отдавать выбранные ранее блоки.
                        if progress:
                            progress(
                                f"{source.name}: фильтр по области не работает, "
                                "файл читается целиком"
                            )
                        # Откат затрагивает только текущий файл: записи
                        # предыдущих файлов остаются в силе.
                        for name, handle in list(handles.items()):
                            if name in marks:
                                handle.flush()
                                handle.seek(marks[name])
                                handle.truncate()
                                handle.seek(0, os.SEEK_END)
                            else:
                                handle.close()
                                del handles[name]
                                path = feature_files.pop(name, None)
                                if path is not None:
                                    path.unlink(missing_ok=True)
                        seen.difference_update(file_ids)
                        features_seen = seen_before
                        features_written = written_before
                        last_percent = 0
                        dataset = None
                        use_filter = False
                        filter_enabled = False
                        continue
                    break
            finally:
                dataset = None
            try:
                features_written += _supplement_closed_coastline(
                    config, source, bbox, bbox_geometry, index, handles,
                    feature_files, field_names, field_sets, seen, pbf_dir,
                    position, partial, cancel,
                )
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - проход не критичен
                warnings.append(
                    "PBF: закрытые береговые контуры не прочитаны: "
                    f"{exc}"
                )
            if progress and total_files > 1:
                progress(f"PBF: file {position}/{total_files} processed")

        if not partial:
            if recover_thread is not None:
                recover_thread.join()
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("PBF processing cancelled")
                error = recover_ready.get("error")
                if error is not None:
                    raise error
                nodes, ways, relations, read_warnings = recover_ready["data"]
                warnings.extend(read_warnings)
                features_written += _write_relation_member_ways(
                    index, handles, feature_files, field_names, pbf_dir,
                    field_sets, seen, bbox_geometry, nodes, ways, relations,
                    progress, admin_relations=admin_relations,
                )
            else:
                features_written += _recover_relation_member_ways(
                    config, index, handles, feature_files, field_names,
                    pbf_dir, field_sets, seen, read_paths, bbox_geometry,
                    cancel, progress, warnings,
                    admin_relations=admin_relations,
                )
    finally:
        if recover_thread is not None and recover_thread.is_alive():
            # Поток читает временные файлы источника: их нельзя
            # освобождать, пока он жив.
            recover_thread.join()
        for handle in handles.values():
            handle.close()

    for name, path in list(feature_files.items()):
        if path.stat().st_size == 0:
            path.unlink(missing_ok=True)
            del feature_files[name]

    notes = [
        "PBF: чтение идёт с грубым фильтром по области, "
        "остальные объекты файла пропускаются."
    ]
    if total_files > 1:
        notes.append("PBF: выгрузки объединены в один источник.")
    if index.unsupported:
        notes.append(
            "PBF: запросы по членам отношений не поддерживаются и "
            "пропущены: "
            + ", ".join(sorted(index.unsupported))
            + ". Для этих слоёв нужен источник Overpass."
        )
    if marine_skipped:
        notes.append(
            "PBF: морские архипелаги не считаются островами: "
            f"объектов {marine_skipped}"
        )
    if progress:
        progress(f"PBF: {features_seen} objects, {features_written} feature matches")
    return PbfDataset(
        feature_files=feature_files,
        warnings=warnings,
        notes=notes,
        temp_files=temp_files,
        source_paths=[str(path) for path in paths],
        admin_relations=admin_relations,
        seen_count=features_seen,
        written_count=features_written,
    )


def _probe_source(gdal, source, temp_dir, index, bbox_geometry, bbox, cancel,
                  progress, seen):
    """Считает объекты одного файла: всего, в области и подходящих.

    Читается так же, как при подготовке: собственным индексом GDAL, а
    при отказе — без него; с грубым фильтром по области, а если фильтр
    не отдал нужную область — файл целиком.
    """
    error = ""
    for custom_indexing in (True, False):
        for use_filter in (True, False):
            dataset = None
            try:
                dataset = _open_dataset(
                    gdal, source, temp_dir, custom_indexing=custom_indexing
                )
                layers = [
                    layer for layer in (
                        dataset.GetLayerByName(name)
                        for name in INTERLEAVED_LAYER_ORDER
                    )
                    if layer is not None
                ]
                definitions = {
                    layer.GetName(): layer.GetLayerDefn() for layer in layers
                }
                field_cache = {}
                filtered = use_filter and _apply_spatial_filter(
                    layers, source, bbox
                )
                # Свой набор идентификаторов на попытку: при откате от
                # фильтра файл читается заново, и объекты не должны
                # считаться дважды.
                local = set()
                counts = _count_features(
                    dataset, definitions, index, bbox_geometry, bbox, cancel,
                    progress, filtered, local,
                )
                if filtered and not counts["delivered"]:
                    # Фильтр драйвера не доставил нужную область: файл
                    # читается заново целиком.
                    continue
                seen.update(local)
                return counts["total"], counts["in_bbox"], counts["matched"]
            except RuntimeError as exc:
                error = str(exc).strip() or type(exc).__name__
                continue
            finally:
                dataset = None
    raise PbfError(
        f"GDAL could not read {Path(source).name}: {error}. "
        "Make sure the OSM/PBF driver is available in this QGIS build."
    )


def _count_features(dataset, definitions, index, bbox_geometry, bbox, cancel,
                    progress, filtered, seen):
    """Счётчики объектов файла и признак, что фильтр отдал область."""
    total = 0
    in_bbox = 0
    matched = 0
    read_box = None
    field_cache = {}
    for feature, layer_name in _iter_features(dataset, cancel):
        total += 1
        if total % 50000 == 0 and progress:
            progress(f"PBF: проверено {total} объектов")
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        if filtered:
            try:
                read_box = _extend_box(read_box, *geometry.GetEnvelope())
            except Exception:
                pass
        try:
            if not geometry.Intersects(bbox_geometry):
                continue
        except Exception:
            continue
        in_bbox += 1
        kind = _kind_for_layer(layer_name, feature)
        definition = definitions.get(layer_name)
        if definition is None:
            continue
        properties = _feature_properties(
            feature, definition, kind,
            _field_entries(definition, field_cache),
            _internal_indexes(definition, field_cache),
        )
        if properties and index.matching_names(kind, properties):
            identity = (layer_name, properties.get("@id"))
            if identity[1]:
                if identity in seen:
                    continue
                seen.add(identity)
            matched += 1
    area = (bbox.lon_min, bbox.lon_max, bbox.lat_min, bbox.lat_max)
    return {
        "total": total,
        "in_bbox": in_bbox,
        "matched": matched,
        "delivered": _filter_delivered(read_box, area) if filtered else True,
    }


def probe_dataset(config, bbox, query_names, query_texts=None, cancel=None,
                  progress=None, sources=None):
    gdal, ogr = _gdal()
    _require_dataset_reading()
    paths = [Path(item).expanduser() for item in (sources or [config.pbf_path])]
    for source in paths:
        if not source.exists():
            raise FileNotFoundError(f"OSM extract not found: {source}")

    config.ensure_directories()
    query_texts = query_texts or {}
    index = QueryIndex({name: query_texts[name] for name in query_names if name in query_texts})
    bbox_geometry = _bbox_geometry(ogr, bbox)
    total = 0
    in_bbox = 0
    matched = 0
    seen = set()
    started = time.monotonic()
    # Оценка должна идти по тому же конфигу, что и сборка: иначе area,
    # fixme и площадные ключи в счётчиках расходятся с результатом.
    previous = gdal.GetConfigOption("OSM_CONFIG_FILE")
    osm_config = ensure_osm_config(config)
    if osm_config is not None:
        _set_osm_config(osm_config)
    try:
        for position, original in enumerate(paths, 1):
            stem = f"probe_{time.monotonic_ns()}_{position}"
            source, temporary = _decompress(
                original, config.temp_dir, stem=stem, cancel=cancel
            )
            try:
                counts = _probe_source(
                    gdal, source, config.temp_dir, index, bbox_geometry, bbox,
                    cancel, progress, seen,
                )
            finally:
                for path in temporary:
                    Path(path).unlink(missing_ok=True)
            total += counts[0]
            in_bbox += counts[1]
            matched += counts[2]
    finally:
        _set_osm_config(previous)

    return PbfProbe(total, in_bbox, matched, time.monotonic() - started)
