import json
import os
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


# Площадными считаются замкнутые way с ключами из списка GDAL
# (osmconf.ini, closed_ways_are_polygons).  Тот же список применяет
# драйвер GDAL в режиме PBF, поэтому один и тот же объект приходит
# площадью в обоих режимах: остров, граница региона, площадка спорта.
AREA_KEYS = frozenset({
    "aeroway", "amenity", "boundary", "building", "craft", "geological",
    "historic", "landuse", "leisure", "military", "natural", "office",
    "place", "shop", "sport", "tourism",
})
# Точные пары «ключ=значение» из того же списка GDAL.
AREA_PAIRS = frozenset({"highway=platform", "public_transport=platform"})

# Площадные значения man_made сверх списка GDAL.  Те же пары дописывает
# ensure_osm_config в closed_ways_are_polygons, иначе в режиме PBF
# замкнутые резервуары и силосы приходили бы линиями и пропадали в
# полигональных слоях.
AREA_MAN_MADE = {
    "pier", "breakwater", "bridge", "tower", "water_tower", "reservoir_covered",
    "wastewater_plant", "works", "lighthouse", "storage_tank", "bunker_silo",
    "monitoring_station",
}
AREA_POWER = {"plant", "substation", "generator"}


def _tags(element):
    result = {}
    for tag in element.findall("tag"):
        key = tag.get("k")
        value = tag.get("v")
        if key is not None and value is not None:
            result[key] = value
    return result


def sqlite_field_name(name):
    """Имя поля в том виде, в каком его создаёт драйвер SQLite.

    GDAL SQLite приводит имя к нижнему регистру и заменяет апостроф,
    дефис и решётку на подчёркивание (``LaunderName``).  Теги вроде
    ``name:ko-Hani`` и ``name:ko_hani`` после этого неразличимы, и
    создание таблицы падает на повторяющейся колонке.

    Пробел и запятая тоже заменяются: слой вырезается командой
    ``-select`` со списком полей через запятую, и один тег вроде
    ``service area`` ронял весь слой целиком.  Остальные символы
    оставляются как есть — драйвер их не меняет.
    """
    return (
        str(name).lower()
        .replace("'", "_")
        .replace("-", "_")
        .replace("#", "_")
        .replace(" ", "_")
        .replace(",", "_")
        .replace('"', "_")
    )


class FieldNames:
    """Имена полей, уникальные в том виде, в каком их хранит SQLite.

    SQLite не различает регистр имён колонок и заменяет часть символов,
    поэтому теги вроде `communication:5G`/`communication:5g` или
    `name:ko-Hani`/`name:ko_hani` приводили бы к ошибке создания
    таблицы, и слой молча терялся. Совпадающие имена переименуются
    одинаково для всех объектов слоя.
    """

    def __init__(self, priority=("name",)):
        self._mapping = {}
        self._used = set()
        for name in priority:
            self.resolve(name)

    def resolve(self, name):
        target = self._mapping.get(name)
        if target is not None:
            return target
        target = sqlite_field_name(name)
        used = target
        if used in self._used:
            index = 2
            while f"{used}{index}" in self._used:
                index += 1
            target = f"{used}{index}"
            used = target
        self._mapping[name] = target
        self._used.add(used)
        return target

    def apply(self, properties):
        """Свойства с уникальными именами; исходный словарь, если всё ок.

        У большинства объектов все имена уже известны и совпадают с
        исходными: строить новый словарь и сравнивать его со старым
        незачем.  Проверка по отображению дешевле полной сборки.
        """
        mapping = self._mapping
        for key in properties:
            if mapping.get(key) != key:
                break
        else:
            return properties
        resolved = {}
        for key, value in properties.items():
            resolved[self.resolve(key)] = value
        if resolved == properties:
            return properties
        return resolved

    def renames(self):
        """Переименования, накопленные для полей слоя."""
        return {
            source: target
            for source, target in self._mapping.items()
            if source != target
        }


def _is_area(tags):
    """Площадной ли замкнутый way.

    Правило — как в драйвере GDAL: площадью считается замкнутый way с
    любым из ключей ``AREA_KEYS`` или с точной парой «ключ=значение» из
    ``AREA_PAIRS``.  Тег ``area`` решает всё сам: ``area=no`` запрещает
    площадь, ``area=yes`` — требует.
    """
    if tags.get("area") == "yes":
        return True
    if tags.get("area") == "no":
        return False
    if tags.get("type") in ("multipolygon", "boundary"):
        return True
    if "building" in tags or "building:part" in tags:
        return True
    for key, value in tags.items():
        if key in AREA_KEYS:
            return True
        if f"{key}={value}" in AREA_PAIRS:
            return True
    if tags.get("man_made") in AREA_MAN_MADE:
        return True
    if tags.get("power") in AREA_POWER:
        return True
    if tags.get("waterway") in ("riverbank", "dock"):
        return True
    return False


def _coords(node_ids, nodes):
    """Координаты узлов way; None, если какого-то узла нет."""
    getter = getattr(nodes, "get_many", None)
    if getter is not None:
        found = getter(node_ids)
    else:
        found = {
            node_id: nodes[node_id]
            for node_id in node_ids
            if node_id in nodes
        }
    result = []
    for node_id in node_ids:
        node = found.get(node_id)
        if node is None:
            return None
        result.append([node[0], node[1]])
    return result


def _ring_is_closed(ring):
    return len(ring) >= 4 and ring[0] == ring[-1]


def _assemble_rings(way_ids, ways, nodes):
    """Кольца мультиполигона из его way.

    Продолжение кольца ищется по индексу «конец отрезка → кандидаты»,
    поэтому сборка линейна по числу way.  Раньше кандидаты перебирались
    по всему списку, и мультиполигон в несколько тысяч way собирался
    квадратично.
    """
    pending = []
    for way_id in way_ids:
        way = ways.get(way_id)
        if way is None:
            continue
        coords = _coords(way["refs"], nodes)
        if coords and len(coords) >= 2:
            pending.append(coords)
    # Конец отрезка → кандидаты, у которых этот конец началом или концом.
    index = {}
    for position, coords in enumerate(pending):
        index.setdefault(tuple(coords[0]), []).append(position)
        index.setdefault(tuple(coords[-1]), []).append(position)
    used = [False] * len(pending)
    rings = []
    for position, coords in enumerate(pending):
        if used[position]:
            continue
        used[position] = True
        ring = list(coords)
        while not _ring_is_closed(ring):
            last = tuple(ring[-1])
            for candidate in index.get(last, ()):
                if used[candidate]:
                    continue
                other = pending[candidate]
                if other[0] == ring[-1]:
                    ring.extend(other[1:])
                elif other[-1] == ring[-1]:
                    ring.extend(reversed(other[:-1]))
                else:
                    continue
                used[candidate] = True
                break
            else:
                break
        if _ring_is_closed(ring):
            rings.append(ring)
    return rings


def _ring_contains(ring, point):
    x, y = point
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        intersects = ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def relation_is_sea_archipelago(tags, member_tags):
    """Архипелаг, собранный из морских границ, а не из береговых линий.

    ``place=archipelago`` может быть не группой островов, а морской
    административной границей: её члены — ``boundary=administrative`` и
    ``maritime=yes``.  Полигон такого отношения покрывает море между
    островами.  Если записать его в слой island, океан вычитает острова
    и вместе с ними теряет воду.

    Суша архипелага всегда описана членами ``natural=coastline`` или
    ``boundary=land_area``.  Поэтому отношение с такими членами остаётся,
    даже если у него есть и морские границы.  ``member_tags`` — теги
    way-членов, которые удалось прочитать: без них (например, в ответе
    Overpass с ``out skel``) признаков моря нет и отношение сохраняется.
    """
    if tags.get("place") != "archipelago":
        return False
    if tags.get("type") not in ("multipolygon", "boundary"):
        return False
    maritime = False
    for way_tags in member_tags:
        if (way_tags.get("natural") == "coastline"
                or way_tags.get("boundary") == "land_area"):
            return False
        if (way_tags.get("maritime") == "yes"
                or way_tags.get("boundary") == "administrative"):
            maritime = True
    return maritime


def _relation_geometry(members, ways, nodes, tags, stats=None):
    """Геометрия отношения.

    ``stats`` — счётчик отброшенных колец: кольцо, не попавшее ни в
    один внешний контур, раньше пришивалось к первому полигону, и дырка
    оказывалась не на месте.
    """
    if tags.get("type") not in ("multipolygon", "boundary", "route"):
        return None
    way_members = [member for member in members if member[0] == "way"]
    if not way_members:
        return None
    if tags.get("type") == "route":
        lines = []
        for _, ref, _ in way_members:
            way = ways.get(ref)
            if way is None:
                continue
            coords = _coords(way["refs"], nodes)
            if coords and len(coords) >= 2:
                lines.append(coords)
        if not lines:
            return None
        return {"type": "MultiLineString" if len(lines) > 1 else "LineString",
                "coordinates": lines if len(lines) > 1 else lines[0]}

    outer_ids = [ref for kind, ref, role in way_members if kind == "way" and role in ("outer", "")]
    inner_ids = [ref for kind, ref, role in way_members if kind == "way" and role == "inner"]
    outer_rings = _assemble_rings(outer_ids, ways, nodes)
    inner_rings = _assemble_rings(inner_ids, ways, nodes)
    if not outer_rings:
        return None

    polygons = [[outer] for outer in outer_rings]
    for inner in inner_rings:
        candidates = [
            index for index, polygon in enumerate(polygons)
            if _ring_contains(polygon[0], inner[0])
        ]
        if candidates:
            target = min(candidates, key=lambda index: abs(_ring_area(polygons[index][0])))
            polygons[target].append(inner)
        elif stats is not None:
            # Дырка без внешнего контура: пришивать её к чужому полигону
            # нельзя, кольцо просто теряется — но об этом сообщается.
            stats["dropped_rings"] = stats.get("dropped_rings", 0) + 1

    if len(polygons) == 1:
        return {"type": "Polygon", "coordinates": polygons[0]}
    return {"type": "MultiPolygon", "coordinates": polygons}


def _ring_area(ring):
    area = 0.0
    for index in range(len(ring) - 1):
        x1, y1 = ring[index]
        x2, y2 = ring[index + 1]
        area += x1 * y2 - x2 * y1
    return area / 2.0


def _feature(osm_type, osm_id, tags, geometry, field_names=None):
    properties = dict(tags)
    properties["@id"] = f"{osm_type}/{osm_id}"
    properties["@type"] = osm_type
    if field_names is not None:
        properties = field_names.apply(properties)
    return {
        "type": "Feature",
        "properties": properties,
        "geometry": geometry,
    }


class _NodeStore:
    """Координаты узлов: сначала в памяти, дальше во временной базе.

    Выгрузка на страну — это десятки миллионов узлов, и словарь с
    координатами в памяти занимает гигабайты: подготовка падала по
    памяти.  Когда узлов становится много, координаты переносятся в
    SQLite, а в памяти остаётся только горячая часть.
    """

    LIMIT = 2_000_000

    def __init__(self, limit=None):
        self._memory = {}
        self._limit = self.LIMIT if limit is None else limit
        self._path = None
        self._connection = None

    def put(self, node_id, lon, lat):
        self._memory[node_id] = (lon, lat)
        if len(self._memory) > self._limit:
            self._spill()

    def _spill(self):
        if self._connection is None:
            handle, path = tempfile.mkstemp(
                prefix="xtopo-nodes-", suffix=".sqlite"
            )
            os.close(handle)
            self._path = path
            self._connection = sqlite3.connect(path)
            self._connection.execute("PRAGMA journal_mode=OFF")
            self._connection.execute("PRAGMA synchronous=OFF")
            self._connection.execute(
                "CREATE TABLE nodes ("
                "id INTEGER PRIMARY KEY, lon REAL, lat REAL)"
            )
        self._connection.executemany(
            "INSERT OR REPLACE INTO nodes (id, lon, lat) VALUES (?, ?, ?)",
            (
                (node_id, lon, lat)
                for node_id, (lon, lat) in self._memory.items()
            ),
        )
        self._connection.commit()
        self._memory.clear()

    def get(self, node_id):
        value = self._memory.get(node_id)
        if value is not None:
            return value
        if self._connection is None:
            return None
        row = self._connection.execute(
            "SELECT lon, lat FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()
        return None if row is None else (row[0], row[1])

    def get_many(self, node_ids):
        """Координаты сразу для списка узлов (по одному запросу на way)."""
        found = {}
        missing = []
        for node_id in node_ids:
            value = self._memory.get(node_id)
            if value is None:
                missing.append(node_id)
            else:
                found[node_id] = value
        if missing and self._connection is not None:
            for start in range(0, len(missing), 500):
                chunk = missing[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for node_id, lon, lat in self._connection.execute(
                    "SELECT id, lon, lat FROM nodes "
                    f"WHERE id IN ({marks})",
                    chunk,
                ):
                    found[node_id] = (lon, lat)
        return found

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None
        if self._path:
            try:
                os.unlink(self._path)
            except OSError:
                pass
            self._path = None


def _iter_features(source, progress=None, cancel=None, field_names=None):
    """Объекты OSM по одному.

    Объекты отдаются по мере готовности, а не списком: на большой
    выгрузке список из сотен тысяч признаков занимал больше памяти,
    чем сами данные.  Порядок тот же: узлы, затем way, затем отношения.
    """
    nodes = _NodeStore()
    try:
        yield from _features(source, nodes, progress, cancel, field_names)
    finally:
        # Временная база координат удаляется вместе с разбором.
        nodes.close()


def _features(source, nodes, progress=None, cancel=None, field_names=None):
    """Разобранные объекты OSM (узлы хранилища уже созданы)."""
    node_tags = {}
    ways = {}
    relations = []
    count = 0

    context = ET.iterparse(str(source), events=("start", "end"))
    try:
        _event, root = next(context)
    except StopIteration:
        root = None
    for event, element in (context if root is not None else ()):
        if event != "end":
            continue
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Conversion cancelled")
        if element.tag == "node":
            node_id = int(element.get("id"))
            nodes.put(
                node_id,
                round(float(element.get("lon")), 7),
                round(float(element.get("lat")), 7),
            )
            tags = _tags(element)
            if tags:
                node_tags[node_id] = tags
        elif element.tag == "way":
            way_id = int(element.get("id"))
            refs = [int(nd.get("ref")) for nd in element.findall("nd")]
            ways[way_id] = {"refs": refs, "tags": _tags(element)}
        elif element.tag == "relation":
            relation_id = int(element.get("id"))
            members = [
                (member.get("type"), int(member.get("ref")), member.get("role", ""))
                for member in element.findall("member")
            ]
            relations.append((relation_id, members, _tags(element)))
        else:
            continue
        element.clear()
        # Корень держит ссылки на все разобранные элементы, поэтому его
        # тоже чистим: иначе дерево вырастает на весь файл.
        root.clear()
        count += 1
        if progress is not None and count % 10000 == 0:
            progress(f"Parsed {count} objects")

    for node_id, tags in node_tags.items():
        position = nodes.get(node_id)
        if position is None:
            continue
        lon, lat = position
        yield _feature(
            "node", node_id, tags,
            {"type": "Point", "coordinates": [lon, lat]},
            field_names,
        )
    node_tags.clear()

    # Геометрия отношений считается заранее: она определяет, какие way
    # уже попадут в слой вместе с отношением.  В режиме PBF драйвер GDAL
    # так же поглощает внешние кольца в отношение, и way отдельно не
    # выдаётся.  Без этого озеро приходило двумя одинаковыми
    # площадями — с двойной штриховкой и двумя подписями.
    stats = {}
    relation_features = []
    covered_ways = set()
    for relation_id, members, tags in relations:
        if not tags:
            continue
        member_tags = [
            ways[ref]["tags"]
            for kind, ref, _role in members
            if kind == "way" and ref in ways
        ]
        if relation_is_sea_archipelago(tags, member_tags):
            continue
        geometry = _relation_geometry(members, ways, nodes, tags, stats)
        if geometry is None:
            continue
        relation_features.append((relation_id, tags, geometry))
        for kind, ref, role in members:
            if kind == "way" and role in ("outer", ""):
                covered_ways.add(ref)

    for way_id, way in ways.items():
        # Теги way отношениям не нужны — освобождаем их сразу.
        tags = way.pop("tags", None)
        if not tags:
            continue
        if way_id in covered_ways:
            continue
        coords = _coords(way["refs"], nodes)
        if not coords or len(coords) < 2:
            continue
        if _ring_is_closed(coords) and _is_area(tags):
            geometry = {"type": "Polygon", "coordinates": [coords]}
        else:
            geometry = {"type": "LineString", "coordinates": coords}
        yield _feature("way", way_id, tags, geometry, field_names)

    for relation_id, tags, geometry in relation_features:
        yield _feature("relation", relation_id, tags, geometry, field_names)
    if stats.get("dropped_rings") and progress is not None:
        progress(
            f"WARNING: не замкнутых колец отношений: "
            f"{stats['dropped_rings']}"
        )


def convert_osm_to_features(source, progress=None, cancel=None, field_names=None):
    """Все объекты OSM списком."""
    return list(
        _iter_features(
            source, progress=progress, cancel=cancel,
            field_names=field_names,
        )
    )


def convert_osm_xml(source, destination, progress=None, cancel=None):
    """Пишет объекты OSM в GeoJSON, не держа их всех в памяти."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with destination.open("w", encoding="utf-8") as handle:
        handle.write('{"type":"FeatureCollection","features":[')
        for feature in _iter_features(
            source, progress=progress, cancel=cancel,
            field_names=FieldNames(),
        ):
            if count:
                handle.write(",")
            json.dump(
                feature, handle, ensure_ascii=False, separators=(",", ":")
            )
            count += 1
        handle.write("]}")
    return count
