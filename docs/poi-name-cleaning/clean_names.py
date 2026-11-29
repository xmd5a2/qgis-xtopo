#!/usr/bin/env python3
"""Прогон правил очистки имён по собранным данным OSM.

Движок лежит в ``core/poi_name_rules.py`` и не зависит от QGIS; этот
скрипт — тонкая обёртка: запускает правила на файлах ``names_*.json``
рядом с собой, печатает статистику и пишет ``examples.json`` с примерами
«было → стало».  Словари правятся в движке, здесь их нет.

    python3 clean_names.py
"""
import collections
import glob
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "poi_name_rules", ROOT / "core" / "poi_name_rules.py",
)
_rules = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_rules)

KINDS = _rules.KINDS
WATER_KINDS = _rules.WATER_KINDS
clean_name = _rules.clean_name
water_state = _rules.water_state


def main():
    total = cleared = shortened = 0
    water = collections.Counter()
    per_layer = collections.Counter()
    examples = collections.defaultdict(list)
    for path in sorted(glob.glob("names_*.json")):
        layer = path[len("names_"):-len(".json")]
        kind = None
        for key, value in KINDS.items():
            if layer.endswith(key):
                kind = value
        if kind is None:
            continue
        data = json.load(open(path))
        for field, bucket in data.items():
            for name, count in bucket.items():
                total += count
                result = clean_name(name, kind)
                if kind in WATER_KINDS:
                    water[water_state(name)] += count
                if not result:
                    cleared += count
                    per_layer[layer] += count
                elif result != name:
                    shortened += count
                if result != name and len(examples[layer]) < 250:
                    examples[layer].append((name, count, result))
    print(f"имён {total}, убрано целиком {cleared} "
          f"({cleared * 100 // max(total, 1)}%), укорочено {shortened}")
    for layer, count in per_layer.most_common():
        print(f"  {layer}: {count}")
    print(f"вода: есть {water['present']}, нет/сухо/плохая {water['absent']}")
    with open("examples.json", "w", encoding="utf-8") as handle:
        json.dump(examples, handle, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
