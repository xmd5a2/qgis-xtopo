#!/usr/bin/env python3
"""Один холодный прогон подготовки эталонного охвата.

Источник — локальный вырез PBF (по происхождению — карта Geofabrik).
Для совместимости поддержан и режим Geofabrik с заранее положенной
картой в кэш. Скачивание исключено: все данные лежат в каталоге из
reference.json, раннер только подкладывает их в кэш проекта. Кэши
плагина и профиль QGIS стираются, поэтому прогон холодный. Рельеф
берётся из локальных тайлов SRTM.

Запускать в отдельном transient scope, иначе пик памяти cgroup будет
содержать чужие процессы:

    systemd-run --user --scope -p MemoryAccounting=yes -- \
        unshare -Urn python3 tools/bench/prepare.py ...

Каждый прогон — отдельный процесс: QGIS не допускает второй
QgsApplication в одном процессе.
"""

import argparse
import importlib.util
import json
import os
import re
import resource
import shutil
import sys
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH_DIR))

import metrics  # noqa: E402


def load_package(root):
    """Import a tested source tree as the qgis_xtopo package."""
    spec = importlib.util.spec_from_file_location(
        "qgis_xtopo", root / "__init__.py",
        submodule_search_locations=[str(root)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["qgis_xtopo"] = module
    spec.loader.exec_module(module)
    return module


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True,
                        help="root of the tested qgis-xtopo tree")
    parser.add_argument("--work", required=True,
                        help="working directory; its projects and home "
                             "are wiped before the run")
    parser.add_argument("--out", required=True, help="result JSON path")
    parser.add_argument("--pc", default="PC2", help="machine label")
    parser.add_argument("--run", type=int, default=1, help="run number")
    parser.add_argument("--project-name", default="bench")
    parser.add_argument("--data-dir", default=None,
                        help="directory with the PBF extract and SRTM; "
                             "defaults to data_dir from reference.json")
    parser.add_argument("--reference", default=str(BENCH_DIR / "reference.json"))
    return parser.parse_args()


def parse_stages(log):
    stages = {}
    for _seconds, message in log:
        if "Хронометраж: по этапам" not in message:
            continue
        text = message.split("по этапам — ", 1)[-1]
        for part in text.split(", "):
            match = re.match(r"(.+?) — ([\d.]+) с", part)
            if match:
                stages[match.group(1)] = float(match.group(2))
    return stages


def parse_ops(log):
    for _seconds, message in log:
        match = re.search(
            r"сумма операций ([\d.]+) с при (\d+) потоках", message)
        if match:
            return float(match.group(1)), int(match.group(2))
    return None, None


def parse_pbf(log):
    objects = matches = None
    for _seconds, message in log:
        match = re.search(r"PBF: (\d+) объектов, (\d+) совпадений", message)
        if not match:
            match = re.search(
                r"PBF: (\d+) objects, (\d+) feature matches", message)
        if match:
            objects, matches = int(match.group(1)), int(match.group(2))
    return objects, matches


def read_version(root):
    try:
        for line in (root / "metadata.txt").read_text(
                encoding="utf-8").splitlines():
            if line.startswith("version="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def seed_geofabrik(config, reference, data_dir):
    """Положить PBF и индекс в кэш проекта, не скачивая их."""
    from qgis_xtopo.core import geofabrik

    cache = config.geofabrik_dir
    cache.mkdir(parents=True, exist_ok=True)
    index_source = data_dir / reference["index"]["file"]
    shutil.copy2(index_source, cache / "index-v1.json")
    meta = {
        "fetched_at": time.time(),
        "last_modified": "benchmark-pinned",
        "warning": "",
    }
    (cache / "index-meta.json").write_text(
        json.dumps(meta), encoding="utf-8")

    index = geofabrik.load_index(cache / "index-v1.json")
    wanted = reference["geofabrik"]["map"]
    item = next(
        (entry.map for entry in index.entries if entry.map.id == wanted), None)
    if item is None:
        raise SystemExit(f"карта {wanted!r} не найдена в индексе Geofabrik")
    destination = geofabrik.local_path(config, item)
    if not destination.exists():
        source = data_dir / reference["geofabrik"]["pbf"]
        try:
            os.link(source, destination)
        except OSError:
            os.symlink(source, destination)
    if not geofabrik.local_ready(config, item):
        raise SystemExit(f"PBF не читается: {destination}")
    return destination


def main():
    args = parse_args()
    root = Path(args.root).resolve()
    work = Path(args.work).resolve()
    out = Path(args.out).resolve()
    reference = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    data_dir = Path(
        args.data_dir
        or reference.get("data_dir")
        or os.environ.get("QGIS_XTOPO_BENCH_DATA",
                          "~/.cache/qgis-xtopo-bench/data")
    ).expanduser().resolve()
    home = work / "home"
    projects = work / "projects"

    # Cold start: no plugin caches and no QGIS settings from a previous run.
    shutil.rmtree(home, ignore_errors=True)
    shutil.rmtree(projects, ignore_errors=True)
    for directory in (
        home / ".config",
        home / ".cache",
        home / ".local" / "share",
        home / "qgis",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    projects.mkdir(parents=True, exist_ok=True)

    os.environ.update({
        "QT_QPA_PLATFORM": "offscreen",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "QGIS_CUSTOM_CONFIG_PATH": str(home / "qgis"),
    })

    load_package(root)

    from qgis.core import Qgis, QgsApplication

    started_init = time.monotonic()
    app = QgsApplication([], False)
    app.initQgis()
    init_seconds = time.monotonic() - started_init
    loadavg_before = metrics.loadavg()
    monitor = metrics.RSSMonitor().start()
    cgroup_peak, cgroup_baseline, cgroup_path = metrics.cgroup_memory()

    from qgis_xtopo.core.config import Config
    from qgis_xtopo.core.pipeline import run_project

    terrain = reference["terrain"]
    source = reference["source"]
    source_mode = source.get("type", "geofabrik")
    source_kwargs = {}
    if source_mode == "pbf":
        source_kwargs["pbf_path"] = str(data_dir / source["file"])
    elif source_mode == "geofabrik":
        source_kwargs["geofabrik_maps"] = [source["map"]]
    else:
        raise SystemExit(f"неизвестный тип источника: {source_mode}")
    config = Config(
        qgis_projects_dir=str(projects),
        project_name=args.project_name,
        bbox=",".join(str(value) for value in reference["bbox"]),
        source_mode=source_mode,
        **source_kwargs,
        parallel_workers=0,
        resolve_polygon_overlaps=True,
        generate_terrain=True,
        terrain_source="manual",
        terrain_src_dir=str(data_dir),
        download_terrain_tiles=False,
        get_terrain_tiles=False,
        generate_terrain_hillshade_slope=bool(
            terrain["hillshade_slope"]),
        generate_terrain_isolines=True,
        isolines_step=int(terrain["isolines_step"]),
        isolines_units=terrain["isolines_units"],
        smooth_isolines=bool(terrain["smooth_isolines"]),
    )

    started = time.monotonic()
    log = []
    error = None
    project_path = None
    try:
        if source_mode == "geofabrik":
            seed_geofabrik(config, reference, data_dir)
        started = time.monotonic()

        def progress(message):
            line = f"{time.monotonic() - started:8.1f}s {message}"
            log.append((time.monotonic() - started, message))
            print(line, flush=True)

        project_path = run_project(config, progress=progress)
    except Exception as exc:  # noqa: BLE001 - failed run is data
        error = f"{type(exc).__name__}: {exc}"
        log.append((time.monotonic() - started, error))
        print("ERROR", error, flush=True)

    elapsed = time.monotonic() - started
    rss = monitor.stop()
    cgroup_peak, _cgroup_current, _path = metrics.cgroup_memory()
    loadavg_after = metrics.loadavg()

    stages = parse_stages(log)
    ops_sum, workers = parse_ops(log)
    pbf_objects, pbf_matches = parse_pbf(log)
    download_seconds = stages.get("скачивание данных", 0.0)
    network = [
        message for _s, message in log
        if "Загрузка индекса Geofabrik" in message
        or message.startswith("Скачивание")
        or "скачано" in message.lower()
    ]
    invalid = bool(network) or download_seconds > 0.5

    vector_layers = 0
    raster_layers = 0
    try:
        vector_layers = len(list((config.project_dir / "vector").glob("*.sqlite")))
        raster_layers = len(list((config.project_dir / "raster").glob("*.tif")))
    except OSError:
        pass

    result = {
        "date": time.strftime("%Y-%m-%d"),
        "pc": args.pc,
        "run": args.run,
        "root": str(root),
        "commit": os.environ.get("QGIS_XTOPO_BENCH_COMMIT", ""),
        "version": read_version(root),
        "qgis_version": Qgis.QGIS_VERSION,
        "bbox": config.bbox,
        "queries": len(config.array_queries),
        "terrain": True,
        "init_seconds": round(init_seconds, 2),
        "seconds": round(elapsed, 2),
        "peak_rss_mb": rss["peak_rss_mb"],
        "peak_pss_mb": rss["peak_pss_mb"],
        "baseline_rss_mb": rss["baseline_rss_mb"],
        "baseline_pss_mb": rss["baseline_pss_mb"],
        "main_maxrss_mb": round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
        "cgroup_peak_mb": cgroup_peak,
        "cgroup_baseline_mb": cgroup_baseline,
        "cgroup": cgroup_path,
        "stages": stages,
        "ops_sum_s": ops_sum,
        "workers": workers,
        "pbf_objects": pbf_objects,
        "pbf_matches": pbf_matches,
        "vector_layers": vector_layers,
        "raster_layers": raster_layers,
        "download_seconds": download_seconds,
        "network": network,
        "invalid": invalid,
        "loadavg_before": loadavg_before,
        "loadavg_after": loadavg_after,
        "project": str(project_path) if project_path else None,
        "error": error,
        "log": [message for _s, message in log],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"TOTAL {elapsed:.1f} s, peak RSS {rss['peak_rss_mb']:.0f} MB, "
          f"PSS {rss['peak_pss_mb']:.0f} MB "
          f"(cgroup {cgroup_peak or 0:.0f} MB), stages {len(stages)}",
          flush=True)
    app.exitQgis()
    if error or invalid:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
