"""Длина линии для фильтров рендерера и подписей изолиний.

QGIS-выражение `$length` считает длину по эллипсоиду для каждого объекта
в кадре.  У изолиний это сотни тысяч вершин, и длина считается дважды:
в фильтре правила рендерера и в выражении подписи.  Поле ``len_m``
считается один раз при подготовке и повторяет `$length`.

Значение совпадает с `$length` в контексте подписей: длина по
эллипсоиду WGS84 в метрах.  Фильтры рендерера с этим полем уходят в SQL,
и провайдер читает только подходящие объекты.
"""

from pathlib import Path

# Имя поля с длиной линии в метрах.
LENGTH_FIELD = "len_m"
# Имя поля с периметром полигона в метрах (`$perimeter`).
PERIMETER_FIELD = "perim_m"


def source_crs(layer):
    """СК слоя в виде QgsCoordinateReferenceSystem."""
    from qgis.core import QgsCoordinateReferenceSystem

    srs = layer.GetSpatialRef()
    if srs is not None:
        authority = srs.GetAuthorityName(None)
        code = srs.GetAuthorityCode(None)
        if authority and code:
            crs = QgsCoordinateReferenceSystem(f"{authority}:{code}")
            if crs.isValid():
                return crs
        crs = QgsCoordinateReferenceSystem()
        if crs.createFromWkt(srs.ExportToWkt()):
            return crs
    return QgsCoordinateReferenceSystem("EPSG:4326")


def distance_area(layer):
    """Счётчик длин для геометрий слоя.

    Слой изолиний лежит в СК DEM.  Для географической СК длина
    считается по эллипсоиду, для проекционной — плановая в её единицах.
    """
    from qgis.core import QgsCoordinateTransformContext, QgsDistanceArea

    area = QgsDistanceArea()
    area.setSourceCrs(source_crs(layer), QgsCoordinateTransformContext())
    area.setEllipsoid("WGS84")
    return area


def length_meters(geometry, area):
    """Длина линии OGR в метрах; у пустой геометрии ноль."""
    shape = _geometry(geometry)
    if shape is None:
        return 0.0
    return float(area.measureLength(shape))


def perimeter_meters(geometry, area):
    """Периметр полигона OGR в метрах; у пустой геометрии ноль."""
    shape = _geometry(geometry)
    if shape is None:
        return 0.0
    return float(area.measurePerimeter(shape))


def _geometry(geometry):
    """Геометрия QGIS из OGR или None для пустой."""
    from qgis.core import QgsGeometry

    if geometry is None or geometry.IsEmpty():
        return None
    shape = QgsGeometry()
    shape.fromWkb(bytes(geometry.ExportToWkb()))
    if shape.isEmpty():
        return None
    return shape


def create_field(layer, name=LENGTH_FIELD):
    """Добавляет поле метрики в слой, если его ещё нет."""
    from osgeo import ogr

    if layer.GetLayerDefn().GetFieldIndex(name) < 0:
        layer.CreateField(ogr.FieldDefn(name, ogr.OFTReal))
        return True
    return False


def add_length_field(path):
    """Добавляет и заполняет ``len_m`` в одном SQLite-слое.

    Значение совпадает с `$length` в контексте подписей: длина по
    эллипсоиду WGS84 в метрах.  Повторный вызов на готовом слое ничего
    не меняет.
    """
    return add_measured_field(path, LENGTH_FIELD, length_meters)


def add_perimeter_field(path):
    """Добавляет и заполняет ``perim_m`` — периметр полигона в метрах."""
    return add_measured_field(path, PERIMETER_FIELD, perimeter_meters)


def add_measured_field(path, field, measure):
    """Добавляет и заполняет поле метрикой ``measure``.

    Значение совпадает с `$length`/`$perimeter` в контексте подписей и
    фильтров: длина по эллипсоиду WGS84 в метрах.  Повторный вызов на
    готовом слое ничего не меняет.
    """
    from osgeo import gdal, ogr

    gdal.UseExceptions()
    ogr.UseExceptions()
    path = Path(path)
    if not path.exists():
        return False
    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR | gdal.OF_UPDATE)
    if dataset is None:
        return False
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return False
        index = layer.GetLayerDefn().GetFieldIndex(field)
        if index >= 0:
            for feature in layer:
                if feature.IsFieldSetAndNotNull(index):
                    return False
        else:
            create_field(layer, field)
            index = layer.GetLayerDefn().GetFieldIndex(field)

        area = distance_area(layer)
        layer.StartTransaction()
        try:
            layer.ResetReading()
            for feature in layer:
                feature.SetField(
                    index, measure(feature.GetGeometryRef(), area))
                layer.SetFeature(feature)
            layer.CommitTransaction()
        except Exception:
            layer.RollbackTransaction()
            raise
        return True
    finally:
        dataset = None
