"""Упаковка линейных, площадных и точечных объектов для рендера.

Именованные дороги сливаются в цепочки только по общим концам.  Для
односторонних дорог слияние направленное: конец одного сегмента должен
совпасть с началом следующего.  Поэтому ориентация линии не меняется и
стрелки ``oneway`` остаются правильными.  Безымянные дороги пакуются в
``MultiLineString`` по тайлам без слияния геометрий: каждая исходная
часть сохраняет своё направление.

Обрабатываются ``highway_main.sqlite``, ``path.sqlite``,
``track.sqlite`` и ``railway_all.sqlite``.  Разбиения ``highway_main``
по ``layer``, мосты, туннели, ``railway_disused`` и
``railway_all_exploded`` остаются отдельными слоями и не пакуются.  У
``path`` из ключа исключены ``highway_integrity`` и ``oneway``: стрелок
там нет, а интегритет слишком дробит группы.  У ``track`` интегритет в
ключе: в стиле трека 67 фильтров по ``highway_integrity``, и без него
группа получала символ одного случайного представителя.  У
``railway_all`` в ключе только тип, ``service`` и ``usage``; имя и
``ref`` не входят, поэтому все линии пакуются по тайлам.

``access`` входит в ключ всех трёх дорожных слоёв: стиль рисует запрет
доступа пунктиром по значению этого тега, и слитая группа иначе
получила бы access одного случайного сегмента.

После заполнения ``area_m2`` отдельным проходом пакуются площадные слои
(``grass``, ``farmland``, ``landuse_residential``, ``wood``, ``scrub``)
и простые линии без подписей (``stream``, ``stream_intermittent``,
``tree_row``, ``power_minor_line``, ``embankment``, ``cutline``).
Полигоны пишутся в ``MultiPolygon`` по тайлам, каждая часть сохраняется
без слияния.  Именованные объекты остаются отдельными, чтобы не потерять
подписи.  У слоёв с фильтрами по площади в ключ входит класс площади,
поэтому правила рендерера продолжают выбирать тот же символ.  У ручьёв
в ключ входит ``dry_rank``: объекты с разной видимостью нельзя сливать в
один.  Точечный слой ``tree`` без подписей и без зависимостей символа от
полей пишется в ``MultiPoint`` по тайлам: координаты точек не меняются.
"""

import math
import os
from pathlib import Path

from . import spatialite

_OGR_BINDINGS = None


def _ogr_bindings():
    """Сырые SWIG-функции OGR без обёрток osgeo.ogr.

    Обёртки проверяют тип поля на каждом чтении и регистрируют weakref
    на каждую геометрию.  На слое здания это десятки тысяч лишних
    вызовов, поэтому чтение идёт напрямую, как в ``pbf_source``.
    """
    global _OGR_BINDINGS
    if _OGR_BINDINGS is None:
        try:
            from osgeo import _ogr as bindings
        except ImportError:  # pragma: no cover - старые сборки GDAL
            bindings = False
        _OGR_BINDINGS = bindings
    return _OGR_BINDINGS


def _field_text(feature, index):
    """Строковое поле без обёртки osgeo.ogr; None — пустая строка."""
    if index is None:
        return ""
    bindings = _ogr_bindings()
    if bindings:
        return bindings.Feature_GetFieldAsString(feature, index)
    return feature.GetFieldAsString(index)


def _feature_geometry(feature):
    """Геометрия объекта без weakref-обёртки osgeo.ogr."""
    bindings = _ogr_bindings()
    if bindings:
        return bindings.Feature_GetGeometryRef(feature)
    return feature.GetGeometryRef()


def _feature_fid(feature):
    bindings = _ogr_bindings()
    if bindings:
        return bindings.Feature_GetFID(feature)
    return feature.GetFID()


ROAD_LAYERS = ("highway_main", "path", "track", "railway_all")
SIMPLE_LINE_LAYERS = (
    "stream", "stream_intermittent", "tree_row", "power_minor_line",
    "embankment", "cutline",
)
PACK_LAYERS = ROAD_LAYERS + SIMPLE_LINE_LAYERS
AREA_PACK_LAYERS = (
    "grass", "farmland", "landuse_residential", "wood", "scrub",
    "building",
)
# Точечные слои без подписей: дерево рисуется одним маркером, а его
# правило не зависит от полей.  Упаковка в MultiPoint сохраняет
# положение каждой точки.
POINT_PACK_LAYERS = ("tree",)
# У building больше тысячи полей OSM.  Группы без подписей не нуждаются
# в них: стиль читает только ключевые поля и area_m2.  Полные атрибуты
# сохраняются только у именованных зданий.
COMPACT_ATTRIBUTE_LAYERS = ("building", "tree")
POST_PASS_LAYERS = (
    SIMPLE_LINE_LAYERS + AREA_PACK_LAYERS + POINT_PACK_LAYERS
)

# Ключ упаковки.  У path/track нет стрелок oneway, а highway_integrity
# намеренно не входит в ключ: иначе мелкие различия дробят группы.
KEY_FIELDS = {
    "highway_main": (
        "highway", "highway_integrity", "service", "embankment",
        "winter_road", "ice_road", "layer", "oneway", "access",
        "living_street",
    ),
    "path": (
        "highway", "service", "embankment", "winter_road", "ice_road",
        "layer", "access",
    ),
    "track": (
        "highway", "highway_integrity", "service", "embankment",
        "winter_road", "ice_road", "layer", "access",
    ),
    "railway_all": ("railway", "service", "usage"),
    "stream": ("waterway", "dry_rank"),
    "stream_intermittent": ("waterway", "dry_rank"),
    "tree_row": (),
    "power_minor_line": (),
    "embankment": (),
    "cutline": (),
}

# У railway ключ задан только типом, service и usage; название и ref
# в ключ не входят, поэтому именованные объекты тоже пакуются по тайлам.
# У простых линий подписей нет, имена не нужны.
USE_NAMES = {
    "highway_main": True,
    "path": True,
    "track": True,
    "railway_all": False,
    "stream": False,
    "stream_intermittent": False,
    "tree_row": False,
    "power_minor_line": False,
    "embankment": False,
    "cutline": False,
}

# Площадные слои: ключ содержит поля фильтров рендерера.  Класс площади
# считается по `area_m2` и порогам из правил: внутри класса фильтры
# `< порог` дают одинаковый результат на всех масштабах.
AREA_KEY_FIELDS = {
    "grass": (),
    "farmland": (),
    "landuse_residential": ("residential",),
    "wood": ("wood:damage", "wood:age", "wood:density"),
    "scrub": (),
    "building": ("abandoned", "disused", "building", "ruins", "historic"),
}
AREA_USE_NAMES = {name: True for name in AREA_PACK_LAYERS}
POINT_KEY_FIELDS = {"tree": ()}
# Пороги площадей: классы нужны и правилам символов, и фильтру
# @level_of_detail.  Для building это 2000/1000 из стиля и 300/175/100/50
# из LOD; внутри класса все фильтры дают одинаковый результат.
AREA_THRESHOLDS = {
    "grass": (),
    "farmland": (500000,),
    "landuse_residential": (),
    "wood": (8000, 60000, 75000, 250000, 400000, 500000, 1000000),
    "scrub": (8000, 75000, 250000, 500000),
    "building": (50, 100, 175, 300, 1000, 2000),
}

# Тайл 0.05° примерно 5.5 км на широте Гуаякиля.  Для проецированных
# данных берём 5 км в единицах слоя.  Площади и короткие линии дробим
# мельче: иначе на крупном масштабе провайдер читает весь тайл.
TILE_SIZE = 0.05
PROJECTED_TILE_SIZE = 5000.0
SIMPLE_LINE_TILE_SIZE = 0.02
SIMPLE_LINE_PROJECTED_TILE_SIZE = 2000.0
AREA_TILE_SIZE = 0.02
AREA_PROJECTED_TILE_SIZE = 2000.0
POINT_TILE_SIZE = 0.02
POINT_PROJECTED_TILE_SIZE = 2000.0
DEGREE_TO_METER = 111319.49079327357

NAME_EXTRA_FIELDS = (
    "alt_name", "int_name", "loc_name", "official_name", "old_name",
    "short_name",
)

def pack(directory, name, cancel=None):
    """Упаковывает слой. Возвращает число записанных объектов."""
    path = Path(directory) / f"{name}.sqlite"
    if not path.exists():
        return 0
    if name in AREA_PACK_LAYERS:
        return _pack_polygon_file(
            path,
            AREA_KEY_FIELDS[name],
            AREA_THRESHOLDS[name],
            use_names=AREA_USE_NAMES[name],
            compact=name in COMPACT_ATTRIBUTE_LAYERS,
            cancel=cancel,
        )
    if name in POINT_PACK_LAYERS:
        return _pack_point_file(
            path,
            POINT_KEY_FIELDS[name],
            compact=name in COMPACT_ATTRIBUTE_LAYERS,
            cancel=cancel,
        )
    if name not in PACK_LAYERS:
        return 0
    tile_size = (
        SIMPLE_LINE_TILE_SIZE if name in SIMPLE_LINE_LAYERS else None
    )
    projected_tile_size = (
        SIMPLE_LINE_PROJECTED_TILE_SIZE
        if name in SIMPLE_LINE_LAYERS else None
    )
    return _pack_file(
        path,
        KEY_FIELDS[name],
        use_names=USE_NAMES[name],
        tile_size=tile_size,
        projected_tile_size=projected_tile_size,
        cancel=cancel,
    )


def pack_all(directory, cancel=None, progress=None, skip=()):
    """Пакует площади, здания, точки и простые линии после полей.

    Слои независимы и пишутся в свои файлы, поэтому крупнейший идёт
    первым, а остальные пакуются параллельно.  Так здание больше не
    держит простаивающие ядра, пока пакуются мелкие слои.

    ``skip`` — имена уже упакованных слоёв (например, здание пакуется
    сразу после сохранения).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from .memory import layer_worker_limit

    base = Path(directory)
    skipped = set(skip)
    names = [
        name for name in POST_PASS_LAYERS
        if name not in skipped and (base / f"{name}.sqlite").exists()
    ]
    names.sort(
        key=lambda name: (base / f"{name}.sqlite").stat().st_size,
        reverse=True,
    )
    if not names:
        return 0
    workers = min(layer_worker_limit(4), len(names))
    if workers <= 1:
        written = 0
        for name in names:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            count = pack(directory, name, cancel=cancel)
            written += count
            if progress is not None:
                progress(f"{name}: упаковано {count} объектов")
        return written
    written = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(pack, directory, name, cancel): name
            for name in names
        }
        try:
            for future in as_completed(futures):
                name = futures[future]
                count = future.result()
                written += count
                if progress is not None:
                    progress(f"{name}: упаковано {count} объектов")
        except Exception:
            for future in futures:
                future.cancel()
            raise
    return written


def _feature_text(feature, index):
    if index is None:
        return ""
    return _field_text(feature, index).strip()


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _special_name_ids(
    source, layer, field_names, name_index, ref_index, other_indexes
):
    """FID объектов без name/ref, но с другим вариантом имени.

    Таких объектов единицы.  Их список позволяет не читать все поля
    названий у десятков тысяч безымянных дорог.
    """
    if not other_indexes:
        return set()
    empty = []
    for index in (name_index, ref_index):
        if index is None:
            empty.append("1=1")
        else:
            field = _quote(field_names[index])
            empty.append(f"({field} IS NULL OR {field} = '')")
    present = " OR ".join(
        f"({_quote(field_names[index])} IS NOT NULL "
        f"AND {_quote(field_names[index])} <> '')"
        for index in other_indexes
    )
    where = " AND ".join(empty) + f" AND ({present})"
    fid_column = layer.GetFIDColumn() or "rowid"
    sql = (
        f"SELECT {_quote(fid_column)} AS \"special_id\" "
        f"FROM {_quote(layer.GetName())} WHERE {where}"
    )
    try:
        result = source.ExecuteSQL(sql)
    except Exception:  # noqa: BLE001 - слой не должен пропасть из-за запроса
        return None
    if result is None:
        return None
    try:
        return {feature.GetField(0) for feature in result}
    finally:
        source.ReleaseResultSet(result)


def _attribute_values(feature, field_types):
    """Поля первого объекта группы с сохранением типов и NULL."""
    from osgeo import ogr

    bindings = _ogr_bindings()
    values = []
    if bindings:
        get_integer = bindings.Feature_GetFieldAsInteger
        get_integer64 = bindings.Feature_GetFieldAsInteger64
        get_double = bindings.Feature_GetFieldAsDouble
        get_string = bindings.Feature_GetFieldAsString
        is_set = bindings.Feature_IsFieldSet
        is_null = bindings.Feature_IsFieldNull
        for index, kind in enumerate(field_types):
            if kind == ogr.OFTInteger:
                value = get_integer(feature, index)
                if value == 0 and (
                    not is_set(feature, index) or is_null(feature, index)
                ):
                    value = None
            elif kind == ogr.OFTInteger64:
                value = get_integer64(feature, index)
                if value == 0 and (
                    not is_set(feature, index) or is_null(feature, index)
                ):
                    value = None
            elif kind == ogr.OFTReal:
                value = get_double(feature, index)
                if value == 0 and (
                    not is_set(feature, index) or is_null(feature, index)
                ):
                    value = None
            elif kind in (ogr.OFTString, ogr.OFTWideString):
                value = get_string(feature, index)
                if value == "" and is_null(feature, index):
                    value = None
            else:
                value = feature.GetField(index)
            values.append(value)
        return tuple(values)
    for index, kind in enumerate(field_types):
        if kind == ogr.OFTInteger:
            value = feature.GetFieldAsInteger(index)
            if value == 0 and (
                not feature.IsFieldSet(index) or feature.IsFieldNull(index)
            ):
                value = None
        elif kind == ogr.OFTInteger64:
            value = feature.GetFieldAsInteger64(index)
            if value == 0 and (
                not feature.IsFieldSet(index) or feature.IsFieldNull(index)
            ):
                value = None
        elif kind == ogr.OFTReal:
            value = feature.GetFieldAsDouble(index)
            if value == 0 and (
                not feature.IsFieldSet(index) or feature.IsFieldNull(index)
            ):
                value = None
        elif kind in (ogr.OFTString, ogr.OFTWideString):
            value = feature.GetFieldAsString(index)
            if value == "" and feature.IsFieldNull(index):
                value = None
        else:
            value = feature.GetField(index)
        values.append(value)
    return tuple(values)


def _name_fields(field_names):
    """Поля названий: все name* и варианты имени из набора подписей."""
    lowered = {name.lower() for name in field_names}
    result = [
        name for name in field_names if name.lower().startswith("name")
    ]
    for name in NAME_EXTRA_FIELDS:
        if name in lowered and name not in result:
            result.append(name)
    return result


def _geometry_parts(geometry, bindings=None):
    """Линейные части геометрии как объекты OGR.

    Безымянные дороги не сливаются: их части просто переносятся в
    MultiLineString.  Держать для них координаты в Python-списках и
    собирать линии заново по точкам незачем — это заметная доля
    времени упаковки.
    """
    if geometry is None or geometry.IsEmpty():
        return []
    if bindings:
        kind = bindings.Geometry_GetGeometryName(geometry)
        if kind == "LINESTRING":
            if bindings.Geometry_GetPointCount(geometry) < 2:
                return []
            return [bindings.Geometry_Clone(geometry)]
        if kind in ("MULTILINESTRING", "GEOMETRYCOLLECTION"):
            parts = []
            for index in range(
                bindings.Geometry_GetGeometryCount(geometry)
            ):
                parts.extend(_geometry_parts(
                    bindings.Geometry_GetGeometryRef(geometry, index),
                    bindings,
                ))
            return parts
        return []
    kind = geometry.GetGeometryName()
    if kind == "LINESTRING":
        if geometry.GetPointCount() < 2:
            return []
        return [geometry.Clone()]
    if kind in ("MULTILINESTRING", "GEOMETRYCOLLECTION"):
        parts = []
        for index in range(geometry.GetGeometryCount()):
            parts.extend(_geometry_parts(geometry.GetGeometryRef(index)))
        return parts
    return []


def _part_points(part):
    """Координаты линейной части для слияния именованных дорог."""
    if part is None or part.GetPointCount() < 2:
        return []
    return part.GetPoints()


def _point_key(point):
    return (round(point[0], 9), round(point[1], 9))


def _chain_points(parts):
    """Склеивает части цепочки, убирая повтор точки на стыке."""
    points = []
    for part in parts:
        if points and _point_key(points[-1]) == _point_key(part[0]):
            points.extend(part[1:])
        else:
            points.extend(part)
    return points


def _reverse_if(part, reverse):
    return list(reversed(part)) if reverse else part


def _merge_directed(parts):
    """Сливает односторонние части только по схеме конец → начало."""
    if len(parts) < 2:
        return [[part] for part in parts]
    starts = {}
    ends = {}
    for index, part in enumerate(parts):
        starts.setdefault(_point_key(part[0]), []).append(index)
        ends.setdefault(_point_key(part[-1]), []).append(index)

    used = set()
    chains = []

    def can_follow(index):
        end = _point_key(parts[index][-1])
        incoming = ends.get(end, [])
        outgoing = starts.get(end, [])
        if len(incoming) != 1 or len(outgoing) != 1:
            return None
        candidate = outgoing[0]
        if candidate == index or candidate in used:
            return None
        # Не склеивать сегмент, который сразу разворачивает линию назад:
        # это дубль дороги в обратную сторону, и стрелка станет неверной.
        if _point_key(parts[candidate][-1]) == _point_key(parts[index][0]):
            return None
        return candidate

    # Сначала цепочки со свободным началом, потом замкнутые кольца.
    starts_order = sorted(
        range(len(parts)),
        key=lambda index: _point_key(parts[index][0]) not in ends,
        reverse=True,
    )
    for first in starts_order:
        if first in used:
            continue
        used.add(first)
        chain = [parts[first]]
        current = first
        while True:
            following = can_follow(current)
            if following is None:
                break
            used.add(following)
            chain.append(parts[following])
            current = following
        chains.append(chain)
    return chains


def _merge_undirected(parts):
    """Сливает двухсторонние части через узлы степени 2."""
    if len(parts) < 2:
        return [[part] for part in parts]
    incidents = {}
    for index, part in enumerate(parts):
        incidents.setdefault(_point_key(part[0]), []).append((index, 0))
        incidents.setdefault(_point_key(part[-1]), []).append((index, 1))

    links = {}
    for entries in incidents.values():
        if len(entries) != 2:
            continue
        first, second = entries
        if first[0] == second[0]:
            continue
        links[first] = second
        links[second] = first

    used = set()
    chains = []
    for first in range(len(parts)):
        if first in used:
            continue
        used.add(first)
        chain = [(first, False)]

        def extend(at_end):
            part_index, reverse = chain[-1] if at_end else chain[0]
            if at_end:
                endpoint = 0 if reverse else 1
            else:
                endpoint = 1 if reverse else 0
            other = links.get((part_index, endpoint))
            if other is None:
                return False
            other_index, other_endpoint = other
            if other_index in used:
                return False
            used.add(other_index)
            # Общая точка должна оказаться навстречу текущему концу.
            if at_end:
                other_reverse = other_endpoint == 1
                chain.append((other_index, other_reverse))
            else:
                other_reverse = other_endpoint == 0
                chain.insert(0, (other_index, other_reverse))
            return True

        while extend(True):
            pass
        while extend(False):
            pass
        chains.append([
            _reverse_if(parts[index], reverse)
            for index, reverse in chain
        ])
    return chains


def _multi_geometry(parts):
    from osgeo import ogr

    multi = ogr.Geometry(ogr.wkbMultiLineString)
    added = 0
    for points in parts:
        if len(points) < 2:
            continue
        line = ogr.Geometry(ogr.wkbLineString)
        for point in points:
            line.AddPoint_2D(point[0], point[1])
        multi.AddGeometry(line)
        added += 1
    return multi if added else None


def _multi_from_geometries(parts):
    """MultiLineString из готовых линейных частей."""
    from osgeo import ogr

    multi = ogr.Geometry(ogr.wkbMultiLineString)
    added = 0
    for part in parts:
        if part is None or part.GetPointCount() < 2:
            continue
        multi.AddGeometry(part)
        added += 1
    return multi if added else None


def _pack_file(path, key_fields, use_names=True, tile_size=None,
               projected_tile_size=None, cancel=None):
    from osgeo import ogr

    source = ogr.Open(str(path))
    if source is None:
        raise OSError(f"Cannot open {path}")
    layer = source.GetLayer(0)
    definition = layer.GetLayerDefn()
    field_definitions = []
    for index in range(definition.GetFieldCount()):
        source_field = definition.GetFieldDefn(index)
        field = ogr.FieldDefn(source_field.GetName(), source_field.GetType())
        field.SetWidth(source_field.GetWidth())
        field.SetPrecision(source_field.GetPrecision())
        field_definitions.append(field)
    spatial_ref = layer.GetSpatialRef()
    if spatial_ref is not None:
        spatial_ref = spatial_ref.Clone()
    field_names = [field.GetName() for field in field_definitions]
    index_of = {
        name.lower(): index for index, name in enumerate(field_names)
    }
    if use_names:
        name_indexes = [
            index_of[name.lower()] for name in _name_fields(field_names)
            if name.lower() in index_of
        ]
        ref_index = index_of.get("ref")
        name_index = index_of.get("name")
        other_name_indexes = [
            index for index in name_indexes
            if index not in (name_index, ref_index)
        ]
        special_names = _special_name_ids(
            source, layer, field_names, name_index, ref_index,
            other_name_indexes,
        )
        check_all_names = special_names is None
    else:
        name_indexes = []
        ref_index = None
        name_index = None
        special_names = set()
        check_all_names = False
    if tile_size is None:
        tile_size = TILE_SIZE
        if spatial_ref is not None and not spatial_ref.IsGeographic():
            tile_size = PROJECTED_TILE_SIZE
    elif projected_tile_size is not None and spatial_ref is not None \
            and not spatial_ref.IsGeographic():
        # 0.02° для градусов, 2 км для проецированных единиц.
        tile_size = projected_tile_size
    field_types = [field.GetType() for field in field_definitions]
    key_indexes = [index_of.get(name) for name in key_fields]
    oneway_position = (
        key_fields.index("oneway") if "oneway" in key_fields else None
    )
    bindings = _ogr_bindings()
    get_x = bindings.Geometry_GetX if bindings else None
    get_y = bindings.Geometry_GetY if bindings else None

    groups = {}
    processed = 0
    try:
        for feature in layer:
            if cancel is not None and processed % 1000 == 0 and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            processed += 1
            geometry = _feature_geometry(feature)
            parts = _geometry_parts(geometry, bindings)
            if not parts:
                continue

            key_values = tuple(
                _field_text(feature, index).strip()
                if index is not None else ""
                for index in key_indexes
            )
            name_value = _feature_text(feature, name_index)
            ref = _feature_text(feature, ref_index)
            if (check_all_names or name_value or ref
                    or (special_names
                        and _feature_fid(feature) in special_names)):
                names = tuple(
                    _field_text(feature, index).strip()
                    for index in name_indexes
                )
            else:
                names = ()
            named = bool(ref) or any(names)
            oneway_value = (
                key_values[oneway_position]
                if oneway_position is not None else ""
            )
            # oneway входит в ключ только у highway_main.  У именованных
            # односторонних дорог направление ещё и проверяется при
            # слиянии (конец → начало), а безымянные части не сливаются
            # и сохраняют исходную ориентацию.
            if named:
                key = ("named",) + key_values + (names, ref)
            else:
                first = parts[0]
                if get_x is not None:
                    x = get_x(first, 0)
                    y = get_y(first, 0)
                else:
                    x = first.GetX(0)
                    y = first.GetY(0)
                tile = (
                    math.floor(x / tile_size),
                    math.floor(y / tile_size),
                )
                key = ("unnamed",) + key_values + (tile,)
            group = groups.get(key)
            if group is None:
                group = {
                    "attrs": _attribute_values(feature, field_types),
                    "parts": [],
                    "named": named,
                    "directional": oneway_value in ("yes", "-1"),
                }
                groups[key] = group
            if named:
                group["parts"].extend(
                    points for points in map(_part_points, parts) if points
                )
            else:
                group["parts"].extend(parts)
    finally:
        feature = None
        geometry = None
        layer = None
        definition = None
        source = None

    written = _write(
        path, field_definitions, spatial_ref, groups, cancel=cancel
    )
    return written


def _write(path, field_definitions, spatial_ref, groups, cancel=None):
    from osgeo import ogr

    path = Path(path)
    temporary = path.with_name(f"{path.stem}.packed{path.suffix}")
    temporary.unlink(missing_ok=True)
    driver = ogr.GetDriverByName("SQLite")
    dataset = driver.CreateDataSource(
        str(temporary), options=list(spatialite.CREATION_OPTIONS)
    )
    if dataset is None:
        raise OSError(f"Cannot create {temporary}")
    layer = dataset.CreateLayer(
        path.stem, spatial_ref, ogr.wkbMultiLineString,
        options=["SPATIAL_INDEX=YES"],
    )
    if layer is None:
        dataset = None
        temporary.unlink(missing_ok=True)
        raise OSError(f"Cannot create layer in {temporary}")
    for field in field_definitions:
        layer.CreateField(field)

    written = 0
    try:
        layer.StartTransaction()
        out_definition = layer.GetLayerDefn()
        for group in groups.values():
            if group["named"]:
                if group["directional"]:
                    chains = _merge_directed(group["parts"])
                else:
                    chains = _merge_undirected(group["parts"])
                geometries = [_multi_geometry([_chain_points(chain)])
                              for chain in chains]
            else:
                # Безымянные части не склеиваются: каждая сохраняет
                # собственное направление.
                geometries = [_multi_from_geometries(group["parts"])]
            for geometry in geometries:
                if geometry is None:
                    continue
                feature = ogr.Feature(out_definition)
                for index, value in enumerate(group["attrs"]):
                    if value is not None:
                        feature.SetField(index, value)
                feature.SetGeometry(geometry)
                layer.CreateFeature(feature)
                written += 1
                if (cancel is not None and written % 200 == 0
                        and cancel.is_set()):
                    raise InterruptedError("Preparation cancelled")
        layer.CommitTransaction()
    except Exception:
        layer.RollbackTransaction()
        layer = None
        dataset = None
        temporary.unlink(missing_ok=True)
        raise
    layer = None
    dataset = None
    os.replace(temporary, path)
    return written


def _polygon_parts(geometry, bindings=None):
    """Площадные части геометрии как объекты OGR."""
    if geometry is None or geometry.IsEmpty():
        return []
    if bindings:
        kind = bindings.Geometry_GetGeometryName(geometry)
        if kind == "POLYGON":
            return [bindings.Geometry_Clone(geometry)]
        if kind in ("MULTIPOLYGON", "GEOMETRYCOLLECTION"):
            parts = []
            for index in range(
                bindings.Geometry_GetGeometryCount(geometry)
            ):
                parts.extend(_polygon_parts(
                    bindings.Geometry_GetGeometryRef(geometry, index),
                    bindings,
                ))
            return parts
        return []
    kind = geometry.GetGeometryName()
    if kind == "POLYGON":
        return [geometry.Clone()]
    if kind in ("MULTIPOLYGON", "GEOMETRYCOLLECTION"):
        parts = []
        for index in range(geometry.GetGeometryCount()):
            parts.extend(_polygon_parts(geometry.GetGeometryRef(index)))
        return parts
    return []


def _multi_polygon(parts):
    """MultiPolygon из готовых площадных частей."""
    from osgeo import ogr

    multi = ogr.Geometry(ogr.wkbMultiPolygon)
    added = 0
    for part in parts:
        if part is None or part.IsEmpty():
            continue
        multi.AddGeometry(part)
        added += 1
    return multi if added else None


def _area_factor(spatial_ref):
    """Множитель площади СК слоя в квадратные метры."""
    if spatial_ref is None or spatial_ref.IsGeographic():
        return DEGREE_TO_METER ** 2
    return spatial_ref.GetLinearUnits() ** 2


def _area_value(feature, area_index, geometry, factor):
    """Площадь из поля, а при его отсутствии — из геометрии."""
    if area_index is not None:
        try:
            bindings = _ogr_bindings()
            if bindings:
                if bindings.Feature_IsFieldSetAndNotNull(
                        feature, area_index):
                    return bindings.Feature_GetFieldAsDouble(
                        feature, area_index)
            elif feature.IsFieldSetAndNotNull(area_index):
                return feature.GetFieldAsDouble(area_index)
        except Exception:  # noqa: BLE001 - поле могло быть без значения
            pass
    return geometry.GetArea() * factor


def _area_class(value, thresholds):
    """Номер интервала площади; границы совпадают с правилами стиля."""
    for index, threshold in enumerate(thresholds):
        if value < threshold:
            return index
    return len(thresholds)


def _point_parts(geometry, bindings=None):
    """Координаты точечной геометрии."""
    if geometry is None or geometry.IsEmpty():
        return []
    if bindings:
        kind = bindings.Geometry_GetGeometryName(geometry)
        if kind == "POINT":
            return [(
                bindings.Geometry_GetX(geometry, 0),
                bindings.Geometry_GetY(geometry, 0),
            )]
        if kind in ("MULTIPOINT", "GEOMETRYCOLLECTION"):
            points = []
            for index in range(
                bindings.Geometry_GetGeometryCount(geometry)
            ):
                points.extend(_point_parts(
                    bindings.Geometry_GetGeometryRef(geometry, index),
                    bindings,
                ))
            return points
        return []
    kind = geometry.GetGeometryName()
    if kind == "POINT":
        return [(geometry.GetX(), geometry.GetY())]
    if kind in ("MULTIPOINT", "GEOMETRYCOLLECTION"):
        points = []
        for index in range(geometry.GetGeometryCount()):
            points.extend(_point_parts(geometry.GetGeometryRef(index)))
        return points
    return []


def _pack_point_file(path, key_fields, compact=False, cancel=None):
    """Пакует точечный слой в MultiPoint по тайлам.

    Точки не сливаются и не смещаются: меняется только число объектов,
    которое читает провайдер.  Слой должен рисоваться одним символом,
    не зависящим от полей, и не иметь подписей; иначе группировка
    потеряет различия между точками.
    """
    from osgeo import ogr

    source = ogr.Open(str(path))
    if source is None:
        raise OSError(f"Cannot open {path}")
    layer = source.GetLayer(0)
    definition = layer.GetLayerDefn()
    field_definitions = []
    for index in range(definition.GetFieldCount()):
        source_field = definition.GetFieldDefn(index)
        field = ogr.FieldDefn(source_field.GetName(), source_field.GetType())
        field.SetWidth(source_field.GetWidth())
        field.SetPrecision(source_field.GetPrecision())
        field_definitions.append(field)
    spatial_ref = layer.GetSpatialRef()
    if spatial_ref is not None:
        spatial_ref = spatial_ref.Clone()
    field_names = [field.GetName() for field in field_definitions]
    index_of = {
        name.lower(): index for index, name in enumerate(field_names)
    }
    field_types = [field.GetType() for field in field_definitions]
    key_indexes = [index_of.get(name) for name in key_fields]
    tile_size = POINT_TILE_SIZE
    if spatial_ref is not None and not spatial_ref.IsGeographic():
        tile_size = POINT_PROJECTED_TILE_SIZE

    groups = {}
    processed = 0
    feature = None
    geometry = None
    bindings = _ogr_bindings()
    get_envelope = (
        bindings.Geometry_GetEnvelope if bindings else None
    )
    try:
        for feature in layer:
            if cancel is not None and processed % 1000 == 0 and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            processed += 1
            geometry = _feature_geometry(feature)
            points = _point_parts(geometry, bindings)
            if not points:
                continue
            if get_envelope is not None:
                minx, maxx, miny, maxy = get_envelope(geometry)
            else:
                minx, maxx, miny, maxy = geometry.GetEnvelope()
            tile = (
                math.floor((minx + maxx) / 2 / tile_size),
                math.floor((miny + maxy) / 2 / tile_size),
            )
            key_values = tuple(
                _field_text(feature, index).strip()
                if index is not None else ""
                for index in key_indexes
            )
            key = ("point",) + key_values + (tile,)
            group = groups.get(key)
            if group is None:
                if compact:
                    attrs = {
                        index: value
                        for index, value in zip(key_indexes, key_values)
                        if index is not None and value
                    }
                else:
                    attrs = list(_attribute_values(feature, field_types))
                group = {"attrs": attrs, "points": []}
                groups[key] = group
            group["points"].extend(points)
    finally:
        feature = None
        geometry = None
        layer = None
        definition = None
        source = None

    return _write_points(
        path, field_definitions, spatial_ref, groups, cancel=cancel
    )


def _write_points(path, field_definitions, spatial_ref, groups,
                  cancel=None):
    from osgeo import ogr

    path = Path(path)
    temporary = path.with_name(f"{path.stem}.packed{path.suffix}")
    temporary.unlink(missing_ok=True)
    driver = ogr.GetDriverByName("SQLite")
    dataset = driver.CreateDataSource(
        str(temporary), options=list(spatialite.CREATION_OPTIONS)
    )
    if dataset is None:
        raise OSError(f"Cannot create {temporary}")
    layer = dataset.CreateLayer(
        path.stem, spatial_ref, ogr.wkbMultiPoint,
        options=["SPATIAL_INDEX=YES"],
    )
    if layer is None:
        dataset = None
        temporary.unlink(missing_ok=True)
        raise OSError(f"Cannot create layer in {temporary}")
    for field in field_definitions:
        layer.CreateField(field)

    written = 0
    try:
        layer.StartTransaction()
        out_definition = layer.GetLayerDefn()
        for group in groups.values():
            multi = ogr.Geometry(ogr.wkbMultiPoint)
            for x, y in group["points"]:
                point = ogr.Geometry(ogr.wkbPoint)
                point.AddPoint_2D(x, y)
                multi.AddGeometry(point)
            if multi.GetGeometryCount() == 0:
                continue
            feature = ogr.Feature(out_definition)
            attrs = group["attrs"]
            if isinstance(attrs, dict):
                for index, value in attrs.items():
                    if value is not None:
                        feature.SetField(index, value)
            else:
                for index, value in enumerate(attrs):
                    if value is not None:
                        feature.SetField(index, value)
            feature.SetGeometry(multi)
            layer.CreateFeature(feature)
            written += 1
            if (cancel is not None and written % 200 == 0
                    and cancel.is_set()):
                raise InterruptedError("Preparation cancelled")
        layer.CommitTransaction()
    except Exception:
        layer.RollbackTransaction()
        layer = None
        dataset = None
        temporary.unlink(missing_ok=True)
        raise
    layer = None
    dataset = None
    os.replace(temporary, path)
    return written


def _pack_polygon_file(path, key_fields, thresholds, use_names=True,
                       compact=False, cancel=None):
    """Пакует площадной слой в MultiPolygon по тайлам.

    Именованные объекты остаются отдельными: подпись не должна
    переехать на объединённую геометрию.  Безымянные группируются по
    полям стиля, классу площади и тайлу.  Класс площади нужен, чтобы
    фильтры ``area_m2 < порог`` давали тот же результат, что и до
    упаковки.

    ``compact`` хранит у безымянной группы только ключевые поля и
    площадь: остальные колонки у объединённого объекта всё равно
    бессмысленны, а на слое с тысячей полей экономят гигабайты.
    """
    from osgeo import ogr

    source = ogr.Open(str(path))
    if source is None:
        raise OSError(f"Cannot open {path}")
    layer = source.GetLayer(0)
    definition = layer.GetLayerDefn()
    field_definitions = []
    for index in range(definition.GetFieldCount()):
        source_field = definition.GetFieldDefn(index)
        field = ogr.FieldDefn(source_field.GetName(), source_field.GetType())
        field.SetWidth(source_field.GetWidth())
        field.SetPrecision(source_field.GetPrecision())
        field_definitions.append(field)
    spatial_ref = layer.GetSpatialRef()
    if spatial_ref is not None:
        spatial_ref = spatial_ref.Clone()
    field_names = [field.GetName() for field in field_definitions]
    index_of = {
        name.lower(): index for index, name in enumerate(field_names)
    }
    if use_names:
        name_indexes = [
            index_of[name.lower()] for name in _name_fields(field_names)
            if name.lower() in index_of
        ]
        ref_index = index_of.get("ref")
        name_index = index_of.get("name")
        other_name_indexes = [
            index for index in name_indexes
            if index not in (name_index, ref_index)
        ]
        special_names = _special_name_ids(
            source, layer, field_names, name_index, ref_index,
            other_name_indexes,
        )
        check_all_names = special_names is None
    else:
        name_indexes = []
        ref_index = None
        name_index = None
        special_names = set()
        check_all_names = False
    tile_size = AREA_TILE_SIZE
    if spatial_ref is not None and not spatial_ref.IsGeographic():
        tile_size = AREA_PROJECTED_TILE_SIZE
    field_types = [field.GetType() for field in field_definitions]
    key_indexes = [index_of.get(name) for name in key_fields]
    area_index = index_of.get("area_m2")
    if thresholds and area_index is None:
        raise ValueError(
            f"{path.name}: area_m2 is required for area packing"
        )
    area_factor = _area_factor(spatial_ref)
    bindings = _ogr_bindings()
    get_envelope = (
        bindings.Geometry_GetEnvelope if bindings else None
    )

    groups = {}
    processed = 0
    try:
        for feature in layer:
            if cancel is not None and processed % 1000 == 0 and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            processed += 1
            geometry = _feature_geometry(feature)
            parts = _polygon_parts(geometry, bindings)
            if not parts:
                continue

            key_values = tuple(
                _field_text(feature, index).strip()
                if index is not None else ""
                for index in key_indexes
            )
            name_value = _feature_text(feature, name_index)
            ref = _feature_text(feature, ref_index)
            if (check_all_names or name_value or ref
                    or (special_names
                        and _feature_fid(feature) in special_names)):
                names = tuple(
                    _field_text(feature, index).strip()
                    for index in name_indexes
                )
            else:
                names = ()
            named = bool(ref) or any(names)
            area_value = None
            if named:
                # Именованные части не сливаются: иначе одна подпись
                # заменит несколько и может уехать на другой полигон.
                identifier = _feature_fid(feature)
                if identifier is None or identifier < 0:
                    identifier = processed
                key = ("named", identifier)
            else:
                if get_envelope is not None:
                    minx, maxx, miny, maxy = get_envelope(geometry)
                else:
                    minx, maxx, miny, maxy = geometry.GetEnvelope()
                tile = (
                    math.floor((minx + maxx) / 2 / tile_size),
                    math.floor((miny + maxy) / 2 / tile_size),
                )
                area_value = _area_value(
                    feature, area_index, geometry, area_factor
                )
                area_key = (
                    _area_class(area_value, thresholds)
                    if thresholds else None
                )
                key = ("unnamed",) + key_values + (area_key, tile)
            group = groups.get(key)
            if group is None:
                if compact and not named:
                    attrs = {
                        index: value
                        for index, value in zip(key_indexes, key_values)
                        if index is not None and value
                    }
                    if area_index is not None and area_value is not None:
                        attrs[area_index] = area_value
                else:
                    attrs = list(_attribute_values(feature, field_types))
                    if (thresholds and area_index is not None
                            and attrs[area_index] is None):
                        attrs[area_index] = area_value
                group = {"attrs": attrs, "parts": []}
                groups[key] = group
            group["parts"].extend(parts)
    finally:
        feature = None
        geometry = None
        layer = None
        definition = None
        source = None

    return _write_polygons(
        path, field_definitions, spatial_ref, groups, cancel=cancel
    )


def _write_polygons(path, field_definitions, spatial_ref, groups,
                    cancel=None):
    from osgeo import ogr

    path = Path(path)
    temporary = path.with_name(f"{path.stem}.packed{path.suffix}")
    temporary.unlink(missing_ok=True)
    driver = ogr.GetDriverByName("SQLite")
    dataset = driver.CreateDataSource(
        str(temporary), options=list(spatialite.CREATION_OPTIONS)
    )
    if dataset is None:
        raise OSError(f"Cannot create {temporary}")
    layer = dataset.CreateLayer(
        path.stem, spatial_ref, ogr.wkbMultiPolygon,
        options=["SPATIAL_INDEX=YES"],
    )
    if layer is None:
        dataset = None
        temporary.unlink(missing_ok=True)
        raise OSError(f"Cannot create layer in {temporary}")
    for field in field_definitions:
        layer.CreateField(field)

    written = 0
    try:
        layer.StartTransaction()
        out_definition = layer.GetLayerDefn()
        for group in groups.values():
            geometry = _multi_polygon(group["parts"])
            if geometry is None:
                continue
            feature = ogr.Feature(out_definition)
            attrs = group["attrs"]
            if isinstance(attrs, dict):
                for index, value in attrs.items():
                    if value is not None:
                        feature.SetField(index, value)
            else:
                for index, value in enumerate(attrs):
                    if value is not None:
                        feature.SetField(index, value)
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
            written += 1
            if (cancel is not None and written % 200 == 0
                    and cancel.is_set()):
                raise InterruptedError("Preparation cancelled")
        layer.CommitTransaction()
    except Exception:
        layer.RollbackTransaction()
        layer = None
        dataset = None
        temporary.unlink(missing_ok=True)
        raise
    layer = None
    dataset = None
    os.replace(temporary, path)
    return written
