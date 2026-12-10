"""Перенос грязевых вулканов в коричневый слой и нормализация типа.

Слой ``volcano_dirt`` в шаблоне рисуется коричневой иконкой.  В него
попадают объекты с ``volcano:type=dirt`` или ``mud_volcano``, а также
вулканы без типа, имя которых описывает грязевой вулкан.  Значения
``dirt`` и ``mud`` в подготовленном слое заменяются на основной
``mud_volcano``: исходные теги OSM не меняются, тег пишется только в
векторный слой проекта.

Перенос делается после обработки слоёв: к этому моменту у вулканов уже
есть центроиды, а шаблон читает именно ``*_centroids.sqlite``.  Порядок
операций как у ``core/peak_hills.py``: сначала объект дописывается в
целевой слой, затем удаляется из исходного, поэтому сбой не теряет
вулкан.
"""

from pathlib import Path

from . import volcano_names

SOURCE = "volcano"
SOURCE_CENTROIDS = "volcano_centroids"
TARGET = "volcano_dirt"
TARGET_CENTROIDS = "volcano_dirt_centroids"
TYPE_FIELD = "volcano:type"


def enabled(config):
    """Нужен ли шаг: запрошен слой вулканов или грязевых вулканов."""
    queries = set(getattr(config, "array_queries", None) or ())
    return bool(queries & {SOURCE, TARGET})


def _field_names(layer):
    definition = layer.GetLayerDefn()
    return {
        definition.GetFieldDefn(index).GetName().casefold(): index
        for index in range(definition.GetFieldCount())
    }


def _ensure_type_field(target):
    from osgeo import ogr

    if TYPE_FIELD.casefold() in _field_names(target):
        return
    target.CreateField(ogr.FieldDefn(TYPE_FIELD, ogr.OFTString))


def _ensure_fields(target, source_definition):
    """Добавляет в целевой слой поля исходного, которых в нём нет."""
    existing = _field_names(target)
    for index in range(source_definition.GetFieldCount()):
        definition = source_definition.GetFieldDefn(index)
        key = definition.GetName().casefold()
        if key in existing:
            continue
        target.CreateField(definition)
        existing[key] = index
    _ensure_type_field(target)


def _copy_feature(source, source_fields, target, type_value=None,
                  geometry=None):
    """Копирует объект в целевой слой, при необходимости меняя геометрию."""
    from osgeo import ogr

    definition = target.GetLayerDefn()
    target_fields = _field_names(target)
    feature = ogr.Feature(definition)
    for name, target_index in target_fields.items():
        source_index = source_fields.get(name)
        if source_index is None:
            continue
        if source.IsFieldSetAndNotNull(source_index):
            feature.SetField(target_index, source.GetField(source_index))
    if type_value is not None:
        type_index = target_fields.get(TYPE_FIELD.casefold())
        if type_index is not None:
            feature.SetField(type_index, type_value)
    shape = geometry if geometry is not None else source.GetGeometryRef()
    if shape is not None and not shape.IsEmpty():
        feature.SetGeometry(shape.Clone())
    target.CreateFeature(feature)


def _open_target(path, layer_name, source_layer, geometry_type=None):
    """Открывает целевой слой или создаёт его по схеме исходного."""
    from osgeo import ogr

    if path.exists() and path.stat().st_size > 0:
        dataset = ogr.Open(str(path), 1)
        if dataset is not None:
            layer = dataset.GetLayer(0)
            if layer is not None:
                return dataset, layer
        path.unlink(missing_ok=True)
    dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
    if dataset is None:
        raise RuntimeError(f"Cannot create {path}")
    if geometry_type is None:
        geometry_type = source_layer.GetGeomType()
        if geometry_type in (ogr.wkbUnknown, ogr.wkbNone):
            geometry_type = ogr.wkbGeometryCollection
    layer = dataset.CreateLayer(
        layer_name, source_layer.GetSpatialRef(), geometry_type
    )
    if layer is None:
        dataset = None
        raise RuntimeError(f"Cannot create {layer_name} layer in {path}")
    _ensure_fields(layer, source_layer.GetLayerDefn())
    return dataset, layer


def _id_value(feature, fields):
    index = fields.get("@id")
    if index is None:
        return ""
    value = feature.GetField(index)
    return "" if value is None else str(value)


def _target_ids(layer):
    fields = _field_names(layer)
    index = fields.get("@id")
    if index is None:
        return set()
    result = set()
    for feature in layer:
        if feature.IsFieldSetAndNotNull(index):
            result.add(str(feature.GetField(index)))
    return result


def _type_value(feature, fields):
    index = fields.get(TYPE_FIELD.casefold())
    if index is None:
        return ""
    value = feature.GetField(index)
    return "" if value is None else str(value)


def _name_indexes(fields):
    return [
        index for name, index in fields.items()
        if volcano_names.is_name_field(name)
    ]


def _classify(feature, fields, names):
    """(переносить ли, значение volcano:type для целевого слоя)."""
    raw = _type_value(feature, fields)
    if volcano_names.is_mud_type(raw):
        return True, volcano_names.normalize_mud_type(raw)
    if raw.strip():
        # Явный другой тип главнее имени и не переписывается.
        return False, raw
    for index in names:
        value = feature.GetField(index)
        if value and volcano_names.is_mud_volcano_name(value):
            return True, volcano_names.MAIN_MUD_TYPE
    return False, raw


def _collect_moves(layer, fields, names, cancel=None):
    moves = []
    identifiers = set()
    for position, feature in enumerate(layer, 1):
        if cancel is not None and position % 500 == 0 and cancel.is_set():
            raise InterruptedError("Mud volcano classification cancelled")
        move, type_value = _classify(feature, fields, names)
        if not move:
            continue
        moves.append((feature.GetFID(), feature.Clone(), type_value))
        identifier = _id_value(feature, fields)
        if identifier:
            identifiers.add(identifier)
    return moves, identifiers


def _append_moves(target, moves, source_fields, existing):
    appended = 0
    target.StartTransaction()
    try:
        for _fid, feature, type_value in moves:
            identifier = _id_value(feature, source_fields)
            if identifier and identifier in existing:
                continue
            _copy_feature(
                feature, source_fields, target, type_value=type_value
            )
            if identifier:
                existing.add(identifier)
            appended += 1
        target.CommitTransaction()
    except Exception:
        target.RollbackTransaction()
        raise
    target.SyncToDisk()
    return appended


def _delete_source(source, fids):
    if not fids:
        return
    source.StartTransaction()
    try:
        for fid in fids:
            source.DeleteFeature(fid)
        source.CommitTransaction()
    except Exception:
        source.RollbackTransaction()
        raise
    source.SyncToDisk()


def _normalize_layer(path, cancel=None):
    """Заменяет dirt/mud на mud_volcano во всём слое."""
    from osgeo import ogr

    if not path.exists():
        return 0
    dataset = ogr.Open(str(path), 1)
    if dataset is None:
        return 0
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return 0
        fields = _field_names(layer)
        index = fields.get(TYPE_FIELD.casefold())
        if index is None:
            return 0
        changed = 0
        layer.StartTransaction()
        try:
            for position, feature in enumerate(layer, 1):
                if (
                    cancel is not None
                    and position % 1000 == 0
                    and cancel.is_set()
                ):
                    raise InterruptedError(
                        "Mud volcano type normalization cancelled"
                    )
                raw = feature.GetField(index)
                raw = "" if raw is None else str(raw)
                normalized = volcano_names.normalize_mud_type(raw)
                if normalized and normalized != raw:
                    feature.SetField(index, normalized)
                    layer.SetFeature(feature)
                    changed += 1
            layer.CommitTransaction()
        except Exception:
            layer.RollbackTransaction()
            raise
        layer.SyncToDisk()
        return changed
    finally:
        dataset = None


def _centroid_geometry(geometry):
    """Точка для слоя центроидов: у точки та же, у площади — центроид."""
    if geometry is None or geometry.IsEmpty():
        return None
    if geometry.GetGeometryName() == "POINT":
        return geometry.Clone()
    result = geometry.Centroid()
    if result is None or result.IsEmpty():
        return None
    return result


def _base_centroids(moves):
    """Центроиды перенесённых объектов, если файла центроидов нет."""
    result = []
    for _fid, feature, type_value in moves:
        geometry = _centroid_geometry(feature.GetGeometryRef())
        if geometry is None:
            continue
        result.append((feature, type_value, geometry))
    return result


def _append_computed_centroids(target, features, source_fields, existing):
    appended = 0
    target.StartTransaction()
    try:
        for feature, type_value, geometry in features:
            identifier = _id_value(feature, source_fields)
            if identifier and identifier in existing:
                continue
            _copy_feature(
                feature, source_fields, target, type_value=type_value,
                geometry=geometry,
            )
            if identifier:
                existing.add(identifier)
            appended += 1
        target.CommitTransaction()
    except Exception:
        target.RollbackTransaction()
        raise
    target.SyncToDisk()
    return appended


def _move_centroids(vector, moved_ids, base_moves, base_layer, base_fields,
                    cancel=None):
    """Переносит центроиды в коричневый слой и создаёт их при отсутствии."""
    from osgeo import ogr

    source_path = vector / f"{SOURCE_CENTROIDS}.sqlite"
    target_path = vector / f"{TARGET_CENTROIDS}.sqlite"
    appended = 0
    target_dataset = None
    source_dataset = None
    try:
        if source_path.exists():
            source_dataset = ogr.Open(str(source_path), 1)
            source_layer = (
                source_dataset.GetLayer(0) if source_dataset else None
            )
            if source_layer is not None:
                fields = _field_names(source_layer)
                names = _name_indexes(fields)
                if moved_ids:
                    moves = []
                    for feature in source_layer:
                        if _id_value(feature, fields) not in moved_ids:
                            continue
                        type_value = _type_value(feature, fields)
                        if volcano_names.is_mud_type(type_value):
                            type_value = volcano_names.normalize_mud_type(
                                type_value
                            )
                        elif not type_value.strip():
                            type_value = volcano_names.MAIN_MUD_TYPE
                        moves.append(
                            (feature.GetFID(), feature.Clone(), type_value)
                        )
                else:
                    moves, identifiers = _collect_moves(
                        source_layer, fields, names, cancel=cancel
                    )
                    moved_ids.update(identifiers)
                if moves:
                    target_dataset, target_layer = _open_target(
                        target_path, TARGET_CENTROIDS, source_layer,
                        geometry_type=ogr.wkbPoint,
                    )
                    _ensure_fields(target_layer, source_layer.GetLayerDefn())
                    existing = _target_ids(target_layer)
                    appended += _append_moves(
                        target_layer, moves, fields, existing
                    )
                    _delete_source(
                        source_layer, [fid for fid, _f, _t in moves]
                    )
        elif base_moves and base_layer is not None:
            # Файла центроидов нет — строим точки по перенесённым объектам.
            features = _base_centroids(base_moves)
            if features:
                target_dataset, target_layer = _open_target(
                    target_path, TARGET_CENTROIDS, base_layer,
                    geometry_type=ogr.wkbPoint,
                )
                _ensure_fields(target_layer, base_layer.GetLayerDefn())
                existing = _target_ids(target_layer)
                appended += _append_computed_centroids(
                    target_layer, features, base_fields, existing
                )
    finally:
        target_dataset = None
        source_dataset = None
    return appended


def reclassify(config, cancel=None):
    """Переносит грязевые вулканы в ``volcano_dirt``.

    Возвращает счётчики: ``moved`` — сколько объектов классифицировано,
    ``normalized`` — у скольких исправлен тип на ``mud_volcano``,
    ``centroids`` — сколько центроидов перенесено или создано.
    """
    from osgeo import ogr

    ogr.UseExceptions()
    vector = Path(config.vector_dir)
    source_path = vector / f"{SOURCE}.sqlite"
    target_path = vector / f"{TARGET}.sqlite"
    moved_ids = set()
    base_moves = []
    normalized = 0
    source_dataset = None
    target_dataset = None
    base_layer = None
    base_fields = None
    try:
        if source_path.exists():
            source_dataset = ogr.Open(str(source_path), 1)
            if source_dataset is not None:
                source_layer = source_dataset.GetLayer(0)
                if source_layer is not None:
                    fields = _field_names(source_layer)
                    names = _name_indexes(fields)
                    base_moves, moved_ids = _collect_moves(
                        source_layer, fields, names, cancel=cancel
                    )
                    if base_moves:
                        target_dataset, target_layer = _open_target(
                            target_path, TARGET, source_layer
                        )
                        _ensure_fields(
                            target_layer, source_layer.GetLayerDefn()
                        )
                        existing = _target_ids(target_layer)
                        _append_moves(
                            target_layer, base_moves, fields, existing
                        )
                        _delete_source(
                            source_layer,
                            [fid for fid, _f, _t in base_moves],
                        )
                    base_layer = source_layer
                    base_fields = fields
        if target_path.exists():
            normalized = _normalize_layer(target_path, cancel=cancel)
        centroids = _move_centroids(
            vector, moved_ids, base_moves, base_layer, base_fields,
            cancel=cancel,
        )
        target_centroids = vector / f"{TARGET_CENTROIDS}.sqlite"
        if target_centroids.exists():
            normalized += _normalize_layer(target_centroids, cancel=cancel)
        return {
            "moved": len(moved_ids),
            "normalized": normalized,
            "centroids": centroids,
        }
    finally:
        target_dataset = None
        source_dataset = None
