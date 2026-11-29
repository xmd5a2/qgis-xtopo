#!/usr/bin/env python3
"""Сбор имён туристических объектов по тайлам (с потоками).

Инструмент исследования, из которого выросла очистка имён
(`docs/poi-name-cleaning.md`).  Собирает все поля ``name*`` по набору тегов
в прямоугольнике и сохраняет их в JSON: ``{поле: {значение: сколько раз}}``.

Источник данных — сервер OSM API, адрес задаётся переменной окружения
``OSM_API_URL``.  Тайлы по 0.5°, четыре потока.  Имена файлов — те, что
ожидает `tools/poi_names_report.py`.  Корпус — данные, поэтому его держат
вне репозитория (на этой машине ``/mnt/samsung512/poi-name-cleaning``).
Примеры:

    OSM_API_URL=... python3 tools/collect_poi_names.py \\
        'node["tourism"="viewpoint"]' \\
        /mnt/samsung512/poi-name-cleaning/names_tr_viewpoint.json \\
        35.7 25.6 42.2 44.9
    OSM_API_URL=... python3 tools/collect_poi_names.py \\
        'node["natural"="spring"]' \\
        /mnt/samsung512/poi-name-cleaning/names_cauc_spring.json \\
        38.4 37.8 45.6 48.6
"""
import gzip
import json
import os
import sys
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

URL = os.environ.get("OSM_API_URL", "")


def _endpoint():
    if not URL:
        raise SystemExit("задайте OSM_API_URL — адрес сервера OSM API")
    return URL


def fetch(query, tries=4):
    data = urllib.parse.urlencode({"data": query}).encode()
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(
                _endpoint(), data=data,
                headers={"Accept-Encoding": "gzip"},
            )
            with urllib.request.urlopen(req, timeout=240) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(f"ошибка запроса: {last}")


def tiles(bbox, step):
    south, west, north, east = bbox
    lat = south
    while lat < north - 1e-9:
        lon = west
        while lon < east - 1e-9:
            yield (lat, lon, min(lat + step, north), min(lon + step, east))
            lon += step
        lat += step


def collect(statement, bbox, step=0.5, workers=4):
    lock = threading.Lock()
    result = {}
    queries = list(tiles(bbox, step))

    def work(tile):
        query = (
            "[out:json][timeout:180];"
            f"{statement}({tile[0]},{tile[1]},{tile[2]},{tile[3]});"
            "out tags;"
        )
        try:
            data = fetch(query)
        except Exception as exc:  # noqa: BLE001
            print(f"тайл {tile} пропущен: {exc}", file=sys.stderr)
            return
        found = {}
        for element in data.get("elements", ()):
            tags = element.get("tags", {})
            for key, value in tags.items():
                if key == "name" or key.startswith("name:"):
                    found.setdefault(key, {})
                    found[key][value] = found[key].get(value, 0) + 1
        with lock:
            for key, values in found.items():
                bucket = result.setdefault(key, {})
                for value, count in values.items():
                    bucket[value] = bucket.get(value, 0) + count
        print(f"тайл {tile}: {len(data.get('elements', ()))}", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(work, queries))
    return result


if __name__ == "__main__":
    statement = sys.argv[1]
    out = sys.argv[2]
    bbox = tuple(float(x) for x in sys.argv[3:7])
    data = collect(statement, bbox)
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    total = sum(len(v) for v in data.values())
    print(f"готово: {out} (полей {len(data)}, значений {total})", file=sys.stderr)
