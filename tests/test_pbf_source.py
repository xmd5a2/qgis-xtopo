import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qgis_xtopo.core import osmium_tool
from qgis_xtopo.core.bbox import BBox
from qgis_xtopo.core.config import Config
from qgis_xtopo.core.pbf_source import (
    QueryIndex, _apply_spatial_filter, _count_features, _filter_delivered,
    parse_tags, prepare_dataset,
)


class PbfSourceTest(unittest.TestCase):
    def test_count_features_uses_passed_bbox(self):
        """Счётчик не должен искать bbox в области видимости."""

        class _EmptyDataset:
            def GetNextFeature(self, include_layer=True):
                return None, None

        counts = _count_features(
            _EmptyDataset(), {}, QueryIndex({}), None,
            BBox(1.0, 2.0, 3.0, 4.0), None, None, False, set(),
        )
        self.assertEqual(counts["total"], 0)
        self.assertTrue(counts["delivered"])

    def test_json_tags(self):
        tags = parse_tags('{"natural":"water","name:ru":"Озеро"}')
        self.assertEqual(tags["natural"], "water")
        self.assertEqual(tags["name:ru"], "Озеро")

    def test_hstore_tags(self):
        tags = parse_tags('"natural"=>"water","name:ru"=>"Озеро","surface"=>"asphalt"')
        self.assertEqual(tags["natural"], "water")
        self.assertEqual(tags["name:ru"], "Озеро")
        self.assertEqual(tags["surface"], "asphalt")

    def test_hstore_escapes(self):
        text = r'''"name"=>"D\"Or","int_name"=>"Principat d\'Andorra"'''
        tags = parse_tags(text)
        self.assertEqual(tags["name"], 'D"Or')
        self.assertEqual(tags["int_name"], "Principat d'Andorra")

    def test_osm_config_keeps_ele(self):
        from qgis_xtopo.core.pbf_source import ensure_osm_config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="osm",
                bbox="1,2,3,4",
            )
            config.ensure_directories()
            path = ensure_osm_config(config)
            self.assertTrue(path.exists())
            lines = path.read_text(encoding="utf-8").splitlines()
            ignore_lines = [
                line for line in lines if line.startswith("ignore=")
            ]
            self.assertTrue(ignore_lines)
            for ignore in ignore_lines:
                keys = [
                    item.strip()
                    for item in ignore[len("ignore="):].split(",")
                ]
                lowered = {item.lower() for item in keys}
                # area и fixme читают запросы: они не должны выпадать
                # ни в одной секции, не только в [points].
                self.assertNotIn("ele", lowered)
                self.assertNotIn("area", lowered)
                self.assertNotIn("fixme", lowered)

    def test_closed_coastline_config_keeps_other_polygons(self):
        """Для дополнительного прохода flatten только ключи островов."""
        from qgis_xtopo.core.pbf_source import _closed_coastline_osm_config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="osm",
                bbox="1,2,3,4",
            )
            config.ensure_directories()
            path = _closed_coastline_osm_config(config)
            self.assertTrue(path.exists())
            polygon_lines = [
                line for line in path.read_text(
                    encoding="utf-8").splitlines()
                if line.startswith("closed_ways_are_polygons=")
            ]
            self.assertTrue(polygon_lines)
            tokens = {
                token.strip()
                for token in polygon_lines[0].split("=", 1)[1].split(",")
            }
            # Закрытые береговые контуры с этими ключами — ещё не суша.
            self.assertNotIn("natural", tokens)
            self.assertNotIn("place", tokens)
            self.assertNotIn("boundary", tokens)
            # Остальные площадные ключи не должны попасть в lines.
            self.assertIn("building", tokens)
            self.assertIn("landuse", tokens)

    def test_osm_config_adds_area_man_made(self):
        from qgis_xtopo.core.osm_convert import AREA_MAN_MADE
        from qgis_xtopo.core.pbf_source import ensure_osm_config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="osm",
                bbox="1,2,3,4",
            )
            config.ensure_directories()
            path = ensure_osm_config(config)
            text = path.read_text(encoding="utf-8")
            line = next(
                line for line in text.splitlines()
                if line.startswith("closed_ways_are_polygons=")
            )
            tokens = [
                item.strip() for item in line.split("=", 1)[1].split(",")
            ]
            # Существующие площадные ключи не потеряны.
            self.assertIn("building", tokens)
            self.assertIn("highway=platform", tokens)
            for value in AREA_MAN_MADE:
                self.assertIn(f"man_made={value}", tokens)
            self.assertIn("power=plant", tokens)
            self.assertIn("waterway=riverbank", tokens)
            self.assertIn("building:part", tokens)
            self.assertEqual(len(tokens), len(set(tokens)))
            # Повторный вызов не дублирует пары.
            self.assertEqual(
                text, ensure_osm_config(config).read_text(encoding="utf-8")
            )

    def test_osm_config_creates_polygon_line_without_system_config(self):
        from qgis_xtopo.core.pbf_source import ensure_osm_config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="osm",
                bbox="1,2,3,4",
            )
            config.ensure_directories()
            with mock.patch(
                "qgis_xtopo.core.pbf_source._system_osm_config",
                return_value=None,
            ):
                path = ensure_osm_config(config)
            text = path.read_text(encoding="utf-8")
            line = next(
                line for line in text.splitlines()
                if line.startswith("closed_ways_are_polygons=")
            )
            tokens = [
                item.strip() for item in line.split("=", 1)[1].split(",")
            ]
            self.assertIn("building", tokens)
            self.assertIn("man_made=storage_tank", tokens)
            self.assertIn("man_made=bunker_silo", tokens)
            # Запасной конфиг обязан описывать все секции драйвера, иначе
            # в lines/multipolygons нет osm_id/osm_way_id и объекты теряются.
            for section in (
                "[points]", "[lines]", "[multipolygons]",
                "[multilinestrings]", "[other_relations]",
            ):
                self.assertIn(section, text)

    def test_kind_without_osm_way_id_field(self):
        """Отсутствие osm_way_id в конфиге не должно бросать KeyError."""
        from osgeo import ogr

        from qgis_xtopo.core.pbf_source import _kind_for_layer

        dataset = ogr.GetDriverByName("Memory").CreateDataSource("x")
        layer = dataset.CreateLayer("multipolygons", None, ogr.wkbPolygon)
        feature = ogr.Feature(layer.GetLayerDefn())
        self.assertEqual(
            _kind_for_layer("multipolygons", feature, internal={}),
            "relation",
        )
        dataset = None

    def test_all_tags_is_read_without_other_tags(self):
        """all_tags=yes в osmconf.ini не должен лишать объекты тегов."""
        from osgeo import ogr

        from qgis_xtopo.core.pbf_source import _feature_properties

        dataset = ogr.GetDriverByName("Memory").CreateDataSource("x")
        layer = dataset.CreateLayer("points", None, ogr.wkbPoint)
        for name in ("osm_id", "all_tags"):
            layer.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetField("osm_id", "1")
        feature.SetField(
            "all_tags", '"natural"=>"peak","ele"=>"1234","name"=>"P"')
        properties = _feature_properties(
            feature, layer.GetLayerDefn(), "node")
        self.assertEqual(properties["natural"], "peak")
        self.assertEqual(properties["ele"], "1234")
        self.assertEqual(properties["name"], "P")
        dataset = None

    def test_query_index(self):
        index = QueryIndex({
            "water": 'way["natural"="water"]["intermittent"!="yes"];',
            "peak": 'node["natural"="peak"];',
        })
        self.assertEqual(index.matching_names("way", {"natural": "water"}), {"water"})
        self.assertEqual(index.matching_names("node", {"natural": "peak"}), {"peak"})
        self.assertEqual(
            index.matching_names("way", {"natural": "water", "intermittent": "yes"}),
            set(),
        )


    def test_query_index_simple_and_exists(self):
        index = QueryIndex({
            "water": 'way["natural"="water"];',
            "any_building": 'way["building"];',
            "river": 'way["natural"="water"]["waterway"="river"];',
            "peak": 'node["natural"="peak"];',
        })
        # Одно условие: объект подходит по самому значению поля.
        self.assertEqual(
            index.matching_names("way", {"natural": "water"}), {"water"}
        )
        # Условие «поле есть»: подходит любое непустое значение.
        self.assertEqual(
            index.matching_names("way", {"building": "house"}),
            {"any_building"},
        )
        # Два условия: второе проверяется отдельно от первого.
        self.assertEqual(
            index.matching_names(
                "way", {"natural": "water", "waterway": "river"},
            ),
            {"water", "river"},
        )
        self.assertEqual(
            index.matching_names(
                "way", {"natural": "water", "waterway": "stream"},
            ),
            {"water"},
        )
        # Вид объекта различает запросы.
        self.assertEqual(
            index.matching_names("node", {"natural": "water"}), set()
        )

    def test_filter_extent_expands_bbox(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.pbf_source import _filter_extent

        bbox = BBox(9.0, 46.0, 9.1, 46.1)
        min_x, min_y, max_x, max_y = _filter_extent(bbox)
        self.assertLess(min_x, bbox.lon_min)
        self.assertGreater(max_x, bbox.lon_max)
        self.assertLess(min_y, bbox.lat_min)
        self.assertGreater(max_y, bbox.lat_max)
        # Запас одинаков со всех сторон
        self.assertAlmostEqual(bbox.lon_min - min_x, bbox.lat_min - min_y, 6)
        self.assertAlmostEqual(bbox.lon_min - min_x, max_y - bbox.lat_max, 6)

    def test_filter_extent_margin_grows_with_bbox(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.pbf_source import _filter_extent

        small = _filter_extent(BBox(9.0, 46.0, 9.01, 46.01))
        large = _filter_extent(BBox(9.0, 46.0, 10.0, 47.0))
        self.assertGreater(
            large[2] - large[0], small[2] - small[0]
        )

    def test_spatial_filter_uses_gdal_argument_order(self):
        """Углы фильтра передаются в порядке GDAL (minx, miny, maxx, maxy)."""
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.pbf_source import _filter_extent

        bbox = BBox(9.0, 46.0, 9.1, 46.1)
        min_x, min_y, max_x, max_y = _filter_extent(bbox)
        self.assertLess(min_x, min_y)
        self.assertLess(max_x, max_y)


class SourceFieldsTest(unittest.TestCase):
    """В источник пишутся только поля, нужные рецепту слоя."""

    def test_building_keeps_style_fields_and_names(self):
        from qgis_xtopo.core import query_recipes
        from qgis_xtopo.core.pbf_source import _source_properties

        allowed = query_recipes.source_fields("building")
        self.assertIsNotNone(allowed)
        properties = {
            "building": "yes",
            "name": "Дом",
            "name:en": "House",
            "ref": "1",
            "roof:shape": "gabled",
            "@id": "way/1",
            "@type": "way",
        }
        filtered = _source_properties(properties, allowed)
        self.assertIn("building", filtered)
        self.assertIn("name:en", filtered)
        self.assertIn("ref", filtered)
        self.assertIn("@id", filtered)
        self.assertIn("@type", filtered)
        self.assertNotIn("roof:shape", filtered)

    def test_highway_keeps_split_and_integrity_fields(self):
        from qgis_xtopo.core import query_recipes

        allowed = query_recipes.source_fields("highway_main")
        for name in (
            "highway", "highway_integrity", "layer", "oneway", "junction",
            "surface", "smoothness", "tracktype",
        ):
            self.assertIn(name, allowed, name)

    def test_recipe_without_field_preset_is_not_filtered(self):
        from qgis_xtopo.core import query_recipes

        # Barrier сохраняется без набора полей: стиль может читать любое.
        self.assertIsNone(query_recipes.source_fields("barrier"))
        self.assertIsNone(query_recipes.source_fields("railway_all"))

    def test_industrial_keeps_landuse_and_names(self):
        from qgis_xtopo.core import query_recipes

        from qgis_xtopo.core.pbf_source import _source_properties

        allowed = query_recipes.source_fields("industrial")
        self.assertIsNotNone(allowed)
        filtered = _source_properties({
            "landuse": "industrial", "name": "ТЭЦ",
            "name:en": "Power plant", "phone": "123",
        }, allowed)
        self.assertIn("landuse", filtered)
        self.assertIn("name", filtered)
        self.assertIn("name:en", filtered)
        self.assertNotIn("phone", filtered)


class CleanGeometryTest(unittest.TestCase):
    """Пустые части составной геометрии не должны попадать в слой."""

    def _geometry(self, wkt):
        from osgeo import ogr

        return ogr.CreateGeometryFromWkt(wkt)

    def test_empty_parts_are_dropped(self):
        from qgis_xtopo.core.pbf_source import _clean_geometry

        geometry = self._geometry(
            "GEOMETRYCOLLECTION(POLYGON EMPTY,"
            "LINESTRING(7.4 46.9,7.41 46.91))"
        )
        cleaned = _clean_geometry(geometry)
        self.assertEqual(cleaned.GetGeometryName(), "LINESTRING")

    def test_collection_of_several_parts_is_kept(self):
        from qgis_xtopo.core.pbf_source import _clean_geometry

        geometry = self._geometry(
            "GEOMETRYCOLLECTION(LINESTRING(7.4 46.9,7.41 46.91),"
            "LINESTRING(7.42 46.92,7.43 46.93))"
        )
        cleaned = _clean_geometry(geometry)
        self.assertEqual(cleaned.GetGeometryName(), "GEOMETRYCOLLECTION")
        self.assertEqual(cleaned.GetGeometryCount(), 2)

    def test_mixed_parts_stay_a_collection(self):
        from qgis_xtopo.core.pbf_source import _clean_geometry

        geometry = self._geometry(
            "GEOMETRYCOLLECTION(LINESTRING(7.4 46.9,7.41 46.91),"
            "POLYGON((7.42 46.92,7.43 46.92,7.43 46.93,7.42 46.92,7.42 46.92)))"
        )
        cleaned = _clean_geometry(geometry)
        self.assertEqual(cleaned.GetGeometryName(), "GEOMETRYCOLLECTION")
        self.assertEqual(cleaned.GetGeometryCount(), 2)

    def test_fully_empty_collection_is_dropped(self):
        from qgis_xtopo.core.pbf_source import _clean_geometry

        geometry = self._geometry("GEOMETRYCOLLECTION(POLYGON EMPTY)")
        self.assertIsNone(_clean_geometry(geometry))

    def test_part_without_points_is_dropped(self):
        """Полигон с нулём точек: IsEmpty() у него ложно."""
        from qgis_xtopo.core.pbf_source import _clean_geometry

        geometry = self._geometry(
            "GEOMETRYCOLLECTION(POLYGON EMPTY,"
            "LINESTRING(7.4 46.9,7.41 46.91))"
        )
        cleaned = _clean_geometry(geometry)
        self.assertEqual(cleaned.GetGeometryName(), "LINESTRING")
        self.assertEqual(cleaned.GetPointCount(), 2)

    def test_plain_geometry_is_unchanged(self):
        from qgis_xtopo.core.pbf_source import _clean_geometry

        geometry = self._geometry(
            "POLYGON((7.4 46.9,7.41 46.9,7.41 46.91,7.4 46.91,7.4 46.9))"
        )
        self.assertIs(_clean_geometry(geometry), geometry)


class GdalVersionTest(unittest.TestCase):
    """На старом GDAL нужна явная ошибка, а не тихая потеря объектов."""

    def test_old_gdal_gives_a_clear_error(self):
        from qgis_xtopo.core import pbf_source

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "extract.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            with mock.patch.object(
                pbf_source, "_dataset_reading_supported", return_value=False,
            ):
                with self.assertRaises(pbf_source.PbfError) as context:
                    pbf_source.prepare_dataset(
                        config, BBox(43.8, 41.7, 44.2, 42.0), ["peak"],
                        query_texts={"peak": 'node["natural"="peak"];'},
                        sources=[str(source)],
                    )
        self.assertIn("3.6", str(context.exception))


class PbfFastBoundsTest(unittest.TestCase):
    """Разбор protobuf проверяет границы буфера."""

    def test_truncated_varint(self):
        from qgis_xtopo.core.pbf_fast import UnsupportedPbf, _varint

        with self.assertRaises(UnsupportedPbf):
            _varint(b"\x80", 0)

    def test_truncated_field(self):
        from qgis_xtopo.core.pbf_fast import UnsupportedPbf, _fields

        with self.assertRaises(UnsupportedPbf):
            list(_fields(b"\x12\x05ab"))

    def test_implausible_block_header(self):
        import struct

        from qgis_xtopo.core.pbf_fast import UnsupportedPbf, _blobs

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.osm.pbf"
            path.write_bytes(struct.pack(">I", 0xFFFFFFFF) + b"junk")
            with path.open("rb") as handle:
                with self.assertRaises(UnsupportedPbf):
                    list(_blobs(handle))


if __name__ == "__main__":
    unittest.main()


class _FakeGeometry:
    def __init__(self, x, y):
        self._x = x
        self._y = y

    def IsEmpty(self):
        return False

    def GetEnvelope(self):
        return (self._x, self._x, self._y, self._y)

    def GetGeometryName(self):
        return "POINT"

    def GetPointCount(self):
        return 1

    def Intersects(self, other):
        try:
            min_x, max_x, min_y, max_y = other.GetEnvelope()
        except Exception:
            return True
        return min_x <= self._x <= max_x and min_y <= self._y <= max_y

    def ExportToJson(self):
        return json.dumps({"type": "Point", "coordinates": [self._x, self._y]})


class _FakeFieldDefn:
    def __init__(self, name):
        self._name = name

    def GetName(self):
        return self._name


class _FakeDefinition:
    def __init__(self, names):
        self._names = names

    def GetFieldCount(self):
        return len(self._names)

    def GetFieldDefn(self, index):
        return _FakeFieldDefn(self._names[index])

    def GetFieldIndex(self, name):
        return self._names.index(name) if name in self._names else -1


class _FakeFeature:
    def __init__(self, osm_id, tags, x, y):
        self._values = {"osm_id": osm_id, "other_tags": json.dumps(tags)}
        self._geometry = _FakeGeometry(x, y)

    def GetGeometryRef(self):
        return self._geometry

    def GetFieldIndex(self, name):
        return list(self._values).index(name) if name in self._values else -1

    def GetField(self, index):
        return list(self._values.values())[index]

    def GetFieldAsString(self, index):
        value = list(self._values.values())[index]
        return "" if value is None else str(value)


class _FakeLayer:
    """Слой, который при фильтре отдаёт чужие объекты."""

    def __init__(self, features, name="lines"):
        self._features = list(features)
        self._name = name
        self.filter = None

    def GetName(self):
        return self._name

    def GetLayerDefn(self):
        return _FakeDefinition(["osm_id", "other_tags"])

    def SetSpatialFilterRect(self, *box):
        self.filter = box

    def SetSpatialFilter(self, value):
        self.filter = value

    def ResetReading(self):
        pass

    def GetNextFeature(self):
        if not self._features:
            return None
        return self._features.pop(0)


class _FakeDataset:
    def __init__(self, layer):
        self._layer = layer

    def GetLayerByName(self, name):
        return self._layer if name == self._layer.GetName() else None

    def GetNextFeature(self, include_layer=False):
        """Датасетное чтение GDAL 3.6+: объект и слой."""
        feature = self._layer.GetNextFeature()
        if feature is None:
            return (None, None) if include_layer else None
        if include_layer:
            return feature, self._layer
        return feature


class BrokenSpatialFilterTest(unittest.TestCase):
    """Драйвер OSM иногда отдаёт объекты из другого места файла.

    Тогда грубый фильтр не только бесполезен, но и вред��н: нужная
    область в вывод не попадает.  Плагин замечает это и читает файл целиком.
    """

    def _run(self, broken, whole, bbox):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "extract.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            opened = []

            def open_dataset(*args, **kwargs):
                # Первый раз файл открывается с фильтром и отдаёт чужие
                # объекты, второй раз — целиком.
                features = broken if not opened else whole
                layer = _FakeLayer(features)
                opened.append(layer)
                return _FakeDataset(layer)

            with mock.patch(
                "qgis_xtopo.core.pbf_source._open_dataset",
                side_effect=open_dataset,
            ):
                dataset = prepare_dataset(
                    config, bbox, ["peak"], query_texts={
                        "peak": 'way["natural"="peak"];'
                    },
                    sources=[str(source)],
                )
            content = {}
            for name, path_ in dataset.feature_files.items():
                content[name] = path_.read_text(encoding="utf-8")
            return content, opened

    def test_broken_filter_is_dropped(self):
        inside = _FakeFeature(2, {"natural": "peak"}, 44.0, 41.8)
        broken = [_FakeFeature(1, {"natural": "peak"}, 10.0, 10.0)]
        whole = [broken[0], inside]
        bbox = BBox(43.8127, 41.7225, 44.2264, 41.9738)
        content, opened = self._run(broken, whole, bbox)
        # Файл открыт дважды: сначала с фильтром, потом целиком.
        self.assertEqual(len(opened), 2)
        self.assertIsNotNone(opened[0].filter)
        self.assertIsNone(opened[1].filter)
        self.assertIn("peak", content)
        self.assertIn("way/2", content["peak"])

    def test_working_filter_keeps_reading(self):
        inside = _FakeFeature(1, {"natural": "peak"}, 44.0, 41.8)
        bbox = BBox(43.8127, 41.7225, 44.2264, 41.9738)
        content, opened = self._run([inside], [inside], bbox)
        self.assertEqual(len(opened), 1)
        self.assertIsNotNone(opened[0].filter)
        self.assertIn("peak", content)


class FilterDeliveredTest(unittest.TestCase):
    """Фильтр драйвера считается рабочим, если прочитанное рядом с областью."""

    AREA = (43.8127, 44.2264, 41.7225, 41.9738)

    def test_read_box_covers_area(self):
        self.assertTrue(
            _filter_delivered((43.0, 41.5, 44.5, 42.5), self.AREA)
        )

    def test_read_box_elsewhere(self):
        self.assertFalse(
            _filter_delivered((41.6, 42.0, 43.7, 44.1), self.AREA)
        )

    def test_nothing_read(self):
        self.assertFalse(_filter_delivered(None, self.AREA))


class _NamedLayer:
    """Слой с именем: фильтр запоминается."""

    def __init__(self, name):
        self._name = name
        self.filter = None

    def GetName(self):
        return self._name

    def SetSpatialFilterRect(self, *box):
        self.filter = box


class SpatialFilterLayersTest(unittest.TestCase):
    """Фильтр ставится не на все слои: слой points ломает relations."""

    def _layers(self):
        return [_NamedLayer(name) for name in (
            "points", "lines", "multilinestrings", "multipolygons",
            "other_relations",
        )]

    def test_points_layer_is_not_filtered(self):
        layers = self._layers()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "extract.osm.pbf"
            source.write_bytes(b"not a real pbf")
            _apply_spatial_filter(layers, source, BBox(43.8, 41.7, 44.2, 42.0))
        points = layers[0]
        self.assertIsNone(
            points.filter,
            "фильтр на points обрезает кольца отношений и теряет их",
        )

    def test_other_layers_are_filtered(self):
        layers = self._layers()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "extract.osm.pbf"
            source.write_bytes(b"not a real pbf")
            _apply_spatial_filter(layers, source, BBox(43.8, 41.7, 44.2, 42.0))
        for layer in layers[1:]:
            self.assertIsNotNone(layer.filter, f"{layer.GetName()} не отфильтрован")

    def test_non_pbf_files_are_not_filtered(self):
        layers = self._layers()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "extract.osm"
            source.write_bytes(b"not a real pbf")
            self.assertFalse(
                _apply_spatial_filter(layers, source, BBox(43.8, 41.7, 44.2, 42.0))
            )
        self.assertIsNone(layers[0].filter)


class IndexingFallbackTest(unittest.TestCase):
    """Падение индекса GDAL приводит к повторному чтению без него."""

    def test_read_is_retried_without_custom_indexing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "extract.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            calls = []

            def fake_open(gdal, path, temp_dir, custom_indexing=True):
                calls.append(custom_indexing)
                if custom_indexing:
                    raise RuntimeError("Non increasing node id")
                raise RuntimeError("could not open")

            with mock.patch(
                "qgis_xtopo.core.pbf_source._open_dataset",
                side_effect=fake_open,
            ):
                with self.assertRaises(Exception):
                    prepare_dataset(
                        config, BBox(43.8, 41.7, 44.2, 42.0), ["peak"],
                        query_texts={"peak": 'node["natural"="peak"];'},
                        sources=[str(source)],
                    )
            self.assertEqual(calls, [True, False])



class MultiFileDatasetTest(unittest.TestCase):
    """Чтение нескольких файлов: данные одного файла не теряются.

    Файлы читаются по очереди, и каждый пишет в общие файлы слоёв.
    Откат «фильтр не сработал» затрагивает только текущий файл: иначе
    пустой файл горных массивов стирал бы слои предыдущего файла.
    """

    BBOX = BBox(43.8127, 41.7225, 44.2264, 41.9738)

    def _prepare(self, features, covering_names=(), queries=None):
        queries = queries or {"peak": 'way["natural"="peak"];'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            files = []
            for name in features:
                path = root / name
                path.write_bytes(b"not a real pbf")
                files.append(str(path))
            covering = [str(root / name) for name in covering_names]
            opened = []

            def fake_open(gdal, source, temp_dir, custom_indexing=True):
                name = Path(source).name
                variants = features[name]
                index = len([item for item in opened if item[0] == name])
                layer = _FakeLayer(list(variants[min(index, len(variants) - 1)]))
                opened.append((name, index, layer))
                return _FakeDataset(layer)

            with mock.patch(
                "qgis_xtopo.core.pbf_source._open_dataset",
                side_effect=fake_open,
            ), mock.patch(
                "qgis_xtopo.core.osmium_prefilter.prefilter_sources",
                return_value=(files, [], covering),
            ), mock.patch(
                "qgis_xtopo.core.pbf_source.osmium_tool.find_osmium",
                return_value=None,
            ):
                dataset = prepare_dataset(
                    config, self.BBOX, list(queries),
                    query_texts=queries,
                    sources=files,
                )
            content = {
                name: path.read_text(encoding="utf-8")
                for name, path in dataset.feature_files.items()
            }
            return content, opened, dataset

    def test_empty_covering_file_keeps_layers_of_previous_file(self):
        content, opened, _dataset = self._prepare(
            {
                "extract.osm.pbf": [
                    [_FakeFeature(1, {"natural": "peak"}, 44.0, 41.8)],
                ],
                "covering.osm.pbf": [[]],
            },
            covering_names=["covering.osm.pbf"],
        )
        self.assertIn("peak", content)
        self.assertIn("way/1", content["peak"])
        # Файл горных массивов читается целиком: фильтр драйвера его
        # геометрию, лежащую вне области, отбросил бы.
        covering = [item for item in opened if item[0] == "covering.osm.pbf"]
        self.assertTrue(covering)
        self.assertIsNone(covering[0][2].filter)

    def test_rollback_of_one_file_keeps_other_files(self):
        content, _opened, _dataset = self._prepare(
            {
                "extract.osm.pbf": [
                    [_FakeFeature(1, {"natural": "peak"}, 10.0, 10.0)],
                    [
                        _FakeFeature(1, {"natural": "peak"}, 10.0, 10.0),
                        _FakeFeature(2, {"natural": "peak"}, 44.0, 41.8),
                    ],
                ],
                "covering.osm.pbf": [[], []],
            },
        )
        self.assertIn("peak", content)
        self.assertIn("way/2", content["peak"])

    def test_expected_pbf_behaviour_is_reported_as_notes(self):
        """Грубый фильтр и объединение выгрузок — заметки, а не предупреждения."""
        _content, _opened, dataset = self._prepare(
            {
                "extract.osm.pbf": [
                    [_FakeFeature(1, {"natural": "peak"}, 44.0, 41.8)],
                ],
                "covering.osm.pbf": [[]],
            },
        )
        self.assertTrue(any("грубым фильтром" in note for note in dataset.notes))
        self.assertTrue(any("один источник" in note for note in dataset.notes))
        self.assertFalse(
            any("грубым фильтром" in warning for warning in dataset.warnings)
        )
        self.assertFalse(
            any("один источник" in warning for warning in dataset.warnings)
        )

    def test_relation_member_queries_are_reported_as_notes(self):
        """Неподдерживаемые в PBF запросы — заметка, а не ошибка."""
        _content, _opened, dataset = self._prepare(
            {"extract.osm.pbf": [[]]},
            queries={
                "water": 'way["natural"="water"];',
                "place_admin_centre_2": (
                    'rel["admin_level"="2"]->.relations;\n'
                    'node(r.relations:"label")["place"="city"];'
                ),
            },
        )
        note = next(
            item for item in dataset.notes if "place_admin_centre_2" in item
        )
        self.assertIn("Overpass", note)
        self.assertFalse(
            any("relation-member" in warning for warning in dataset.warnings)
        )


class RelationMemberWaysTest(unittest.TestCase):
    """Way-члены отношений, которых драйвер GDAL не отдаёт отдельно.

    Внешние кольца мультиполигона входят в геометрию отношения, поэтому
    собственные теги way теряются.  Восстановление должно вернуть такой
    объект в его слой, но не дублировать слой, который уже покрывает
    отношение.
    """

    OPL = "\n".join([
        "n1 v1 dV c0 t i0 u T x0 y0",
        "n2 v1 dV c0 t i0 u T x1 y0",
        "n3 v1 dV c0 t i0 u T x1 y1",
        "n4 v1 dV c0 t i0 u T x0 y1",
        "n5 v1 dV c0 t i0 u T x0.2 y0.2",
        "n6 v1 dV c0 t i0 u T x0.8 y0.2",
        "n7 v1 dV c0 t i0 u T x0.8 y0.8",
        "n8 v1 dV c0 t i0 u T x0.2 y0.8",
        "w1 v1 dV c0 t i0 u Nn1,n2,n3,n4,n1",
        (
            "w2 v1 dV c0 t i0 u Tnatural=water,water=reservoir "
            "Nn5,n6,n7,n8,n5"
        ),
        (
            "r1 v1 dV c0 t i0 u "
            "Tnatural=water,water=reservoir,intermittent=yes,"
            "type=multipolygon Mw1@outer,w2@outer"
        ),
    ])

    def _geometry(self):
        from osgeo import ogr

        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
            ring.AddPoint_2D(x, y)
        polygon = ogr.Geometry(ogr.wkbPolygon)
        polygon.AddGeometry(ring)
        return polygon

    def _states(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.osm_convert import FieldNames
        from qgis_xtopo.core.pbf_source import QueryIndex
        from qgis_xtopo.core.query_recipes import source_fields
        from qgis_xtopo.core.resources import read_query

        names = ["water", "water_intermittent"]
        index = QueryIndex({name: read_query(name) for name in names})
        return names, index, {
            name: source_fields(name) for name in names
        }, {name: FieldNames() for name in names}

    def _admin_states(self):
        from qgis_xtopo.core.osm_convert import FieldNames
        from qgis_xtopo.core.pbf_source import QueryIndex
        from qgis_xtopo.core.query_recipes import source_fields
        from qgis_xtopo.core.resources import read_query

        names = ["admin_level_2", "admin_level_4"]
        index = QueryIndex({name: read_query(name) for name in names})
        return names, index, {
            name: source_fields(name) for name in names
        }, {name: FieldNames() for name in names}

    def _run(self, opl, names, index, field_sets, field_names, seen=None,
             admin_relations=None):
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pbf_source import _recover_relation_member_ways

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="pbf",
                bbox="0,0,1,1",
            )
            config.ensure_directories()
            pbf_dir = config.temp_dir / "pbf"
            pbf_dir.mkdir(parents=True, exist_ok=True)
            handles = {}
            feature_files = {}
            seen = set() if seen is None else seen
            warnings = []

            def fake_run(command, cancel=None):
                target = Path(command[command.index("-o") + 1])
                target.write_text(opl, encoding="utf-8")
                return 0, b"", b""

            with mock.patch(
                "qgis_xtopo.core.pbf_source.osmium_tool.find_osmium",
                return_value="/usr/bin/osmium",
            ), mock.patch(
                "qgis_xtopo.core.pbf_source.osmium_tool.run_process",
                side_effect=fake_run,
            ):
                written = _recover_relation_member_ways(
                    config, index, handles, feature_files, field_names,
                    pbf_dir, field_sets, seen, ["fake.osm.pbf"],
                    self._geometry(), None, None, warnings,
                    admin_relations=admin_relations,
                )
                again = _recover_relation_member_ways(
                    config, index, handles, feature_files, field_names,
                    pbf_dir, field_sets, seen, ["fake.osm.pbf"],
                    self._geometry(), None, None, warnings,
                )
            for handle in handles.values():
                handle.close()
            content = {}
            for name, path in feature_files.items():
                content[name] = [
                    json.loads(line)
                    for line in path.read_text(encoding="utf-8").splitlines()
                ]
            return written, again, content, warnings

    def test_parse_opl_members_and_tags(self):
        from qgis_xtopo.core.pbf_source import _parse_opl_objects

        nodes, ways, relations = _parse_opl_objects(self.OPL)
        self.assertEqual(nodes[1], (0.0, 0.0))
        self.assertEqual(ways[2][0], [5, 6, 7, 8, 5])
        self.assertEqual(
            ways[2][1], {"natural": "water", "water": "reservoir"}
        )
        members, tags = relations[1]
        self.assertEqual(members, [("w", 1, "outer"), ("w", 2, "outer")])
        self.assertEqual(tags["intermittent"], "yes")

    def test_opl_non_ascii_tags_are_decoded(self):
        """OPL кодирует не-ASCII кодом символа, а не двумя hex-цифрами."""
        from qgis_xtopo.core.pbf_source import _unescape_opl

        self.assertEqual(_unescape_opl("%65e5%%672c%"), "日本")
        self.assertEqual(
            _unescape_opl("%b300%%d55c%%bbfc%%ad6d%"), "대한민국"
        )
        self.assertEqual(_unescape_opl("a%20%b%2c%c"), "a b,c")

    def test_relation_filters_skip_negative_conditions(self):
        from qgis_xtopo.core.pbf_source import _relation_member_filters

        _names, index, _field_sets, _field_names = self._states()
        expressions = _relation_member_filters(index, [
            "water", "water_intermittent",
        ])
        self.assertIn("r/natural=water", expressions)
        self.assertTrue(all(item.startswith("r/") for item in expressions))
        self.assertFalse(any("!=" in item for item in expressions))

    def test_member_way_goes_to_its_own_layer(self):
        names, index, field_sets, field_names = self._states()
        written, again, content, warnings = self._run(
            self.OPL, names, index, field_sets, field_names
        )
        self.assertEqual(written, 1)
        self.assertEqual(again, 0)
        self.assertEqual(warnings, [])
        self.assertEqual(set(content), {"water"})
        self.assertEqual(len(content["water"]), 1)
        feature = content["water"][0]
        self.assertEqual(feature["properties"]["@id"], "way/2")
        self.assertEqual(feature["geometry"]["type"], "Polygon")
        self.assertEqual(len(feature["geometry"]["coordinates"][0]), 5)

    def test_member_way_does_not_duplicate_relation_layer(self):
        names, index, field_sets, field_names = self._states()
        opl = self.OPL.replace(",intermittent=yes", "")
        written, _again, content, _warnings = self._run(
            opl, names, index, field_sets, field_names
        )
        self.assertEqual(written, 0)
        self.assertEqual(content, {})

    ADMIN_RING = [
        "n1 v1 dV c0 t i0 u T x0 y0",
        "n2 v1 dV c0 t i0 u T x1 y0",
        "n3 v1 dV c0 t i0 u T x1 y1",
        "n4 v1 dV c0 t i0 u T x0 y1",
        (
            "w1 v1 dV c0 t i0 u "
            "Tadmin_level=2,boundary=administrative Nn1,n2,n3,n4,n1"
        ),
    ]

    def test_way_filters_include_admin_ways(self):
        from qgis_xtopo.core.pbf_source import _way_member_filters

        _names, index, _field_sets, _field_names = self._admin_states()
        expressions = _way_member_filters(
            index, ["admin_level_2", "admin_level_4"]
        )
        self.assertEqual(
            set(expressions),
            {"w/admin_level=2", "w/admin_level=4"},
        )

    def test_lost_admin_way_is_recovered(self):
        """Городское отношение другого уровня не прячет границу страны."""
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING + [
            (
                "r1 v1 dV c0 t i0 u "
                "Tadmin_level=2,boundary=administrative,type=boundary "
                "Mw1@outer,w99@outer"
            ),
            (
                "r2 v1 dV c0 t i0 u "
                "Tadmin_level=4,boundary=administrative,type=boundary "
                "Mw1@outer"
            ),
        ])
        written, again, content, warnings = self._run(
            opl, names, index, field_sets, field_names
        )
        self.assertEqual(written, 1)
        self.assertEqual(again, 0)
        self.assertEqual(warnings, [])
        self.assertEqual(set(content), {"admin_level_2"})
        feature = content["admin_level_2"][0]
        self.assertEqual(feature["properties"]["@id"], "way/1")
        self.assertEqual(feature["properties"]["admin_level"], "2")
        self.assertEqual(feature["geometry"]["type"], "Polygon")

    def test_admin_relation_tags_are_kept_for_name_fallback(self):
        """Теги отношений сохраняются, даже если членов не хватает.

        Fallback подписей узнаёт по ним, какие регионы драйвер GDAL
        выбросил вместе с неполной геометрией, и не сканирует PBF заново.
        """
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING + [
            (
                "r1 v1 dV c0 t i0 u "
                "Tadmin_level=2,boundary=administrative,name=Country "
                "Mw1@outer,w99@outer"
            ),
            (
                "r2 v1 dV c0 t i0 u "
                "Tadmin_level=4,boundary=administrative,name=Region "
                "Mw1@outer"
            ),
        ])
        admin_relations = {}
        self._run(
            opl, names, index, field_sets, field_names,
            admin_relations=admin_relations,
        )
        self.assertEqual(
            admin_relations["2"][1][1]["name"], "Country"
        )
        self.assertEqual(
            admin_relations["4"][2][1]["name"], "Region"
        )
        self.assertIn(("w", 1, "outer"), admin_relations["2"][1][0])

    def test_admin_relation_outside_bbox_is_not_cached(self):
        """Границы за пределами охвата не попадают в кэш подписей.

        Иначе fallback считал бы их отсутствующими в слое названий и
        тянул бы их границы через osmium getid по всей выгрузке.
        Внутри отношения остаются только члены, задевающие охват.
        """
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING + [
            "n10 v1 dV c0 t i0 u T x10 y10",
            "n11 v1 dV c0 t i0 u T x11 y10",
            "n12 v1 dV c0 t i0 u T x11 y11",
            "n13 v1 dV c0 t i0 u T x10 y11",
            (
                "w10 v1 dV c0 t i0 u "
                "Tadmin_level=4,boundary=administrative Nn10,n11,n12,n13,n10"
            ),
            (
                "r1 v1 dV c0 t i0 u "
                "Tadmin_level=2,boundary=administrative,name=Country "
                "Mw1@outer,w10@outer"
            ),
            (
                "r10 v1 dV c0 t i0 u "
                "Tadmin_level=4,boundary=administrative,name=Outside "
                "Mw10@outer"
            ),
        ])
        admin_relations = {}
        self._run(
            opl, names, index, field_sets, field_names,
            admin_relations=admin_relations,
        )
        self.assertEqual(
            admin_relations["2"][1][1]["name"], "Country"
        )
        self.assertIn(
            ("w", 1, "outer"), admin_relations["2"][1][0]
        )
        self.assertNotIn(
            ("w", 10, "outer"), admin_relations["2"][1][0]
        )
        self.assertNotIn("4", admin_relations)

    def test_complete_admin_relation_covers_way(self):
        """Полное отношение того же уровня уже содержит контур way."""
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING + [
            (
                "r1 v1 dV c0 t i0 u "
                "Tadmin_level=2,boundary=administrative,type=boundary "
                "Mw1@outer"
            ),
        ])
        written, _again, content, _warnings = self._run(
            opl, names, index, field_sets, field_names
        )
        self.assertEqual(written, 0)
        self.assertEqual(content, {})

    def test_empty_outer_role_covers_way(self):
        """Пустая роль — это outer: GDAL включает член в отношение."""
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING + [
            (
                "r1 v1 dV c0 t i0 u "
                "Tadmin_level=2,boundary=administrative,type=boundary "
                "Mw1@"
            ),
        ])
        written, _again, content, _warnings = self._run(
            opl, names, index, field_sets, field_names
        )
        self.assertEqual(written, 0)
        self.assertEqual(content, {})

    def test_delivered_admin_way_is_not_recovered(self):
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING)
        written, _again, content, _warnings = self._run(
            opl, names, index, field_sets, field_names,
            seen={("multipolygons", "way/1")},
        )
        self.assertEqual(written, 0)
        self.assertEqual(content, {})

    def test_admin_way_without_relation_is_recovered(self):
        """Way мог остаться только в отношении другого уровня."""
        names, index, field_sets, field_names = self._admin_states()
        opl = "\n".join(self.ADMIN_RING)
        written, _again, content, _warnings = self._run(
            opl, names, index, field_sets, field_names
        )
        self.assertEqual(written, 1)
        self.assertEqual(set(content), {"admin_level_2"})


class MarineArchipelagoFilterTest(unittest.TestCase):
    """Морской архипелаг не попадает в island.

    Отношение ``place=archipelago``, собранное из административных границ
    (``maritime=yes``), покрывает море между островами.  Попав в
    island.sqlite, оно вычиталось из океана вместе с водой: на Филиппинах
    так исчезло море вокруг Себу (отношение Visayas).
    """

    BBOX = BBox(43.8127, 41.7225, 44.2264, 41.9738)
    OPL = "\n".join([
        "n1 v1 dV c0 t i0 u T x0 y0",
        "n2 v1 dV c0 t i0 u T x1 y0",
        "n3 v1 dV c0 t i0 u T x1 y1",
        "n4 v1 dV c0 t i0 u T x0 y1",
        (
            "w1 v1 dV c0 t i0 u Tboundary=administrative,maritime=yes "
            "Nn1,n2,n3,n4,n1"
        ),
        (
            "w2 v1 dV c0 t i0 u Tnatural=coastline "
            "Nn1,n2,n3,n4,n1"
        ),
        (
            "r100 v1 dV c0 t i0 u "
            "Tplace=archipelago,type=multipolygon Mw1@outer"
        ),
        (
            "r200 v1 dV c0 t i0 u "
            "Tplace=archipelago,type=multipolygon Mw2@outer"
        ),
    ])

    def test_maritime_archipelago_is_not_written_to_island(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "extract.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            layer = _FakeLayer([
                _FakeFeature(
                    100,
                    {"place": "archipelago", "type": "multipolygon"},
                    44.0, 41.8,
                ),
                _FakeFeature(
                    200,
                    {"place": "archipelago", "type": "multipolygon"},
                    44.1, 41.9,
                ),
            ], name="multipolygons")
            commands = []

            def fake_run(command, cancel=None):
                commands.append(command)
                target = Path(command[command.index("-o") + 1])
                target.write_text(self.OPL, encoding="utf-8")
                return 0, b"", b""

            with mock.patch(
                "qgis_xtopo.core.pbf_source._open_dataset",
                return_value=_FakeDataset(layer),
            ), mock.patch(
                "qgis_xtopo.core.osmium_prefilter.prefilter_sources",
                return_value=([str(source)], [], []),
            ), mock.patch(
                "qgis_xtopo.core.pbf_source.osmium_tool.find_osmium",
                return_value="/usr/bin/osmium",
            ), mock.patch(
                "qgis_xtopo.core.pbf_source.osmium_tool.run_process",
                side_effect=fake_run,
            ):
                dataset = prepare_dataset(
                    config, self.BBOX, ["island"],
                    query_texts={
                        "island": 'relation["place"="archipelago"];'
                    },
                    sources=[str(source)],
                )
            content = dataset.feature_files["island"].read_text(
                encoding="utf-8"
            )
        self.assertIn("relation/200", content)
        self.assertNotIn("relation/100", content)
        self.assertTrue(any(
            "морские архипелаги" in note for note in dataset.notes
        ))
        self.assertTrue(any(
            "r/place=archipelago" in " ".join(command)
            for command in commands
        ))


class ParallelMergeTest(unittest.TestCase):
    def test_merge_drops_boundary_duplicates_and_sea_archipelagos(self):
        """Склейка частей: дубликаты границы и морские архипелаги."""
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import _merge_parts

        def line(identifier, geometry=None):
            return (
                '{"type":"Feature","properties":{"@id":"'
                + identifier
                + '"},"geometry":'
                + (geometry or '{"type":"Point","coordinates":[0,0]}')
                + "}\n"
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parts = []
            contents = (
                {
                    "peak": line("node/1") + line("way/2"),
                    "island": line("relation/9") + line("relation/8"),
                },
                {
                    "peak": (
                        line("node/1")
                        + line("node/3", "null")
                        + '{"type":"Feature","properties":'
                        '{"@id":"way/4","FixMe":"x"},"geometry":null}\n'
                    ),
                    "island": line("relation/9"),
                },
            )
            for index, files in enumerate(contents):
                part = root / f"part{index}"
                part.mkdir()
                mapping = {}
                for name, content in files.items():
                    path = part / f"{name}.ndjson"
                    path.write_text(content, encoding="utf-8")
                    mapping[name] = path
                parts.append(mapping)

            feature_files, seen, written, skipped, _names = _merge_parts(
                parts, root / "merged", {b"relation/9"}, None,
            )

            peak = feature_files["peak"].read_text(encoding="utf-8")
            island = feature_files["island"].read_text(encoding="utf-8")

        self.assertEqual(peak.count("node/1"), 1)
        self.assertIn("node/3", peak)
        self.assertIn('"fixme":"x"', peak)
        self.assertNotIn("FixMe", peak)
        self.assertEqual(island.count("relation/9"), 0)
        self.assertIn("relation/8", island)
        self.assertEqual(skipped, 1)
        self.assertEqual(written, 5)
        self.assertIn(("lines", "way/2"), seen)
        self.assertIn(("points", "node/1"), seen)

    def test_merge_drops_way_polygons_missing_from_source_order(self):
        """Часть не выпускает way отдельным полигоном, если обычное
        чтение целой выгрузки этого объекта не отдаёт."""
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import _merge_parts

        def feature(identifier, geometry_type):
            return (
                '{"type":"Feature","properties":{"@id":"'
                + identifier
                + '","@type":"way"},"geometry":{"type":"'
                + geometry_type
                + '","coordinates":[]}}\n'
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parts = []
            contents = (
                {
                    "island": (
                        feature("way/1", "MultiPolygon")
                        + feature("way/2", "MultiPolygon")
                    ),
                    "coastline": (
                        feature("way/1", "MultiPolygon")
                        + feature("way/4", "LineString")
                    ),
                },
                {"island": feature("way/3", "MultiPolygon")},
            )
            for index, files in enumerate(contents):
                part = root / f"part{index}"
                part.mkdir()
                mapping = {}
                for name, content in files.items():
                    path = part / f"{name}.ndjson"
                    path.write_text(content, encoding="utf-8")
                    mapping[name] = path
                parts.append(mapping)

            feature_files, _seen, written, _skipped, _names = _merge_parts(
                parts, root / "merged", set(), None,
                sorted_parts=1, order={"way/2": 1},
            )

            island = feature_files["island"].read_text(encoding="utf-8")
            coastline = feature_files["coastline"].read_text(
                encoding="utf-8")

        self.assertIn("way/2", island)
        # Файл горных массивов идёт после частей порядка: его не трогаем.
        self.assertIn("way/3", island)
        # Обычное чтение эту way полигоном не отдаёт — части ошиблись.
        self.assertNotIn("way/1", island)
        self.assertNotIn("way/1", coastline)
        # Отсутствие в порядке не повод выбрасывать линию.
        self.assertIn("way/4", coastline)
        self.assertEqual(written, 3)

    def test_merge_raises_when_source_order_object_missing(self):
        """Пропажа объекта порядка откатывает параллельное чтение."""
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import _merge_parts

        line = (
            '{"type":"Feature","properties":{"@id":"node/1"},'
            '"geometry":{"type":"Point","coordinates":[0,0]}}\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            part = root / "part"
            part.mkdir()
            path = part / "peak.ndjson"
            path.write_text(line, encoding="utf-8")
            with self.assertRaises(RuntimeError):
                _merge_parts(
                    [{"peak": path}], root / "merged", set(), None,
                    sorted_parts=1,
                    order={"node/1": 1, "way/2": 2},
                )

    def test_merge_creates_field_names_for_all_layers(self):
        """Восстановленный way-член отношения дописывается без KeyError."""
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import _merge_parts, _write_matches

        line = (
            '{"type":"Feature","properties":{"@id":"node/1"},'
            '"geometry":{"type":"Point","coordinates":[0,0]}}\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            part = root / "part"
            part.mkdir()
            path = part / "peak.ndjson"
            path.write_text(line, encoding="utf-8")
            _files, _seen, _written, _skipped, field_names = _merge_parts(
                [{"peak": path}], root / "merged", set(), None,
                layer_names=("peak", "water"),
            )
            self.assertIn("water", field_names)
            handles = {}
            files = {}
            _write_matches(
                handles, files, field_names, root / "merged", ["water"],
                {"@id": "way/9"},
                '{"type":"LineString","coordinates":[[0,0],[1,1]]}',
                {"water": None},
            )
            for handle in handles.values():
                handle.close()
            content = files["water"].read_text(encoding="utf-8")
        self.assertIn("way/9", content)

    def test_merge_refuses_layer_that_does_not_fit_memory(self):
        """Склейка, не помещающаяся в бюджет, откатывается до чтения."""
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import _merge_parts

        line = (
            '{"type":"Feature","properties":{"@id":"node/1"},'
            '"geometry":{"type":"Point","coordinates":[0,0]}}\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            part = root / "part"
            part.mkdir()
            path = part / "peak.ndjson"
            path.write_text(line * 100, encoding="utf-8")
            with mock.patch(
                "qgis_xtopo.core.memory.memory_budget", return_value=1000,
            ):
                with self.assertRaises(RuntimeError):
                    _merge_parts(
                        [{"peak": path}], root / "merged", set(), None,
                    )


class ParallelCellTest(unittest.TestCase):
    def test_cells_cover_padded_extraction_area(self):
        """Ячейки делят область с запасом, а не точный bbox."""
        from qgis_xtopo.core.pbf_source import (
            _cell_boxes, _parallel_cell_boxes,
        )

        bbox = BBox(10.0, 20.0, 10.02, 20.02)
        plain = _cell_boxes(bbox, 4)
        cells = _parallel_cell_boxes(bbox, 4)
        self.assertEqual(len(cells), 4)
        west = min(cell.lon_min for cell in cells)
        east = max(cell.lon_max for cell in cells)
        south = min(cell.lat_min for cell in cells)
        north = max(cell.lat_max for cell in cells)
        self.assertLessEqual(west, bbox.lon_min)
        self.assertGreaterEqual(east, bbox.lon_max)
        self.assertLessEqual(south, bbox.lat_min)
        self.assertGreaterEqual(north, bbox.lat_max)
        # Запас 0.3° вокруг области: узлы длинных way за пределами bbox
        # попадают хоть в одну ячейку.
        self.assertLess(west, 9.71)
        self.assertGreater(east, 10.31)
        self.assertLess(south, 19.71)
        self.assertGreater(north, 20.31)
        self.assertLess(west, min(cell.lon_min for cell in plain))


PARALLEL_TEST_OSM = """<?xml version='1.0' encoding='UTF-8'?>
<osm version='0.6' generator='test'>
  <node id='1' lat='0.0002' lon='-0.2'/>
  <node id='2' lat='0.0002' lon='0.2'/>
  <node id='3' lat='0.0003' lon='0.002'/>
  <node id='4' lat='0.0003' lon='0.008'/>
  <way id='10'><nd ref='1'/><nd ref='2'/><tag k='highway' v='primary'/></way>
  <way id='11'><nd ref='3'/><nd ref='4'/><tag k='highway' v='primary'/></way>
</osm>
"""


@unittest.skipUnless(
    osmium_tool.find_osmium(), "osmium is not available",
)
class ParallelSplitTest(unittest.TestCase):
    OSM = PARALLEL_TEST_OSM

    def test_split_keeps_way_without_node_inside_bbox(self):
        """way/10 пересекает bbox, но её узлы лежат только в запасе."""
        import subprocess
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import (
            _parallel_cell_boxes, _split_cells,
        )

        executable = osmium_tool.find_osmium()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            osm = root / "source.osm"
            osm.write_text(self.OSM, encoding="utf-8")
            pbf = root / "source.osm.pbf"
            subprocess.run(
                [str(executable), "cat", "-o", str(pbf),
                 "--overwrite", str(osm)],
                check=True, capture_output=True,
            )
            cells_dir = root / "cells"
            cells_dir.mkdir()
            cells = _parallel_cell_boxes(
                BBox(-0.01, -0.01, 0.01, 0.01), 2,
            )
            _split_cells(executable, pbf, cells, cells_dir, None)
            found = False
            for cell in sorted(cells_dir.glob("cell_*.osm.pbf")):
                text = subprocess.run(
                    [str(executable), "cat", "-f", "opl", str(cell)],
                    check=True, capture_output=True, text=True,
                ).stdout
                found = found or any(
                    line.startswith("w10 ")
                    for line in text.splitlines()
                )
        self.assertTrue(found)


@unittest.skipUnless(
    osmium_tool.find_osmium(), "osmium is not available",
)
class ParallelReadingTest(unittest.TestCase):
    def test_parallel_read_matches_serial(self):
        """Параллельное чтение находит ту же way/10, что и обычное."""
        import subprocess
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core import pbf_source
        from qgis_xtopo.core.pbf_source import prepare_dataset

        executable = osmium_tool.find_osmium()
        bbox = BBox(-0.01, -0.01, 0.01, 0.01)
        query = {"roads": 'way["highway"];'}
        ids = {}
        contents = {}
        messages = {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            osm = root / "source.osm"
            osm.write_text(PARALLEL_TEST_OSM, encoding="utf-8")
            pbf = root / "source.osm.pbf"
            subprocess.run(
                [str(executable), "cat", "-o", str(pbf),
                 "--overwrite", str(osm)],
                check=True, capture_output=True,
            )
            for parallel in (False, True):
                config = Config(
                    qgis_projects_dir=str(root / f"p{parallel}"),
                )
                config.ensure_directories()
                log = []
                patches = [
                    mock.patch(
                        "qgis_xtopo.core.osmium_prefilter."
                        "prefilter_sources",
                        return_value=(
                            [str(pbf)],
                            [str(pbf)] if parallel else [],
                            [],
                        ),
                    ),
                ]
                if parallel:
                    patches += [
                        mock.patch.object(
                            pbf_source, "PARALLEL_MIN_BYTES", 0,
                        ),
                        mock.patch.object(
                            pbf_source, "_parallel_worker_count",
                            return_value=2,
                        ),
                    ]
                for patch in patches:
                    patch.start()
                try:
                    dataset = prepare_dataset(
                        config, bbox, ["roads"], query_texts=query,
                        sources=[str(pbf)], progress=log.append,
                    )
                finally:
                    for patch in reversed(patches):
                        patch.stop()
                path = dataset.feature_files["roads"]
                content = path.read_text(encoding="utf-8")
                contents[parallel] = sorted(content.splitlines())
                ids[parallel] = sorted(
                    line.split('"@id":"', 1)[1].split('"', 1)[0]
                    for line in contents[parallel]
                    if '"@id":"' in line
                )
                messages[parallel] = log
        self.assertEqual(contents[False], contents[True])
        self.assertEqual(ids[False], ids[True])
        self.assertIn("way/10", ids[True])
        self.assertTrue(any(
            "PBF: параллельное чтение" in message
            for message in messages[True]
        ))
        self.assertFalse(any(
            "WARNING: параллельное чтение" in message
            for message in messages[True]
        ))


class ParallelGateTest(unittest.TestCase):
    def test_parallel_is_not_started_without_prefilter(self):
        """Без состоявшейся вырезки исходный PBF читается обычным путём."""
        import tempfile
        from pathlib import Path

        from qgis_xtopo.core.pbf_source import PbfDataset, prepare_dataset

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            with mock.patch(
                "qgis_xtopo.core.osmium_prefilter.prefilter_sources",
                return_value=([str(source)], [], []),
            ), mock.patch(
                "qgis_xtopo.core.pbf_source._prepare_parallel",
            ) as parallel, mock.patch(
                "qgis_xtopo.core.pbf_source._prepare_dataset",
                return_value=PbfDataset({}),
            ):
                prepare_dataset(
                    config, BBox(1.0, 2.0, 3.0, 4.0), ["peak"],
                    query_texts={"peak": 'node["natural"="peak"];'},
                    sources=[str(source)],
                )
            parallel.assert_not_called()


class DirectSourceReadTest(unittest.TestCase):
    def test_small_local_extract_is_read_directly(self):
        from qgis_xtopo.core.pbf_source import _direct_source_read

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(source_mode="pbf")
            self.assertTrue(_direct_source_read(
                config, [source], BBox(1.0, 2.0, 3.0, 4.0)
            ))

    def test_large_file_still_uses_extraction(self):
        from qgis_xtopo.core import pbf_source

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.osm.pbf"
            source.write_bytes(b"x" * 64)
            config = Config(source_mode="pbf")
            with mock.patch.object(
                pbf_source, "DIRECT_READ_MAX_BYTES", 16
            ):
                self.assertFalse(pbf_source._direct_source_read(
                    config, [source], BBox(1.0, 2.0, 3.0, 4.0)
                ))

    def test_geofabrik_mode_always_extracts(self):
        from qgis_xtopo.core.pbf_source import _direct_source_read

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(source_mode="geofabrik")
            self.assertFalse(_direct_source_read(
                config, [source], BBox(1.0, 2.0, 3.0, 4.0)
            ))

    def test_several_maps_are_merged_through_extraction(self):
        from qgis_xtopo.core.pbf_source import _direct_source_read

        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.osm.pbf"
            second = Path(directory) / "second.osm.pbf"
            first.write_bytes(b"not a real pbf")
            second.write_bytes(b"not a real pbf")
            config = Config(source_mode="local")
            self.assertFalse(_direct_source_read(
                config, [first, second], BBox(1.0, 2.0, 3.0, 4.0)
            ))

    def test_header_bbox_must_fit_padded_area(self):
        from qgis_xtopo.core.pbf_source import _direct_source_read

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.osm.pbf"
            source.write_bytes(b"not a real pbf")
            config = Config(source_mode="pbf")
            bbox = BBox(1.0, 2.0, 3.0, 4.0)
            with mock.patch(
                "qgis_xtopo.core.pbf_fast._header_bbox",
                return_value=(0.0, 10.0, 10.0, 0.0),
            ):
                self.assertFalse(_direct_source_read(
                    config, [source], bbox
                ))
            with mock.patch(
                "qgis_xtopo.core.pbf_fast._header_bbox",
                return_value=(1.5, 2.5, 3.5, 2.5),
            ):
                self.assertTrue(_direct_source_read(
                    config, [source], bbox
                ))

    def test_direct_path_keeps_covering_filter(self):
        from qgis_xtopo.core.pbf_source import PbfDataset

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.osm.pbf"
            config = Config(
                qgis_projects_dir=str(Path(directory) / "projects"),
                source_mode="pbf",
            )
            config.ensure_directories()
            covering = [str(Path(directory) / "covering.osm.pbf")]
            with mock.patch(
                "qgis_xtopo.core.pbf_source._direct_source_read",
                return_value=True,
            ), mock.patch(
                "qgis_xtopo.core.osmium_prefilter.prefilter_sources",
            ) as prefilter, mock.patch(
                "qgis_xtopo.core.osmium_prefilter.covering_sources",
                return_value=(covering, []),
            ) as covering_call, mock.patch(
                "qgis_xtopo.core.pbf_source._prepare_dataset",
                return_value=PbfDataset({}),
            ) as prepare:
                prepare_dataset(
                    config, BBox(1.0, 2.0, 3.0, 4.0), ["peak"],
                    query_texts={"peak": 'node["natural"="peak"];'},
                    sources=[str(source)],
                )
            prefilter.assert_not_called()
            covering_call.assert_called_once()
            paths = prepare.call_args.kwargs["sources"]
            self.assertEqual(
                [Path(item).name for item in paths],
                ["source.osm.pbf", "covering.osm.pbf"],
            )

