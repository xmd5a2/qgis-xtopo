# Стенд qgis-xtopo

Эталонный охват и раннеры для сравнения подготовки и рендера между
коммитами. Методика и отчёт — в [docs/benchmarks](../../docs/benchmarks/README.md).

| Файл | Назначение |
|---|---|
| `reference.json` | bbox, центр, вырез PBF, настройки рельефа и рендера |
| `prepare.py` | один холодный прогон подготовки без скачивания |
| `series.py` | дата → последний коммит дня → 3 подготовки + 3 рендера на масштаб |
| `report.py` | CSV → таблица в `docs/benchmarks/antalya-west.md` |
| `metrics.py` | пик памяти дерева процессов (PSS и RSS), cgroup, loadavg |

Пример серии:

```sh
python3 tools/bench/series.py \
    --dates 2026-12-02,2026-11-30,2026-11-28 --pc PC2

python3 tools/bench/report.py \
    --csv docs/benchmarks/data/antalya-west-pc2.csv \
    --md docs/benchmarks/antalya-west.md
```

Данные для `prepare.py` лежат вне репозитория, в
`/home/xmd5a/Dropbox/qgis-xtopo-bench-data` (путь задаётся
`data_dir` в `reference.json`): вырез `antalya-west-2026-11-07.osm.pbf`
и SRTM `N36E030.hgt`. Хэши — в `reference.json`. `series.py` сверяет
SHA-256 и копирует данные в `/dev/shm/qgis-xtopo-bench/data`, чтобы все
прогоны читали их из RAM (`--no-ram` отключает, `--keep-ram` оставляет
копию). Скачивание в замер не входит; прогон идёт в `unshare -Urn`,
поэтому попытка выйти в сеть его роняет.

Каждый прогон запускается в отдельном `systemd-run --user --scope`
(`MemoryAccounting=yes`), чтобы пик памяти не смешивался с другими
процессами. Без scope `prepare.py` всё равно считает RSS дерева
процессов, но cgroup-метрика будет общей.
