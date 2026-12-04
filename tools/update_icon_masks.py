#!/usr/bin/env python3
"""Обновляет маски значков (MaskMarker) в automap.qgz.

QGIS предупреждает, если разные источники маскируют один слой разными
наборами symbol layer id. Шаблон хранит для всех источников один и тот же
набор: у каждой цели маскируются все её линейные symbol layer (границы).
Заливки (`SimpleFill`, `SVGFill`, `CentroidFill`) целями маски не
добавляются: значок на площади не должен оставлять в ней дыру. Уже
записанные заливки сохраняются, пока их id существуют в рендерере.

Исключение — symbol layer, цвет которых считается по полю
``highway_integrity``: это поверхность дороги Highway main, и её маска
значка не режет, иначе дорога под значком разрывается. Обводка дороги
(более широкий чёрный слой под ней) остаётся вырезанной.

Так же не режется поверхность пешеходных дорог (правило ``pedestrian``):
символ состоит из тёмной обводки и серой поверхности, и маска должна
резать только обводку — иначе серая полоса под значком разрывается.

У слоёв ``highway main bridge`` и ``highway main tunnel`` не режется
поверхность дороги: у моста она белая, у туннеля поверх цвета дороги
лежит белая полупрозрачная плёнка.  Маска должна резать только обводку
(``pass=0``) и штриховку туннеля, иначе под значком остаётся
невыкрашенный клин.

У ``highway raceway`` маска режет только тёмную обводку: светлая
поверхность (``pass > 0``) остаётся целой, как у дороги Highway main.
Обводка и поверхность разнесены по rendering pass ещё и для того, чтобы
на стыке двух линий поверхность второго сегмента ложилась поверх
обводки первого: иначе в месте стыка виден тёмный «зуб».

Пунктир и круги запретов доступа тоже не режутся: это смысловая линия
поверх дороги, и под значком она должна оставаться целой, как
поверхность дороги.  Слой узнаётся по выражению ``@show_access`` в
data-defined свойствах.

Фиолетовая обводка административных границ тоже не режется: широкая
полупрозрачная полоса под значком не должна разрываться.  В слоях
``admin level`` маска режет только чёрные элементы — метки границы.

Скрипт читает цели из существующих масок (устаревшие и точечные слои
отбрасываются), при необходимости добавляет отсутствующие линейные
symbol layer id и записывает одинаковый список во все MaskMarker. Проект
не открывается в QGIS: слои шаблона невалидны, и QGIS сохранил бы их
исходный XML вместо изменённых рендереров.

    python3 tools/update_icon_masks.py --dry-run
    python3 tools/update_icon_masks.py
    python3 tools/update_icon_masks.py --output /tmp/automap.qgz
"""

import argparse
import os
import sys
import uuid
import zipfile
from xml.etree import ElementTree

DEFAULT_TEMPLATE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "automap.qgz",
)

# Каталог значков плагина: SVG-файлы нужны, чтобы понять, подставляет ли
# значок цвет символа.
ICONS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "resources", "icons",
)

# Цвет фиолетовой обводки административных границ.
ADMIN_BORDER_COLOR = "207,91,235"


# Symbol layer, рисующие границы. Заливки в маски не добавляются:
# значок не должен оставлять дыру в площади.
LINE_CLASSES = {
    "SimpleLine",
    "MarkerLine",
    "ArrowLine",
    "InterpolatedLine",
    "HashLine",
}

# Поле, по которому считается цвет поверхности дороги Highway main.
INTEGRITY_FIELD = "highway_integrity"

# Выражение, по которому узнаётся пунктир запретов доступа.
ACCESS_FIELD = "@show_access"

# Правила, рисующие пешеходные дороги.  Их символ двухслойный: обводка и
# поверхность.
PEDESTRIAN_FILTERS = ("highway = 'pedestrian'", "highway='pedestrian'")

# Слои мостов и туннелей: поверхность рисуется белым (у туннеля — белой
# полупрозрачной плёнкой поверх цвета дороги) и маской не режется.
BRIDGE_LAYERS = ("highway main bridge", "highway main tunnel")

# Гоночная трасса: обводка и поверхность разнесены по rendering pass,
# поэтому поверхность (pass > 0) легко отличить от обводки.
RACEWAY_LAYER = "highway raceway"


def pedestrian_surface_layers(layer):
    """Поверхность пешеходных дорог: маска режет только обводку.

    В символе правила ``pedestrian`` первый symbol layer — тёмная
    обводка, следующие — серая поверхность.  Поверхность в цели масок не
    попадает: иначе в полосе пешеходной дороги под значком появляется
    светлый разрыв, как было бы у дороги Highway main без исключения по
    ``highway_integrity``.
    """
    renderer = layer.find("renderer-v2")
    if renderer is None:
        return set()
    symbols = set()
    for rule in renderer.iter("rule"):
        text = rule.get("filter") or ""
        if not any(filter_text in text for filter_text in PEDESTRIAN_FILTERS):
            continue
        # Символ обычно у дочерних правил, у родительского его нет.
        for child in rule.iter("rule"):
            if child.get("symbol"):
                symbols.add(child.get("symbol"))
        if rule.get("symbol"):
            symbols.add(rule.get("symbol"))
    result = set()
    for name in symbols:
        symbol = renderer.find(f"symbols/symbol[@name='{name}']")
        if symbol is None:
            continue
        layers = [
            symbol_layer for symbol_layer in symbol.findall("layer")
            if symbol_layer.get("id")
        ]
        for symbol_layer in layers[1:]:
            result.add(symbol_layer.get("id"))
    return result


def integrity_symbol_layers(layer):
    """symbol layer слоя, цвет которых считается по highway_integrity.

    Это поверхность дороги: её маска значка не режет, иначе дорога под
    значком разрывается.  Обводка дороги — более широкий слой под ней —
    остаётся вырезанной.
    """
    result = set()
    for symbol_layer in layer.iter("layer"):
        symbol_layer_id = symbol_layer.get("id")
        if not symbol_layer_id:
            continue
        properties = symbol_layer.find("data_defined_properties")
        if properties is None:
            continue
        if INTEGRITY_FIELD in ElementTree.tostring(
                properties, encoding="unicode"):
            result.add(symbol_layer_id)
    return result


def access_overlay_layers(layer):
    """Пунктир запретов доступа: маска значков его не режет.

    Линия запрета — смысловая надстройка над дорогой.  Как и поверхность
    дороги Highway main, она должна оставаться целой под значком и
    подписью.  У треков и троп запрет нарисован кругами (`MarkerLine`),
    у остальных дорог — пунктиром (`SimpleLine`); в обоих случаях
    исключается линейный symbol layer, а не вложенный значок.
    """
    result = set()
    for symbol_layer in renderer_layers(layer):
        symbol_layer_id = symbol_layer.get("id")
        if not symbol_layer_id:
            continue
        if symbol_layer.get("class") not in LINE_CLASSES:
            continue
        if ACCESS_FIELD in ElementTree.tostring(
                symbol_layer, encoding="unicode"):
            result.add(symbol_layer_id)
    return result


def parse_mask_pairs(value):
    """Пары (id слоя, id symbol layer) из mask_symbollayers."""
    pairs = []
    if not value:
        return pairs
    if "," in value:
        for part in value.split(";"):
            if part and "," in part:
                layer_id, symbol_layer_id = part.split(",", 1)
                pairs.append((layer_id, symbol_layer_id))
    else:
        parts = value.split(";")
        for index in range(0, len(parts) - 1, 2):
            pairs.append((parts[index], parts[index + 1]))
    return pairs


def parse_mask_targets(value):
    """id целевых слоёв из значения mask_symbollayers (новый и старый формат)."""
    return {layer_id for layer_id, _ in parse_mask_pairs(value)}


def renderer_layers(layer):
    renderer = layer.find("renderer-v2")
    if renderer is None:
        return []
    return list(renderer.iter("layer"))


def bridge_surface_layers(layer):
    """Поверхность мостов и туннелей: маска режет только обводку.

    У ``highway main bridge`` дорога на мосту рисуется белой поверхностью,
    у ``highway main tunnel`` поверх цвета дороги лежит белая
    полупрозрачная плёнка.  Оба слоя в цели масок не попадают: иначе под
    значком остаётся невыкрашенный клин.  Обводка (symbol layer с
    ``pass=0``) и штриховка туннеля остаются в целях.
    """
    if (layer.findtext("layername") or "") not in BRIDGE_LAYERS:
        return set()
    result = set()
    for symbol_layer in renderer_layers(layer):
        if symbol_layer.get("class") != "SimpleLine":
            continue
        try:
            passing = int(symbol_layer.get("pass") or 0)
        except ValueError:
            continue
        if passing > 0 and symbol_layer.get("id"):
            result.add(symbol_layer.get("id"))
    return result


def raceway_surface_layers(layer):
    """Светлая поверхность гоночной трассы: маска режет только обводку.

    Обводка и поверхность ``highway raceway`` разнесены по rendering
    pass: обводка идёт в ``pass=0``, поверхность — в ``pass=10``.  В цели
    масок попадает только обводка, иначе светлая полоса под значком
    разрывается.
    """
    if (layer.findtext("layername") or "") != RACEWAY_LAYER:
        return set()
    result = set()
    for symbol_layer in renderer_layers(layer):
        if symbol_layer.get("class") != "SimpleLine":
            continue
        try:
            passing = int(symbol_layer.get("pass") or 0)
        except ValueError:
            continue
        if passing > 0 and symbol_layer.get("id"):
            result.add(symbol_layer.get("id"))
    return result


def mask_option(symbol_layer):
    for option in symbol_layer.findall("./Option/Option"):
        if option.get("name") == "mask_symbollayers":
            return option
    return None


def symbol_options(symbol_layer):
    """Свойства symbol layer в виде словаря."""
    return {
        option.get("name"): option.get("value")
        for option in symbol_layer.findall("Option/Option")
    }


def symbol_color(symbol_layer):
    """Цвет symbol layer или пустая строка."""
    options = symbol_options(symbol_layer)
    for name in ("line_color", "color", "stroke_color"):
        value = options.get(name)
        if value:
            return value
    return ""


def svg_uses_symbol_color(symbol_layer):
    """Подставляет ли значок SVG цвет символа.

    QGIS меняет цвет только в подстановках ``param(fill)`` и
    ``param(outline)``.  Если в файле их нет, значок остаётся
    собственным: метки границы нарисованы чёрным, и маска их режет.
    """
    name = symbol_options(symbol_layer).get("name") or ""
    if not name:
        return False
    path = os.path.join(ICONS_DIR, os.path.basename(name))
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return False
    return "param(fill)" in text or "param(outline)" in text


def admin_border_layers(layer):
    """Фиолетовая обводка admin level: маской значка она не режется.

    Граница рисуется широкой полупрозрачной фиолетовой линией, и под
    значком в ней не должно быть разрыва.  Режутся только чёрные
    элементы слоя — метки границы (HashLine с чёрным значком).
    """
    if not (layer.findtext("layername") or "").startswith("admin level"):
        return set()
    result = set()
    for symbol_layer in renderer_layers(layer):
        symbol_layer_id = symbol_layer.get("id")
        if not symbol_layer_id:
            continue
        if (
            symbol_layer.get("class") == "SvgMarker"
            and not svg_uses_symbol_color(symbol_layer)
        ):
            # Значок нарисован своим цветом: он чёрный, его режём.
            continue
        if symbol_color(symbol_layer).startswith(ADMIN_BORDER_COLOR):
            result.add(symbol_layer_id)
    return result


def collect_targets(layers, mask_layers):
    target_ids = set()
    for symbol_layer in mask_layers:
        option = mask_option(symbol_layer)
        if option is not None:
            target_ids |= parse_mask_targets(option.get("value") or "")
    targets = []
    for layer_id in target_ids:
        layer = layers.get(layer_id)
        if layer is None:
            continue
        if layer.get("geometry") not in ("Line", "Polygon"):
            continue
        targets.append(layer)
    names = {layer.findtext("layername") for layer in targets}
    if any("isolines" in (name or "") for name in names):
        for layer in layers.values():
            if (
                "isolines" in (layer.findtext("layername") or "")
                and layer not in targets
                and layer.get("geometry") == "Line"
            ):
                targets.append(layer)
    # Слой обзора рисует ту же линейную графику на мелких масштабах.
    # Без него ровно на 1:200000 дорога выходит из-под маски: highway
    # main скрывается, а highway main overview остаётся.
    for layer in layers.values():
        name = layer.findtext("layername") or ""
        if not name.endswith(" overview") or layer in targets:
            continue
        if layer.get("geometry") == "Line" and name[:-len(" overview")] in names:
            targets.append(layer)
    targets.sort(key=lambda layer: (
        layer.findtext("layername") or "",
        layer.findtext("id"),
    ))
    return targets


def update(root, dry_run=False):
    project_layers = root.find("projectlayers")
    layers = {
        layer.findtext("id"): layer
        for layer in project_layers.findall("maplayer")
    }
    assigned = 0
    for layer in layers.values():
        for symbol_layer in renderer_layers(layer):
            if not symbol_layer.get("id"):
                symbol_layer.set("id", "{" + str(uuid.uuid4()) + "}")
                assigned += 1

    mask_layers = [
        symbol_layer
        for layer in layers.values()
        for symbol_layer in layer.iter("layer")
        if symbol_layer.get("class") == "MaskMarker"
    ]
    targets = collect_targets(layers, mask_layers)
    existing = {}
    for symbol_layer in mask_layers:
        option = mask_option(symbol_layer)
        if option is None:
            continue
        for layer_id, symbol_layer_id in parse_mask_pairs(
                option.get("value") or ""):
            existing.setdefault(layer_id, set()).add(symbol_layer_id)
    ids = {}
    for layer in targets:
        layer_id = layer.findtext("id")
        renderer = {
            symbol_layer.get("id")
            for symbol_layer in renderer_layers(layer)
            if symbol_layer.get("id")
        }
        integrity = integrity_symbol_layers(layer)
        access = access_overlay_layers(layer)
        pedestrian = pedestrian_surface_layers(layer)
        bridge = bridge_surface_layers(layer)
        raceway = raceway_surface_layers(layer)
        admin = admin_border_layers(layer)
        borders = {
            symbol_layer.get("id")
            for symbol_layer in renderer_layers(layer)
            if symbol_layer.get("id")
            and symbol_layer.get("class") in LINE_CLASSES
        } - integrity - bridge
        ids[layer_id] = sorted(
            ((existing.get(layer_id, set()) & renderer) | borders)
            - integrity - pedestrian - bridge - raceway - admin - access
        )
    parts = []
    for layer in targets:
        layer_id = layer.findtext("id")
        for symbol_layer_id in ids[layer_id]:
            parts.extend((layer_id, symbol_layer_id))
    value = ";".join(parts)

    if not dry_run:
        for symbol_layer in mask_layers:
            option = mask_option(symbol_layer)
            if option is None:
                parent = symbol_layer.find("./Option")
                if parent is None:
                    parent = ElementTree.SubElement(symbol_layer, "Option")
                option = ElementTree.SubElement(
                    parent, "Option", {"name": "mask_symbollayers"})
            option.set("type", "QString")
            option.set("value", value)

    return {
        "assigned": assigned,
        "sources": len(mask_layers),
        "targets": len(targets),
        "refs": len(parts) // 2,
        "length": len(value),
        "value": value,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--template", default=DEFAULT_TEMPLATE)
    parser.add_argument("--output", help="куда записать qgz (по умолчанию на месте)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with zipfile.ZipFile(args.template) as archive:
        entries = [(info, archive.read(info.filename)) for info in archive.infolist()]
    qgs = next(data for info, data in entries if info.filename.endswith(".qgs"))
    root = ElementTree.fromstring(qgs)
    stats = update(root, dry_run=args.dry_run)
    print(
        f"источников {stats['sources']}, целей {stats['targets']}, "
        f"ссылок {stats['refs']}, назначено id {stats['assigned']}"
    )
    if args.dry_run:
        return

    # Без пересборки zip: меняем только qgs, остальные вложения копируем.
    output = args.output or args.template
    temporary = output + ".tmp"
    # Шаблон пересобирается с максимальным сжатием: он попадает и в
    # плагин, и в инсталлятор.
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=9) as archive:
        for info, data in entries:
            if info.filename.endswith(".qgs"):
                data = ElementTree.tostring(
                    root, encoding="utf-8", xml_declaration=True)
            # У готовой ZipInfo свой уровень сжатия не задаётся: его
            # нужно передать в writestr, иначе zlib сжимает по умолчанию.
            archive.writestr(info, data, compresslevel=9)
    os.replace(temporary, output)
    print(f"записан {output}")


if __name__ == "__main__":
    sys.exit(main())
