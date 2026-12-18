#!/usr/bin/env python3
"""Одноразовый патчер: добавляет в `automap.qgz` слои OsmAnd Topo.

Партия: остановки транспорта (`highway=bus_stop`, `public_transport=platform`,
`railway=tram_stop`), электрогенераторы, мачты, порталы ЛЭП, столбы,
`attraction=big_wheel`, `harbour=yes`, геологические обнажения и
палеонтологические объекты, лавовые поля.  Стиль новых слоёв собран из
соседних слоёв шаблона (доноры), разметка диапазонов масштаба — как у
них.  Фильтры подавления значков добавляет отдельный проход
(`bake_poi_suppression.py`).

Запуск: `python3 tools/add_topo_layers.py --template automap.qgz \
--output /tmp/automap.qgz`; без аргументов правит шаблон на месте.
"""

import argparse
import copy
import sys
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent

# Фильтр площади электростанций: тот же порог у генераторов.
POWER_AREA_FILTER = (
    "area_m2 * 1000000 >= CASE WHEN coalesce(@level_of_detail, 6) "
    ">= 6 THEN 1 ELSE 1.5 END * @map_scale * @map_scale"
)

ICON_LAYERS = [
    dict(
        name="bus stop", slug="bus_stop", file="bus_stop",
        donor="viewpoint", icon="bus_stop.svg", size="3.2",
        scale=20000, labels=[(0, 15000)], after="bus station",
    ),
    dict(
        name="tram stop", slug="tram_stop", file="tram_stop",
        donor="viewpoint", icon="tram_stop.svg", size="3.2",
        scale=20000, labels=[(0, 15000)], after="bus stop",
    ),
    dict(
        name="power generator", slug="power_generator",
        file="power_generator_node", donor="power substation nodes",
        icon="power_generator.svg", size="3.2",
        scale=30000, labels=[(0, 20000)], after="power substation centroids",
    ),
    dict(
        name="power portal", slug="power_portal", file="power_portal",
        donor="power substation nodes", icon="power_portal.svg", size="3.0",
        scale=15000, labels=[], after="power generator",
    ),
    dict(
        name="mast", slug="mast", file="mast",
        donor="power substation nodes", icon="mast.svg", size="3.4",
        scale=50000, labels=[(0, 30000)], after="tower communication",
    ),
    dict(
        name="utility pole", slug="utility_pole", file="utility_pole",
        donor="power pole", icon=None, size=None,
        scale=15000, labels=[], after="power pole",
    ),
    dict(
        name="big wheel", slug="big_wheel", file="big_wheel_centroids",
        donor="viewpoint", icon="big_wheel.svg", size="3.2",
        scale=30000, labels=[(0, 20000)], after="attraction centroids",
    ),
    dict(
        name="harbour", slug="harbour", file="harbour_centroids",
        donor="power substation nodes", icon="harbour.svg", size="3.2",
        scale=30000, labels=[(0, 30000)], after="pier polygon",
    ),
    dict(
        name="outcrop", slug="outcrop", file="outcrop_centroids",
        donor="power substation nodes", icon="outcrop.svg", size="3.2",
        scale=20000, labels=[(0, 15000)], label_donor="bare rock",
        after="stone",
    ),
    dict(
        name="palaeontological site", slug="palaeontological_site",
        file="palaeontological_site_centroids",
        donor="power substation nodes", icon="palaeontological_site.svg",
        size="3.2", scale=30000, labels=[(0, 20000)], label_donor="bare rock",
        after="outcrop",
    ),
]

AREA_LAYERS = [
    dict(
        name="platform", slug="platform", file="platform",
        donor="industrial", scale=30000,
        symbol_options={"0": [("color", "186,186,186,255,rgb:0.7294118,0.7294118,0.7294118,1")]},
        rules=[("0", None, 30000, None)], labels=None,
        after="building",
    ),
    dict(
        name="power generator polygons", slug="power_generator_polygons",
        file="power_generator", donor="power plant polygons", scale=130000,
        symbol_options={}, rules=[("0", None, 130000, "donor")], labels=None,
        after="power substation polygons",
    ),
    dict(
        name="outcrop polygon", slug="outcrop_polygon", file="outcrop",
        donor="ruins polygon", scale=50000,
        symbol_options={"0": [
            ("color", "101,63,63,34,rgb:0.3960784,0.2470588,0.2470588,0.1333333"),
            ("outline_color", "136,106,106,255,rgb:0.5333333,0.4156863,0.4156863,1"),
            ("outline_width", "0.4"),
        ]},
        rules=[("0", None, 50000, None)], labels=None,
        after="bare rock",
    ),
    dict(
        name="lava field", slug="lava_field", file="lava_field",
        donor="scree", scale=None,
        symbol_options={
            "0": [("svgFile", "../icons/h_topo_volcanic_lava_field.svg"),
                  ("color", "250,249,246,255,rgb:0.9803922,0.9764706,0.9647059,1")],
            "1": [("svgFile", "../icons/h_topo_volcanic_lava_field.svg"),
                  ("color", "250,249,246,255,rgb:0.9803922,0.9764706,0.9647059,1")],
            "2": [("svgFile", "../icons/h_topo_volcanic_lava_field.svg"),
                  ("color", "250,249,246,255,rgb:0.9803922,0.9764706,0.9647059,1")],
            "3": [("svgFile", "../icons/h_topo_volcanic_lava_field.svg"),
                  ("color", "250,249,246,255,rgb:0.9803922,0.9764706,0.9647059,1")],
        },
        rules=[
            ("0", None, 50000, None),
            ("1", 50000, 100000, None),
            ("2", 100000, 300000, None),
            ("3", 300000, None, None),
        ],
        labels="donor",
        after="scree",
    ),
]


def new_uuid():
    return "{" + str(uuid.uuid4()) + "}"


def make_id(slug):
    return f"{slug}_{str(uuid.uuid4()).replace('-', '_')}"


def maplayer_spans(text):
    position = 0
    while True:
        start = text.find("<maplayer", position)
        if start < 0:
            break
        boundary = start + len("<maplayer")
        if boundary < len(text) and text[boundary] not in " \t\r\n>/":
            position = boundary
            continue
        end = text.find("</maplayer>", start)
        if end < 0:
            break
        end += len("</maplayer>")
        yield start, end
        position = end


def layer_elements(text):
    for start, end in maplayer_spans(text):
        yield start, end, ET.fromstring(text[start:end])


def donor_elements(text, names):
    donors = {}
    for _start, _end, element in layer_elements(text):
        name = element.findtext("layername")
        if name in names and name not in donors:
            donors[name] = element
    missing = set(names) - set(donors)
    if missing:
        raise SystemExit(f"нет слоя-донора: {sorted(missing)}")
    return donors


def set_option(layer, name, value):
    for option in layer.findall("Option/Option"):
        if option.get("name") == name:
            option.set("value", value)
            return True
    return False


def fresh_layer_ids(element):
    for layer in element.iter("layer"):
        if layer.get("id"):
            layer.set("id", new_uuid())


def set_icon(symbol, icon, size):
    """Значок символа: SvgMarker верхнего уровня и внутри MaskMarker."""
    for layer in symbol.findall("layer"):
        if layer.get("class") == "SvgMarker":
            set_option(layer, "name", f"../icons/{icon}")
            set_option(layer, "size", size)
            # Дубликат прежних партий: в шаблоне у части слоёв два
            # одинаковых SvgMarker подряд.
            siblings = symbol.findall("layer")
            duplicates = [
                item for item in siblings if item.get("class") == "SvgMarker"
            ]
            for extra in duplicates[1:]:
                symbol.remove(extra)
        elif layer.get("class") == "MaskMarker":
            nested = layer.find("symbol")
            for inner in nested.findall("layer"):
                if inner.get("class") == "SvgMarker":
                    set_option(inner, "name", f"../icons/{icon}")
                    set_option(inner, "size", size)


def apply_symbol_options(symbol, options):
    for option_name, value in options:
        for layer in symbol.findall("layer"):
            if layer.get("class") == "SimpleLine":
                continue
            set_option(layer, option_name, value)


def build_rules(specs, donor_rules):
    rules = ET.Element("rules", {"key": new_uuid()})
    for symbol, minimum, maximum, filter_text in specs:
        if filter_text == "donor":
            filter_text = donor_rules.find("rule").get("filter")
        rule = ET.SubElement(rules, "rule", {
            "key": new_uuid(),
            "symbol": symbol,
        })
        if minimum:
            rule.set("scalemindenom", str(minimum))
        if maximum:
            rule.set("scalemaxdenom", str(maximum))
        if filter_text:
            rule.set("filter", filter_text)
    return rules


def build_labeling(donor_labeling, specs):
    """Правила подписи по образцу донора: свои ключи и диапазоны."""
    labeling = copy.deepcopy(donor_labeling)
    rules = labeling.find("rules")
    template = None
    for rule in rules.findall("rule"):
        if rule.find("settings") is not None:
            template = rule
            break
    if template is None:
        raise SystemExit("у донора подписей нет правила с настройками")
    new_rules = ET.Element("rules", {"key": rules.get("key") or new_uuid()})
    for minimum, maximum in specs:
        rule = copy.deepcopy(template)
        rule.set("key", new_uuid())
        rule.attrib.pop("filter", None)
        for name, value in (("scalemindenom", minimum),
                            ("scalemaxdenom", maximum)):
            rule.attrib.pop(name, None)
            if value:
                rule.set(name, str(value))
        new_rules.append(rule)
    labeling.remove(rules)
    labeling.append(new_rules)
    return labeling


def icon_layer(donor, spec):
    element = copy.deepcopy(donor)
    element.set("hasScaleBasedVisibilityFlag", "1")
    element.set("minScale", str(spec["scale"]))
    element.set("maxScale", "0")
    element.set("labelsEnabled", "1" if spec["labels"] else "0")
    if spec["icon"]:
        set_icon(element.find("renderer-v2/symbols/symbol"),
                 spec["icon"], spec["size"])
    renderer = element.find("renderer-v2")
    donor_rules = renderer.find("rules")
    rules = build_rules(
        [("0", None, spec["scale"], None)], donor_rules,
    )
    renderer.remove(donor_rules)
    renderer.append(rules)
    if spec["labels"]:
        label_element = spec.get("label_donor_element")
        donor_labeling = (
            label_element if label_element is not None else donor
        ).find("labeling")
        labeling = build_labeling(donor_labeling, spec["labels"])
        old = element.find("labeling")
        element.remove(old)
        element.append(labeling)
    else:
        # Подписи выключены: правила донора могут выходить за видимость
        # нового слоя, поэтому оставляем одно правило по его диапазону.
        labeling = element.find("labeling")
        if labeling is not None and labeling.get("type") == "rule-based":
            rebuilt = build_labeling(labeling, [(None, spec["scale"])])
            element.remove(labeling)
            element.append(rebuilt)
    fresh_layer_ids(element)
    return element


def area_layer(donor, spec):
    element = copy.deepcopy(donor)
    if spec["scale"] is not None:
        element.set("hasScaleBasedVisibilityFlag", "1")
        element.set("minScale", str(spec["scale"]))
        element.set("maxScale", "0")
    renderer = element.find("renderer-v2")
    for symbol in renderer.findall("symbols/symbol"):
        options = spec["symbol_options"].get(symbol.get("name"))
        if options:
            apply_symbol_options(symbol, options)
    donor_rules = renderer.find("rules")
    rules = build_rules(spec["rules"], donor_rules)
    renderer.remove(donor_rules)
    renderer.append(rules)
    labeling = element.find("labeling")
    if spec["labels"] is None:
        element.set("labelsEnabled", "0")
        # Правила подписи донора могут выходить за видимость нового
        # слоя: оставляем одно правило по его диапазону.
        if labeling is not None and labeling.get("type") == "rule-based":
            rebuilt = build_labeling(labeling, [(None, spec["scale"])])
            element.remove(labeling)
            element.append(rebuilt)
    elif isinstance(spec["labels"], list):
        rebuilt = build_labeling(labeling, spec["labels"])
        element.remove(labeling)
        element.append(rebuilt)
    fresh_layer_ids(element)
    return element


def set_identity(element, name, layer_id, datasource):
    element.find("id").text = layer_id
    element.find("layername").text = name
    element.find("datasource").text = datasource
    for tag in ("extent", "wgs84extent"):
        extent = element.find(tag)
        for child in extent:
            child.text = "0"


def tree_entry(name, layer_id, datasource):
    return (
        f'    <layer-tree-layer checked="Qt::Checked" legend_exp="" '
        f'providerKey="ogr" name="{name}" patch_size="0,0" '
        f'legend_split_behavior="0" id="{layer_id}" expanded="0" '
        f'source="{datasource}">\n'
        "      <customproperties>\n"
        '        <Option type="Map">\n'
        '          <Option name="expandedLegendNodes" type="invalid" />\n'
        "        </Option>\n"
        "      </customproperties>\n"
        "    </layer-tree-layer>\n"
    )


def insert_after_tree_entry(text, anchor, entry):
    position = 0
    while True:
        start = text.find("<layer-tree-layer", position)
        if start < 0:
            raise SystemExit(f"нет слоя в дереве: {anchor}")
        tag_end = text.find(">", start)
        tag = text[start:tag_end + 1]
        if f'name="{anchor}"' in tag:
            break
        position = tag_end
    closing = text.find("</layer-tree-layer>", tag_end)
    if closing < 0:
        raise SystemExit(f"не разобран слой дерева: {anchor}")
    closing += len("</layer-tree-layer>")
    line_end = text.find("\n", closing) + 1
    return text[:line_end] + entry + text[line_end:]


def build_all(text):
    specs = ICON_LAYERS + AREA_LAYERS
    donors = donor_elements(
        text,
        {spec["donor"] for spec in specs}
        | {spec["label_donor"] for spec in specs if spec.get("label_donor")},
    )
    for spec in specs:
        if spec.get("label_donor"):
            spec["label_donor_element"] = donors[spec["label_donor"]]
        spec["kind"] = "icon" if spec in ICON_LAYERS else "area"
    for spec in specs:
        donor = donors[spec["donor"]]
        if spec["kind"] == "icon":
            element = icon_layer(donor, spec)
        else:
            element = area_layer(donor, spec)
        datasource = (
            f"./vector/{spec['file']}.sqlite|layerid=0|"
            f"geometrytype={element.get('wkbType')}"
        )
        layer_id = make_id(spec["slug"])
        set_identity(element, spec["name"], layer_id, datasource)
        spec["layer_id"] = layer_id
        spec["datasource"] = datasource
        spec["element"] = element
    return specs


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

    specs = build_all(text)
    for spec in specs:
        if f"<layername>{spec['name']}</layername>" in text:
            raise SystemExit(f"слой уже есть: {spec['name']}")

    # Блоки maplayer — в конец projectlayers, порядок в дереве задаёт
    # layer-tree-layer.
    closing = text.find("</projectlayers>")
    if closing < 0:
        raise SystemExit("нет </projectlayers>")
    blocks = "".join(
        "    " + ET.tostring(spec["element"], encoding="unicode") + "\n"
        for spec in specs
    )
    text = text[:closing] + blocks + text[closing:]

    for spec in specs:
        text = insert_after_tree_entry(
            text, spec["after"],
            tree_entry(spec["name"], spec["layer_id"], spec["datasource"]),
        )

    layerorder = text.find("</layerorder>")
    if layerorder < 0:
        raise SystemExit("нет </layerorder>")
    items = "".join(
        f'    <layer id="{spec["layer_id"]}" />\n' for spec in specs
    )
    text = text[:layerorder] + items + text[layerorder:]

    temporary = output.with_suffix(output.suffix + ".new")
    with zipfile.ZipFile(
        temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=9,
    ) as archive:
        for name in names:
            data = text.encode("utf-8") if name == qgs_name else others[name]
            archive.writestr(name, data)
    temporary.replace(output)
    print(f"слоёв добавлено: {len(specs)} -> {output}")


if __name__ == "__main__":
    main()
