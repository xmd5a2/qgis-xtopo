"""Поля, которые шаблон иначе считает в каждом кадре.

QGIS пересчитывает `$length`, `$perimeter` и `raster_value` для каждого
объекта в каждом кадре.  Значения зависят только от данных и DEM, поэтому
считаются один раз при подготовке, а шаблон читает обычные поля.  Длина и
периметр совпадают с `$length`/`$perimeter` (эллипсоид WGS84, метры),
высота — с прежним полем-выражением `ele_calc`.

Флаги `overlay_*` сюда не входят: замена фильтра `try(overlay_within(...))`
на поле меняет раскладку QGIS при коллизиях подписей, хотя значения те же
(проверено A/B по пикселям).

Повторный вызов на готовых данных ничего не меняет.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cpu, length_field

# Линейные слои, у которых `$length` стоит в фильтрах рендерера или в
# размере подписи.  Имя файла без расширения.
LENGTH_LAYERS = (
    "power_line_dissolved",
    "cliff",
    "cliff_lines",
    "stream_smoothed",
    "river_smoothed",
    "river_intermittent_smoothed",
    "ridge",
    "ridge_simpl_smoothed",
    "bay_polygon_names",
    "strait_skel",
    "strait",
    "valley",
    "wetland_names",
    "glacier_names",
    "track",
)

# Полигональные слои с `$perimeter`.
PERIMETER_LAYERS = ("spoil_heap",)

# Высоты по DEM: шаблон брал их полем-выражением `ele_calc`.
ELEVATION_FIELD = "ele_calc_dem"
ELEVATION_EXPRESSION = (
    "IF(layer_property('merged_dem','id') IS NULL,-9999,"
    "raster_value('merged_dem',1,$geometry))"
)
ELEVATION_LAYERS = (
    "peak",
    "hill",
    "volcano_centroids",
    "volcano_dirt_centroids",
    "mountain_pass",
)

INTEGER = "integer"
REAL = "real"


def ensure_render_fields(config, cancel=None):
    """Считает все поля для шаблона; возвращает имена обновлённых слоёв."""
    changed = []
    changed.extend(_measure_fields(Path(config.vector_dir), cancel))
    changed.extend(_elevation_fields(config, cancel))
    return changed


def _measure_fields(vector_dir, cancel):
    """Длина линий и периметр полигонов по эллипсоиду WGS84."""
    jobs = []
    for name in LENGTH_LAYERS:
        path = vector_dir / f"{name}.sqlite"
        if path.exists():
            jobs.append((path, length_field.LENGTH_FIELD,
                         length_field.length_meters))
    for name in PERIMETER_LAYERS:
        path = vector_dir / f"{name}.sqlite"
        if path.exists():
            jobs.append((path, length_field.PERIMETER_FIELD,
                         length_field.perimeter_meters))
    if not jobs:
        return []

    def run(job):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        from . import gdal_log

        path, field, measure = job
        gdal_log.LOG.install()
        try:
            if length_field.add_measured_field(path, field, measure):
                return path.stem
            return None
        finally:
            gdal_log.LOG.restore()

    changed = []
    workers = min(cpu.cpu_workers(limit=4), len(jobs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for name in pool.map(run, jobs):
            if name:
                changed.append(name)
    return changed


def _elevation_fields(config, cancel):
    """Высота точки по DEM — вместо `raster_value` в каждом кадре."""
    from qgis.core import QgsMapLayerStore, QgsRasterLayer, QgsVectorLayer

    vector_dir = Path(config.vector_dir)
    targets = [
        name for name in ELEVATION_LAYERS
        if (vector_dir / f"{name}.sqlite").exists()
        and not has_values(vector_dir / f"{name}.sqlite", ELEVATION_FIELD)
    ]
    if not targets:
        return []
    store = QgsMapLayerStore()
    raster = Path(config.raster_dir) / "merged_dem.tif"
    if raster.exists():
        layer = QgsRasterLayer(str(raster), "merged_dem")
        if layer.isValid():
            store.addMapLayer(layer)
    changed = []
    for name in targets:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        path = vector_dir / f"{name}.sqlite"
        layer = QgsVectorLayer(str(path), name, "ogr")
        if not layer.isValid():
            continue
        values = _evaluate(layer, store, ELEVATION_EXPRESSION, cancel)
        layer = None
        if _write_values(path, ELEVATION_FIELD, REAL, values):
            changed.append(name)
    store = None
    return changed


def has_values(path, field):
    """В поле уже есть значения у всех объектов."""
    from osgeo import gdal, ogr

    gdal.UseExceptions()
    ogr.UseExceptions()
    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
    if dataset is None:
        return False
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return False
        index = layer.GetLayerDefn().GetFieldIndex(field)
        if index < 0:
            return False
        for feature in layer:
            if not feature.IsFieldSetAndNotNull(index):
                return False
        return True
    finally:
        dataset = None


def _context(layer, store):
    """Контекст выражений без зависимости от открытого проекта."""
    from qgis.core import (
        QgsCoordinateTransformContext, QgsExpressionContext,
        QgsExpressionContextScope, QgsExpressionContextUtils,
    )

    scope = QgsExpressionContextScope()
    scope.addVariable(QgsExpressionContextScope.StaticVariable(
        "project_ellipsoid", "WGS84", True, True))
    scope.addVariable(QgsExpressionContextScope.StaticVariable(
        "_project_transform_context", QgsCoordinateTransformContext(),
        True, True))
    scope.addLayerStore(store)
    context = QgsExpressionContext()
    context.appendScope(QgsExpressionContextUtils.globalScope())
    context.appendScope(scope)
    context.appendScope(QgsExpressionContextUtils.layerScope(layer))
    return context


def _evaluate(layer, store, expression, cancel=None):
    """Значения выражения по объектам: список (fid, значение)."""
    from qgis.core import QgsExpression

    context = _context(layer, store)
    expr = QgsExpression(expression)
    expr.prepare(context)
    if expr.hasParserError():
        raise RuntimeError(expr.parserErrorString())
    values = []
    for feature in layer.getFeatures():
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        context.setFeature(feature)
        value = expr.evaluate(context)
        if expr.hasEvalError():
            raise RuntimeError(expr.evalErrorString())
        values.append((feature.id(), value))
    return values


def _write_values(path, field, kind, values):
    """Пишет поле в слой; ``None`` остаётся NULL."""
    from osgeo import gdal, ogr

    gdal.UseExceptions()
    ogr.UseExceptions()
    path = Path(path)
    if not path.exists() or not values:
        return False
    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR | gdal.OF_UPDATE)
    if dataset is None:
        return False
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return False
        index = layer.GetLayerDefn().GetFieldIndex(field)
        if index < 0:
            definition = ogr.OFTReal if kind == REAL else ogr.OFTInteger
            layer.CreateField(ogr.FieldDefn(field, definition))
            index = layer.GetLayerDefn().GetFieldIndex(field)
        layer.StartTransaction()
        try:
            for fid, value in values:
                feature = layer.GetFeature(fid)
                if feature is None:
                    continue
                if value is None:
                    feature.SetFieldNull(index)
                else:
                    feature.SetField(index, value)
                layer.SetFeature(feature)
            layer.CommitTransaction()
        except Exception:
            layer.RollbackTransaction()
            raise
        return True
    finally:
        dataset = None
