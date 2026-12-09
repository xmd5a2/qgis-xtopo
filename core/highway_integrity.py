"""Материализация ``highway_integrity`` для дорожных слоёв.

Шаблон раньше объявлял поле виртуальным: QGIS вычислял его выражением на
каждый объект при каждом кадре, а выражение вызывало Python-функцию. Это
заметно на плотных дорожных слоях. Подготовка пишет те же значения в
обычный столбец, и рендер читает его без Python.

Численная оценка повторяет ``calculateIntegrity`` из OsmAnd-tools
(``MapRenderingTypesEncoder.java``): значения ``surface``, штрафы
``smoothness``/``tracktype`` и правила ``path`` с
``bicycle``/``foot=designated``. Составной ``surface`` оценивается по
худшей части, а переименования из ``rendering_types.xml``
(``soil`` → ``ground`` и т. п.) применяются до расчёта, как
``tag_transform`` в OsmAnd.

Выражение QGIS ``calculate_highway_integrity`` вызывает ту же функцию
``calculate``, поэтому формула у подготовки и у старых проектов одна.
"""

import sqlite3
from pathlib import Path

from . import sqlite_fields

MAX_INTEGRITY = 30

# Слои, чьи данные читают поле. Для highway_main записываются ещё
# разбиения по layer, которые шаблон показывает отдельными слоями.
INTEGRITY_LAYERS = (
    "bridge_area",
    "highway_main",
    "highway_main_area",
    "highway_main_bridge",
    "highway_main_tunnel",
    "place_square_highway_area",
    "track",
)

_SYSTEM_TABLES = frozenset({
    "spatial_ref_sys", "spatialite_history", "geometry_columns",
    "spatial_ref_sys_aux", "views_geometry_columns",
    "virts_geometry_columns", "geometry_columns_statistics",
    "views_geometry_columns_statistics", "virts_geometry_columns_statistics",
    "geometry_columns_field_infos", "views_geometry_columns_field_infos",
    "virts_geometry_columns_field_infos", "geometry_columns_time",
    "geometry_columns_auth", "views_geometry_columns_auth",
    "virts_geometry_columns_auth", "data_licenses", "sql_statements_log",
    "SpatialIndex", "ElementaryGeometries", "KNN2",
})

# Переименования surface из rendering_types.xml: OsmAnd применяет их
# tag_transform до расчёта интегритета, и оценка берёт уже новое значение.
_SURFACE_RENAMES = {
    "grass;earth": "grass;ground",
    "earth": "ground", "soil": "ground",
    "dirt/sand": "dirt",
    "granite": "stone", "rock": "stone", "rocks": "stone",
    "rocky": "stone", "bare_rock": "stone",
    "metal_grid": "metal",
    "boardwalk": "wood", "woodchips": "wood",
    "grit": "gravel",
    "hard": "compacted",
    "tarmac": "asphalt",
    "concrete:plates": "concrete", "concrete:lanes": "concrete",
    "cement": "concrete",
    "cobblestone:flattened": "sett",
    "brick": "cobblestone", "bricks": "cobblestone",
    "unhewn_cobblestone": "cobblestone",
    "paving_stones:20": "paving_stones",
    "paving_stones:30": "paving_stones",
    "paving_stones:double_t": "paving_stones",
    "paving_stones:lanes": "paving_stones",
    "stepping_stones": "paving_stones",
    "brick_weave": "paving_stones",
    "shells": "paved",
    "moss": "grass",
}

_SURFACE_VALUES = {
    "paved": 3, "concrete": 3, "concrete:lanes": 3,
    "concrete:plates": 3, "sett": 3, "paving_stones": 3,
    "metal": 3, "wood": 3, "chipseal": 3,
    "fine_gravel": 4, "grass_paver": 4,
    "compacted": 8, "cobblestone": 8,
    "ground": 9, "earth": 9, "pebblestone": 9, "dirt": 9,
    "laterite": 9, "clay": 9,
    "grass": 12, "gravel": 12,
    "stone": 13, "rock": 13, "rocky": 13,
    "unpaved": 14,
    "salt": 15, "ice": 15, "snow": 15,
    "sand": 16,
    "mud": 18,
}

_SMOOTHNESS_PENALTY = {
    "excellent": 5, "very_good": 4, "good": 2,
}

_SMOOTHNESS_FIXED = {
    "excellent": 7, "very_good": 6, "good": 8, "intermediate": 9,
    "bad": 9, "very_bad": 12, "horrible": 15,
    "very_horrible": 18, "impassable": 24,
}

_SMOOTHNESS_ADD = {
    "bad": 6, "very_bad": 7, "horrible": 9,
    "very_horrible": 11, "impassable": 12,
}

_SMOOTHNESS_ADD_ASPHALT = {
    "bad": 7, "very_bad": 12, "horrible": 19,
    "very_horrible": 22, "impassable": 26,
}

_TRACKTYPE_ADD = {
    "grade1": 1, "grade2": 3, "grade3": 7, "grade4": 10, "grade5": 15,
}

_PAVED_HIGHWAYS = frozenset({
    "motorway", "motorway_link", "trunk", "trunk_link",
    "primary", "primary_link", "secondary", "secondary_link",
    "tertiary", "tertiary_link", "unclassified", "residential",
    "service", "pedestrian", "living_street", "footway", "cycleway",
})


def _surface_points(surface):
    """Баллы surface; составное ``a;b`` оценивается по худшей части."""
    return max(
        (_SURFACE_VALUES.get(part.strip(), 0)
         for part in surface.split(";")),
        default=0,
    )


def calculate(highway, surface, smoothness, tracktype, bicycle=None,
              foot=None):
    """Целочисленная оценка проезжаемости дороги, 0…33."""
    highway = "" if highway is None else str(highway)
    surface = ("" if surface is None else str(surface)).lower()
    surface = _SURFACE_RENAMES.get(surface, surface)
    smoothness = ("" if smoothness is None else str(smoothness)).lower()
    tracktype = ("" if tracktype is None else str(tracktype)).lower()
    bicycle = "" if bicycle is None else str(bicycle)
    foot = "" if foot is None else str(foot)

    result = _surface_points(surface)
    track_or_path = highway in ("track", "path") and surface == ""
    if smoothness in _SMOOTHNESS_FIXED and track_or_path:
        result = _SMOOTHNESS_FIXED[smoothness]
    elif smoothness in _SMOOTHNESS_PENALTY:
        result -= _SMOOTHNESS_PENALTY[smoothness]
    elif smoothness in _SMOOTHNESS_ADD:
        if surface == "asphalt":
            result += _SMOOTHNESS_ADD_ASPHALT[smoothness]
        else:
            result += _SMOOTHNESS_ADD[smoothness]
    # intermediate не меняет результат вне track/path — как в оригинале.

    if surface == "":
        result += _TRACKTYPE_ADD.get(tracktype, 0)

    if highway in _PAVED_HIGHWAYS and surface == "" and smoothness == "":
        result = 100
    if highway in ("track", "path") and not (
            surface or smoothness or tracktype):
        result = 100
    if highway == "path":
        if bicycle == "designated":
            result = 0
        elif foot == "designated":
            result = 2
    if result < 0:
        result = 0
    return int(result * 10 / MAX_INTEGRITY)


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _geometry_table(connection):
    try:
        row = connection.execute(
            "SELECT f_table_name FROM geometry_columns LIMIT 1"
        ).fetchone()
        if row:
            return row[0]
    except sqlite3.Error:
        pass
    names = [
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'idx_%'"
        )
        if row[0] not in _SYSTEM_TABLES
    ]
    return names[0] if len(names) == 1 else None


def _file_names(name):
    if name == "highway_main":
        return (name, f"{name}_layer_1", f"{name}_layer_-1")
    if name == "highway_main_bridge":
        # Шаблон красит мост цветом дороги только по растворённому слою:
        # белая поверхность остаётся на масштабах, где виден значок.
        return (f"{name}_dissolved",)
    return (name,)


def _add_to_file(path):
    connection = sqlite_fields.connect(path)
    try:
        table = _geometry_table(connection)
        if not table:
            return 0
        columns = [
            row[1] for row in
            connection.execute(f"PRAGMA table_info({_quote(table)})")
        ]
        if "highway_integrity" in columns:
            return 0
        connection.execute(
            f'ALTER TABLE {_quote(table)} '
            f'ADD COLUMN "highway_integrity" INTEGER'
        )
        source = [
            _quote(field) if field in columns else "NULL"
            for field in ("highway", "surface", "smoothness", "tracktype",
                          "bicycle", "foot")
        ]
        # Одна SQL-команда вызывает calculate для каждой строки: выборка
        # всех строк в Python и отдельный UPDATE на строку заметно дороже.
        connection.create_function(
            "xtopo_integrity", 6, calculate, deterministic=True,
        )
        connection.execute(
            f'UPDATE {_quote(table)} SET "highway_integrity" = '
            f"xtopo_integrity({', '.join(source)})"
        )
        count = connection.execute("SELECT changes()").fetchone()[0]
        connection.commit()
        return count
    except sqlite3.Error as exc:
        # Причина ошибки возвращается наружу: молчаливый откат оставлял
        # слой без поля highway_integrity, и фильтры дорог по интегритету
        # не срабатывали.
        connection.rollback()
        return 0, str(exc)
    finally:
        connection.close()


def store(directory, name):
    """Дописывает поле в готовые файлы слоя.

    Возвращает пару (строки, ошибка): ошибка не пуста, если запись в
    один из файлов сорвалась.
    """
    total = 0
    error = ""
    for stem in _file_names(name):
        path = Path(directory) / f"{stem}.sqlite"
        if not path.exists():
            continue
        result = _add_to_file(path)
        if isinstance(result, tuple):
            rows, reason = result
            total += rows
            if reason and not error:
                error = f"{path.name}: {reason}"
        else:
            total += result
    return total, error
