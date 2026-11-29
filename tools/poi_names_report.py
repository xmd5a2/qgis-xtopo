#!/usr/bin/env python3
"""Прогон правил очистки имён POI по собранным данным OSM.

Инструмент разработки: проверяет словари `core/poi_name_rules.py` на
корпусе имён (`docs/poi-name-cleaning/names_*.json`), печатает, сколько
имён убирается и укорачивается, и сверяет с движком оба набора
примеров: `examples.txt` (ручной список) и `examples12.json` (полный
список до 250 записей на слой).  Расхождение — ошибка: движок и примеры
разошлись.

С `--update` примеры переписываются по текущим правилам.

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
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "core" / "poi_name_rules.py"
DATA = ROOT / "docs" / "poi-name-cleaning"
SECTION = re.compile(r"^## .*\(([a-z_]+)\)\s*$")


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
    """Сверяет примеры «было → стало» с движком; при ``--update`` пишет их.

    ``examples.txt`` — ручной список по всем типам, строка
    «``имя  ->  результат``»; ``(пусто)`` означает удалённое имя.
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
            actual = rules.clean_name(name, kind) or "(пусто)"
            if actual != result.strip():
                changes.append((kind, name, result.strip(), actual))
            count += 1
            lines.append(f"  {name}  ->  {actual}")
        else:
            lines.append(line)
    if update:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return count, changes


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data", default=str(DATA), help="каталог с names_*.json",
    )
    parser.add_argument(
        "--update", action="store_true",
        help="переписать examples12.json по текущим правилам",
    )
    arguments = parser.parse_args()
    stats = collect(load_rules(), arguments.data)
    print(f"имён {stats['total']}, убрано целиком {stats['cleared']} "
          f"({stats['cleared'] * 100 // max(stats['total'], 1)}%), "
          f"укорочено {stats['shortened']}")
    for layer, count in stats["per_layer"].most_common():
        print(f"  {layer}: {count}")
    print(f"вода: есть {stats['water']['present']}, "
          f"нет/сухо/плохая {stats['water']['absent']}")
    rules = load_rules()
    count, changes = check_examples(
        rules, Path(arguments.data) / "examples.txt", update=arguments.update,
    )
    print(f"примеров в examples.txt: {count}, расхождений: {len(changes)}")
    for kind, name, result, actual in changes[:20]:
        print(f"  {kind}: {name!r}: {result!r} -> {actual!r}")
    if arguments.update:
        target = Path(arguments.data) / "examples12.json"
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(stats["examples"], handle, ensure_ascii=False, indent=1)
        print(f"обновлён {target}")
    if changes and not arguments.update:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
