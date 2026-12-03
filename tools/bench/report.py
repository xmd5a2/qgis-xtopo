#!/usr/bin/env python3
"""Собрать таблицу отчёта из CSV серии.

Таблица вставляется между маркерами <!-- bench:start --> и
<!-- bench:end --> в markdown-файле отчёта. В отчёт идут медианы трёх
прогонов; сырые прогоны остаются в CSV.
"""

import argparse
import csv
import statistics
from collections import defaultdict
from pathlib import Path

SCALES = (50000, 100000, 300000)
START = "<!-- bench:start -->"
END = "<!-- bench:end -->"


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, nargs="+",
                        help="один или несколько CSV серий")
    parser.add_argument("--md", required=True)
    return parser.parse_args()


def number(value, digits=1):
    try:
        return f"{float(value):.{digits}f}".replace(".", ",")
    except (TypeError, ValueError):
        return "—"


def median(values):
    values = [float(value) for value in values if value not in ("", None)]
    return statistics.median(values) if values else None


def spread(values):
    values = [float(value) for value in values if value not in ("", None)]
    if len(values) < 2:
        return 0.0
    middle = statistics.median(values)
    return (max(values) - min(values)) / middle * 100 if middle else 0.0


def group_rows(rows):
    groups = defaultdict(lambda: {"prepare": [], "render": []})
    for row in rows:
        if row.get("status") != "ok":
            continue
        key = (row["pc"], row["date"], row["commit"])
        mode = row.get("mode")
        if mode == "prepare":
            groups[key]["prepare"].append(row)
        elif mode == "render":
            groups[key]["render"].append(row)
    return groups


def build_table(rows):
    groups = group_rows(rows)
    # Коммиты одного дня идут в порядке CSV, а не по хэшу: при ручном
    # объединении строк «до/после» хэш нового коммита может оказаться
    # между старыми, и сравнение с предыдущей строкой станет неверным.
    order = {}
    for row in rows:
        if row.get("status") != "ok":
            continue
        key = (row["pc"], row["date"], row["commit"])
        order.setdefault(key, len(order))
    previous = {}
    lines = [
        "| ПК | Дата | Коммит | Версия | Запросов | Подготовка, с | "
        "Пик памяти (PSS), МБ | 1:50 000, с | 1:100 000, с | 1:300 000, с | "
        "Память рендера (PSS), МБ | Слоёв | Примечание |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for key in sorted(
            groups,
            key=lambda item: (item[0], item[1], order.get(item, len(order)))):
        pc, date, commit = key
        prep = groups[key]["prepare"]
        render = groups[key]["render"]
        prep_seconds = median([row["seconds"] for row in prep])
        prep_rss = median([row.get("peak_pss_mb") or row.get("peak_rss_mb")
                           for row in prep])
        queries = next((row["queries"] for row in prep if row["queries"]), "—")
        layers = next((row["layers"] for row in prep if row["layers"]), "—")
        version = next((row["version"] for row in prep), "")
        scale_seconds = {}
        for scale in SCALES:
            scale_seconds[scale] = median(
                [row["seconds"] for row in render
                 if str(row.get("scale")) == str(scale)])
        render_rss = median([row.get("peak_pss_mb") or row.get("peak_rss_mb")
                             for row in render])

        note = []
        prep_spread = spread([row["seconds"] for row in prep])
        if prep_spread > 10:
            note.append(f"разброс подготовки {prep_spread:.0f} %")
        for scale in SCALES:
            values = [row["seconds"] for row in render
                      if str(row.get("scale")) == str(scale)]
            if spread(values) > 10:
                note.append(f"разброс 1:{scale} {spread(values):.0f} %")
        old = previous.get(pc)
        if old and old["commit"] == commit:
            note.append("тот же коммит")
        if old and prep_seconds and old["prepare"]:
            delta = (prep_seconds / old["prepare"] - 1) * 100
            if delta >= 10:
                note.append(f"подготовка {delta:+.0f} %")
        if old:
            for scale in SCALES:
                new = scale_seconds.get(scale)
                before = old["render"].get(scale)
                if new and before:
                    delta = (new / before - 1) * 100
                    if delta >= 10:
                        note.append(f"рендер 1:{scale} {delta:+.0f} %")
        previous[pc] = {"commit": commit, "prepare": prep_seconds,
                        "render": scale_seconds}

        lines.append(
            f"| {pc} | {date} | `{commit}` | {version or '—'} | {queries} | "
            f"{number(prep_seconds)} | {number(prep_rss, 0)} | "
            f"{number(scale_seconds.get(50000))} | "
            f"{number(scale_seconds.get(100000))} | "
            f"{number(scale_seconds.get(300000))} | "
            f"{number(render_rss, 0)} | {layers} | {'; '.join(note) or ''} |")
    return "\n".join(lines)


def main():
    args = parse_args()
    rows = []
    for path in args.csv:
        with Path(path).open(encoding="utf-8", newline="") as handle:
            rows.extend(csv.DictReader(handle))
    table = build_table(rows)

    md = Path(args.md)
    text = md.read_text(encoding="utf-8") if md.exists() else "# Отчёт\n"
    if START in text and END in text:
        before = text.split(START, 1)[0]
        after = text.split(END, 1)[1]
        text = f"{before}{START}\n{table}\n{END}{after}"
    else:
        text = f"{text.rstrip()}\n\n{START}\n{table}\n{END}\n"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(text, encoding="utf-8")
    print(table)


if __name__ == "__main__":
    main()
