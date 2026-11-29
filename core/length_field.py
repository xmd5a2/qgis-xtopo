"""Длина линии для фильтров рендерера и подписей изолиний.

QGIS-выражение `$length` считает длину по эллипсоиду для каждого объекта
в кадре.  У изолиний это сотни тысяч вершин, и длина считается дважды:
в фильтре правила рендерера и в выражении подписи.  Поле ``len_m``
считается один раз при подготовке и повторяет `$length`.

Значение совпадает с `$length` в контексте подписей: длина по
эллипсоиду WGS84 в метрах.  Фильтры рендерера с этим полем уходят в SQL,
и провайдер читает только подходящие объекты.

Метрика определена только там, где она определена в QGIS: ``$length`` —
для линий, ``$perimeter`` — для площадей, у точки оба равны NULL.  Поэтому
у точек длина не считается вовсе, а в файле, где есть только точки, поля
``len_m`` не появляется.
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
    """Длина линии OGR в метрах; у точки и площади — None.

    `$length` в QGIS считают только для линий: у точки и площади он
    NULL, поэтому и в поле метрики у них пусто.
    """
    shape = _geometry(geometry)
    if shape is None or shape.constGet().dimension() != 1:
        return None
    return float(area.measureLength(shape))


def perimeter_meters(geometry, area):
    """Периметр полигона OGR в метрах; у линии и точки — None.

    `$perimeter` в QGIS считают только для площадей: у линии и точки он
    NULL.
    """
    shape = _geometry(geometry)
    if shape is None or shape.constGet().dimension() != 2:
        return None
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

    У объектов, у которых метрика не определена (точка у длины, линия у
    периметра), поле пустое.  Если таких объектов нет ни одного, поле
    вовсе не создаётся: в файле из точек длины делать нечего.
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
            # У точек метрики нет по определению, поэтому «поле есть у
            # всех» проверяется только для линий (длина) и полигонов
            # (периметр).  Иначе частично заполненное поле после
            # прерванной сборки никогда не досчитается.
            missing = 0
            for feature in layer:
                geometry = feature.GetGeometryRef()
                if geometry is None:
                    continue
                dimension = geometry.GetDimension()
                wanted = 1 if field == LENGTH_FIELD else 2
                if dimension != wanted:
                    continue
                if not feature.IsFieldSetAndNotNull(index):
                    missing += 1
            if not missing:
                return False
        else:
            create_field(layer, field)
            index = layer.GetLayerDefn().GetFieldIndex(field)

        area = distance_area(layer)
        measured = 0
        layer.StartTransaction()
        try:
            layer.ResetReading()
            for feature in layer:
                value = measure(feature.GetGeometryRef(), area)
                if value is None:
                    feature.SetFieldNull(index)
                else:
                    feature.SetField(index, value)
                    measured += 1
                layer.SetFeature(feature)
            layer.CommitTransaction()
        except Exception:
            layer.RollbackTransaction()
            raise
        if not measured:
            # Метрики нет ни у одного объекта: поле лишнее, убираем.
            layer.DeleteField(index)
            return False
        return True
    finally:
        dataset = None
