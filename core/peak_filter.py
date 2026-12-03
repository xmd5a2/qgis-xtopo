"""Удаление ложных пиков и правка высоты по рельефу проекта.

Проверка выполняется после подготовки рельефа: правило работает по
``merged_dem.tif`` и тем же порогам, что ``tools/check_peak_placement.py``.
Безымянные пики, которые правило считает ошибочными, удаляются из слоя
``peak.sqlite``.  У остальных безымянных пиков с тегом ``ele`` высота
заменяется на высоту рельефа, если расхождение больше 10 %.

Расхождение высоты само по себе не удаляет пик: конъюнкция 11 при
удалении отключена.  Иначе пик с верным положением, но устаревшей
высотой исчезал бы вместо исправления.
"""

import hashlib
import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import numpy as np

from . import i18n, peak_placement, terrain_cache
from .cpu import cpu_workers

TILE_PIXELS = 3601

# С какого числа безымянных пиков проверку выгодно вести процессами.
# Каждый процесс поднимает Python, numpy и GDAL, поэтому на маленьком
# слое потоки дешевле.  Метрики от способа расчёта не зависят.
PEAK_PROCESS_MIN = 80
PEAK_PROCESS_CHUNK = 48
PEAK_PROCESS_WORKERS = 8

# Версия правила проверки пиков.  Меняя пороги, признаки или способ
# классификации, поднимайте число: иначе кэш вернёт старые вердикты.
PEAK_FILTER_VERSION = 1
# Сколько результатов проверки хранить.
PEAK_CACHE_KEEP = 5


def tile_name(lat, lon):
    """Имя тайла SRTM для точки."""
    north = f"N{lat:02d}" if lat >= 0 else f"S{abs(lat):02d}"
    east = f"E{lon:03d}" if lon >= 0 else f"W{abs(lon):03d}"
    return f"{north}{east}"


@dataclass
class PeakFeature:
    """Пик из слоя проекта: поля, нужные правилу и правке ele."""

    fid: int
    osm_id: str
    lon: float
    lat: float
    ele: Optional[float]
    has_ele: bool
    named: bool

    @property
    def category(self):
        if self.named:
            return "named"
        if self.ele is not None:
            return "ele_only"
        return "anonymous"


class ProjectDem:
    """Окна рельефа проекта в сетке 1″ (EPSG:4326)."""

    def __init__(self, path):
        from osgeo import gdal

        gdal.UseExceptions()
        self.path = Path(path)
        self.dataset = gdal.Open(str(self.path))
        if self.dataset is None:
            raise RuntimeError(f"Не удалось открыть рельеф: {self.path}")
        self.transform = self.dataset.GetGeoTransform()
        self.step_x = abs(self.transform[1])
        self.step_y = abs(self.transform[5])
        self.width = self.dataset.RasterXSize
        self.height = self.dataset.RasterYSize
        self.band = self.dataset.GetRasterBand(1)
        self.nodata = self.band.GetNoDataValue()
        self.lon_min = self.transform[0]
        self.lon_max = self.lon_min + self.width * self.step_x
        self.lat_max = self.transform[3]
        self.lat_min = self.lat_max - self.height * self.step_y
        pixel = peak_placement.PIXEL_DEGREES
        self.direct = (
            abs(self.step_x - pixel) <= pixel * 0.01
            and abs(self.step_y - pixel) <= pixel * 0.01
        )
        self._array = None
        # Чтение из GDAL не потокобезопасно: без замка два потока,
        # читающие один датасет, мешают друг другу.
        self._lock = threading.Lock()

    def prepare_shared(self):
        """Загружает растр в память для параллельных окон.

        Проверка пиков читает тысячи маленьких окон.  Для растра в сетке
        1″ дешевле один раз прочитать весь массив, чем каждый раз
        распаковывать полосы TIFF.  Массив только читается, поэтому его
        можно безопасно делить между потоками.
        """
        if not self.direct or self._array is not None:
            return self._array is not None
        # Ограничение ~96 МБ: крупные охваты остаются на оконном чтении.
        if self.width * self.height > 24_000_000:
            return False
        array = self.band.ReadAsArray().astype("float32")
        if self.nodata is not None:
            array[array == self.nodata] = np.nan
        self._array = array
        return True

    def covers(self, bbox, margin=0.01):
        """Покрывает ли рельеф текущий охват."""
        return (
            self.lon_min <= bbox.lon_min + margin
            and self.lon_max >= bbox.lon_max - margin
            and self.lat_min <= bbox.lat_min + margin
            and self.lat_max >= bbox.lat_max - margin
        )

    def close(self):
        self._array = None
        self.band = None
        self.dataset = None

    def window(self, lon, lat, half_x, half_y):
        if self.direct:
            return self._direct_window(lon, lat, half_x, half_y)
        return self._resampled_window(lon, lat, half_x, half_y)

    def _direct_window(self, lon, lat, half_x, half_y):
        """Прямое чтение, когда растр уже в сетке 1″."""
        width = 2 * half_x + 1
        height = 2 * half_y + 1
        out = np.full((height, width), np.nan, dtype="float32")

        # Центр окна — ячейка, в которой лежит точка: QGIS raster_value
        # берёт именно её.  Округление к ближайшему узлу сетки давало
        # соседнюю ячейку, и высота в точке расходилась с ele_calc_dem
        # на крутых склонах.
        column = int(math.floor((lon - self.transform[0]) / self.step_x))
        row = int(math.floor((self.transform[3] - lat) / self.step_y))
        x0 = column - half_x
        y0 = row - half_y
        x1 = x0 + width
        y1 = y0 + height
        sx0, sy0 = max(0, x0), max(0, y0)
        sx1 = min(self.width, x1)
        sy1 = min(self.height, y1)
        if sx1 <= sx0 or sy1 <= sy0:
            return out

        if self._array is not None:
            piece = self._array[sy0:sy1, sx0:sx1]
        else:
            with self._lock:
                piece = self.band.ReadAsArray(
                    sx0, sy0, sx1 - sx0, sy1 - sy0
                ).astype("float32")
            if self.nodata is not None:
                piece[piece == self.nodata] = np.nan
        # Строки растра идут с севера на юг, а в окне — с юга на север.
        piece = piece[::-1]
        out_x = sx0 - x0
        out_y = (height - 1) - (sy1 - 1 - y0)
        out[out_y:out_y + piece.shape[0], out_x:out_x + piece.shape[1]] = piece
        return out

    def _resampled_window(self, lon, lat, half_x, half_y):
        """Чтение с приведением к сетке 1″ (3DEP, ручной рельеф)."""
        width = 2 * half_x + 1
        height = 2 * half_y + 1
        pixel = peak_placement.PIXEL_DEGREES
        # Привязываем сетку 1″ к сетке растра проекта: инструмент так же
        # округляет окно к узлам сетки, а не к точке пика.
        lon_min = self.transform[0] + round(
            (lon - half_x * pixel - self.transform[0]) / pixel
        ) * pixel
        lat_max = self.transform[3] - round(
            (self.transform[3] - (lat + half_y * pixel)) / pixel
        ) * pixel
        lat_min = lat_max - (height - 1) * pixel
        longitudes = lon_min + np.arange(width) * pixel
        latitudes = lat_min + np.arange(height) * pixel
        columns = (longitudes - self.transform[0]) / self.transform[1] - 0.5
        rows = (latitudes - self.transform[3]) / self.transform[5] - 0.5

        c0 = max(0, int(math.floor(columns.min())) - 1)
        c1 = min(self.width, int(math.ceil(columns.max())) + 2)
        r0 = max(0, int(math.floor(rows.min())) - 1)
        r1 = min(self.height, int(math.ceil(rows.max())) + 2)
        if c1 <= c0 or r1 <= r0:
            return np.full((height, width), np.nan, dtype="float32")

        with self._lock:
            piece = self.band.ReadAsArray(
                c0, r0, c1 - c0, r1 - r0
            ).astype("float32")
        if self.nodata is not None:
            piece[piece == self.nodata] = np.nan
        piece = piece[::-1]
        sample_rows = (r1 - 1) - rows
        sample_columns = columns - c0
        row_grid, column_grid = np.meshgrid(
            sample_rows, sample_columns, indexing="ij"
        )
        return peak_placement.sample(piece, row_grid, column_grid)


class SrtmTiles:
    """Тайлы SRTM из кэша плагина: та же сетка, что у инструмента."""

    def __init__(self, cache_dir):
        self.cache_dir = Path(cache_dir).expanduser()
        self._tiles = {}
        self._order = []
        # Кэш тайлов общий на потоки: загрузка и вытеснение под замком.
        self._lock = threading.Lock()

    def path(self, name):
        return self.cache_dir / name[:3] / f"{name}.hgt"

    def load(self, name):
        with self._lock:
            cached = self._tiles.get(name)
        if cached is not None:
            return cached
        path = self.path(name)
        if not path.exists():
            return None
        array = np.fromfile(str(path), dtype=">i2")
        if array.size != TILE_PIXELS * TILE_PIXELS:
            return None
        array = array.reshape(TILE_PIXELS, TILE_PIXELS).astype("float32")
        array[array <= -1000] = np.nan
        with self._lock:
            if name not in self._tiles:
                self._tiles[name] = array
                self._order.append(name)
                while len(self._order) > 6:
                    self._tiles.pop(self._order.pop(0), None)
        return array

    def _tile_window(self, name, lon_min, lon_max, lat_min, lat_max):
        array = self.load(name)
        if array is None:
            return None
        lat0 = int(name[1:3])
        if name[0] == "S":
            lat0 = -lat0
        lon0 = int(name[4:7])
        if name[3] == "W":
            lon0 = -lon0
        pixel = peak_placement.PIXEL_DEGREES
        col_min = int(round((lon_min - lon0) / pixel))
        col_max = int(round((lon_max - lon0) / pixel))
        row_min = int(round((lat0 + 1 - lat_max) / pixel))
        row_max = int(round((lat0 + 1 - lat_min) / pixel))
        col_min = max(0, min(TILE_PIXELS - 1, col_min))
        col_max = max(0, min(TILE_PIXELS - 1, col_max))
        row_min = max(0, min(TILE_PIXELS - 1, row_min))
        row_max = max(0, min(TILE_PIXELS - 1, row_max))
        if col_max < col_min or row_max < row_min:
            return None
        return array[row_min:row_max + 1, col_min:col_max + 1]

    def window(self, lon, lat, half_px_x, half_px_y):
        """Окно SRTM в сетке тайлов (строка 0 — южный край)."""
        pixel = peak_placement.PIXEL_DEGREES
        lon_min = lon - half_px_x * pixel
        lon_max = lon + half_px_x * pixel
        lat_min = lat - half_px_y * pixel
        lat_max = lat + half_px_y * pixel
        rows = 2 * half_px_y + 1
        columns = 2 * half_px_x + 1
        out = np.full((rows, columns), np.nan, dtype="float32")
        lat_from = math.floor(lat_min)
        lat_to = math.floor(lat_max)
        lon_from = math.floor(lon_min)
        lon_to = math.floor(lon_max)
        for lat_index in range(lat_from, lat_to + 1):
            for lon_index in range(lon_from, lon_to + 1):
                name = tile_name(lat_index, lon_index)
                overlap_lon_min = max(lon_min, lon_index)
                overlap_lon_max = min(lon_max, lon_index + 1)
                overlap_lat_min = max(lat_min, lat_index)
                overlap_lat_max = min(lat_max, lat_index + 1)
                if (overlap_lon_max < overlap_lon_min
                        or overlap_lat_max < overlap_lat_min):
                    continue
                piece = self._tile_window(
                    name, overlap_lon_min, overlap_lon_max,
                    overlap_lat_min, overlap_lat_max,
                )
                if piece is None:
                    continue
                col_offset = int(round(
                    (overlap_lon_min - lon_min) / pixel
                ))
                row_offset = int(round(
                    (overlap_lat_min - lat_min) / pixel
                ))
                out[
                    row_offset:row_offset + piece.shape[0],
                    col_offset:col_offset + piece.shape[1],
                ] = piece[::-1]
        return out


class SrtmDem:
    """SRTM из кэша с запасным чтением из растра проекта."""

    def __init__(self, cache_dir, fallback):
        self.tiles = SrtmTiles(cache_dir)
        self.fallback = fallback

    def prepare_shared(self):
        """Готовность к параллельным окнам.

        Тайлы SRTM после чтения только читаются, кэш тайлов защищён
        замком, запасной растр — своим.  Поэтому окна можно считать в
        нескольких потоках: в отличие от режима PBF, проверка пиков на
        SRTM больше не идёт в один поток.  Запасной растр в память не
        читается: он нужен редко, а массив стоит десятки мегабайт.
        """
        return True

    def covers(self, bbox, margin=0.01):
        return self.fallback.covers(bbox, margin)

    def close(self):
        self.fallback.close()

    def window(self, lon, lat, half_x, half_y):
        window = self.tiles.window(lon, lat, half_x, half_y)
        if window is None or np.isnan(window).all():
            return self.fallback.window(lon, lat, half_x, half_y)
        if np.isnan(window).any():
            # Тайл есть, но часть окна в нём отсутствует: значения из
            # соседей давали бы пику искусственную поверхность, и он
            # мог быть ошибочно удалён или «исправлен».  В таком случае
            # берётся запасной растр проекта.
            fallback = self.fallback.window(lon, lat, half_x, half_y)
            if fallback is not None and not np.isnan(fallback).all():
                return fallback
        return window


def _as_float(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _field_map(layer):
    definition = layer.GetLayerDefn()
    return {
        definition.GetFieldDefn(index).GetName().lower(): index
        for index in range(definition.GetFieldCount())
    }


def _read_peak(feature, fields):
    geometry = feature.GetGeometryRef()
    if geometry is None:
        return None
    lon = geometry.GetX()
    lat = geometry.GetY()
    if lon is None or lat is None:
        return None

    named = False
    for name, index in fields.items():
        key = name.lower()
        if key in peak_placement.NAME_TAGS or key.startswith("name:"):
            if feature.GetField(index) not in (None, ""):
                named = True
                break

    ele = None
    has_ele = False
    ele_index = fields.get("ele")
    raw = feature.GetField(ele_index) if ele_index is not None else None
    if raw not in (None, ""):
        ele = _as_float(raw)
        has_ele = ele is not None
    else:
        height_index = fields.get("height")
        if height_index is not None:
            ele = _as_float(feature.GetField(height_index))

    osm_id = ""
    id_index = fields.get("@id")
    if id_index is not None:
        osm_id = str(feature.GetField(id_index) or "")
    if not osm_id:
        osm_id = f"fid/{feature.GetFID()}"
    return PeakFeature(
        fid=feature.GetFID(), osm_id=osm_id, lon=lon, lat=lat,
        ele=ele, has_ele=has_ele, named=named,
    )


def _sample_dem_values(dem, peaks, cancel, fraction):
    values = {}
    total = len(peaks)
    for index, peak in enumerate(peaks, 1):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Peak check cancelled")
        window = dem.window(peak.lon, peak.lat, 1, 1)
        if window is None or np.isnan(window).all():
            values[peak.osm_id] = float("nan")
        else:
            window = peak_placement.fill_nan(window)
            # Окно 3×3 центрировано на точке: её высота — центральная
            # ячейка.  Среднее блока [0:2, 0:2] брало юго-западные
            # соседние ячейки и занижало высоту.
            values[peak.osm_id] = float(window[1, 1])
        if fraction is not None and (index % 100 == 0 or index == total):
            fraction(0.3 * index / total)
    return values


def _neighbour_stats(peaks, dem_values):
    results = [
        (peak, SimpleNamespace(dem=dem_values[peak.osm_id]), "", [], None)
        for peak in peaks
    ]
    return peak_placement.neighbour_stats(results)


def _needs_ele_update(peak, metrics, thresholds):
    if not peak.has_ele or peak.ele in (None, 0):
        return False
    if math.isnan(metrics.dem):
        return False
    difference = abs(metrics.dem - peak.ele) / abs(peak.ele) * 100.0
    return difference > thresholds["ele_diff"]


def _peak_verdict(peak, metrics, neighbour, thresholds,
                  removal_thresholds):
    """Вердикт по готовым метрикам: удалить, поправить ele или оставить."""
    verdict, _flags, _ = peak_placement.classify(
        peak, metrics, removal_thresholds, neighbour,
    )
    if verdict == "error":
        return "removed", None
    if _needs_ele_update(peak, metrics, thresholds):
        return "updated", float(metrics.dem)
    return None, None


def _run_peak_job(job):
    """Проверяет часть пиков в отдельном процессе.

    Классификация идёт тем же кодом, что и в потоках, поэтому родителю
    достаточно вернуть fid удаляемых пиков и новые высоты: сами метрики
    ему не нужны.
    """
    source = job.get("source")
    dem = ProjectDem(job["dem_path"])
    if source == "srtm" and job.get("cache_dir"):
        dem = SrtmDem(Path(job["cache_dir"]), dem)
    try:
        dem.prepare_shared()
        thresholds = job["thresholds"]
        removal_thresholds = job["removal_thresholds"]
        neighbours = job.get("neighbours") or {}
        radii = [int(radius) for radius in job["radii"]]
        removed = []
        updates = []
        for data in job["peaks"]:
            peak = PeakFeature(**data)
            neighbour = neighbours.get(peak.osm_id)
            if neighbour is not None:
                neighbour = tuple(neighbour)
            metrics = peak_placement.measure(peak, dem, radii, thresholds)
            verdict, value = _peak_verdict(
                peak, metrics, neighbour, thresholds, removal_thresholds,
            )
            if verdict == "removed":
                removed.append(peak.fid)
            elif verdict == "updated":
                updates.append([peak.fid, value])
        return {
            "index": job["index"],
            "removed": removed,
            "updates": updates,
        }
    finally:
        dem.close()


def _check_peaks_processes(work, neighbours, config, dem_path, radii,
                           thresholds, removal_thresholds, report, cancel,
                           fraction=None):
    """Считает метрики пиков отдельными процессами.

    Возвращает ``fid`` -> ``("removed", None)``/``("updated", высота)``
    или ``None``, если отдельный Python недоступен.  Процессы не делят
    GIL с изолиниями и значками, поэтому проверка не растягивает
    остальные стадии.
    """
    from . import terrain

    if len(work) < PEAK_PROCESS_MIN:
        return None
    python, env = terrain._worker_python()
    if python is None:
        return None
    from .memory import PEAK_WORKER_BYTES, worker_cap

    workers = min(
        PEAK_PROCESS_WORKERS,
        cpu_workers(limit=PEAK_PROCESS_WORKERS),
        max(1, math.ceil(len(work) / PEAK_PROCESS_CHUNK)),
        worker_cap(PEAK_WORKER_BYTES, cpu_limit=PEAK_PROCESS_WORKERS),
    )
    if workers < 2:
        return None
    source = config.resolved_terrain_source()
    cache_dir = getattr(config, "terrain_cache_dir", None)
    jobs = []
    for index in range(workers):
        chunk = work[index::workers]
        job = {
            "mode": "peaks",
            "index": index,
            "dem_path": str(dem_path),
            "source": source,
            "cache_dir": (
                str(cache_dir)
                if source == "srtm" and cache_dir is not None else None
            ),
            "radii": radii,
            "thresholds": thresholds,
            "removal_thresholds": removal_thresholds,
            "peaks": [asdict(peak) for peak in chunk],
            "neighbours": {
                peak.osm_id: neighbours.get(peak.osm_id) for peak in chunk
            },
            "temp_dir": str(config.temp_dir),
        }
        job_path = Path(config.temp_dir) / f"peak_job_{index}.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        jobs.append((job, job_path))
    try:
        results = terrain._run_workers(
            jobs, python, env, workers, report, cancel,
            log_prefix="peak_worker", progress_template=None,
            on_done=(
                None if fraction is None
                else lambda done, total: fraction(
                    0.3 + 0.5 * done / total
                )
            ),
        )
    finally:
        for _job, job_path in jobs:
            job_path.unlink(missing_ok=True)
    verdicts = {}
    for result in results:
        for fid in result.get("removed") or ():
            verdicts[int(fid)] = ("removed", None)
        for fid, value in result.get("updates") or ():
            verdicts[int(fid)] = ("updated", float(value))
    return verdicts


def _apply_changes(layer, fields, removed, updates):
    from osgeo import ogr

    for peak in removed:
        layer.DeleteFeature(peak.fid)

    ele_index = fields.get("ele")
    if updates and ele_index is not None:
        definition = layer.GetLayerDefn()
        field_type = definition.GetFieldDefn(ele_index).GetType()
        numeric = (ogr.OFTInteger, ogr.OFTReal)
        integer64 = getattr(ogr, "OFTInteger64", None)
        if integer64 is not None:
            numeric = numeric + (integer64,)
        for peak, value in updates:
            feature = layer.GetFeature(peak.fid)
            if feature is None:
                continue
            rounded = int(round(value))
            if field_type in numeric:
                feature.SetField(ele_index, rounded)
            else:
                feature.SetField(ele_index, str(rounded))
            layer.SetFeature(feature)
    layer.SyncToDisk()


def _peak_dem_key(dem_path, dem_key):
    if dem_key:
        return str(dem_key)
    try:
        stat = Path(dem_path).stat()
    except OSError:
        return "missing"
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def _peak_cache_key(config, bbox, layer_path, dem_key):
    digest = hashlib.sha1()
    parts = (
        PEAK_FILTER_VERSION,
        bbox.as_key() if hasattr(bbox, "as_key") else str(bbox),
        config.resolved_terrain_source(),
        dem_key,
        terrain_cache.layer_digest(layer_path),
    )
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _peak_cache_path(config, key):
    root = getattr(config, "terrain_result_cache_dir", None)
    if root is None:
        return None
    return Path(root) / "peak" / f"{key}.json"


def _prune_peak_cache(directory):
    try:
        entries = [item for item in directory.iterdir() if item.is_file()]
    except OSError:
        return

    def mtime(item):
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    entries.sort(key=mtime, reverse=True)
    for item in entries[PEAK_CACHE_KEEP:]:
        item.unlink(missing_ok=True)


def _write_peak_cache(path, checked, removed, updates, no_data):
    """Сохраняет вердикты: при том же рельефе и пиках проверка не нужна."""
    path = Path(path)
    data = {
        "checked": int(checked),
        "removed": [peak.osm_id for peak in removed],
        "ele": {
            peak.osm_id: int(round(value))
            for peak, value in updates
        },
        "no_data": int(no_data),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".part")
        temporary.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        temporary.replace(path)
    except OSError:
        return
    _prune_peak_cache(path.parent)


def _read_peak_cache(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _apply_cached(layer_path, data):
    """Применяет к слою пиков готовые вердикты из кэша."""
    from osgeo import ogr

    ogr.UseExceptions()
    dataset = ogr.Open(str(layer_path), 1)
    if dataset is None:
        return None
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return None
        fields = _field_map(layer)
        removed = set(data.get("removed") or ())
        updates = data.get("ele") or {}
        ele_index = fields.get("ele")
        definition = layer.GetLayerDefn()
        field_type = (
            definition.GetFieldDefn(ele_index).GetType()
            if ele_index is not None else None
        )
        numeric = (ogr.OFTInteger, ogr.OFTReal)
        integer64 = getattr(ogr, "OFTInteger64", None)
        if integer64 is not None:
            numeric = numeric + (integer64,)
        removed_count = 0
        updated_count = 0
        remove_fids = []
        update_fids = []
        for feature in layer:
            peak = _read_peak(feature, fields)
            if peak is None:
                continue
            if peak.osm_id in removed:
                remove_fids.append(peak.fid)
            elif peak.osm_id in updates and ele_index is not None:
                update_fids.append((
                    peak.fid, int(round(float(updates[peak.osm_id]))),
                ))
        for fid in remove_fids:
            layer.DeleteFeature(fid)
            removed_count += 1
        for fid, value in update_fids:
            feature = layer.GetFeature(fid)
            if feature is None:
                continue
            if field_type in numeric:
                feature.SetField(ele_index, value)
            else:
                feature.SetField(ele_index, str(value))
            layer.SetFeature(feature)
            updated_count += 1
        layer.SyncToDisk()
        return {
            "checked": int(data.get("checked") or 0),
            "removed": removed_count,
            "ele_fixed": updated_count,
            "no_data": int(data.get("no_data") or 0),
        }
    finally:
        dataset = None


def _filter_layer(layer_path, dem, config, report, cancel, fraction,
                  cache_path=None, dem_path=None):
    from osgeo import ogr

    ogr.UseExceptions()
    dataset = ogr.Open(str(layer_path), 1)
    if dataset is None:
        report(i18n.tr("Пики: не удалось открыть слой, проверка пропущена"))
        return None
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            report(i18n.tr("Пики: слой не найден"))
            return None
        fields = _field_map(layer)
        peaks = []
        for feature in layer:
            peak = _read_peak(feature, fields)
            if peak is not None:
                peaks.append(peak)
        if not peaks:
            report(i18n.tr("Пики: нет объектов"))
            return None

        # Общий доступ только на чтение: окна рельефа можно считать в
        # нескольких потоках и для растра проекта, и для SRTM.
        prepare = getattr(dem, "prepare_shared", None)
        shared = bool(prepare and prepare())
        dem_values = _sample_dem_values(dem, peaks, cancel, fraction)
        neighbours = _neighbour_stats(peaks, dem_values)
        thresholds = peak_placement.thresholds_for_source(
            config.resolved_terrain_source()
        )
        radii = sorted({
            thresholds["radius"], thresholds["deep_radius"], 1500,
        })
        # Расхождение ele — повод поправить высоту, а не удалить пик.
        # Остальные конъюнкции по-прежнему удаляют ложные пики.
        removal_thresholds = dict(thresholds)
        removal_thresholds["ele_diff"] = float("inf")

        # Безымянные пики нужны и с ele: у них проверяется и при
        # необходимости исправляется высота, но положение не трогается
        # (classify возвращает skipped).
        work = [
            peak for peak in peaks
            if not peak.named and not math.isnan(dem_values[peak.osm_id])
        ]
        checked = len(work)
        no_data = sum(
            1 for peak in peaks
            if not peak.named and math.isnan(dem_values[peak.osm_id])
        )
        total = len(work)
        metrics_by_id = {}
        process_verdicts = None
        if total >= PEAK_PROCESS_MIN:
            try:
                process_verdicts = _check_peaks_processes(
                    work, neighbours, config, dem_path, radii, thresholds,
                    removal_thresholds, report, cancel, fraction,
                )
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - есть запасной путь
                report(i18n.trf(
                    "Пики: процессы не удались ({}); проверка в потоках",
                    exc,
                ))
                process_verdicts = None
        if process_verdicts is None:
            def measure_peak(peak):
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Peak check cancelled")
                return peak_placement.measure(peak, dem, radii, thresholds)

            # Метрики пиков независимы.  Растр в памяти только читается,
            # поэтому окна можно считать в нескольких потоках; на общем
            # растре это даёт заметный выигрыш без изменения результата.
            workers = max(1, min(cpu_workers(limit=4), total)) if total else 1
            if shared and workers > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = {
                        pool.submit(measure_peak, peak): peak
                        for peak in work
                    }
                    done = 0
                    for future in as_completed(futures):
                        peak = futures[future]
                        metrics_by_id[peak.osm_id] = future.result()
                        done += 1
                        if fraction is not None and (
                                done % 25 == 0 or done == total):
                            fraction(0.3 + 0.5 * done / total)
            else:
                for index, peak in enumerate(work, 1):
                    metrics_by_id[peak.osm_id] = measure_peak(peak)
                    if fraction is not None and (
                            index % 25 == 0 or index == total):
                        fraction(0.3 + 0.5 * index / total)

        removed = []
        updates = []
        for index, peak in enumerate(work, 1):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Peak check cancelled")
            if process_verdicts is not None:
                verdict, value = process_verdicts.get(
                    peak.fid, (None, None),
                )
            else:
                metrics = metrics_by_id[peak.osm_id]
                verdict, value = _peak_verdict(
                    peak, metrics, neighbours.get(peak.osm_id),
                    thresholds, removal_thresholds,
                )
            if verdict == "removed":
                removed.append(peak)
            elif verdict == "updated":
                updates.append((peak, value))
            if fraction is not None and (index % 25 == 0 or index == total):
                fraction(0.8 + 0.2 * index / total)

        _apply_changes(layer, fields, removed, updates)
        if cache_path is not None:
            _write_peak_cache(cache_path, checked, removed, updates, no_data)
        report(i18n.trf(
            "Пики: проверено {}, удалено {}, исправлено ele {}",
            checked, len(removed), len(updates),
        ))
        if no_data:
            report(i18n.trf("Пики: без рельефа {}", no_data))
        return {
            "checked": checked,
            "removed": len(removed),
            "ele_fixed": len(updates),
            "no_data": no_data,
        }
    finally:
        dataset = None


def filter_peak_layer(config, bbox, progress=None, cancel=None, fraction=None,
                      dem_key=None):
    """Проверяет слой пиков по рельефу проекта.

    Возвращает словарь со статистикой или None, если проверка не
    выполнялась (нет слоя, нет рельефа или рельеф не покрывает охват).
    Готовые вердикты переиспользуются, пока не изменились рельеф, слой
    пиков или версия правила.
    """
    report = progress or (lambda message: None)
    layer_path = config.vector_dir / "peak.sqlite"
    if not layer_path.exists():
        return None
    dem_path = config.raster_dir / "merged_dem.tif"
    if not dem_path.exists():
        report(i18n.tr("Пики: рельеф не подготовлен, проверка пропущена"))
        return None
    resolved_key = _peak_dem_key(dem_path, dem_key)
    cache_path = _peak_cache_path(
        config, _peak_cache_key(config, bbox, layer_path, resolved_key)
    )
    if cache_path is not None:
        cached = _read_peak_cache(cache_path)
        if cached is not None:
            stats = _apply_cached(layer_path, cached)
            if stats is not None:
                report(i18n.trf(
                    "Пики: проверено {}, удалено {}, исправлено ele {}",
                    stats["checked"], stats["removed"], stats["ele_fixed"],
                ))
                if stats["no_data"]:
                    report(i18n.trf("Пики: без рельефа {}", stats["no_data"]))
                return stats
    dem = ProjectDem(dem_path)
    source = config.resolved_terrain_source()
    cache_dir = getattr(config, "terrain_cache_dir", None)
    if source == "srtm" and cache_dir:
        dem = SrtmDem(cache_dir, dem)
    try:
        if not dem.covers(bbox):
            report(i18n.tr("Пики: рельеф не покрывает охват, проверка пропущена"))
            return None
        return _filter_layer(
            layer_path, dem, config, report, cancel, fraction,
            cache_path=cache_path, dem_path=dem_path,
        )
    finally:
        dem.close()
