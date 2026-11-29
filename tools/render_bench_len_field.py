"""Замена `$length` на поле `len_m` в слоях изолиний — для A/B-замера.

Подключается к `tools/render_bench.py` через `--mutate`: правка живёт
только в памяти, проект не сохраняется. Правится только слои изолиний:
у рек и ручьёв поля `len_m` нет.

    tools/render_bench.py ab --project P.qgz --out /tmp/bench \\
        --variant len_field --mutate tools/render_bench_len_field.py
"""


def _replace_filters(rule):
    changed = 0
    expression = rule.filterExpression()
    if expression and "$length" in expression:
        rule.setFilterExpression(expression.replace("$length", '"len_m"'))
        changed += 1
    for child in rule.children():
        changed += _replace_filters(child)
    return changed


def _replace_labels(rule):
    changed = 0
    settings = rule.settings()
    if settings is not None:
        field = settings.fieldName
        if field and "$length" in field:
            settings.fieldName = field.replace("$length", '"len_m"')
            rule.setSettings(settings)
            changed += 1
    for child in rule.children():
        changed += _replace_labels(child)
    return changed


def mutate(project):
    filters = 0
    labels = 0
    for layer in project.mapLayers().values():
        if not layer.name().startswith("[TERRAIN] isolines"):
            continue
        renderer = layer.renderer()
        if renderer is not None and hasattr(renderer, "rootRule"):
            for rule in renderer.rootRule().children():
                filters += _replace_filters(rule)
        labeling = layer.labeling()
        if labeling is not None and hasattr(labeling, "rootRule"):
            for rule in labeling.rootRule().children():
                labels += _replace_labels(rule)
    print(f"фильтров заменено: {filters}, выражений подписей: {labels}")
