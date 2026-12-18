#!/usr/bin/env python3
"""Одноразовый патчер: дописывает подавление значков новым слоям.

Пороги подавления считаются при подготовке данных и лежат в поле
``hide`` слоя, а правила шаблона читают слот своего диапазона масштаба.
После ``tools/add_topo_layers.py`` у правил новых слоёв фильтра нет:
скрипт собирает его тем же кодом, что и раньше (``core.poi_icons``) —
основа правила, проверка полос и условие подавления.

Канонические диапазоны масштаба от новых слоёв не меняются (их границы
уже есть у существующих слоёв), поэтому фильтры правил с готовым
подавлением не трогаются: пересборка сдвинула бы проверки полос у части
правил и изменила бы видимость подписей.

Скрипт идемпотентен: повторный запуск на пересобранном шаблоне ничего
не меняет.

Запуск: `python3 tools/bake_poi_suppression.py --template automap.qgz
--output /tmp/automap.qgz`; без аргументов правит шаблон на месте.
"""

import argparse
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import poi_icons  # noqa: E402


def escape(text):
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def unescape(text):
    return (
        text.replace("&quot;", '"')
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
    )


def layer_regions(text):
    regions = []
    position = 0
    while True:
        start = text.find("<maplayer", position)
        if start < 0:
            break
        end = text.find("</maplayer>", start)
        if end < 0:
            break
        end += len("</maplayer>")
        regions.append((start, end))
        position = end
    return regions


def has_suppression(text):
    """Есть ли в фильтре уже запёкнное условие подавления."""
    text = text or ""
    return '"hide"' in text or "overlay_nearest(" in text


def band_guard(minimum, maximum):
    """Проверка полос масштаба вокруг условия подавления."""
    parts = []
    if minimum:
        parts.append(f"@map_scale >= {minimum - 0.5:.10g}")
    if maximum:
        parts.append(f"@map_scale < {maximum + 0.5:.10g}")
    if not parts:
        return ""
    if len(parts) == 1:
        return f"({parts[0]})"
    return f"({parts[0]} AND {parts[1]})"


def combine(base, guard, suppression):
    parts = []
    if base:
        parts.append(f"({base})")
    if suppression == "false":
        # Подавления нет — проверка полос не нужна.
        return " AND ".join(parts)
    if guard:
        parts.append(guard)
    text = " AND ".join(parts)
    return f"{text} AND NOT ({suppression})" if text else f"NOT ({suppression})"


def collect(layers, bands):
    """Ожидаемые фильтры: (имя слоя, локатор) -> новый фильтр.

    Только правила без подавления: остальные уже запёкнны и не трогаются.
    """
    expected = {}
    for layer in layers:
        for leaf in poi_icons.leaves(layer.root):
            if has_suppression(leaf.filter):
                continue
            new_filter = combine(
                leaf.filter or "",
                band_guard(leaf.minimum, leaf.maximum),
                poi_icons.suppression_data_expression(layer, leaf, bands),
            )
            if not new_filter or new_filter == (leaf.filter or ""):
                continue
            expected[(layer.name, "symbol", leaf.symbol)] = new_filter
        for label in layer.labels:
            if has_suppression(label.filter):
                continue
            new_filter = combine(
                label.filter or "",
                band_guard(label.minimum, label.maximum),
                poi_icons.layer_suppression_data_expression(
                    layer, bands, label.minimum, label.maximum,
                ),
            )
            if not new_filter or new_filter == (label.filter or ""):
                continue
            expected[(layer.name, "key", label.key)] = new_filter
    return expected


def rule_pattern(attribute, value):
    return re.compile(
        rf'<rule\b[^>]*\b{attribute}="{re.escape(value)}"[^>]*>'
    )


def patch_filter(region, locator, new_filter):
    attribute, value = locator
    pattern = rule_pattern(attribute, value)
    match = pattern.search(region)
    if match is None:
        raise SystemExit(f"правило не найдено: {attribute}={value}")
    tag = match.group(0)
    replacement = f'filter="{escape(new_filter)}"'
    patched, count = re.subn(r'filter="[^"]*"', replacement, tag)
    if not count:
        if tag.endswith("/>"):
            patched = tag[:-2].rstrip() + f" {replacement} />"
        else:
            patched = tag[:-1].rstrip() + f" {replacement}>"
    return region[:match.start()] + patched + region[match.end():]


def read_filter(region, locator):
    attribute, value = locator
    pattern = rule_pattern(attribute, value)
    match = pattern.search(region)
    if match is None:
        return None
    found = re.search(r'filter="([^"]*)"', match.group(0))
    return unescape(found.group(1)) if found else ""


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--template", default=str(ROOT / "automap.qgz"))
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    template = Path(args.template)
    output = Path(args.output) if args.output else template
    with zipfile.ZipFile(template) as archive:
        names = archive.namelist()
        qgs_name = next(name for name in names if name.endswith(".qgs"))
        text = archive.read(qgs_name).decode("utf-8")
        others = {
            name: archive.read(name) for name in names if name != qgs_name
        }

    # Слои читаются из того же файла, который правится.
    poi_icons._TEMPLATE_DATA.pop(Path(template), None)
    layers = poi_icons.read_template_poi(template)
    bands = poi_icons.canonical_bands(layers)
    expected = collect(layers, bands)

    grouped = {}
    for (layer_name, attribute, value), filter_text in expected.items():
        grouped.setdefault(layer_name, []).append(
            ((attribute, value), filter_text),
        )

    regions = layer_regions(text)
    pieces = []
    position = 0
    changed = 0
    for start, end in regions:
        region = text[start:end]
        name_match = re.search(r"<layername>(.*?)</layername>", region)
        name = name_match.group(1) if name_match else None
        for locator, filter_text in grouped.get(name, ()):
            region = patch_filter(region, locator, filter_text)
            changed += 1
        pieces.append(text[position:start])
        pieces.append(region)
        position = end
    pieces.append(text[position:])
    text = "".join(pieces)

    temporary = output.with_suffix(output.suffix + ".new")
    with zipfile.ZipFile(
        temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=9,
    ) as archive:
        for name in names:
            data = text.encode("utf-8") if name == qgs_name else others[name]
            archive.writestr(name, data)

    # Проверка 1: у каждого правленого правила фильтр ровно ожидаемый.
    problems = []
    check_regions = layer_regions(text)
    by_layer = {}
    for start, end in check_regions:
        region = text[start:end]
        name_match = re.search(r"<layername>(.*?)</layername>", region)
        name = name_match.group(1) if name_match else None
        by_layer.setdefault(name, []).append(region)
    for (layer_name, attribute, value), filter_text in expected.items():
        found = None
        for region in by_layer.get(layer_name, ()):
            candidate = read_filter(region, (attribute, value))
            if candidate is not None:
                found = candidate
                break
        if found != filter_text:
            problems.append((layer_name, attribute, value))
    if problems:
        for item in problems[:5]:
            print(f"фильтр не записан: {item}", file=sys.stderr)
        raise SystemExit(f"расхождений: {len(problems)}")

    # Проверка 2: повторный сбор не находит правил без подавления —
    # скрипт идемпотентен, а правки попали в нужные правила.
    poi_icons._TEMPLATE_DATA.pop(Path(temporary), None)
    check_layers = poi_icons.read_template_poi(temporary)
    again = collect(check_layers, poi_icons.canonical_bands(check_layers))
    if again:
        for item in list(again)[:5]:
            print(f"правило без подавления: {item}", file=sys.stderr)
        raise SystemExit(f"расхождений: {len(again)}")

    temporary.replace(output)
    print(f"фильтров добавлено: {changed} -> {output}")


if __name__ == "__main__":
    main()
