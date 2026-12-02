"""Процесс чтения одной части PBF при параллельной подготовке источника.

Скрипт запускается обычным Python из QGIS и не создаёт QgsApplication:
нужны только GDAL/OGR.  Родительский процесс делит выгрузку на области
osmium-ом, запускает по процессу на область и склеивает NDJSON с
удалением объектов, попавших в две области сразу.
"""

import importlib.util
import json
import sys
import traceback
from pathlib import Path

_PBF = None


def _load_pbf():
    """Импортирует ``qgis_xtopo.core.pbf_source`` и в исходниках, и в QGIS."""
    global _PBF
    if _PBF is not None:
        return _PBF
    package_dir = Path(__file__).resolve().parents[1]
    if package_dir.name == "qgis_xtopo":
        parent = str(package_dir.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
    else:
        spec = importlib.util.spec_from_file_location(
            "qgis_xtopo",
            package_dir / "__init__.py",
            submodule_search_locations=[str(package_dir)],
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["qgis_xtopo"] = module
        spec.loader.exec_module(module)
    from qgis_xtopo.core import pbf_source

    _PBF = pbf_source
    return pbf_source


def main(job_path):
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    pbf = _load_pbf()
    from qgis_xtopo.core import gdal_log
    from qgis_xtopo.core.bbox import parse_bbox
    from qgis_xtopo.core.config import Config

    cell = Path(job["cell_path"])
    config = Config(
        qgis_projects_dir=job["project_dir"],
        project_name="pbf",
        bbox=job["cell_bbox"],
        source_mode="pbf",
        pbf_path=str(cell),
        array_queries=job["query_names"],
        generate_terrain=False,
    )
    config.ensure_directories()
    if job.get("osm_config"):
        pbf._set_osm_config(job["osm_config"])
    field_sets = {
        name: None if fields is None else frozenset(fields)
        for name, fields in job["field_sets"].items()
    }
    gdal_log.LOG.reset()
    gdal_log.LOG.install()
    try:
        dataset = pbf._prepare_dataset(
            config, parse_bbox(job["bbox"]), job["query_names"],
            query_texts=job["query_texts"],
            sources=[cell],
            field_sets=field_sets,
            partial=True,
        )
    finally:
        gdal_log.LOG.restore()
    print(json.dumps({
        "files": {
            name: str(path) for name, path in dataset.feature_files.items()
        },
        "warnings": dataset.warnings,
        "gdal": gdal_log.LOG.summary(),
        "seen": dataset.seen_count,
        "written": dataset.written_count,
    }, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception:  # noqa: BLE001 - причина уходит в лог процесса
        traceback.print_exc()
        sys.exit(1)
