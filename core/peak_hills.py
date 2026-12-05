"""Пики ниже 10 м превращаются в холмы.

Тег ``ele`` у вершины меньше десяти метров означает, что перед нами не
горный пик, а холм.  Такие точки переносятся из ``peak.sqlite`` в
``hill.sqlite`` с ``natural=hill``: слой пиков не подписывает их
треугольником вершины, а слой холмов даёт обычный значок холма.  Если
файла холмов в охвате не было, он создаётся по схеме слоя пиков.
"""

import re
from pathlib import Path

from . import i18n

LOW_PEAK_MAX_ELE = 10.0
PEAK_FILE = "peak.sqlite"
HILL_FILE = "hill.sqlite"


def _parse_ele(value):
    """Первое число из тега высоты: ``8``, ``8 м``, ``-3.5``."""
    if value is None:
        return None
    match = re.search(r"[-+]?\d+(?:[.,]\d+)?", str(value))
    if match is None:
        return None
    try:
        return float(match.group(0).replace(",", "."))
    except ValueError:
        return None


def _field_names(layer):
    definition = layer.GetLayerDefn()
    return {
        definition.GetFieldDefn(index).GetName().lower(): index
        for index in range(definition.GetFieldCount())
    }


def _ensure_fields(target, source_definition):
    """Добавляет в целевой слой поля пиков, которых в нём нет."""
    from osgeo import ogr

    existing = {
        target.GetLayerDefn().GetFieldDefn(index).GetName().lower()
        for index in range(target.GetLayerDefn().GetFieldCount())
    }
    for index in range(source_definition.GetFieldCount()):
        definition = source_definition.GetFieldDefn(index)
        if definition.GetName().lower() in existing:
            continue
        target.CreateField(definition)
        existing.add(definition.GetName().lower())
    if "natural" not in existing:
        target.CreateField(ogr.FieldDefn("natural", ogr.OFTString))


def _copy_feature(source, source_fields, target):
    """Копирует объект пика в слой холмов и ставит natural=hill."""
    from osgeo import ogr

    definition = target.GetLayerDefn()
    target_feature = ogr.Feature(definition)
    target_fields_by_name = {
        definition.GetFieldDefn(index).GetName().lower(): index
        for index in range(definition.GetFieldCount())
    }
    for name, target_index in target_fields_by_name.items():
        source_index = source_fields.get(name)
        if source_index is None:
            continue
        if source.IsFieldSetAndNotNull(source_index):
            target_feature.SetField(target_index, source.GetField(source_index))
    target_feature.SetField(target_fields_by_name["natural"], "hill")
    target_feature.SetGeometry(source.GetGeometryRef().Clone())
    target.CreateFeature(target_feature)


def _open_hill(path, peak_layer):
    from osgeo import ogr

    if path.exists() and path.stat().st_size > 0:
        try:
            dataset = ogr.Open(str(path), 1)
        except RuntimeError:
            dataset = None
        if dataset is not None:
            layer = dataset.GetLayer(0)
            if layer is not None:
                return dataset, layer, False
    path.unlink(missing_ok=True)
    driver = ogr.GetDriverByName("SQLite")
    dataset = driver.CreateDataSource(str(path))
    if dataset is None:
        raise RuntimeError(f"Cannot create {path}")
    layer = dataset.CreateLayer(
        "hill", peak_layer.GetSpatialRef(), ogr.wkbPoint,
    )
    if layer is None:
        dataset = None
        raise RuntimeError(f"Cannot create hill layer in {path}")
    return dataset, layer, True


def convert_low_peaks(config, progress=None, cancel=None):
    """Переносит пики с ``ele`` < 10 м в слой холмов.

    Возвращает число перенесённых объектов.  Сначала объекты дописываются
    в ``hill.sqlite``, затем удаляются из ``peak.sqlite``: сбой между
    шагами оставит дубликат, но не потеряет вершину.
    """
    report = progress or (lambda message: None)
    peak_path = Path(config.vector_dir) / PEAK_FILE
    if not peak_path.exists():
        return 0

    from osgeo import ogr

    ogr.UseExceptions()
    source = ogr.Open(str(peak_path), 1)
    if source is None:
        return 0
    hill_dataset = None
    try:
        peak_layer = source.GetLayer(0)
        if peak_layer is None:
            return 0
        fields = _field_names(peak_layer)
        ele_index = fields.get("ele")
        if ele_index is None:
            return 0

        low = []
        fids = []
        for index, feature in enumerate(peak_layer, 1):
            if (
                cancel is not None
                and index % 500 == 0
                and cancel.is_set()
            ):
                raise InterruptedError("Preparation cancelled")
            if not feature.IsFieldSetAndNotNull(ele_index):
                continue
            value = _parse_ele(feature.GetField(ele_index))
            if value is None or value >= LOW_PEAK_MAX_ELE:
                continue
            fids.append(feature.GetFID())
            low.append(feature.Clone())
        if not low:
            return 0

        hill_dataset, hill_layer, _created = _open_hill(
            Path(config.vector_dir) / HILL_FILE, peak_layer,
        )
        _ensure_fields(hill_layer, peak_layer.GetLayerDefn())
        hill_layer.StartTransaction()
        try:
            for feature in low:
                _copy_feature(feature, fields, hill_layer)
            hill_layer.CommitTransaction()
        except Exception:
            hill_layer.RollbackTransaction()
            raise

        peak_layer.StartTransaction()
        try:
            for fid in fids:
                peak_layer.DeleteFeature(fid)
            peak_layer.CommitTransaction()
        except Exception:
            peak_layer.RollbackTransaction()
            raise
        report(i18n.trf("Пики ниже 10 м: {} → холмы", len(low)))
        return len(low)
    finally:
        hill_dataset = None
        source = None
