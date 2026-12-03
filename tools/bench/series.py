#!/usr/bin/env python3
"""Серия эталонных прогонов: дата → последний коммит дня → 3 прогона.

Для каждой даты дерево коммита распаковывается в отдельный каталог,
подготовка выполняется в холодном проекте без скачивания, затем проект
рендерится на масштабах эталона. Результаты пишутся в CSV, сырые JSON и
PNG остаются в каталоге вне репозитория.

Пример:

    python3 tools/bench/series.py \
        --dates 2026-12-02,2026-11-30,2026-11-28 --pc PC2
"""

import argparse
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parent
REPO = BENCH.parents[1]
sys.path.insert(0, str(BENCH))

import metrics  # noqa: E402

FIELDS = [
    "date", "pc", "commit", "version", "mode", "scale", "run",
    "seconds", "project_load_s", "render_ms",
    "peak_rss_mb", "baseline_rss_mb", "main_maxrss_mb", "cgroup_peak_mb",
    "peak_pss_mb", "baseline_pss_mb",
    "layers", "queries", "png_bytes", "png_sha256",
    "loadavg", "status", "error",
]


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dates", required=True,
                        help="даты через запятую: 2026-12-02,...")
    parser.add_argument("--pc", default="PC2")
    parser.add_argument("--repo", default=str(REPO))
    parser.add_argument("--reference", default=str(BENCH / "reference.json"))
    parser.add_argument("--data-dir", default=None,
                        help="каталог с вырезом PBF и SRTM; по умолчанию "
                             "QGIS_XTOPO_BENCH_DATA, data_dir из "
                             "reference.json или "
                             "~/.cache/qgis-xtopo-bench/data")
    parser.add_argument("--work-root",
                        default="~/.cache/qgis-xtopo-bench/work")
    parser.add_argument("--csv", help="CSV с результатами; по умолчанию "
                                      "docs/benchmarks/data/<name>-<pc>.csv")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warmups", type=int, default=1,
                        help="прогревающие прогоны, не попадающие в CSV")
    parser.add_argument("--keep-work", action="store_true")
    parser.add_argument("--no-offline", action="store_true",
                        help="не запускать в сетевом namespace")
    parser.add_argument("--no-ram", action="store_true",
                        help="не копировать данные в tmpfs")
    parser.add_argument("--keep-ram", action="store_true",
                        help="оставить копию данных в /dev/shm")
    parser.add_argument("--no-verify", action="store_true",
                        help="не сверять SHA-256 данных с эталоном")
    parser.add_argument("--max-load", type=float, default=4.0,
                        help="остановиться, если loadavg выше")
    parser.add_argument("--force", action="store_true",
                        help="продолжать при высокой нагрузке")
    return parser.parse_args()


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_data(data_dir, reference):
    """Сверить данные с зафиксированными хэшами из reference.json."""
    source = reference["source"]
    expected = {source["file"]: source["sha256"]}
    for item in reference["srtm"]:
        expected[item["name"]] = item["sha256"]
    for name, wanted in expected.items():
        path = data_dir / name
        if not path.exists():
            raise SystemExit(
                f"нет файла данных: {path}\n"
                "задайте каталог стенда через QGIS_XTOPO_BENCH_DATA "
                "или --data-dir"
            )
        actual = _sha256(path)
        if actual != wanted:
            raise SystemExit(
                f"хэш {name} не совпадает: {actual} != {wanted}")
    print("данные сверены с эталоном", flush=True)


def stage_ram(data_dir, reference):
    """Скопировать PBF, индекс и SRTM в tmpfs: чтение не зависит от кэша."""
    shm = Path("/dev/shm")
    if not shm.is_dir():
        return data_dir
    target = shm / "qgis-xtopo-bench" / "data"
    names = [reference["source"]["file"]]
    names += [item["name"] for item in reference["srtm"]]
    try:
        need = sum((data_dir / name).stat().st_size for name in names)
        free = shutil.disk_usage(shm).free
        if free < need + 128 * 1024 * 1024:
            print(f"tmpfs: свободно {free / 2**30:.1f} ГБ, нужно "
                  f"{need / 2**30:.1f} ГБ — данные остаются на диске",
                  flush=True)
            return data_dir
        target.mkdir(parents=True, exist_ok=True)
        for name in names:
            source = data_dir / name
            destination = target / name
            if (destination.exists()
                    and destination.stat().st_size == source.stat().st_size):
                continue
            print(f"tmpfs: {name}…", flush=True)
            shutil.copy2(source, destination)
    except OSError as exc:
        print(f"tmpfs недоступен ({exc}), данные остаются на диске",
              flush=True)
        return data_dir
    return target


def last_commit(repo, date):
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-list", "-1",
         f"--before={date} 23:59:59", "master"],
        text=True).strip()


def archive_tree(repo, commit, destination):
    if (destination / "__init__.py").exists():
        return destination
    destination.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(
        ["git", "-C", str(repo), "archive", commit],
        stdout=subprocess.PIPE)
    extract = subprocess.run(
        ["tar", "-x", "-C", str(destination)],
        stdin=archive.stdout, check=False)
    archive.stdout.close()
    archive.wait()
    if archive.returncode or extract.returncode:
        raise RuntimeError(f"не удалось распаковать {commit}")
    return destination


def wrap_command(command, offline):
    wrapper = []
    if shutil.which("systemd-run"):
        wrapper += ["systemd-run", "--user", "--scope", "--quiet",
                    "-p", "MemoryAccounting=yes", "--"]
    if offline and shutil.which("unshare"):
        wrapper += ["unshare", "-Urn"]
    return wrapper + command


def run_command(command, log_path, offline):
    """Запустить команду, повторить без сетевого namespace при сбое."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    result = None
    for attempt in range(2):
        use_offline = offline and attempt == 0
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(
                wrap_command(command, use_offline),
                stdout=log, stderr=subprocess.STDOUT, env=env)
        if result.returncode == 0 or not use_offline:
            return result.returncode
    return result.returncode if result else 1


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_csv(path, rows, date, pc):
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = []
    if path.exists():
        with path.open(encoding="utf-8", newline="") as handle:
            existing = [row for row in csv.DictReader(handle)
                        if not (row.get("date") == date
                                and row.get("pc") == pc)]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in existing + rows:
            writer.writerow({key: row.get(key, "") for key in FIELDS})


def prepare_row(base, data, run, status="ok", error=""):
    return {
        **base,
        "mode": "prepare",
        "scale": "",
        "run": run,
        "seconds": data.get("seconds", ""),
        "project_load_s": "",
        "render_ms": "",
        "peak_rss_mb": data.get("peak_rss_mb", ""),
        "baseline_rss_mb": data.get("baseline_rss_mb", ""),
        "main_maxrss_mb": data.get("main_maxrss_mb", ""),
        "cgroup_peak_mb": data.get("cgroup_peak_mb", ""),
        "peak_pss_mb": data.get("peak_pss_mb", ""),
        "baseline_pss_mb": data.get("baseline_pss_mb", ""),
        "layers": data.get("vector_layers", ""),
        "queries": data.get("queries", ""),
        "png_bytes": "",
        "png_sha256": "",
        "loadavg": " ".join(str(v) for v in data.get("loadavg_before", [])),
        "status": status,
        "error": error or data.get("error") or (
            "скачивание" if data.get("invalid") else ""),
    }


def render_row(base, data, scale, run, status="ok", error=""):
    walls = data.get("walls") or []
    render_ms = data.get("render_ms") or []
    return {
        **base,
        "mode": "render",
        "scale": scale,
        "run": run,
        "seconds": walls[0] if walls else "",
        "project_load_s": data.get("project_load_s", ""),
        "render_ms": render_ms[0] if render_ms else "",
        "peak_rss_mb": data.get("peak_rss_mb", ""),
        "baseline_rss_mb": data.get("baseline_rss_mb", ""),
        "main_maxrss_mb": data.get("main_maxrss_mb", ""),
        "cgroup_peak_mb": data.get("cgroup_peak_mb", ""),
        "peak_pss_mb": data.get("peak_pss_mb", ""),
        "baseline_pss_mb": data.get("baseline_pss_mb", ""),
        "layers": data.get("visible_layers", ""),
        "queries": "",
        "png_bytes": data.get("png_bytes", ""),
        "png_sha256": data.get("png_sha256", ""),
        "loadavg": " ".join(str(v) for v in data.get("loadavg_before", [])),
        "status": status,
        "error": error or data.get("error", ""),
    }


def main():
    args = parse_args()
    repo = Path(args.repo).resolve()
    reference = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    data_dir = Path(
        args.data_dir
        or os.environ.get("QGIS_XTOPO_BENCH_DATA")
        or reference.get("data_dir")
        or "~/.cache/qgis-xtopo-bench/data"
    ).expanduser().resolve()
    work_root = Path(args.work_root).expanduser().resolve()
    csv_path = (Path(args.csv) if args.csv else
                repo / "docs" / "benchmarks" / "data" /
                f"{reference['name']}-{args.pc.lower()}.csv")
    offline = not args.no_offline

    load = metrics.loadavg()
    if load and load[0] > args.max_load and not args.force:
        print(f"loadavg {load[0]} > {args.max_load}: машина занята, "
              f"остановка (--force чтобы продолжить)", flush=True)
        return 2

    ram_dir = None
    if not args.no_verify:
        verify_data(data_dir, reference)
    if not args.no_ram:
        data_dir = stage_ram(data_dir, reference)
        if str(data_dir).startswith("/dev/shm/"):
            ram_dir = data_dir

    saved = 0
    for date in [item.strip() for item in args.dates.split(",") if item.strip()]:
        commit = last_commit(repo, date)
        if not commit:
            print(f"{date}: коммит не найден", flush=True)
            continue
        short = commit[:12]
        print(f"=== {date} {short} ===", flush=True)
        result_dir = work_root / "results" / date / args.pc
        tree_dir = work_root / "trees" / short
        try:
            archive_tree(repo, commit, tree_dir)
        except RuntimeError as exc:
            print(exc, flush=True)
            continue
        version = ""
        try:
            for line in (tree_dir / "metadata.txt").read_text(
                    encoding="utf-8").splitlines():
                if line.startswith("version="):
                    version = line.split("=", 1)[1].strip()
        except OSError:
            pass
        base = {"date": date, "pc": args.pc, "commit": short,
                "version": version}
        os.environ["QGIS_XTOPO_BENCH_COMMIT"] = commit

        date_rows = []
        project = None
        # Подготовка: прогревающие прогоны, затем холодные замеры.
        for run in range(0, args.runs + args.warmups):
            is_warmup = run < args.warmups
            timed_index = run - args.warmups + 1
            work = work_root / "runs" / date / args.pc / f"prepare-{run}"
            out_json = result_dir / f"prepare-{run}.json"
            # Файл прошлой серии не должен попасть в CSV, если прогон
            # упадёт до записи результата.
            out_json.unlink(missing_ok=True)
            command = [
                sys.executable, str(BENCH / "prepare.py"),
                "--root", str(tree_dir), "--work", str(work),
                "--out", str(out_json), "--pc", args.pc,
                "--run", str(run), "--data-dir", str(data_dir),
                "--reference", str(Path(args.reference).resolve()),
            ]
            log_path = result_dir / f"prepare-{run}.log"
            code = run_command(command, log_path, offline)
            data = read_json(out_json)
            if data is None:
                print(f"  подготовка {run}: нет результата, код {code}",
                      flush=True)
                if not is_warmup:
                    date_rows.append(prepare_row(
                        base, {}, timed_index, "error", f"код {code}"))
                continue
            print(f"  подготовка {run}: {data['seconds']:.1f} с, "
                  f"RSS {data['peak_rss_mb']:.0f} МБ"
                  f"{' (прогрев)' if is_warmup else ''}", flush=True)
            if data.get("project") and not data.get("error") \
                    and not data.get("invalid"):
                project = data["project"]
            if is_warmup:
                continue
            status = (
                "error"
                if data.get("error") or data.get("invalid") else "ok"
            )
            date_rows.append(prepare_row(base, data, timed_index, status))

        if not project:
            print("  проект не подготовлен, рендер пропущен", flush=True)
            write_csv(csv_path, date_rows, date, args.pc)
            saved += len(date_rows)
            continue

        # Рендер: на каждый масштаб прогревающий кадр и замеры.
        for scale in reference["render"]["scales"]:
            for run in range(0, args.runs + args.warmups):
                is_warmup = run < args.warmups
                timed_index = run - args.warmups + 1
                out_dir = result_dir / "render" / str(scale) / f"run-{run}"
                png = out_dir / "frame.png"
                baseline_json = out_dir / "baseline.json"
                baseline_json.unlink(missing_ok=True)
                command = [
                    sys.executable, str(repo / "tools" / "render_bench.py"),
                    "profile",
                    "--root", str(tree_dir),
                    "--project", str(project),
                    "--scale", str(scale),
                    "--center", ",".join(
                        str(v) for v in reference["center_3857"]),
                    "--width", str(reference["render"]["width"]),
                    "--height", str(reference["render"]["height"]),
                    "--dpi", str(reference["render"]["dpi"]),
                    "--runs", "1", "--out", str(out_dir), "--png", str(png),
                    "--pc", args.pc, "--commit", commit,
                ]
                log_path = result_dir / "render" / str(scale) / f"run-{run}.log"
                code = run_command(command, log_path, offline)
                data = read_json(baseline_json)
                if data is None:
                    print(f"  рендер 1:{scale} {run}: нет результата, "
                          f"код {code}", flush=True)
                    if not is_warmup:
                        date_rows.append(render_row(
                            base, {}, scale, timed_index, "error",
                            f"код {code}"))
                    continue
                walls = data.get("walls") or [0]
                print(f"  рендер 1:{scale} {run}: {walls[0]:.2f} с, "
                      f"загрузка {data.get('project_load_s', 0):.2f} с, "
                      f"RSS {data.get('peak_rss_mb', 0):.0f} МБ"
                      f"{' (прогрев)' if is_warmup else ''}", flush=True)
                if not is_warmup:
                    date_rows.append(render_row(
                        base, data, scale, timed_index))

        write_csv(csv_path, date_rows, date, args.pc)
        saved += len(date_rows)
        if not args.keep_work:
            shutil.rmtree(work_root / "runs" / date, ignore_errors=True)
            shutil.rmtree(tree_dir, ignore_errors=True)

    if ram_dir and not args.keep_ram:
        shutil.rmtree(ram_dir, ignore_errors=True)
    if not saved:
        print("нет результатов", flush=True)
        return 1
    print(f"CSV: {csv_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
