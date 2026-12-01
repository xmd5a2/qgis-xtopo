"""Одноразовая правка шаблона: родники скрываются на обзорных масштабах.

Видимость родников зависит от уровня детализации: при LOD 2 родники
видны до 1:50000, при LOD 3 — до 1:100000, при LOD 4 — до 1:120000, при
LOD 5 и 6 — до 1:200000.  Правятся правила слоя `spring` (значки) и
фильтр его подписей; правила диапазонов от 1:200000 удаляются вместе с
своими символами.

Канонические диапазоны масштаба не меняются: границы 1:200000 и
1:300000 остаются в шаблоне у других слоёв, поэтому слоты поля `hide`
не сдвигаются и подготовленные данные остаются годными.

Скрипт одноразовый: после применения удаляется, результат остаётся в
шаблоне (см. AGENTS.md).
"""

import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "automap.qgz"

# Условия видимости значка: диапазон масштаба правила и порог по
# уровню детализации.  Диапазон 1:50000–1:100000 виден с LOD 3,
# диапазон 1:100000–1:200000 — с LOD 5 целиком и с LOD 4 только до
# 1:120000.
VISIBILITY = {
    "50000 - 100000": (
        "(@level_of_detail >= 3) AND "
        "(@map_scale >= 49999.5 AND @map_scale < 100000.5)"
    ),
    "100000 - 200000": (
        "((@level_of_detail >= 5) OR "
        "(@level_of_detail >= 4 AND @map_scale < 120000)) AND "
        "(@map_scale >= 99999.5 AND @map_scale < 200000.5)"
    ),
}

# Подпись повторяет видимость значка: без значка подпись не нужна.
LABEL_VISIBILITY = (
    "((@map_scale < 50000) "
    "OR (@level_of_detail >= 3 AND @map_scale >= 50000 "
    "AND @map_scale < 100000) "
    "OR (((@level_of_detail >= 5) OR "
    "(@level_of_detail >= 4 AND @map_scale < 120000)) "
    "AND @map_scale >= 100000 AND @map_scale < 200000))"
)

# Правила и символы диапазонов, которых больше не будет.
REMOVED_RULES = ("200000 - 300000", "300000 - 0")
REMOVED_SYMBOLS = ("3", "4")

# Последний член подавления в подписи — диапазон 1:200000–1:300000.
# Он больше не читается: подпись заканчивается на 1:200000.
LABEL_TAIL = (
    " OR (@map_scale &gt;= 200000 AND @map_scale &lt; 300000.5) "
    "AND @map_scale * 1.625 / 1000 &gt; coalesce(to_real(NULLIF("
    "array_get(string_to_array(&quot;hide&quot;, ';'), "
    "75 + @level_of_detail - 2), '')), 1e30)"
)


def escape(text):
    """Экранирование значения атрибута XML."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def rule_elements(text, start, end):
    """Элементы ``rule`` между позициями start и end."""
    return [
        match.group(0)
        for match in re.finditer(r"<rule\b[^>]*/>", text[start:end])
    ]


def set_filter(element, visibility):
    """Новый фильтр правила: видимость и прежнее подавление."""
    match = re.search(r'filter="([^"]*)"', element)
    if match is None:
        raise SystemExit("у правила нет фильтра")
    current = match.group(1)
    marker = " AND NOT ("
    position = current.find(marker)
    if position < 0:
        raise SystemExit("у правила нет подавления значка")
    suppression = current[position + len(marker):]
    new_filter = escape(visibility) + " AND NOT (" + suppression
    if new_filter.count("(") != new_filter.count(")"):
        raise SystemExit("в фильтре правила нарушен баланс скобок")
    return element[:match.start(1)] + new_filter + element[match.end(1):]


def label_filter(element):
    """Фильтр подписи с новой видимостью."""
    match = re.search(r'filter="([^"]*)"', element)
    if match is None:
        raise SystemExit("у правила нет фильтра")
    current = match.group(1)
    marker = " AND NOT ("
    position = current.find(marker)
    if position < 0:
        raise SystemExit("у правила нет подавления значка")
    suppression = current[position + len(marker):]
    new_filter = escape(LABEL_VISIBILITY) + " AND NOT (" + suppression
    if new_filter.count("(") != new_filter.count(")"):
        raise SystemExit("в фильтре подписи нарушен баланс скобок")
    return element[:match.start(1)] + new_filter + element[match.end(1):]


def remove_symbols(text, names):
    """Удалить символы правил по имени вместе с вложенными."""
    for name in names:
        pattern = re.compile(
            r"<symbol\b[^>]*name=\"" + re.escape(name) + r"\"[^>]*>"
        )
        match = pattern.search(text)
        if match is None:
            raise SystemExit(f"нет символа {name}")
        depth = 0
        position = match.start()
        while position < len(text):
            opening = text.find("<symbol ", position)
            closing = text.find("</symbol>", position)
            if closing < 0:
                raise SystemExit("символ не закрыт")
            if 0 <= opening < closing:
                depth += 1
                position = opening + len("<symbol ")
                continue
            depth -= 1
            position = closing + len("</symbol>")
            if depth == 0:
                break
        else:
            raise SystemExit(f"символ {name} не найден")
        text = text[:match.start()] + text[position:]
    return text


def remove_rule(text, element):
    """Удалить правило вместе с его строкой."""
    position = text.find(element)
    if position < 0:
        raise SystemExit("правило не найдено")
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position) + 1
    return text[:start] + text[end:]


def patch_spring(block):
    """Правила значков и подписей слоя `spring`."""
    renderer = block.find('<renderer-v2')
    if renderer < 0 or 'type="RuleRenderer"' not in block[
        renderer:block.find(">", renderer)
    ]:
        raise SystemExit("у слоя нет правил значков")
    rules_start = block.find("<rules ", renderer)
    rules_end = block.find("</rules>", rules_start)
    rules = block[rules_start:rules_end]

    patched = rules
    for element in rule_elements(rules, 0, len(rules)):
        label = re.search(r'label="([^"]*)"', element)
        title = label.group(1) if label else ""
        if title in VISIBILITY:
            patched = patched.replace(
                element, set_filter(element, VISIBILITY[title]), 1
            )
        elif title in REMOVED_RULES:
            patched = remove_rule(patched, element)
    block = block[:rules_start] + patched + block[rules_end:]

    symbols_start = block.find("<symbols>")
    symbols_end = block.find("</symbols>", symbols_start)
    symbols = remove_symbols(block[symbols_start:symbols_end], REMOVED_SYMBOLS)
    block = block[:symbols_start] + symbols + block[symbols_end:]

    labeling = block.find("<labeling")
    label_start = block.find("<rule ", labeling)
    label_end = block.find("/>", label_start) + 2
    element = block[label_start:label_end]
    if 'filter="(@map_scale &lt; 300000.5)' not in element:
        raise SystemExit("фильтр подписи не найден")
    if LABEL_TAIL not in element:
        raise SystemExit("последний член подавления подписи не найден")
    element = element.replace(LABEL_TAIL, "")
    block = block[:label_start] + label_filter(element) + block[label_end:]
    return block


def main():
    with zipfile.ZipFile(TEMPLATE) as archive:
        names = archive.namelist()
        payload = {name: archive.read(name) for name in names}

    qgs_name = next(name for name in names if name.endswith(".qgs"))
    text = payload[qgs_name].decode("utf-8")

    marker = "<layername>spring</layername>"
    position = text.find(marker)
    if position < 0:
        raise SystemExit("в шаблоне нет слоя spring")
    start = text.rfind("<maplayer", 0, position)
    end = text.find("</maplayer>", position) + len("</maplayer>")
    block = text[start:end]
    patched = patch_spring(block)
    text = text[:start] + patched + text[end:]

    payload[qgs_name] = text.encode("utf-8")
    with zipfile.ZipFile(TEMPLATE, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, payload[name], compresslevel=9)
    print("шаблон обновлён:", TEMPLATE)


if __name__ == "__main__":
    main()
