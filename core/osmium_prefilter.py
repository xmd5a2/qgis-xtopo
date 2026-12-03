"""Предварительная вырезка области из выгрузок OSM через osmium.

Чтение большой выгрузки целиком драйвером GDAL занимает минуты, хотя
нужна только небольшая область.  osmium вырезает её за секунды, и дальше
GDAL работает с маленьким файлом.

Вырезка идёт с запасом вокруг области: так в результат попадают линии и
полингоны, пересекающие границу, — иначе часть объектов теряется.

Отдельно выбираются объекты, охватывающие всю область целиком (горные
массивы и хребты): их геометрия лежит далеко за пределами области, и
обычная вырезка их не затрагивает, а на карте они нужны.

Вырезанные области нескольких карт склеиваются: отношение, чьи члены
лежат в двух странах (например, песчаная пустыня Grand Erg Oriental на
границе Алжира и Туниса), в каждой выгрузке обрезано, и драйвер GDAL
такое отношение теряет («Relation ... has missing ways»).
"""

import hashlib
import os
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import disk_space, osmium_tool
from .cpu import cpu_workers
from .memory import (
    GIB, RESERVE_BYTES, TERRAIN_RESERVE_BYTES, MemoryLimiter,
    memory_budget, memory_state, osmium_extract_bytes,
    osmium_extract_fits, osmium_extract_peak_bytes, osmium_filter_bytes,
)

# Запас вокруг области вырезки (в градусах и доля от размера области).
# Запас нужен для линий и полигонов, пересекающих границу: osmium оставляет
# только объекты, у которых есть вершина внутри области, а такие объекты
# приходят из выгрузки целиком.  Запас в 0.3° (~30 км) почти ничего не
# стоит — время вырезки определяется чтением выгрузки, а не площадью.
MARGIN_DEGREES = 0.3
MARGIN_RATIO = 0.15

# Объекты, охватывающие область целиком: их вершины лежат за пределами
# вырезки, поэтому для них делается отдельный проход по всей карте.
COVERING_EXPRESSIONS = (
    "w/region:type=mountain_area",
    "r/region:type=mountain_area",
    "w/natural=massif",
    "r/natural=massif",
    "w/natural=mountain_range",
    "r/natural=mountain_range",
)

PBF_SUFFIXES = (".pbf", ".osm.pbf")

# Версия кэша вырезок: меняйте, если изменился способ вырезки.
CACHE_VERSION = 1


def padded_bbox(bbox):
    """Область вырезки с запасом вокруг заданной области."""
    width = bbox.lon_max - bbox.lon_min
    height = bbox.lat_max - bbox.lat_min
    margin = max(MARGIN_DEGREES, MARGIN_RATIO * max(width, height))
    return (
        bbox.lon_min - margin,
        bbox.lat_min - margin,
        bbox.lon_max + margin,
        bbox.lat_max + margin,
    )


def _bbox_argument(bbox):
    lon_min, lat_min, lon_max, lat_max = padded_bbox(bbox)
    return f"{lon_min:.6f},{lat_min:.6f},{lon_max:.6f},{lat_max:.6f}"


def _is_pbf(path):
    name = Path(path).name.lower()
    return name.endswith(PBF_SUFFIXES)


def _temporary_dir(config):
    directory = Path(config.temp_dir) / "osmium"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _merge_files(executable, paths, destination, cancel=None, progress=None):
    """Склеивает файлы osmium в один, оставляя по одной версии объекта.

    ``osmium merge`` сохраняет все версии объекта из пересекающихся
    выгрузок: это поведение history-файла.  Драйвер GDAL OSM читает
    обычный файл и обрывается на повторяющихся id.  ``apply-changes``
    применяет выгрузки как изменения и оставляет последнюю версию
    каждого объекта, но вместе с ней теряет членов отношения из другой
    выгрузки: отношение, разрезанное границей стран, остаётся неполным.
    Поэтому поверх результата применяется отдельный файл с отношениями,
    у которых списки членов объединены.
    """
    if progress:
        progress("Склейка вырезанных областей…")
    directory = Path(destination).parent
    base = directory / f"{Path(destination).name}.dedup.pbf"
    base.unlink(missing_ok=True)
    try:
        osmium_tool.run(
            executable,
            [
                "apply-changes", "--overwrite", "-f", "osm.pbf",
                "-o", str(base), *[str(item) for item in paths],
            ],
            cancel=cancel,
        )
        try:
            relations = _merged_relations_file(
                executable, paths, directory, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception:
            # Не удалось собрать отношения: остаётся обычная склейка,
            # данные без неё не теряются.
            relations = None
        if relations is None:
            os.replace(base, destination)
        else:
            try:
                osmium_tool.run(
                    executable,
                    [
                        "apply-changes", "--overwrite", "-f", "osm.pbf",
                        "-o", str(destination), str(base), str(relations),
                    ],
                    cancel=cancel,
                )
            except InterruptedError:
                raise
            except Exception:
                os.replace(base, destination)
            finally:
                relations.unlink(missing_ok=True)
    finally:
        base.unlink(missing_ok=True)


def _relation_members(line):
    """Члены отношения из строки OPL: ``w1@outer`` и т. п."""
    members = []
    for token in line.split(" "):
        if token.startswith("M"):
            members.extend(
                item for item in token[1:].split(",") if item
            )
    return members


def _without_members(line):
    """Строка OPL без списка членов отношения."""
    return " ".join(
        token for token in line.split(" ") if not token.startswith("M")
    )


def _merge_relation_lines(lines):
    """Объединяет строки OPL отношения из нескольких выгрузок.

    За основу берётся версия с наибольшим числом членов: в ней сохранён
    порядок обхода контура.  Недостающие члены из других выгрузок
    дописываются в конец, поэтому отношение, разрезанное границей, снова
    становится полным.
    """
    grouped = {}
    order = []
    for raw in lines:
        line = raw.strip()
        if not line.startswith("r"):
            continue
        match = re.match(r"r(\d+)", line)
        if not match:
            continue
        key = int(match.group(1))
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(line)
    merged = []
    for key in order:
        variants = grouped[key]
        base = max(variants, key=lambda item: len(_relation_members(item)))
        members = list(_relation_members(base))
        seen = set(members)
        for variant in variants:
            for member in _relation_members(variant):
                if member not in seen:
                    seen.add(member)
                    members.append(member)
        head = _without_members(base)
        merged.append(f"{head} M{','.join(members)}" if members else head)
    return merged


def _merged_relations_file(executable, paths, directory, cancel=None):
    """Файл PBF только с отношениями, у которых объединены члены."""
    lines = []
    for position, path in enumerate(paths, 1):
        output = directory / f"relations_{os.getpid()}_{position}.opl"
        output.unlink(missing_ok=True)
        try:
            osmium_tool.run(
                executable,
                [
                    "cat", "-t", "relation", "-f", "opl",
                    "-o", str(output), "--overwrite", str(path),
                ],
                cancel=cancel,
            )
            if output.exists():
                lines.extend(
                    output.read_text(encoding="utf-8").splitlines()
                )
        finally:
            output.unlink(missing_ok=True)
    merged = _merge_relation_lines(lines)
    if not merged:
        return None
    opl = directory / f"merged_relations_{os.getpid()}.opl"
    pbf = directory / f"merged_relations_{os.getpid()}.osm.pbf"
    opl.write_text("\n".join(merged) + "\n", encoding="utf-8")
    pbf.unlink(missing_ok=True)
    try:
        osmium_tool.run(
            executable,
            [
                "cat", "-F", "opl", "-t", "relation", "-f", "osm.pbf",
                "-o", str(pbf), "--overwrite", str(opl),
            ],
            cancel=cancel,
        )
    finally:
        opl.unlink(missing_ok=True)
    return pbf if pbf.exists() else None


def _cache_key(source, bbox, executable):
    """Ключ вырезки: исходник, область и версия osmium."""
    try:
        stat = Path(source).stat()
    except OSError:
        return None
    try:
        tool = Path(executable).stat()
        tool_key = f"{tool.st_size}:{tool.st_mtime_ns}"
    except OSError:
        tool_key = ""
    payload = "|".join((
        str(CACHE_VERSION), str(Path(source).resolve()), str(stat.st_size),
        str(stat.st_mtime_ns), _bbox_argument(bbox), tool_key,
    ))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]


def _cache_paths(source, bbox, executable, cache_dir):
    key = _cache_key(source, bbox, executable)
    if key is None or cache_dir is None:
        return None
    return (
        cache_dir / f"{key}_extract.osm.pbf",
        cache_dir / f"{key}_covering.osm.pbf",
    )


def _store_cache(path, cache_path):
    """Кладёт готовый файл в кэш атомарно."""
    if cache_path is None:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.part")
    try:
        shutil.copy2(path, temporary)
        os.replace(temporary, cache_path)
    finally:
        temporary.unlink(missing_ok=True)


def covering_sources(paths, bbox, config, progress=None, cancel=None):
    """Ищет горные массивы без вырезки области.

    Небольшой локальный вырез или SliceOSM читается целиком быстрее, чем
    ``osmium extract``: файл уже обрезан по нужной области.  Но покрытие
    ``region:type=mountain_area``/``natural=massif`` драйвер теряет, если
    геометрия лежит за пределами области, поэтому отдельный проход
    ``tags-filter`` остаётся.

    Возвращает ``(пути покрытия, временные файлы)``.  При ошибке —
    пустые списки: чтение источника от этого не зависит.
    """
    original = [str(item) for item in paths]
    if not original:
        return [], []
    executable = osmium_tool.find_osmium(config.temp_dir)
    if not executable:
        return [], []
    directory = _temporary_dir(config)
    cache_dir = Path(config.osmium_cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    temporary = []
    covering = []
    try:
        for position, source in enumerate(original, 1):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("PBF processing cancelled")
            if not _is_pbf(source):
                continue
            stem = Path(source).stem.replace(".", "_")
            covering_path = (
                directory / f"{stem}_{position}_covering.osm.pbf"
            )
            cached = _cache_paths(source, bbox, executable, cache_dir)
            if (
                cached is not None
                and cached[1].exists()
                and cached[1].stat().st_size
            ):
                shutil.copy2(cached[1], covering_path)
            else:
                if progress:
                    progress(
                        f"osmium: поиск горных массивов в "
                        f"{Path(source).name} "
                        f"({position}/{len(original)})…"
                    )
                osmium_tool.run(
                    executable,
                    [
                        "tags-filter",
                        source,
                        *COVERING_EXPRESSIONS,
                        "-o", str(covering_path),
                        "--overwrite",
                    ],
                    cancel=cancel,
                )
                try:
                    _store_cache(
                        covering_path, cached[1] if cached else None
                    )
                except OSError:
                    pass  # кэш не обязателен: покрытие уже готово
            temporary.append(covering_path)
            covering.append(str(covering_path))
    except InterruptedError:
        for path in temporary:
            Path(path).unlink(missing_ok=True)
        raise
    except Exception:  # noqa: BLE001 - источник прочитается и без покрытия
        for path in temporary:
            Path(path).unlink(missing_ok=True)
        return [], []
    return covering, [str(path) for path in temporary]


def prefilter_sources(paths, bbox, config, progress=None, cancel=None):
    """Готовит уменьшенные копии исходных выгрузок.

    Возвращает тройку (пути, временные файлы, файлы горных массивов).
    Если osmium недоступен или отработал с ошибкой, возвращаются исходные
    пути: обработка продолжается прежним способом, просто медленнее.

    Файлы горных массивов читаются без пространственного фильтра
    драйвера: их геометрия лежит за пределами вырезанной области, и
    фильтр отбросил бы их целиком.
    """
    original = [str(item) for item in paths]
    if not original:
        return original, [], []
    executable = osmium_tool.find_osmium(config.temp_dir)
    if not executable:
        return original, [], []
    # На машине с 4 ГБ умная стратегия не помещается и её убивает OOM.
    # Запасной путь (GDAL читает исходный PBF с грубым фильтром) всё
    # равно включился бы, поэтому не тратим время на обречённый запуск.
    # Рельеф строится одновременно с источником, его память тоже резервируем.
    reserve = RESERVE_BYTES
    if getattr(config, "generate_terrain", False):
        reserve += TERRAIN_RESERVE_BYTES
    _total, available = memory_state()
    for source in original:
        if osmium_extract_fits(source, reserve=reserve):
            continue
        if progress:
            needed = osmium_extract_peak_bytes(source) / GIB
            free = max(0, (available or 0) - reserve) / GIB
            progress(
                f"osmium: вырезка {Path(source).name} не помещается "
                f"в память (~{disk_space.format_decimal(needed)} ГБ, "
                f"свободно под неё {disk_space.format_decimal(free)} ГБ) "
                f"— читаю исходный PBF"
            )
        return original, [], []
    directory = _temporary_dir(config)
    cache_dir = Path(config.osmium_cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    temporary = []
    covering = []
    result = []
    extracted = []
    outputs = {}
    tasks = []
    try:
        for position, source in enumerate(original, 1):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("PBF processing cancelled")
            if not _is_pbf(source):
                result.append(source)
                continue
            stem = Path(source).stem.replace(".", "_")
            extracted_path = directory / f"{stem}_{position}_extract.osm.pbf"
            covering_path = directory / f"{stem}_{position}_covering.osm.pbf"
            temporary.extend((extracted_path, covering_path))
            outputs[position] = (extracted_path, covering_path)
            cached = _cache_paths(source, bbox, executable, cache_dir)
            if (
                cached is not None
                and all(
                    path.exists() and path.stat().st_size for path in cached
                )
            ):
                shutil.copy2(cached[0], extracted_path)
                shutil.copy2(cached[1], covering_path)
                continue
            tasks.append((position, source, extracted_path, covering_path,
                          cached))

        if tasks:
            # Вырезка области и поиск горных массивов читают исходную
            # карту независимо, а разные карты не зависят друг от друга.
            # Несколько процессов osmium на ядрах заметно быстрее
            # последовательного прохода, результат тот же.
            # Рельеф в это время уже строится в своём потоке, поэтому
            # оставляем ему запас памяти.
            budget = memory_budget(extra_reserve=2 * GIB)
            limiter = MemoryLimiter(budget)
            workers = max(1, min(cpu_workers(), len(tasks) * 2))
            if progress:
                progress(
                    f"osmium: карт {len(tasks)}, память под вырезку "
                    f"{disk_space.format_decimal(budget / GIB)} ГБ"
                )
            say_lock = threading.Lock()

            def say(message):
                if progress:
                    with say_lock:
                        progress(message)

            def extract(task):
                position, source, extracted_path, _covering_path, cached = task
                say(
                    f"osmium: вырезка области из {Path(source).name} "
                    f"({position}/{len(original)})…"
                )
                with limiter.reservation(osmium_extract_bytes(source)):
                    osmium_tool.run(
                        executable,
                        [
                            "extract",
                            "-b", _bbox_argument(bbox),
                            "--strategy=smart",
                            "-S", "types=any",
                            "-o", str(extracted_path),
                            "--overwrite",
                            source,
                        ],
                        cancel=cancel,
                    )
                try:
                    _store_cache(extracted_path, cached[0] if cached else None)
                except OSError:
                    pass  # кэш не обязателен: вырезка уже готова

            def find_covering(task):
                position, source, _extracted_path, covering_path, cached = task
                say(
                    f"osmium: поиск горных массивов в {Path(source).name} "
                    f"({position}/{len(original)})…"
                )
                with limiter.reservation(osmium_filter_bytes(source)):
                    osmium_tool.run(
                        executable,
                        [
                            "tags-filter",
                            source,
                            *COVERING_EXPRESSIONS,
                            "-o", str(covering_path),
                            "--overwrite",
                        ],
                        cancel=cancel,
                    )
                try:
                    _store_cache(covering_path, cached[1] if cached else None)
                except OSError:
                    pass  # кэш не обязателен: вырезка уже готова

            failures = []
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = []
                for task in tasks:
                    futures.append(pool.submit(extract, task))
                    futures.append(pool.submit(find_covering, task))
                for future in as_completed(futures):
                    try:
                        future.result()
                    except InterruptedError:
                        for pending in futures:
                            pending.cancel()
                        raise
                    except Exception as exc:  # noqa: BLE001 - откат ниже
                        failures.append(exc)
                        for pending in futures:
                            pending.cancel()
            if failures:
                raise failures[0]

        extracted = [
            str(outputs[position][0]) for position in sorted(outputs)
            if outputs[position][0].exists()
        ]
        covering = [
            str(outputs[position][1]) for position in sorted(outputs)
            if outputs[position][1].exists()
        ]
        # Области нескольких карт склеиваются: отношение, разорванное
        # границей стран, в одной выгрузке не собрать, и драйвер его теряет.
        if len(extracted) > 1:
            merged = directory / "extracts_merged.osm.pbf"
            _merge_files(
                executable, extracted, merged, cancel=cancel,
                progress=progress,
            )
            temporary.append(merged)
            extracted = [str(merged)]
        if len(covering) > 1:
            merged_covering = directory / "covering_merged.osm.pbf"
            _merge_files(
                executable, covering, merged_covering, cancel=cancel,
                progress=progress,
            )
            temporary.append(merged_covering)
            covering = [str(merged_covering)]
        result.extend(extracted)
        result.extend(covering)
    except InterruptedError:
        for path in temporary:
            Path(path).unlink(missing_ok=True)
        raise
    except Exception:
        for path in temporary:
            Path(path).unlink(missing_ok=True)
        return original, [], []
    return result, [str(path) for path in temporary], covering
