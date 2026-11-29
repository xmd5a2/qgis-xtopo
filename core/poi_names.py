"""Очистка названий туристических объектов.

Имена смотровых площадок, кемпингов, пикников, информационных объектов,
водопадов, родников и точек питьевой воды в OSM часто не названия, а
описания: «Смотровая площадка на горе», «место для палатки», «10 tents»,
«куча палаток».  Шаг снимает такие описания, сохраняя исходное значение
в поле ``name_original*``, а родник или точку питьевой воды, про которую
написано «воды нет / сухой / плохая», удаляет из слоя целиком.

Сами правила и словари — в ``core/poi_name_rules.py`` (без QGIS), здесь
только работа со слоями: чтение SQLite, запись ``name_original*``,
количество мест под палатки в ``capacity:tents`` и удаление источников
без воды.  Описание правил, словарей, статистики и
примеров — ``docs/poi-name-cleaning.md``.
"""

import collections
import re
import sqlite3
from pathlib import Path

from osgeo import ogr

from . import gdal_log, sqlite_fields
from .poi_name_rules import (
    WATER_KINDS, capacity_label, capacity_name, clean_name, water_state,
)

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
# Количество мест под палатки — данные, а не только подпись.  Тег с
# уточнением (``capacity:tents``) главнее общего (``capacity``), а оба
# главнее числу, вытащенному из имени.
CAPACITY_TENTS = "capacity:tents"
CAPACITY = "capacity"
# «Есть вода» в описании кемпинга — тоже данные, а не подпись.
DRINKING_WATER = "drinking_water"


def enabled(config):
    """Нужен ли шаг: запрошен хотя бы один слой с именами."""
    queries = set(getattr(config, "array_queries", None) or ())
    return bool(queries & set(QUERIES))


def _is_name_field(name):
    base = name.lower().split(":", 1)[0]
    return base == "name" or base in NAME_FIELDS


def _original_field(name):
    """``name`` → ``name_original``, ``name:ru`` → ``name_original:ru``.

    Прочие подписи (``official_name``, ``alt_name``) получают суффикс:
    ``official_name`` → ``name_original:official_name``.
    """
    if name == "name":
        return ORIGINAL
    if name.startswith("name:"):
        return ORIGINAL + name[4:]
    return f"{ORIGINAL}:{name}"


def _text(value):
    if value is None:
        return ""
    return str(value)


def _ensure_column(connection, table, columns, name):
    """Добавляет текстовое поле, если его нет; возвращает имя в таблице."""
    if name.lower() in columns:
        return columns[name.lower()]
    try:
        connection.execute(f'ALTER TABLE {table} ADD COLUMN "{name}" TEXT')
    except sqlite3.DatabaseError:
        # Поле с другим регистром уже есть: пишем в него.
        pass
    columns[name.lower()] = name
    return name


def _clean_layer(path, kind, stats, cancel=None):
    """Чистит один файл слоя: имена, ``name_original``, количество мест."""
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
            _ensure_column(connection, table, columns, _original_field(value))
        extra_fields = []
        if kind == "camp_site":
            for field in (CAPACITY_TENTS, CAPACITY, DRINKING_WATER):
                extra_fields.append(
                    _ensure_column(connection, table, columns, field)
                )
        read_fields = [value for _key, value in names] + extra_fields
        reads = ", ".join(f'"{name}"' for name in read_fields)
        rows = connection.execute(
            f'SELECT rowid, {reads} FROM {table}'
        ).fetchall()
        updates = []
        removed = []
        for position, row in enumerate(rows):
            if cancel is not None and position % 2000 == 0 and cancel.is_set():
                raise InterruptedError("POI names cancelled")
            row_id = row[0]
            values = row[1:1 + len(names)]
            capacity_values = row[1 + len(names):1 + len(names) + 2]
            water_value = (row[1 + len(names) + 2]
                           if kind == "camp_site" else None)
            results = []
            for value in values:
                if value is None or not str(value).strip():
                    results.append(None)
                else:
                    results.append(clean_name(value, kind))
            capacity_update = None
            if kind == "camp_site":
                # Значение из тега главнее имени; если тегов нет — берём
                # число из имени.  В тег пишется однозначное число.
                tag_capacity = None
                for value in capacity_values:
                    digits = re.search(r"\d+", _text(value))
                    if digits:
                        tag_capacity = int(digits.group(0))
                        break
                label = None
                for (field, name), value, result in zip(names, values, results):
                    text = result if result is not None else _text(value)
                    found = capacity_label(text)
                    if found:
                        label = (name, found, value)
                        break
                if tag_capacity is None and label is not None:
                    tag_capacity = label[1][0]
                if (tag_capacity is not None and label is not None
                        and tag_capacity != label[1][0]):
                    # Подпись-количество приводим к значению тега.
                    name, (number, unit), value = label
                    text = capacity_name(tag_capacity, unit)
                    for index, (field, field_name) in enumerate(names):
                        if field_name == name:
                            results[index] = text
                            break
                if (tag_capacity is not None
                        and _text(capacity_values[0]).strip()
                        != str(tag_capacity)):
                    capacity_update = str(tag_capacity)
                    stats["capacity"] += 1
            changed = [
                (name, result, value)
                for (field, name), value, result in zip(names, values, results)
                if result is not None and result != str(value)
            ]
            if not changed:
                stats["same"] += 1
            else:
                stats["changed"] += 1
                if all(not result for _name, result, _value in changed):
                    stats["cleared"] += 1
                else:
                    stats["shortened"] += 1
            water_update = None
            states = set()
            if kind in WATER_KINDS or kind == "camp_site":
                states = {water_state(value) for value in values
                          if value is not None and str(value).strip()}
                states.discard("")
            if kind in WATER_KINDS:
                if "absent" in states:
                    removed.append(row_id)
                    stats["water_absent"] += 1
                    continue
                if "present" in states:
                    stats["water_present"] += 1
            elif kind == "camp_site":
                # «Есть вода» из имени — в тег, подпись при этом снимается.
                # Существующий тег главнее и не перезаписывается.
                if (not _text(water_value).strip() and len(states) == 1):
                    state = next(iter(states))
                    if state == "present":
                        water_update = "yes"
                    elif state == "absent":
                        water_update = "no"
                    if water_update:
                        stats["water_tag"] += 1
            if changed or capacity_update is not None or water_update:
                assignments = []
                arguments = []
                for name, result, value in changed:
                    assignments.append(f'"{name}" = ?')
                    arguments.append(result or None)
                    assignments.append(f'"{_original_field(name)}" = ?')
                    arguments.append(value)
                if capacity_update is not None:
                    assignments.append(f'"{CAPACITY_TENTS}" = ?')
                    arguments.append(capacity_update)
                if water_update is not None:
                    assignments.append(f'"{DRINKING_WATER}" = ?')
                    arguments.append(water_update)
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
    скольких осталось часть имени, ``capacity`` — у скольких записано
    ``capacity:tents``, ``water_absent`` — сколько объектов удалено как
    источники без воды.
    """
    ogr.UseExceptions()
    stats = collections.Counter({
        "layers": 0, "changed": 0, "cleared": 0, "shortened": 0,
        "same": 0, "capacity": 0, "water_tag": 0,
        "water_present": 0, "water_absent": 0,
    })
    for stem, kind in sorted(LAYERS.items()):
        path = Path(vector_dir) / f"{stem}.sqlite"
        if not path.exists():
            continue
        stats["layers"] += 1
        _clean_layer(path, kind, stats, cancel=cancel)
    return dict(stats)
