"""Полные отношения admin_level: сторона общей границы.

Сторона границы в OSM задаётся тегами ``left:``/``right:``, а у морских
участков — ближайшим берегом.  Общая граница, импортированная из
национальных наборов (Kreisgrenzen, cuzk:km), таких тегов не имеет: понять,
где территория страны, можно только по геометрии.  Локальный вырез
содержит лишь часть границы, поэтому отношение скачивается целиком через
API OSM (``/relation/<id>/full``), из его членов склеиваются кольца и
строится территория страны (полигон или мультиполигон).  Проба точек по
обе стороны линии границы даёт сторону: та, что внутри территории, —
сторона страны.

Загрузка идёт через общий сетевой слой плагина (прокси, предохранитель
после сбоя) и кэшируется в каталоге кэша: повторная подготовка того же
охвата не качает отношение заново.  Кэш обновляется раз в
``CACHE_TTL``: границы меняются редко, и запрос на каждую подготовку
был бы лишним, но и вечно хранить старую геометрию нельзя.
"""

import math
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from qgis.core import QgsGeometry, QgsPointXY

from . import net

API_URL = "https://api.openstreetmap.org/api/0.6"
USER_AGENT = "QGIS-xtopo/0.7 (+https://github.com/xmd5a2/qgis-xtopo)"
# Отношение страны — большой ответ: десятки мегабайт XML.
REQUEST_TIMEOUT = 300
READ_CHUNK = 256 * 1024
# Сколько живёт скачанное отношение.  Границы меняются годами, но
# устаревшая геометрия всё-таки должна обновляться.
CACHE_TTL = 30 * 24 * 60 * 60
# Насколько далеко от линии границы щупаем территорию страны, градусы.
# Смещение должно быть заметно больше погрешности координат, но меньше
# ширины пограничной полосы.
PROBE_DEGREES = 0.00025


class RelationError(RuntimeError):
    """Отношение не удалось получить или разобрать."""


def relation_url(relation_id):
    """Адрес полного отношения в API OSM."""
    return f"{API_URL}/relation/{int(relation_id)}/full"


def cache_path(cache_dir, relation_id):
    """Путь файла отношения в кэше."""
    return Path(cache_dir) / f"relation_{int(relation_id)}.osm"


def cached_relation(cache_dir, relation_id, ttl=CACHE_TTL):
    """Скачанное отношение, если оно есть и не устарело.

    ``ttl=None`` — возраст не важен: так ищется файл, который можно
    использовать вместо неудачного обновления.
    """
    path = cache_path(cache_dir, relation_id)
    try:
        if not path.exists() or path.stat().st_size <= 0:
            return None
        if ttl is not None and time.time() - path.stat().st_mtime >= ttl:
            return None
    except OSError:
        return None
    return path


def download_relation(relation_id, cache_dir, cancel=None, on_stale=None):
    """Скачивает полное отношение и возвращает путь к файлу.

    Свежий файл из кэша не скачивается заново.  Устаревший файл
    обновляется, но если сеть отказала, остаётся он же: старая геометрия
    границы лучше, чем отсутствие подписей.  Об этом сообщает
    ``on_stale``.
    """
    target = cache_path(cache_dir, relation_id)
    fresh = cached_relation(cache_dir, relation_id)
    if fresh is not None:
        return fresh
    try:
        return _download(relation_id, target, cancel=cancel)
    except InterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001 - решает вызывающий код
        stale = cached_relation(cache_dir, relation_id, ttl=None)
        if stale is None:
            raise
        if on_stale is not None:
            on_stale(exc)
        return stale


def _download(relation_id, target, cancel=None):
    """Загружает отношение в кэш (без проверки готового файла)."""
    url = relation_url(relation_id)
    if net.offline(url):
        raise RelationError("сеть недоступна")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RelationError(f"нет каталога для кэша: {exc}") from exc
    partial = target.with_name(target.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(
            request, timeout=REQUEST_TIMEOUT
        ) as response:
            with open(partial, "wb") as stream:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise InterruptedError("Загрузка отношения прервана")
                    chunk = response.read(READ_CHUNK)
                    if not chunk:
                        break
                    stream.write(chunk)
    except urllib.error.HTTPError as exc:
        partial.unlink(missing_ok=True)
        raise RelationError(f"{url}: HTTP {exc.code}") from exc
    except InterruptedError:
        partial.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 - сеть может отказать по-разному
        partial.unlink(missing_ok=True)
        raise RelationError(f"{url}: {exc}") from exc
    partial.replace(target)
    return target


def parse_relation(path, relation_id):
    """Читает отношение: координаты узлов, way-члены и состав.

    В ответе ``/full`` узлы могут идти после way, поэтому координаты
    собираются отдельно, а геометрия way — по спискам узлов.
    """
    nodes = {}
    ways = {}
    members = []
    context = ET.iterparse(str(path), events=("start", "end"))
    _, root = next(context)
    for event, element in context:
        if event != "end":
            continue
        tag = element.tag
        if tag == "node":
            nodes[element.get("id")] = (
                float(element.get("lon")),
                float(element.get("lat")),
            )
        elif tag == "way":
            ways[element.get("id")] = [
                node.get("ref") for node in element.findall("nd")
            ]
        elif tag == "relation":
            if element.get("id") == str(relation_id):
                members = [
                    (
                        member.get("type"),
                        member.get("ref"),
                        member.get("role") or "",
                    )
                    for member in element.findall("member")
                ]
            element.clear()
        # Разобранные элементы больше не нужны: в ответе их сотни тысяч.
        # Дочерние элементы (member, nd) не чистим: их читает родитель
        # при закрытии, а очистка сняла бы с них атрибуты.
        root.clear()
    return nodes, ways, members


def _member_chains(members, ways):
    """Цепочки узлов, склеенные из way-членов отношения.

    Члены идут подряд, но way может быть указан в обратном направлении,
    поэтому отрезки склеиваются по общим концам.  Незамкнутые цепочки
    тоже возвращаются: вызывающий код сам решает, годится ли цепочка.
    """
    segments = []
    for kind, ref, role in members:
        if kind != "way" or role not in ("outer", ""):
            continue
        refs = ways.get(ref)
        if refs and len(refs) > 1:
            segments.append(refs)
    if not segments:
        return []
    by_end = {}
    for index, refs in enumerate(segments):
        by_end.setdefault(refs[0], []).append(index)
        by_end.setdefault(refs[-1], []).append(index)
    used = set()
    chains = []
    while True:
        start = None
        for index in range(len(segments)):
            if index not in used:
                start = index
                break
        if start is None:
            break
        chain = []
        current = None
        while True:
            if current is None:
                candidates = [
                    index for index in range(len(segments))
                    if index not in used
                ]
            else:
                candidates = [
                    index for index in by_end.get(current, ())
                    if index not in used
                ]
            if not candidates:
                break
            index = candidates[0]
            used.add(index)
            refs = segments[index]
            if not chain:
                chain.extend(refs)
            elif refs[0] == chain[-1]:
                chain.extend(refs[1:])
            else:
                chain.extend(reversed(refs[:-1]))
            current = chain[-1]
            if current == chain[0]:
                break
        chains.append(chain)
    return chains


def ring_from_members(members, ways):
    """Самое длинное кольцо границы из way-членов отношения.

    Если кольцо не замкнулось (все члены не нашлись), возвращается
    незамкнутая цепочка — вызывающий код её отбросит.
    """
    chains = _member_chains(members, ways)
    return max(chains, key=len) if chains else []


def rings_from_members(members, ways):
    """Все замкнутые кольца границы из way-членов отношения.

    У страны с островами внешняя граница состоит из нескольких колец:
    полуостров, крупный остров, архипелаг.  Незамкнутые цепочки
    отбрасываются: площадь по ним не построить.
    """
    return [
        chain for chain in _member_chains(members, ways)
        if len(chain) >= 4 and chain[0] == chain[-1]
    ]


class CountryArea:
    """Территория страны: полигон с подготовленной геометрией.

    Подготовленная геометрия GEOS нужна для частых проверок «внутри ли
    точка»: страна закрывает сотни тысяч вершин, и обычный ``contains``
    каждый раз собирает геометрию заново.
    """

    def __init__(self, geometry):
        self._geometry = geometry
        self._engine = QgsGeometry.createGeometryEngine(geometry.constGet())
        self._engine.prepareGeometry()

    @property
    def geometry(self):
        return self._geometry

    def contains(self, x, y):
        """Внутри ли точка (x, y) территории страны."""
        try:
            point = QgsGeometry.fromPointXY(QgsPointXY(x, y))
            return bool(self._engine.contains(point.constGet()))
        except Exception:  # noqa: BLE001 - сторона не критична
            return False


def country_area(relation_id, cache_dir, cancel=None, on_stale=None):
    """Территория страны из полного отношения.

    Собирается из всех замкнутых колец: у страны с островами внешняя
    граница состоит из нескольких колец, и только самого длинного из них
    недостаточно — подпись может оказаться у другого острова.  None —
    ни одно кольцо не замкнулось или отношение не прочиталось: страна с
    разорванной границей (морские участки в подотношениях) территорию не
    задаёт.  ``on_stale`` получает ошибку обновления устаревшего кэша.
    """
    path = download_relation(
        relation_id, cache_dir, cancel=cancel, on_stale=on_stale,
    )
    nodes, ways, members = parse_relation(path, relation_id)
    polygons = []
    for ring in rings_from_members(members, ways):
        points = []
        for node_id in ring[:-1]:
            position = nodes.get(node_id)
            if position is None:
                points = None
                break
            points.append(QgsPointXY(position[0], position[1]))
        if points is not None and len(points) >= 3:
            polygons.append(points)
    if not polygons:
        return None
    if len(polygons) == 1:
        geometry = QgsGeometry.fromPolygonXY(polygons)
    else:
        geometry = QgsGeometry.fromMultiPolygonXY(
            [[points] for points in polygons]
        )
    if geometry is None or geometry.isEmpty():
        return None
    return CountryArea(geometry)


def _parts(geometry):
    """Части линии: одна или несколько."""
    if geometry is None or geometry.IsEmpty():
        return []
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        return [geometry]
    if name == "MULTILINESTRING":
        return [
            geometry.GetGeometryRef(index)
            for index in range(geometry.GetGeometryCount())
        ]
    return []


def border_side(area, geometry, distance=PROBE_DEGREES):
    """Сторона линии границы, на которой территория страны.

    1 — страна слева от направления линии, -1 — справа, 0 — сторона
    неизвестна.  Сторона определяется пробой точек по обе стороны линии:
    та, что попала внутрь полигона страны, и есть сторона страны.

    Линия границы в слое и граница в отношении могут немного расходиться
    (разные версии way, сглаживание), поэтому решение принимается по
    большинству проб, а не по первой же: страна занимает почти всю длину
    линии, и по одной неверной пробе сторона ещё не меняется.  Если
    территория оказалась с обеих сторон (линия идёт внутри страны),
    перевеса нет — сторона неизвестна.
    """
    left = 0.0
    right = 0.0
    for part in _parts(geometry):
        count = part.GetPointCount()
        for index in range(1, count):
            x1, y1 = part.GetPoint(index - 1)[:2]
            x2, y2 = part.GetPoint(index)[:2]
            dx = x2 - x1
            dy = y2 - y1
            length = math.hypot(dx, dy)
            if length <= 0:
                continue
            middle_x = (x1 + x2) / 2
            middle_y = (y1 + y2) / 2
            # Нормаль влево от направления линии.
            nx = -dy / length
            ny = dx / length
            if area.contains(
                middle_x + nx * distance, middle_y + ny * distance
            ):
                left += length
            if area.contains(
                middle_x - nx * distance, middle_y - ny * distance
            ):
                right += length
    total = left + right
    if total <= 0:
        return 0
    # Сторона без явного перевеса не определяется: значит, линия идёт
    # внутри территории или по её краю с обеих сторон.
    if left > right * 1.5:
        return 1
    if right > left * 1.5:
        return -1
    return 0
