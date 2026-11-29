#!/usr/bin/env python3
"""Прогон правил очистки имён POI по собранным данным OSM.

Инструмент разработки: проверяет словари `core/poi_name_rules.py` на
корпусе имён (`names_*.json`, собранном `tools/collect_poi_names.py`) и
печатает, сколько имён убирается и укорачивается.  Корпус — данные, а не
документация: он лежит вне репозитория, по умолчанию в
`/mnt/samsung512/poi-name-cleaning` (переопределяется `--data` или
переменной окружения `POI_NAMES_DIR`).

С движком сверяются оба набора примеров: `examples.txt` в
`docs/poi-name-cleaning` (ручной список) и `examples12.json` рядом с
корпусом (полный список до 250 записей на слой).  Расхождение — ошибка:
движок и примеры разошлись.  С `--update` примеры переписываются.

Запуск из корня репозитория:

    python3 tools/poi_names_report.py
    python3 tools/poi_names_report.py --update

Плагин этот скрипт не использует.
"""

import argparse
import collections
import glob
import importlib.util
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "core" / "poi_name_rules.py"
EXAMPLES = ROOT / "docs" / "poi-name-cleaning" / "examples.txt"
DATA = Path(
    os.environ.get("POI_NAMES_DIR", "/mnt/samsung512/poi-name-cleaning")
)
SECTION = re.compile(r"^## .*\(([a-z_]+)\)\s*$")
# Пометка в примерах: сколько мест ушло в тег ``capacity:tents``.
CAPACITY_NOTE = re.compile(r"\[capacity:tents=([^\]]+)\]")


def load_rules():
    """Загружает движок по пути: пакет плагина для прогона не нужен."""
    spec = importlib.util.spec_from_file_location("poi_name_rules", RULES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def collect(rules, directory):
    """Считает статистику и примеры «было → стало» по файлам ``names_*.json``."""
    total = cleared = shortened = 0
    water = collections.Counter()
    per_layer = collections.Counter()
    examples = collections.defaultdict(list)
    for path in sorted(glob.glob(str(Path(directory) / "names_*.json"))):
        layer = Path(path).stem[len("names_"):]
        kind = None
        for key, value in rules.KINDS.items():
            if layer.endswith(key):
                kind = value
        if kind is None:
            continue
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        for bucket in data.values():
            for name, count in bucket.items():
                total += count
                result = rules.clean_name(name, kind)
                if kind in rules.WATER_KINDS:
                    water[rules.water_state(name)] += count
                if not result:
                    cleared += count
                    per_layer[layer] += count
                elif result != name:
                    shortened += count
                if result != name and len(examples[layer]) < 250:
                    examples[layer].append((name, count, result))
    return {
        "total": total, "cleared": cleared, "shortened": shortened,
        "water": water, "per_layer": per_layer, "examples": examples,
    }


def check_examples(rules, path, update=False):
    """Сверяет ``examples.txt`` с движком; при ``--update`` переписывает.

    Строка формата «``имя  ->  результат``»; ``(пусто)`` — имя удалено.
    Число мест у кемпинга пишется пометкой ``[capacity:tents=N]``: столько
    мест уходит в тег, в имени его не остаётся.
    """
    kind = None
    count = 0
    changes = []
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        section = SECTION.match(line)
        if section:
            kind = section.group(1)
            lines.append(line)
            continue
        if kind and "  ->  " in line:
            name, result = line.split("  ->  ", 1)
            name = name.strip()
            expected = CAPACITY_NOTE.sub("", result).strip()
            note = CAPACITY_NOTE.search(result)
            actual_name, places = rules.clean_name_and_capacity(name, kind)
            actual = actual_name or "(пусто)"
            if kind == "camp_site" and places is not None:
                actual = f"{actual} [capacity:tents={places}]"
            if (expected != CAPACITY_NOTE.sub("", actual).strip()
                    or (note.group(1) if note else None)
                    != (str(places) if kind == "camp_site"
                        and places is not None else None)):
                changes.append((kind, name, result.strip(), actual))
            count += 1
            lines.append(f"  {name}  ->  {actual}")
        else:
            lines.append(line)
    if update:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return count, changes


def check_snapshot(path, examples):
    """Сверяет ``examples12.json`` с текущим прогоном; список расхождений."""
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as handle:
        saved = json.load(handle)
    current = {layer: [list(item) for item in items]
               for layer, items in examples.items()}
    changes = []
    for layer in sorted(set(saved) | set(current)):
        before = saved.get(layer, [])
        after = current.get(layer, [])
        if before != after:
            changes.append((layer, len(before), len(after)))
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data", default=str(DATA),
        help="каталог с names_*.json вне репозитория",
    )
    parser.add_argument(
        "--examples", default=str(EXAMPLES),
        help="ручной список примеров examples.txt",
    )
    parser.add_argument(
        "--update", action="store_true",
        help="переписать examples.txt и examples12.json по текущим правилам",
    )
    arguments = parser.parse_args()
    data = Path(arguments.data)
    if not list(data.glob("names_*.json")):
        raise SystemExit(
            f"нет корпуса имён в {data}: соберите его "
            "tools/collect_poi_names.py или укажите --data"
        )
    rules = load_rules()
    stats = collect(rules, data)
    print(f"имён {stats['total']}, убрано целиком {stats['cleared']} "
          f"({stats['cleared'] * 100 // max(stats['total'], 1)}%), "
          f"укорочено {stats['shortened']}")
    for layer, count in stats["per_layer"].most_common():
        print(f"  {layer}: {count}")
    print(f"вода: есть {stats['water']['present']}, "
          f"нет/сухо/плохая {stats['water']['absent']}")
    count, changes = check_examples(
        rules, Path(arguments.examples), update=arguments.update,
    )
    print(f"примеров в examples.txt: {count}, расхождений: {len(changes)}")
    for kind, name, result, actual in changes[:20]:
        print(f"  {kind}: {name!r}: {result!r} -> {actual!r}")
    snapshot = data / "examples12.json"
    snapshot_changes = check_snapshot(snapshot, stats["examples"])
    if snapshot_changes is None:
        print(f"нет {snapshot}: полный список примеров не проверен")
    else:
        print(f"слоёв в examples12.json с расхождениями: "
              f"{len(snapshot_changes)}")
        for layer, before, after in snapshot_changes[:20]:
            print(f"  {layer}: было записей {before}, стало {after}")
    if arguments.update:
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        with open(snapshot, "w", encoding="utf-8") as handle:
            json.dump(
                stats["examples"], handle, ensure_ascii=False, indent=1,
            )
        print(f"обновлён {snapshot}")
    if not arguments.update and (changes or snapshot_changes):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
