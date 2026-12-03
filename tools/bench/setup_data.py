#!/usr/bin/env python3
"""Подготовить и проверить данные эталонного стенда.

Ищет вырез PBF и тайлы SRTM в каталоге данных и сверяет SHA-256 с
reference.json. Умеет скопировать данные с другой машины
(`--copy-from`) и скачать тайлы SRTM по URL из reference.json
(`--download-srtm`). Вырез PBF публично не скачивается: его нужно
скопировать с машины, где стенд уже настроен.

Примеры:

    python3 tools/bench/setup_data.py
    python3 tools/bench/setup_data.py --copy-from /media/usb/bench-data
    python3 tools/bench/setup_data.py --download-srtm
"""

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sys
import urllib.request
from pathlib import Path

BENCH = Path(__file__).resolve().parent


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="каталог данных; по умолчанию "
                             "QGIS_XTOPO_BENCH_DATA, data_dir из "
                             "reference.json или "
                             "~/.cache/qgis-xtopo-bench/data")
    parser.add_argument("--reference", default=str(BENCH / "reference.json"))
    parser.add_argument("--copy-from",
                        help="каталог, откуда скопировать готовые файлы")
    parser.add_argument("--download-srtm", action="store_true",
                        help="скачать тайлы SRTM по URL из reference.json")
    parser.add_argument("--force", action="store_true",
                        help="перезаписать существующие файлы")
    return parser.parse_args()


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def required_files(reference):
    source = reference["source"]
    files = [{
        "name": source["file"],
        "sha256": source["sha256"],
        "size": source.get("size"),
        "origin": "вырез PBF",
    }]
    for item in reference["srtm"]:
        files.append({
            "name": item["name"],
            "sha256": item["sha256"],
            "size": item.get("size"),
            "origin": "SRTM",
        })
    return files


def copy_from(source_dir, data_dir, files, force):
    for item in files:
        source = Path(source_dir).expanduser() / item["name"]
        destination = data_dir / item["name"]
        if not source.exists():
            continue
        if destination.exists() and not force:
            continue
        print(f"копирую {item['name']}…", flush=True)
        shutil.copy2(source, destination)


def download_srtm(reference, data_dir, force):
    for item in reference["srtm"]:
        destination = data_dir / item["name"]
        if destination.exists() and not force:
            continue
        url = item.get("url")
        if not url:
            raise SystemExit(f"у {item['name']} нет URL в reference.json")
        archive = destination.with_name(destination.name + ".gz")
        print(f"скачиваю {url}…", flush=True)
        request = urllib.request.Request(
            url, headers={"User-Agent": "qgis-xtopo-bench/1"})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                with archive.open("wb") as handle:
                    shutil.copyfileobj(response, handle)
            with gzip.open(archive, "rb") as source:
                with destination.open("wb") as target:
                    shutil.copyfileobj(source, target)
        finally:
            archive.unlink(missing_ok=True)


def main():
    args = parse_args()
    reference = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    data_dir = Path(
        args.data_dir
        or os.environ.get("QGIS_XTOPO_BENCH_DATA")
        or reference.get("data_dir")
        or "~/.cache/qgis-xtopo-bench/data"
    ).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    files = required_files(reference)

    if args.copy_from:
        copy_from(args.copy_from, data_dir, files, args.force)
    if args.download_srtm:
        download_srtm(reference, data_dir, args.force)

    problems = []
    for item in files:
        path = data_dir / item["name"]
        if not path.exists():
            problems.append(f"нет файла: {path}")
            continue
        if item["size"] and path.stat().st_size != item["size"]:
            problems.append(
                f"{item['name']}: размер {path.stat().st_size}, "
                f"ожидается {item['size']}")
            continue
        actual = sha256(path)
        if actual != item["sha256"]:
            problems.append(
                f"{item['name']}: SHA-256 {actual}, "
                f"ожидается {item['sha256']}")

    if problems:
        for problem in problems:
            print(problem, flush=True)
        print(
            "\nДанные не готовы. Вырез PBF можно скопировать с машины, "
            "где стенд уже настроен:\n"
            "  QGIS_XTOPO_BENCH_DATA=/путь/к/данным "
            "python3 tools/bench/setup_data.py "
            "--copy-from /путь/к/qgis-xtopo-bench-data",
            flush=True)
        return 1

    print(f"данные готовы: {data_dir}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
