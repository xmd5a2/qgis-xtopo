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

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Имя поля с длиной линии в метрах.
LENGTH_FIELD = "len_m"
# Имя поля с периметром полигона в метрах (`$perimeter`).
PERIMETER_FIELD = "perim_m"

# Сколько объектов читается и обновляется за один заход.  Геометрии
# измеряются потоками, а значения пишутся одной командой на пачку:
# `SetFeature` переписывает объект целиком и на длинных линиях дороже
# самого измерения.
MEASURE_BATCH = 2048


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
        if index >= 0 and not _missing_measurements(layer, field, index):
            return False
        if dataset.GetDriver().GetDescription() == "SQLite":
            # Значения пишутся прямым SQL: `SetFeature` переписывает
            # геометрию каждого объекта, а на изолиниях это дороже самого
            # измерения.  OGR и SQLite не работают одновременно: открытая
            # читающая выборка не даёт зафиксировать запись, поэтому пачка
            # читается и соединение закрывается перед обновлением.
            table = layer.GetName()
            fid_column = layer.GetFIDColumn() or "rowid"
            reference = _measurement_crs(layer)
            dataset = None
            layer = None
            measured = _fill_measured_sqlite(
                path, table, fid_column, field, measure, reference,
            )
            if not measured:
                _delete_measured_field(path, field)
            return bool(measured)
        if index < 0:
            create_field(layer, field)
            layer.SyncToDisk()
            index = layer.GetLayerDefn().GetFieldIndex(field)
        measured = _fill_measured_ogr(layer, index, field, measure)
        if not measured:
            # Метрики нет ни у одного объекта: поле лишнее, убираем.
            layer.DeleteField(index)
        return bool(measured)
    finally:
        dataset = None


def _missing_measurements(layer, field, index):
    """Есть ли объекты нужной размерности без заполненной метрики.

    У точек метрики нет по определению, поэтому «поле есть у всех»
    проверяется только для линий (длина) и полигонов (периметр).  Иначе
    частично заполненное поле после прерванной сборки никогда не
    досчитается.
    """
    wanted = _measured_dimension(field)
    for feature in layer:
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        if geometry.GetDimension() != wanted:
            continue
        if not feature.IsFieldSetAndNotNull(index):
            return True
    return False


def _measurement_crs(layer):
    """Система координат слоя для потока измерения.

    ``QgsDistanceArea`` создаётся в каждом потоке своя: общий объект
    между потоками не гарантирует безопасности.  Строка СК (EPSG или
    WKT) читается из слоя один раз в главном потоке.
    """
    srs = layer.GetSpatialRef()
    if srs is not None:
        authority = srs.GetAuthorityName(None)
        code = srs.GetAuthorityCode(None)
        if authority and code:
            return f"{authority}:{code}"
        wkt = srs.ExportToWkt()
        if wkt:
            return wkt
    return "EPSG:4326"


def _distance_area_from_reference(reference):
    """``QgsDistanceArea`` по строке СК; эллипсоид тот же, что у ``$length``."""
    from qgis.core import (
        QgsCoordinateReferenceSystem, QgsCoordinateTransformContext,
        QgsDistanceArea,
    )

    crs = QgsCoordinateReferenceSystem()
    if reference.startswith("EPSG:"):
        crs.createFromString(reference)
    else:
        crs.createFromWkt(reference)
    if not crs.isValid():
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
    area = QgsDistanceArea()
    area.setSourceCrs(crs, QgsCoordinateTransformContext())
    area.setEllipsoid("WGS84")
    return area


def _measure_workers(count):
    """Сколько потоков измеряет пачку.

    ``measureLength`` освобождает GIL: на 8386 линиях 8 потоков дают
    0,46 с против 1,23 с последовательно.  Мелкие пачки делятся меньше,
    чтобы запуск потоков не стоил дороже измерения.

    Без запущенного ``QgsApplication`` QGIS-измерения в чужих потоках
    портят общий контекст PROJ (после этого проекционная длина
    возвращает NaN), поэтому в тестах и консольных вызовах измеряем в
    одном потоке.
    """
    from qgis.core import QgsApplication

    if QgsApplication.instance() is None:
        return 1
    from .cpu import cpu_workers

    return max(1, min(cpu_workers(limit=8), count // 256 or 1))


def _measured_dimension(field):
    """Размерность геометрии, у которой определена метрика."""
    return 1 if field == LENGTH_FIELD else 2


def _measure_chunk(part, measure, reference):
    area = _distance_area_from_reference(reference)
    return [
        measure(geometry, area) if geometry is not None else None
        for _fid, geometry in part
    ]


def _chunks(items, workers):
    size = max(1, (len(items) + workers - 1) // workers)
    return [items[offset:offset + size] for offset in range(0, len(items), size)]


def _quote_identifier(name):
    return '"' + str(name).replace('"', '""') + '"'


def _fill_measured_sqlite(path, table, fid_column, field, measure, reference):
    """Заполняет колонку SQLite-слоя пачками; возвращает число объектов.

    Пачка читается OGR, соединение закрывается, затем значения пишутся
    одной командой на пачку.  Память не зависит от размера слоя, а
    ``SetFeature`` не переписывает геометрию каждого объекта.
    """
    wanted = _measured_dimension(field)
    workers = _measure_workers(MEASURE_BATCH)
    statement = (
        f"UPDATE {_quote_identifier(table)} "
        f"SET {_quote_identifier(field)} = ? "
        f"WHERE {_quote_identifier(fid_column)} = ?"
    )
    connection = sqlite3.connect(str(path), timeout=30)
    measured = 0
    try:
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA journal_mode=MEMORY")
        _ensure_sqlite_field(connection, table, field)
        last = -(2 ** 63)
        pool = (
            ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
        )
        try:
            while True:
                batch, last = _read_measured_batch(
                    path, fid_column, last, wanted,
                )
                if not batch:
                    break
                values = _measure_values(
                    batch, measure, reference, pool, workers,
                )
                connection.executemany(
                    statement,
                    [
                        (value, fid)
                        for (fid, _geometry), value in zip(batch, values)
                    ],
                )
                connection.commit()
                measured += sum(value is not None for value in values)
        finally:
            if pool is not None:
                pool.shutdown()
    finally:
        connection.close()
    return measured


def _measure_values(batch, measure, reference, pool, workers):
    """Метрики пачки: в потоках или последовательно без QGIS-приложения."""
    if pool is None:
        area = _distance_area_from_reference(reference)
        return [
            measure(geometry, area) if geometry is not None else None
            for _fid, geometry in batch
        ]
    values = []
    for part in pool.map(
        lambda chunk: _measure_chunk(chunk, measure, reference),
        _chunks(batch, workers),
    ):
        values.extend(part)
    return values


def _read_measured_batch(path, fid_column, last, wanted):
    """Читает очередную пачку объектов нужной размерности.

    Возвращает ``(объекты, последний прочитанный fid)``.  Фильтр по
    ``fid_column`` идёт по первичному ключу SQLite, поэтому повторное
    открытие слоя не перебирает предыдущие строки.
    """
    from osgeo import gdal

    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
    if dataset is None:
        return [], last
    batch = []
    last_read = last
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return [], last
        if last > -(2 ** 63):
            layer.SetAttributeFilter(
                f"{_quote_identifier(fid_column)} > {int(last)}"
            )
        for feature in layer:
            last_read = feature.GetFID()
            geometry = feature.GetGeometryRef()
            if (geometry is None or geometry.IsEmpty()
                    or geometry.GetDimension() != wanted):
                continue
            batch.append((feature.GetFID(), geometry.Clone()))
            if len(batch) >= MEASURE_BATCH:
                break
    finally:
        dataset = None
    return batch, last_read


def _ensure_sqlite_field(connection, table, field):
    columns = {
        str(row[1]).lower()
        for row in connection.execute(
            f"PRAGMA table_info({_quote_identifier(table)})"
        )
    }
    if field.lower() not in columns:
        connection.execute(
            f"ALTER TABLE {_quote_identifier(table)} "
            f"ADD COLUMN {_quote_identifier(field)} FLOAT"
        )


def _delete_measured_field(path, field):
    """Убирает пустую колонку метрики, если объектов нужной размерности нет."""
    from osgeo import gdal

    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR | gdal.OF_UPDATE)
    if dataset is None:
        return
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return
        index = layer.GetLayerDefn().GetFieldIndex(field)
        if index >= 0:
            layer.DeleteField(index)
    finally:
        dataset = None


def _fill_measured_ogr(layer, index, field, measure):
    """Запасной путь для не-SQLite слоёв: прежняя запись через OGR."""
    wanted = _measured_dimension(field)
    area = distance_area(layer)
    measured = 0
    layer.StartTransaction()
    try:
        layer.ResetReading()
        for feature in layer:
            geometry = feature.GetGeometryRef()
            if (geometry is None or geometry.IsEmpty()
                    or geometry.GetDimension() != wanted):
                feature.SetFieldNull(index)
            else:
                value = measure(geometry, area)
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
    return measured
