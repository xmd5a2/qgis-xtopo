#!/usr/bin/env python3
"""Пересобрать файл изолиний с полем `len_m` — для A/B-замера рендера.

Подготовка целиком не нужна: достаточно взять готовый слой изолиний,
посчитать длину каждой линии по эллипсоиду и положить её в поле `len_m`.
Файл пишется так же, как это делает плагин (SpatiaLite, индекс): порядок
линий влияет на картинку, без индекса провайдер отдаёт их в порядке
таблицы, и перекрывающиеся изолинии смешиваются иначе.

    tools/render_bench_isolines.py ИСХОДНЫЙ_РЕЗУЛЬТАТ
"""

import importlib.util
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]


def _register_package():
    spec = importlib.util.spec_from_file_location(
        "qgis_xtopo", ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["qgis_xtopo"] = module
    spec.loader.exec_module(module)
    return module


def main():
    from osgeo import gdal, ogr

    _register_package()
    from qgis_xtopo.core import length_field, spatialite

    source = Path(sys.argv[1])
    destination = source.with_name(source.stem + "_len.sqlite")

    gdal.UseExceptions()
    ogr.UseExceptions()
    gdal.SetConfigOption("OGR_SQLITE_SYNCHRONOUS", "OFF")

    dataset = ogr.Open(str(source))
    layer = dataset.GetLayer(0)
    definition = layer.GetLayerDefn()
    names = [definition.GetFieldDefn(index).GetName()
             for index in range(definition.GetFieldCount())]

    destination.unlink(missing_ok=True)
    output = ogr.GetDriverByName("SQLite").CreateDataSource(
        str(destination), options=list(spatialite.CREATION_OPTIONS))
    target = output.CreateLayer(
        "isolines", layer.GetSpatialRef(), ogr.wkbLineString)
    for name in names:
        target.CreateField(definition.GetFieldDefn(names.index(name)))
    length_field.create_field(target)
    area = length_field.distance_area(layer)
    target_defn = target.GetLayerDefn()
    target.StartTransaction()
    count = 0
    for feature in layer:
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        item = ogr.Feature(target_defn)
        for name in names:
            item.SetField(name, feature.GetField(name))
        item.SetGeometry(geometry)
        item.SetField(
            length_field.LENGTH_FIELD,
            length_field.length_meters(geometry, area),
        )
        target.CreateFeature(item)
        item = None
        count += 1
    target.CommitTransaction()
    output = None
    dataset = None
    print(f"{destination}: {count} линий с полем "
          f"{length_field.LENGTH_FIELD}")


if __name__ == "__main__":
    main()
