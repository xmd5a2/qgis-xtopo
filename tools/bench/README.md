# Стенд qgis-xtopo

Эталонный охват и раннеры для сравнения подготовки и рендера между
коммитами. Методика и отчёт — в [docs/benchmarks](../../docs/benchmarks/README.md).

| Файл | Назначение |
|---|---|
| `reference.json` | bbox, центр, вырез PBF, настройки рельефа и рендера |
| `setup_data.py` | проверка SHA-256, копирование данных, загрузка SRTM |
| `prepare.py` | один холодный прогон подготовки без скачивания |
| `series.py` | дата → последний коммит дня → 3 подготовки + 3 рендера на масштаб |
| `report.py` | CSV → таблица в `docs/benchmarks/antalya-west.md` |
| `metrics.py` | пик памяти дерева процессов (PSS и RSS), cgroup, loadavg |

Пример серии:

```sh
python3 tools/bench/series.py \
    --dates 2026-12-02,2026-11-30,2026-11-28 --pc PC2

python3 tools/bench/report.py \
    --csv docs/benchmarks/data/antalya-west-pc1.csv \
          docs/benchmarks/data/antalya-west-pc2.csv \
    --md docs/benchmarks/antalya-west.md
```

`report.py` принимает несколько CSV: в таблицу попадают строки всех
перечисленных машин, сравнение «предыдущая строка» идёт внутри ПК.

Данные для `prepare.py` лежат вне репозитория. Каталог стенда задаётся
переменной `QGIS_XTOPO_BENCH_DATA` или `--data-dir`; если ни то, ни
другое не задано, используется `~/.cache/qgis-xtopo-bench/data`. В
`reference.json` абсолютного пути машины, где стенд настраивали, больше
нет. Нужны вырез `antalya-west-2026-11-07.osm.pbf` и SRTM
`N36E030.hgt`. Хэши — в `reference.json`. `series.py` сверяет SHA-256 и
копирует данные в `/dev/shm/qgis-xtopo-bench/data`, чтобы все прогоны
читали их из RAM (`--no-ram` отключает, `--keep-ram` оставляет копию).
Скачивание в замер не входит; прогон идёт в `unshare -Urn`, поэтому
попытка выйти в сеть его роняет. Без `unshare` (другая ОС) нужен флаг
`--no-offline`; без `/proc` и cgroup не будет части метрик памяти.

Каждый прогон запускается в отдельном `systemd-run --user --scope`
(`MemoryAccounting=yes`), чтобы пик памяти не смешивался с другими
процессами. Без scope `prepare.py` всё равно считает RSS дерева
процессов, но cgroup-метрика будет общей.

## Перенос на другую машину

```sh
# 1. данные: скопировать каталог с настроенной машины или скачать SRTM
export QGIS_XTOPO_BENCH_DATA=/путь/к/qgis-xtopo-bench-data
python3 tools/bench/setup_data.py \
    --copy-from /путь/к/qgis-xtopo-bench-data --download-srtm

# 2. проверить хэши
python3 tools/bench/setup_data.py

# 3. серия и таблица
python3 tools/bench/series.py --dates 2026-12-02,2026-11-30,2026-11-28 --pc PC1
python3 tools/bench/report.py \
    --csv docs/benchmarks/data/antalya-west-pc1.csv \
    --md docs/benchmarks/antalya-west.md
```

Если вырез PBF негде взять, `setup_data.py` скажет, какого файла не
хватает, и проверит SHA-256 после копирования. На Windows скрипты не
рассчитаны: нужны Linux, QGIS 3.30+ с Python (тем же `python3`), `git` и
`tar`; `systemd-run` и `unshare` необязательны, но без них не будет
cgroup-метрики и сетевого предохранителя.
