import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from osgeo import ogr, osr

from qgis_xtopo.core.bbox import BBox
from qgis_xtopo.core.config import Config, default_queries
from qgis_xtopo.core.pipeline import (
    Pipeline, PipelineError, _ProgressTracker, _promote_geometry,
    _report_terrain_stage, clear_zero_elevation, _member_border_values,
    _opl_line_geometries, progress_stages, save_vector,
)
from qgis_xtopo.core.project import (
    begin_staging, commit_staging, discard_staging,
)
from qgis_xtopo.core import (
    field_subset, highway_integrity, mud_volcano, oneway, poi_names,
    riverbank_names, road_packing, stream_drying, volcano_names,
)
from qgis_xtopo.core.query_recipes import RECIPES, recipe_for
from qgis_xtopo.core.resources import query_names, read_query


class _FakeRunner:
    def __init__(self, result):
        self.result = result

    def has_algorithm(self, algorithm):
        return True

    def run(self, algorithm, parameters):
        return self.result(parameters)


def _feature_collection(path):
    path = Path(path)
    path.write_text(
        json.dumps({
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"id": 1},
                    "geometry": {"type": "Point", "coordinates": [1, 2]},
                }
            ],
        }),
        encoding="utf-8",
    )
    return path


class PipelineLogicTest(unittest.TestCase):
    def test_lowercase_algorithm_output(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="logic",
                bbox="1,2,3,4",
                array_queries=["water"],
            )
            config.ensure_directories()
            output = _feature_collection(config.temp_dir / "output.geojson")
            runner = _FakeRunner(lambda parameters: {"output": str(output)})
            pipeline = Pipeline(config, BBox(1, 2, 3, 4), runner)
            result = pipeline._algorithm(
                "native:test",
                {"input": "source.geojson", "output": str(output)},
            )
        self.assertEqual(result, str(output))

    def test_empty_algorithm_output_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="logic",
                bbox="1,2,3,4",
                array_queries=["water"],
            )
            config.ensure_directories()
            output = config.temp_dir / "empty.geojson"
            output.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
            runner = _FakeRunner(lambda parameters: {"OUTPUT": str(output)})
            pipeline = Pipeline(config, BBox(1, 2, 3, 4), runner)
            with self.assertRaises(PipelineError):
                pipeline._algorithm("native:test", {"INPUT": "source.geojson"})


class SplitLayerTest(unittest.TestCase):
    """split_layer раскладывает объекты по тегу layer без JSON."""

    def _source(self, config):
        path = config.temp_dir / "highway_main_source.geojson"
        path.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"layer": value, "name": f"road {value}"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[1, 2], [3, 4]],
                        },
                    }
                    for value in ("0", "1", "-1", "2")
                ],
            }),
            encoding="utf-8",
        )
        return path

    def test_split_layer_writes_three_layers(self):
        from osgeo import ogr

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="logic",
                bbox="1,2,3,4",
                array_queries=["highway_main"],
            )
            config.ensure_directories()
            source = self._source(config)
            pipeline = Pipeline(
                config, BBox(1, 2, 3, 4), _FakeRunner(lambda parameters: {})
            )
            pipeline._split_layer("highway_main", source)
            expected = {
                "highway_main": 1,
                "highway_main_layer_1": 2,
                "highway_main_layer_-1": 1,
            }
            for name, count in expected.items():
                path = config.vector_dir / f"{name}.sqlite"
                self.assertTrue(path.exists(), name)
                dataset = ogr.Open(str(path))
                layer = dataset.GetLayer(0)
                self.assertEqual(layer.GetFeatureCount(), count, name)
                self.assertTrue(
                    layer.GetSpatialRef() is not None, name
                )
                dataset = None


class SaveVectorTest(unittest.TestCase):
    def test_write_is_not_slowed_down_by_skipfailures(self):
        from unittest import mock

        from osgeo import gdal, ogr

        from qgis_xtopo.core.pipeline import save_vector

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = _feature_collection(config.temp_dir / "source.geojson")
            recorded = {}

            def fake_translate(destination, src, options=None):
                recorded["options"] = list(options or [])
                # Настоящий перенос создаёт файл: запись идёт во временный
                # файл, который потом подменяет готовый.
                Path(destination).write_bytes(b"")
                return object()

            with mock.patch.object(gdal, "VectorTranslate", fake_translate):
                save_vector(source, config.vector_dir / "water.sqlite", "water")
        self.assertNotIn("-skipfailures", recorded["options"])

    def test_spatialite_write_skips_full_epsg_table(self):
        """Полная таблица EPSG стоит около 6,7 МБ в каждом файле слоя."""
        from unittest import mock

        from osgeo import gdal, ogr

        from qgis_xtopo.core.pipeline import save_vector

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = _feature_collection(config.temp_dir / "source.geojson")
            recorded = {}

            def fake_translate(destination, src, options=None):
                recorded["options"] = list(options or [])
                Path(destination).write_bytes(b"")
                return object()

            with mock.patch.object(gdal, "VectorTranslate", fake_translate):
                save_vector(source, config.vector_dir / "water.sqlite", "water")
        self.assertIn("INIT_WITH_EPSG=NO", recorded["options"])

    def test_spatialite_output_keeps_one_srs_and_spatial_index(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = _feature_collection(config.temp_dir / "source.geojson")
            destination = config.vector_dir / "water.sqlite"
            save_vector(source, destination, "water")
            with sqlite3.connect(f"file:{destination}?mode=ro", uri=True) as db:
                srs_rows = db.execute(
                    "SELECT COUNT(*) FROM spatial_ref_sys"
                ).fetchone()[0]
                index = db.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE name = 'idx_water_GEOMETRY'"
                ).fetchone()[0]
        self.assertLessEqual(srs_rows, 2)
        self.assertEqual(index, 1)

    def test_spatialite_write_does_not_compress_geometry(self):
        """COMPRESS_GEOM вместе с SPATIALITE меняет топологию полигонов."""
        from unittest import mock

        from osgeo import gdal, ogr

        from qgis_xtopo.core.pipeline import save_vector

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = _feature_collection(config.temp_dir / "source.geojson")
            recorded = {}

            def fake_translate(destination, src, options=None):
                recorded["options"] = list(options or [])
                Path(destination).write_bytes(b"")
                return object()

            with mock.patch.object(gdal, "VectorTranslate", fake_translate):
                save_vector(source, config.vector_dir / "water.sqlite", "water")
        self.assertNotIn("COMPRESS_GEOM=YES", recorded["options"])

    def _collection(self, directory, name, geometries):
        path = Path(directory) / name
        path.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": index},
                        "geometry": geometry,
                    }
                    for index, geometry in enumerate(geometries, start=1)
                ],
            }),
            encoding="utf-8",
        )
        return path

    def test_mixed_geometry_is_not_flattened_to_single_type(self):
        """Полигоны relation не должны сплющиваться в линии way.

        Запросы way+relation дают GeoJSON с разнородными геометриями;
        заголовок такого слоя отражает тип лишь части объектов, и -nlt
        по нему превращал мультиполигоны в линии — слой переставал
        рисоваться (ледники на карте).
        """
        from qgis_xtopo.core.pipeline import _geometry_type

        polygon = {
            "type": "MultiPolygon",
            "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]]],
        }
        line = {"type": "LineString", "coordinates": [[0, 0], [2, 2]]}
        with tempfile.TemporaryDirectory() as directory:
            mixed = self._collection(directory, "mixed.geojson", [line, polygon])
            self.assertEqual(_geometry_type(mixed), "GEOMETRY")
            polygons = self._collection(directory, "polygons.geojson", [polygon])
            self.assertEqual(_geometry_type(polygons), "MULTIPOLYGON")
            lines = self._collection(directory, "lines.geojson", [line])
            self.assertEqual(_geometry_type(lines), "LINESTRING")

    def test_mixed_geometry_is_detected_for_intermediate_files(self):
        """fix() пишет смешанный слой в GeoJSON, однородный — в GeoPackage."""
        from qgis_xtopo.core.pipeline import _layer_has_mixed_geometry

        polygon = {
            "type": "MultiPolygon",
            "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]]],
        }
        point = {"type": "Point", "coordinates": [0, 0]}
        with tempfile.TemporaryDirectory() as directory:
            mixed = self._collection(directory, "mixed.geojson", [point, polygon])
            self.assertTrue(_layer_has_mixed_geometry(mixed))
            polygons = self._collection(
                directory, "polygons.geojson", [polygon]
            )
            self.assertFalse(_layer_has_mixed_geometry(polygons))


class ZeroElevationTest(unittest.TestCase):
    """ele=0.0 в OSM — ошибка ввода, подпись должна взять рельеф."""

    @staticmethod
    def _write_layer(path, values):
        from osgeo import ogr

        ogr.UseExceptions()
        driver = ogr.GetDriverByName("SQLite")
        dataset = driver.CreateDataSource(str(path))
        layer = dataset.CreateLayer("peak", geom_type=ogr.wkbPoint)
        layer.CreateField(ogr.FieldDefn("@id", ogr.OFTString))
        layer.CreateField(ogr.FieldDefn("ele", ogr.OFTString))
        for identifier, value in values:
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("@id", identifier)
            if value is not None:
                feature.SetField("ele", value)
            layer.CreateFeature(feature)
        dataset = None

    def test_zero_ele_is_stored_as_null(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "peak.sqlite"
            self._write_layer(path, [
                ("node/0", "0"),
                ("node/1", "0.0"),
                ("node/2", "4440"),
                ("node/3", ""),
                ("node/4", None),
                ("node/5", "-430"),
            ])
            self.assertEqual(clear_zero_elevation(path), 2)

            database = sqlite3.connect(path)
            values = dict(database.execute('select "@id", ele from peak'))
            database.close()
            self.assertIsNone(values["node/0"])
            self.assertIsNone(values["node/1"])
            self.assertEqual(values["node/2"], "4440")
            self.assertEqual(values["node/3"], "")
            self.assertIsNone(values["node/4"])
            self.assertEqual(values["node/5"], "-430")
            self.assertEqual(clear_zero_elevation(path), 0)

    def test_saving_peak_layer_clears_zero_ele(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "peak.geojson"
            source.write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"name": "Zero", "ele": "0.0"},
                            "geometry": {"type": "Point",
                                         "coordinates": [30.0, 36.0]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"name": "Real", "ele": "4440"},
                            "geometry": {"type": "Point",
                                         "coordinates": [30.01, 36.01]},
                        },
                    ],
                }),
                encoding="utf-8",
            )
            pipeline = Pipeline(
                config, BBox(30.0, 35.99, 30.02, 36.02), _FakeRunner(None)
            )
            pipeline._save("peak", source)

            database = sqlite3.connect(config.vector_dir / "peak.sqlite")
            values = dict(database.execute("select name, ele from peak"))
            database.close()
            self.assertIsNone(values["Zero"])
            self.assertEqual(values["Real"], "4440")


class UnderwaterTest(unittest.TestCase):
    """Подводные объекты определяются по воде, а не по знаку высоты."""

    @staticmethod
    def _write_points(path, layer_name, rows):
        from osgeo import ogr, osr

        ogr.UseExceptions()
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(layer_name, srs, ogr.wkbPoint)
        names = ["@id", "name", "ele"]
        if any(row.get("volcano:type") for row in rows):
            names.append("volcano:type")
        for name in names:
            layer.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for name in names:
                if row.get(name) is not None:
                    feature.SetField(name, str(row[name]))
            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint_2D(row["x"], row["y"])
            feature.SetGeometry(point)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _write_water(path):
        from osgeo import ogr, osr

        ogr.UseExceptions()
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer("water_dissolved", srs, ogr.wkbPolygon)
        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
            ring.AddPoint_2D(x, y)
        polygon = ogr.Geometry(ogr.wkbPolygon)
        polygon.AddGeometry(ring)
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(polygon)
        layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _identifiers(path):
        from osgeo import ogr

        dataset = ogr.Open(str(path))
        try:
            layer = dataset.GetLayer(0)
            ids = set()
            for feature in layer:
                index = layer.GetLayerDefn().GetFieldIndex("@id")
                ids.add(feature.GetField(index))
            return ids
        finally:
            dataset = None

    def test_underwater_is_removed_and_negative_land_peak_is_kept(self):
        from qgis_xtopo.core.underwater import remove_underwater

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="underwater"
            )
            config.ensure_directories()
            self._write_water(config.vector_dir / "water_dissolved.sqlite")
            self._write_points(config.vector_dir / "peak.sqlite", "peak", [
                {"@id": "node/1", "name": "Seamount",
                 "ele": "-1600", "x": 0.5, "y": 0.5},
                # Наземные вершины ниже уровня моря: Долина Смерти.
                {"@id": "node/2", "name": "Cinder Hill",
                 "ele": "-29", "x": 2.0, "y": 2.0},
                {"@id": "node/3", "name": "Mars Hill",
                 "ele": "-69", "x": 2.5, "y": 2.5},
            ])
            self._write_points(config.vector_dir / "volcano.sqlite", "volcano", [
                {"@id": "node/4", "name": "Teahitia",
                 "ele": "-1600", "x": 0.6, "y": 0.6},
                {"@id": "node/5", "name": "Land volcano",
                 "ele": "1000", "x": 2.6, "y": 2.6},
                {"@id": "node/6", "name": "Tagged submarine",
                 "ele": "1000", "volcano:type": "submarine",
                 "x": 3.0, "y": 3.0},
                {"@id": "node/7", "name": "Mud submarine",
                 "ele": "1000",
                 "volcano:type": "mud_volcano;submarine",
                 "x": 3.2, "y": 3.2},
            ])
            self._write_points(
                config.vector_dir / "volcano_centroids.sqlite",
                "volcano_centroids",
                [{"@id": "node/4", "name": "Teahitia",
                  "ele": "-1600", "x": 0.6, "y": 0.6}],
            )

            self.assertEqual(remove_underwater(config), 5)
            self.assertEqual(
                self._identifiers(config.vector_dir / "peak.sqlite"),
                {"node/2", "node/3"},
            )
            self.assertEqual(
                self._identifiers(config.vector_dir / "volcano.sqlite"),
                {"node/5"},
            )
            self.assertEqual(
                self._identifiers(
                    config.vector_dir / "volcano_centroids.sqlite"
                ),
                set(),
            )

    def test_peak_in_island_hole_is_kept(self):
        """Точка в дырке морского полигона — суша, а не подводный объект."""
        from osgeo import ogr, osr

        from qgis_xtopo.core.underwater import remove_underwater

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="underwater"
            )
            config.ensure_directories()
            water_path = config.vector_dir / "water_dissolved.sqlite"
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(
                str(water_path)
            )
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            layer = dataset.CreateLayer(
                "water_dissolved", srs, ogr.wkbPolygon
            )
            outer = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
                outer.AddPoint_2D(x, y)
            inner = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0.4, 0.4), (0.6, 0.4), (0.6, 0.6),
                         (0.4, 0.6), (0.4, 0.4)):
                inner.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(outer)
            polygon.AddGeometry(inner)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None

            self._write_points(config.vector_dir / "peak.sqlite", "peak", [
                {"@id": "node/1", "ele": "-10", "x": 0.2, "y": 0.2},
                {"@id": "node/2", "ele": "-10", "x": 0.5, "y": 0.5},
                {"@id": "node/3", "ele": "-10", "x": 2.0, "y": 2.0},
            ])
            self.assertEqual(remove_underwater(config), 1)
            self.assertEqual(
                self._identifiers(config.vector_dir / "peak.sqlite"),
                {"node/2", "node/3"},
            )


class MudVolcanoTest(unittest.TestCase):
    """Грязевые вулканы: тип по имени, перенос и нормализация."""

    FIELDS = ("@id", "name", "name:en", "volcano:type")

    @staticmethod
    def _write(path, layer_name, rows, geometry_type=ogr.wkbUnknown):
        ogr.UseExceptions()
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(layer_name, srs, geometry_type)
        for name in MudVolcanoTest.FIELDS:
            layer.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for name in MudVolcanoTest.FIELDS:
                if row.get(name) is not None:
                    feature.SetField(name, str(row[name]))
            x = row.get("x", 0.0)
            y = row.get("y", 0.0)
            if row.get("polygon"):
                ring = ogr.Geometry(ogr.wkbLinearRing)
                for dx, dy in ((0, 0), (0.2, 0), (0.2, 0.2),
                               (0, 0.2), (0, 0)):
                    ring.AddPoint_2D(x + dx, y + dy)
                geometry = ogr.Geometry(ogr.wkbPolygon)
                geometry.AddGeometry(ring)
            else:
                geometry = ogr.Geometry(ogr.wkbPoint)
                geometry.AddPoint_2D(x, y)
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _rows(path):
        dataset = ogr.Open(str(path))
        try:
            layer = dataset.GetLayer(0)
            definition = layer.GetLayerDefn()
            names = [
                definition.GetFieldDefn(index).GetName()
                for index in range(definition.GetFieldCount())
            ]
            return [
                {name: feature.GetField(name) for name in names}
                for feature in layer
            ]
        finally:
            dataset = None

    @staticmethod
    def _config(directory, queries):
        config = Config(
            qgis_projects_dir=directory, project_name="mud-volcano"
        )
        config.ensure_directories()
        return SimpleNamespace(
            vector_dir=config.vector_dir, array_queries=list(queries)
        )

    def test_rules_recognize_and_clean_names(self):
        for name in (
            "Грязевой вулкан Тиздар",
            "Mud volcano",
            "Palçıq vulkanı",
            "Volcán de lodo",
            "Schlammvulkan",
            "泥火山",
            "گل‌فشان",
            "ტალახის ვულკანი",
        ):
            self.assertTrue(
                volcano_names.is_mud_volcano_name(name), name
            )
        for name in ("Ключевская сопка", "Грязевая гора",
                     "Muddy Creek Volcano"):
            self.assertFalse(
                volcano_names.is_mud_volcano_name(name), name
            )

        self.assertEqual(
            volcano_names.clean_mud_volcano_name(
                "Грязевой вулкан Тиздар"
            ),
            "Тиздар",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name(
                "Малый грязевой вулкан Пугачево"
            ),
            "Малый грязевой вулкан Пугачево",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name(
                "Южно-Сахалинский грязевой вулкан"
            ),
            "Южно-Сахалинский",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name("Mud volcano"), ""
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name("Mud volcano (active)"),
            "",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name("Mud volcano (Tizdar)"),
            "Tizdar",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name("Mud Volcano 1"),
            "Mud Volcano 1",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name(
                "Erin Bouffe Mud Volcano"
            ),
            "Erin Bouffe",
        )
        self.assertEqual(
            volcano_names.clean_mud_volcano_name(
                "Vulcanii noroioși de la Pâclele Mici"
            ),
            "Pâclele Mici",
        )

    def test_dirt_is_normalized_to_mud_volcano(self):
        self.assertTrue(volcano_names.is_mud_type("dirt"))
        self.assertTrue(volcano_names.is_mud_type("Mud_Volcano"))
        self.assertFalse(volcano_names.is_mud_type("scoria"))
        self.assertEqual(
            volcano_names.normalize_mud_type("dirt"), "mud_volcano"
        )
        self.assertEqual(
            volcano_names.normalize_mud_type("mud;submarine"),
            "mud_volcano;submarine",
        )

    def test_mud_volcanoes_move_with_their_centroids(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(
                directory, ["volcano", "volcano_dirt"]
            )
            rows = [
                {"@id": "node/1", "name": "Грязевой вулкан Тиздар"},
                {"@id": "node/2", "name": "Mud volcano"},
                {"@id": "node/3", "name": "Ключевская сопка"},
                {"@id": "node/4", "name": "X", "volcano:type": "dirt"},
                {"@id": "node/5", "name": "Y", "volcano:type": "scoria"},
                {"@id": "node/6", "name": "Palçıq vulkanı",
                 "volcano:type": ""},
                {"@id": "node/7", "name": "Z",
                 "volcano:type": "mud_volcano"},
            ]
            self._write(
                config.vector_dir / "volcano.sqlite", "volcano", rows
            )
            self._write(
                config.vector_dir / "volcano_centroids.sqlite",
                "volcano_centroids", rows, geometry_type=ogr.wkbPoint,
            )
            dirt = [rows[3], rows[6]]
            self._write(
                config.vector_dir / "volcano_dirt.sqlite",
                "volcano_dirt", dirt,
            )
            self._write(
                config.vector_dir / "volcano_dirt_centroids.sqlite",
                "volcano_dirt_centroids", dirt, geometry_type=ogr.wkbPoint,
            )

            stats = mud_volcano.reclassify(config)
            self.assertEqual(stats["moved"], 5)
            self.assertEqual(
                {row["@id"] for row in self._rows(
                    config.vector_dir / "volcano.sqlite"
                )},
                {"node/3", "node/5"},
            )
            dirt_rows = self._rows(
                config.vector_dir / "volcano_dirt.sqlite"
            )
            self.assertEqual(
                {row["@id"] for row in dirt_rows},
                {"node/1", "node/2", "node/4", "node/6", "node/7"},
            )
            self.assertEqual(
                {row["volcano:type"] for row in dirt_rows},
                {"mud_volcano"},
            )
            centroid_rows = self._rows(
                config.vector_dir / "volcano_dirt_centroids.sqlite"
            )
            self.assertEqual(
                {row["@id"] for row in centroid_rows},
                {"node/1", "node/2", "node/4", "node/6", "node/7"},
            )
            self.assertEqual(
                {row["volcano:type"] for row in centroid_rows},
                {"mud_volcano"},
            )

    def test_missing_centroids_are_created(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, ["volcano"])
            self._write(
                config.vector_dir / "volcano.sqlite", "volcano", [
                    {"@id": "node/1", "name": "Mud volcano"},
                    {"@id": "way/2", "name": "Грязевой вулкан",
                     "polygon": True, "x": 1.0, "y": 1.0},
                    {"@id": "node/3", "name": "Ключевская сопка"},
                ],
            )
            stats = mud_volcano.reclassify(config)
            self.assertEqual(stats["moved"], 2)
            self.assertEqual(stats["centroids"], 2)
            self.assertTrue(
                (config.vector_dir / "volcano_dirt.sqlite").exists()
            )
            centroids = self._rows(
                config.vector_dir / "volcano_dirt_centroids.sqlite"
            )
            self.assertEqual(
                {row["@id"] for row in centroids}, {"node/1", "way/2"}
            )

    def test_only_dirt_layer_normalizes_type(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, ["volcano_dirt"])
            rows = [
                {"@id": "node/1", "name": "Mud volcano",
                 "volcano:type": "dirt"},
                {"@id": "node/2", "name": "X",
                 "volcano:type": "mud"},
                {"@id": "node/3", "name": "Y",
                 "volcano:type": "mud_volcano"},
            ]
            self._write(
                config.vector_dir / "volcano_dirt.sqlite",
                "volcano_dirt", rows,
            )
            self._write(
                config.vector_dir / "volcano_dirt_centroids.sqlite",
                "volcano_dirt_centroids", rows, geometry_type=ogr.wkbPoint,
            )
            stats = mud_volcano.reclassify(config)
            self.assertEqual(stats["moved"], 0)
            self.assertEqual(stats["normalized"], 4)
            self.assertEqual(
                {row["volcano:type"] for row in self._rows(
                    config.vector_dir / "volcano_dirt.sqlite"
                )},
                {"mud_volcano"},
            )

    def test_poi_names_clean_mud_volcano_layer(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, ["volcano_dirt"])
            self._write(
                config.vector_dir / "volcano_dirt.sqlite",
                "volcano_dirt", [
                    {"@id": "node/1", "name": "Грязевой вулкан Тиздар"},
                    {"@id": "node/2", "name": "Mud volcano"},
                    {"@id": "node/3",
                     "name": "Малый грязевой вулкан Пугачево"},
                ],
            )
            stats = poi_names.apply(config.vector_dir)
            self.assertEqual(stats["changed"], 2)
            rows = self._rows(
                config.vector_dir / "volcano_dirt.sqlite"
            )
            self.assertEqual(rows[0]["name"], "Тиздар")
            self.assertIsNone(rows[1]["name"])
            self.assertEqual(
                rows[2]["name"], "Малый грязевой вулкан Пугачево"
            )
            self.assertEqual(
                rows[0]["name_original"], "Грязевой вулкан Тиздар"
            )
            self.assertEqual(
                rows[1]["name_original"], "Mud volcano"
            )


class ProgressTrackerTest(unittest.TestCase):
    def test_progress_moves_through_stages(self):
        config = Config(
            project_name="progress",
            bbox="1,2,3,4",
            array_queries=["water", "forest"],
            source_mode="overpass",
        )
        values = []
        tracker = _ProgressTracker(
            progress_stages(config), values.append, queries=2
        )
        report = tracker.wrap(lambda message: None)
        for message in (
            "Проверка параметров",
            "Создание проекта QGIS",
            "Подготовка источника OSM",
            "water: downloaded",
            "Обработка слоёв",
            "[1/2] water",
            "[2/2] forest",
            "Удаление пустых слоёв",
        ):
            report(message)
        tracker.finish()
        self.assertEqual(values, sorted(values))
        self.assertEqual(values[0], 0)
        self.assertEqual(values[-1], 100)
        self.assertGreater(len(set(values)), 5)

    def test_download_and_pbf_progress_share_source_stage(self):
        config = Config(
            project_name="progress",
            bbox="1,2,3,4",
            array_queries=["water"],
        )
        values = []
        tracker = _ProgressTracker(progress_stages(config), values.append, queries=1)
        tracker.observe("Подготовка источника OSM")
        tracker.download_percent(50, "")
        after_download = values[-1]
        tracker.observe("PBF: processed 80000 objects (10%)")
        self.assertGreater(values[-1], after_download)
        tracker.finish()
        self.assertEqual(values, sorted(values))
        self.assertEqual(values[-1], 100)

    def test_download_text_is_passed_to_status(self):
        config = Config(
            project_name="progress",
            bbox="1,2,3,4",
            array_queries=["water"],
        )
        messages = []
        tracker = _ProgressTracker(
            progress_stages(config), None, queries=1, status=messages.append
        )
        tracker.observe("Подготовка источника OSM")
        tracker.download_percent(10, "Загрузка карт: 10% · 0.5 МБ/с")
        self.assertEqual(messages[-1], "Загрузка карт: 10% · 0.5 МБ/с")

    def test_layer_fraction_stays_inside_stage(self):
        config = Config(
            project_name="progress",
            bbox="1,2,3,4",
            array_queries=["water", "forest"],
        )
        stages = progress_stages(config)
        low, high = None, None
        total = sum(weight for _, weight in stages)
        cursor = 0
        for name, weight in stages:
            if name == "Обработка слоёв":
                low = cursor / total * 100
                high = (cursor + weight) / total * 100
            cursor += weight
        values = []
        tracker = _ProgressTracker(stages, values.append, queries=2)
        tracker.observe("Обработка слоёв")
        tracker.fraction(0.5)
        self.assertGreater(values[-1], low)
        self.assertLess(values[-1], high)


class TerrainStageMessageTest(unittest.TestCase):
    """Пока рельеф догружается, журнал должен говорить об этом."""

    def test_waiting_line_while_terrain_runs(self):
        started = threading.Event()
        release = threading.Event()

        def worker():
            started.set()
            release.wait(5)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            messages = []
            _report_terrain_stage(thread, messages.append)
            self.assertEqual(messages[0], "Обработка рельефа")
            self.assertIn("продолжается", messages[1])
        finally:
            release.set()
            thread.join(5)

    def test_no_waiting_line_when_terrain_done(self):
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join(5)
        messages = []
        _report_terrain_stage(thread, messages.append)
        self.assertEqual(messages, ["Обработка рельефа"])


class AreaRoadTest(unittest.TestCase):
    """Площадные дороги: замкнутый контур должен стать полигоном."""

    def setUp(self):
        from osgeo import gdal, ogr

        gdal.UseExceptions()
        ogr.UseExceptions()
        # После завершения QGIS в предыдущих тестах драйверы сброшены.
        ogr.RegisterAll()
        self.ogr = ogr

    def _ring(self, closed=True):
        ogr = self.ogr
        line = ogr.Geometry(ogr.wkbLineString)
        for x, y in ((1, 1), (2, 1), (2, 2), (1, 2)):
            line.AddPoint_2D(x, y)
        if closed:
            line.AddPoint_2D(1, 1)
        return line

    def test_closed_line_becomes_polygon(self):
        from qgis_xtopo.core.pipeline import _polygon_from_geometry

        polygon = _polygon_from_geometry(self._ring())
        self.assertIsNotNone(polygon)
        self.assertEqual(polygon.GetGeometryName(), "POLYGON")
        self.assertAlmostEqual(polygon.Area(), 1.0)

    def test_open_line_stays_line(self):
        from qgis_xtopo.core.pipeline import _polygon_from_geometry

        self.assertIsNone(_polygon_from_geometry(self._ring(closed=False)))

    def test_polygon_untouched(self):
        from qgis_xtopo.core.pipeline import _polygon_from_geometry

        polygon = self.ogr.CreateGeometryFromWkt(
            "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"
        )
        self.assertIsNone(_polygon_from_geometry(polygon))

    def test_area_layers_convert_lines(self):
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("highway_main_area", "place_square_highway_area"):
            steps = [operation for operation, _ in recipe_for(name).steps]
            self.assertIn("linestopolygons", steps)
            self.assertEqual(steps[-2:], ["save", "highway_integrity"])

    def test_glacier_recipe_keeps_only_polygons(self):
        """В слое ледников — только полигоны: разомкнутые way отбрасываются."""
        from qgis_xtopo.core.query_recipes import recipe_for

        steps = recipe_for("glacier").steps
        self.assertEqual(steps[0][0], "linestopolygons")
        self.assertTrue(steps[0][1].get("drop_others"))

    def test_water_overlay_for_rivers_is_fixed(self):
        """Вода для difference рек чинится: иначе слой river пропускается."""
        from qgis_xtopo.core.query_recipes import recipe_for

        steps = [operation for operation, _ in recipe_for("water_without_riverbanks").steps]
        self.assertEqual(steps, ["fix", "save"])

    def test_drop_others_removes_non_polygonal_geometry(self):
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="area",
                bbox="1,1,3,3",
                array_queries=["glacier"],
            )
            config.ensure_directories()
            source = config.temp_dir / "glacier.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": "closed-way"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [
                                [1, 1], [2, 1], [2, 2], [1, 2], [1, 1],
                            ],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": "open-way"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[1, 1], [2, 2]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": "relation"},
                        "geometry": {
                            "type": "MultiPolygon",
                            "coordinates": [[[
                                [0, 0], [1, 0], [1, 1], [0, 1], [0, 0],
                            ]]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": "node"},
                        "geometry": {"type": "Point", "coordinates": [1, 1]},
                    },
                ],
            }), encoding="utf-8")
            pipeline = Pipeline(config, BBox(1, 1, 3, 3), _FakeRunner(None))
            current = pipeline._step(
                "glacier", source, "linestopolygons", {"drop_others": True}
            )
            dataset = ogr.Open(str(current))
            layer = dataset.GetLayer(0)
            features = list(layer)
            self.assertEqual(len(features), 2)
            for feature in features:
                name = feature.GetGeometryRef().GetGeometryName()
                self.assertIn(name, ("POLYGON", "MULTIPOLYGON"), feature.GetField("id"))
            dataset = None

    def test_optional_conversion_without_polygons_returns_none(self):
        """У пролива без площадей шаг заканчивает рецепт без предупреждения."""
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline, PipelineError

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="area",
                bbox="1,1,3,3",
                array_queries=["strait"],
            )
            config.ensure_directories()
            source = config.temp_dir / "strait.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": "open-way"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[1, 1], [2, 2]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": "node"},
                        "geometry": {"type": "Point", "coordinates": [1, 1]},
                    },
                ],
            }), encoding="utf-8")
            pipeline = Pipeline(config, BBox(1, 1, 3, 3), _FakeRunner(None))
            step = {
                "drop_others": True, "optional": True,
            }
            self.assertIsNone(
                pipeline._step("strait", source, "linestopolygons", step)
            )
            with self.assertRaises(PipelineError):
                pipeline._step(
                    "strait", source, "linestopolygons",
                    {"drop_others": True},
                )

    def test_strait_without_polygons_is_not_skipped(self):
        """Слой пролива остаётся в проекте без предупреждения."""
        from unittest import mock

        from qgis_xtopo.core.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="area",
                bbox="1,1,3,3",
                array_queries=["strait"],
            )
            config.ensure_directories()
            source = config.temp_dir / "strait.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": "line"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[1, 1], [2, 2]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": "point"},
                        "geometry": {"type": "Point", "coordinates": [1, 1]},
                    },
                ],
            }), encoding="utf-8")
            messages = []
            pipeline = Pipeline(
                config, BBox(1, 1, 3, 3), _FakeRunner(None),
                progress=messages.append,
            )
            with mock.patch.object(
                Pipeline, "_source_geojson", return_value=source
            ):
                self.assertTrue(pipeline._run_layer("strait", None, 1, 1))
            self.assertEqual(pipeline.warnings, [])
            self.assertTrue((config.vector_dir / "strait.sqlite").exists())
            self.assertFalse((config.vector_dir / "strait_skel.sqlite").exists())
            self.assertTrue(
                any("остальные шаги пропущены" in message
                    for message in messages),
                messages,
            )

    def test_layer_recipe_saves_polygons(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="area",
                bbox="1,1,3,3",
                array_queries=["highway_main_area"],
            )
            config.ensure_directories()
            source = config.temp_dir / "source.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"name": "Площадь"},
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [
                            [1, 1], [2, 1], [2, 2], [1, 2], [1, 1],
                        ],
                    },
                }],
            }), encoding="utf-8")
            pipeline = Pipeline(config, BBox(1, 1, 3, 3), _FakeRunner(None))
            current = pipeline._step(
                "highway_main_area", source, "linestopolygons", {},
            )
            pipeline._step("highway_main_area", current, "save", {
                "suffix": "", "layer_name": None, "target_crs": None,
            })
            path = config.vector_dir / "highway_main_area.sqlite"
            from osgeo import ogr

            ogr.UseExceptions()
            dataset = ogr.Open(str(path))
            layer = dataset.GetLayerByName("highway_main_area")
            self.assertIsNotNone(layer)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = next(iter(layer))
            self.assertEqual(
                ogr.GeometryTypeToName(
                    feature.GetGeometryRef().GetGeometryType()
                ),
                "Polygon",
            )




class LabelAxisTest(unittest.TestCase):
    """Шаг label_axis строит линии подписи без GRASS."""

    def test_builds_lines_and_keeps_fields(self):
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "wood.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("wood", None, ogr.wkbPolygon)
            layer.CreateField(ogr.FieldDefn("id", ogr.OFTString))
            layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("id", "way/1")
            feature.SetField("name", "Лес")
            ring = ogr.Geometry(ogr.wkbLinearRing)
            corners = ((0.0, 0.0), (0.02, 0.0), (0.02, 0.006), (0.0, 0.006))
            for x, y in corners + corners[:1]:
                ring.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None

            pipeline = Pipeline(config, BBox(0, 0, 0.02, 0.006), _FakeRunner(None))
            output = pipeline._label_axis("wood", source, False)
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiLineString)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = next(iter(layer))
            self.assertEqual(feature.GetField("id"), "way/1")
            self.assertEqual(feature.GetField("name"), "Лес")
            self.assertEqual(
                feature.GetGeometryRef().GetGeometryName(), "MULTILINESTRING"
            )
            dataset = None

    def test_line_feature_does_not_trigger_area_warning(self):
        """GetArea не вызывается у линий: GDAL иначе пишет предупреждение."""
        from osgeo import gdal, ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "wetland.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("wetland", None, ogr.wkbUnknown)
            layer.CreateField(ogr.FieldDefn("id", ogr.OFTString))
            layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
            line = ogr.Geometry(ogr.wkbLineString)
            line.AddPoint_2D(0.0, 0.0)
            line.AddPoint_2D(0.02, 0.006)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("id", "way/1")
            feature.SetField("name", "Протока")
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            corners = ((0.0, 0.0), (0.02, 0.0), (0.02, 0.006), (0.0, 0.006))
            for x, y in corners + corners[:1]:
                ring.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("id", "relation/1")
            feature.SetField("name", "Болото")
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None

            messages = []

            def handler(_cls, _number, message):
                if "OGR_G_Area" in message:
                    messages.append(message)

            pipeline = Pipeline(config, BBox(0, 0, 0.02, 0.006), _FakeRunner(None))
            gdal.PushErrorHandler(handler)
            try:
                pipeline._label_axis("wetland", source, False)
            finally:
                gdal.PopErrorHandler()
            self.assertEqual(messages, [])

    def test_skips_duplicate_name_and_outline(self):
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "glacier.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("glacier", None, ogr.wkbPolygon)
            layer.CreateField(ogr.FieldDefn("id", ogr.OFTString))
            layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
            corners = ((0.0, 0.0), (0.02, 0.0), (0.02, 0.006), (0.0, 0.006))
            for index, shift in enumerate((0.0, 1e-9, 0.05)):
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("id", f"relation/{index + 1}")
                feature.SetField("name", "Ледник")
                ring = ogr.Geometry(ogr.wkbLinearRing)
                for x, y in corners + corners[:1]:
                    ring.AddPoint_2D(x + shift, y)
                polygon = ogr.Geometry(ogr.wkbPolygon)
                polygon.AddGeometry(ring)
                feature.SetGeometry(polygon)
                layer.CreateFeature(feature)
            dataset = None

            pipeline = Pipeline(config, BBox(0, 0, 0.07, 0.006), _FakeRunner(None))
            output = pipeline._label_axis("glacier", source, False)
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            ids = [feature.GetField("id") for feature in layer]
            self.assertEqual(ids, ["relation/1", "relation/3"])
            dataset = None

    @unittest.skipUnless(
        os.environ.get("QGIS_XTOPO_TEST_AUTOMAP"),
        "нужен QGIS_XTOPO_TEST_AUTOMAP с каталогом vector проекта",
    )
    def test_real_duplicate_is_skipped(self):
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        source = Path(os.environ["QGIS_XTOPO_TEST_AUTOMAP"]) / "glacier.sqlite"
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            pipeline = Pipeline(
                config, BBox(7.8, 46.0, 7.95, 46.12), _FakeRunner(None)
            )
            output = pipeline._label_axis("glacier", source, True)
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 190)
            names = [feature.GetField("name") for feature in layer
                     if feature.GetField("name") == "Feegletscher"]
            self.assertEqual(len(names), 1)
            dataset = None

    def test_named_only_skips_unnamed_objects(self):
        """Безымянным объектам линии не нужны: подписи всё равно нет."""
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "wood.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("wood", None, ogr.wkbPolygon)
            layer.CreateField(ogr.FieldDefn("id", ogr.OFTString))
            layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
            corners = ((0.0, 0.0), (0.02, 0.0), (0.02, 0.006), (0.0, 0.006))
            for index, name in enumerate(("Лес", "")):
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("id", f"way/{index + 1}")
                feature.SetField("name", name)
                ring = ogr.Geometry(ogr.wkbLinearRing)
                for x, y in corners + corners[:1]:
                    ring.AddPoint_2D(x + index * 0.05, y)
                polygon = ogr.Geometry(ogr.wkbPolygon)
                polygon.AddGeometry(ring)
                feature.SetGeometry(polygon)
                layer.CreateFeature(feature)
            dataset = None

            pipeline = Pipeline(
                config, BBox(0, 0, 0.07, 0.006), _FakeRunner(None),
            )
            output = pipeline._label_axis("wood", source, False, True)
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = next(iter(layer))
            self.assertEqual(feature.GetField("id"), "way/1")
            dataset = None

    def test_named_only_without_names_gives_empty_layer(self):
        """Слой без полей с именем остаётся пустым, но ошибки не даёт."""
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "wetland.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("wetland", None, ogr.wkbPolygon)
            layer.CreateField(ogr.FieldDefn("natural", ogr.OFTString))
            ring = ogr.Geometry(ogr.wkbLinearRing)
            corners = ((0.0, 0.0), (0.02, 0.0), (0.02, 0.006), (0.0, 0.006))
            for x, y in corners + corners[:1]:
                ring.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("natural", "wetland")
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None

            pipeline = Pipeline(
                config, BBox(0, 0, 0.02, 0.006), _FakeRunner(None),
            )
            output = pipeline._label_axis("wetland", source, False, True)
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 0)
            dataset = None


class CentroidStepTest(unittest.TestCase):
    """Шаг centroid пишет точки и не оставляет пустые геометрии."""

    def test_empty_geometry_is_not_written_to_point_layer(self):
        from osgeo import gdal, ogr

        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "power_plant.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("power_plant", None, ogr.wkbUnknown)
            layer.CreateField(ogr.FieldDefn("id", ogr.OFTString))
            geometries = (
                ("point", "POINT (0 0)"),
                ("polygon", "POLYGON ((1 1, 2 1, 2 2, 1 1))"),
                ("line", "LINESTRING (3 3, 4 4)"),
                ("empty", "MULTILINESTRING EMPTY"),
            )
            for identifier, wkt in geometries:
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("id", identifier)
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                layer.CreateFeature(feature)
            dataset = None

            messages = []

            def handler(_cls, _number, message):
                if "inserted into layer" in message:
                    messages.append(message)

            pipeline = Pipeline(config, BBox(0, 0, 4, 4), _FakeRunner(None))
            gdal.PushErrorHandler(handler)
            try:
                output = pipeline._step(
                    "power_plant", source, "centroid", {}
                )
            finally:
                gdal.PopErrorHandler()
            self.assertEqual(messages, [])
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(ogr.GT_Flatten(layer.GetGeomType()), ogr.wkbPoint)
            self.assertEqual(layer.GetFeatureCount(), 3)
            for feature in layer:
                self.assertEqual(
                    feature.GetGeometryRef().GetGeometryName(), "POINT"
                )
            dataset = None

    def test_empty_collection_uses_geometry_saved_before_fix(self):
        """fixgeometries обнуляет коллекции relation, но центр не теряется."""
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline, save_vector

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "power_plant.geojson"
            source.write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"@id": "relation/1"},
                        "geometry": {
                            "type": "GeometryCollection",
                            "geometries": [
                                {"type": "Point", "coordinates": [0, 0]},
                                {"type": "Point", "coordinates": [2, 2]},
                            ],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            save_vector(
                source, config.vector_dir / "power_plant.sqlite",
                "power_plant",
            )
            fixed = config.temp_dir / "fixed.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(
                str(fixed)
            )
            layer = dataset.CreateLayer("power_plant", None, ogr.wkbUnknown)
            layer.CreateField(ogr.FieldDefn("@id", ogr.OFTString))
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("@id", "relation/1")
            feature.SetGeometry(ogr.Geometry(ogr.wkbGeometryCollection))
            layer.CreateFeature(feature)
            dataset = None

            pipeline = Pipeline(config, BBox(0, 0, 4, 4), _FakeRunner(None))
            output = pipeline._step("power_plant", fixed, "centroid", {})
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = next(iter(layer))
            geometry = feature.GetGeometryRef()
            self.assertEqual(geometry.GetGeometryName(), "POINT")
            self.assertAlmostEqual(geometry.GetX(), 1.0)
            self.assertAlmostEqual(geometry.GetY(), 1.0)
            dataset = None

    def test_missing_base_layer_does_not_fail_centroid(self):
        """Слой без базового файла не теряется из-за пустой коллекции.

        ``save_vector`` включает в GDAL режим исключений, и попытка
        прочитать несуществующий базовый слой раньше роняла весь слой
        (place_of_worship_christian в сборке Осло).
        """
        from osgeo import ogr

        from qgis_xtopo.core.pipeline import Pipeline, save_vector

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            # Включает gdal.UseExceptions()/ogr.UseExceptions(), как при
            # обычной подготовке после первого save_vector().
            source = config.temp_dir / "plain.geojson"
            source.write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"@id": "way/99"},
                        "geometry": {
                            "type": "Point", "coordinates": [0, 0],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            save_vector(
                source, config.vector_dir / "dummy.sqlite", "dummy"
            )

            fixed = config.temp_dir / "fixed.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(
                str(fixed)
            )
            layer = dataset.CreateLayer(
                "place_of_worship_christian", None, ogr.wkbUnknown
            )
            layer.CreateField(ogr.FieldDefn("@id", ogr.OFTString))
            for identifier, geometry in (
                ("relation/1", ogr.Geometry(ogr.wkbGeometryCollection)),
                ("way/2", ogr.CreateGeometryFromWkt(
                    "POLYGON ((0 0, 2 0, 2 2, 0 2, 0 0))"
                )),
            ):
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("@id", identifier)
                feature.SetGeometry(geometry)
                layer.CreateFeature(feature)
            dataset = None

            pipeline = Pipeline(
                config, BBox(0, 0, 4, 4), _FakeRunner(None)
            )
            output = pipeline._step(
                "place_of_worship_christian", fixed, "centroid", {}
            )
            dataset = ogr.Open(str(output))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = next(iter(layer))
            self.assertEqual(feature.GetField("@id"), "way/2")
            dataset = None


class LabelCacheTest(unittest.TestCase):
    """Линии подписи берутся из кэша при повторной подготовке."""

    def _source(self, path, count=1):
        from osgeo import ogr

        dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(path))
        layer = dataset.CreateLayer("wood", None, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn("id", ogr.OFTString))
        layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
        corners = ((0.0, 0.0), (0.02, 0.0), (0.02, 0.006), (0.0, 0.006))
        for index in range(count):
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("id", f"way/{index + 1}")
            feature.SetField("name", "Лес")
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in corners + corners[:1]:
                ring.AddPoint_2D(x + index * 0.05, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
        dataset = None

    def _lines(self, path):
        from osgeo import ogr

        dataset = ogr.Open(str(path))
        layer = dataset.GetLayer(0)
        lines = [
            feature.GetGeometryRef().ExportToWkt()
            for feature in layer
        ]
        dataset = None
        return lines

    def test_second_run_uses_cache(self):
        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "wood.gpkg"
            self._source(source)
            messages = []
            pipeline = Pipeline(
                config, BBox(0, 0, 0.02, 0.006), _FakeRunner(None),
                progress=messages.append,
            )
            first = pipeline._label_axis("wood", source, False)
            lines = self._lines(first)
            self.assertEqual(len(lines), 1)

            messages.clear()
            second = pipeline._label_axis("wood", source, False)
            self.assertEqual(self._lines(second), lines)
            self.assertTrue(
                any("restored from cache" in message for message in messages),
                messages,
            )

    def test_changed_layer_is_recalculated(self):
        from qgis_xtopo.core.pipeline import Pipeline

        ogr.RegisterAll()
        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="logic")
            config.ensure_directories()
            source = config.temp_dir / "wood.gpkg"
            self._source(source)
            messages = []
            pipeline = Pipeline(
                config, BBox(0, 0, 0.07, 0.006), _FakeRunner(None),
                progress=messages.append,
            )
            pipeline._label_axis("wood", source, False)

            self._source(source, count=2)
            messages.clear()
            output = pipeline._label_axis("wood", source, False)
            self.assertEqual(len(self._lines(output)), 2)
            self.assertFalse(
                any("restored from cache" in message for message in messages),
                messages,
            )


class LabelCacheFileTest(unittest.TestCase):
    """Кэш линий подписи: запись целиком, чистка только своих файлов."""

    class _Config:
        def __init__(self, root):
            self.label_cache_dir = Path(root)

    def test_restore_writes_the_whole_file(self):
        from qgis_xtopo.core import label_cache

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._Config(root / "cache")
            key = "0123456789abcdef"
            source = root / "lines.gpkg"
            source.write_bytes(b"lines")
            label_cache.store(config, key, source)
            target = root / "out" / "lines.gpkg"
            self.assertTrue(label_cache.restore(config, key, target))
            self.assertEqual(target.read_bytes(), b"lines")
            # Временного файла не осталось.
            self.assertFalse(
                target.with_name(target.name + ".part").exists()
            )

    def test_prune_keeps_foreign_files(self):
        from qgis_xtopo.core import label_cache

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._Config(root / "cache")
            key = "0123456789abcdef"
            source = root / "lines.gpkg"
            source.write_bytes(b"lines")
            label_cache.store(config, key, source)
            foreign = root / "cache" / "readme.txt"
            foreign.write_text("x", encoding="utf-8")
            part = root / "cache" / "0123456789abcdef.gpkg.part"
            part.write_bytes(b"part")
            label_cache._prune(root / "cache")
            self.assertTrue(foreign.exists())
            self.assertTrue(part.exists())

    def test_missing_cache_is_reported(self):
        from qgis_xtopo.core import label_cache

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._Config(root / "cache")
            target = root / "out" / "lines.gpkg"
            self.assertFalse(
                label_cache.restore(config, "0123456789abcdef", target)
            )
            self.assertFalse(target.exists())


class LabelAxisRecipeTest(unittest.TestCase):
    """Рецепт подписи не должен заранее сглаживать контур."""

    def test_label_axis_uses_unsmoothed_geometry(self):
        # buffer/simplify перед label_axis глушают узкие ветки ледников
        # (у Allalingletscher линия уходила под надпись «3346 м» вместо
        # главной ветки): алгоритм сам упрощает контур, как ему нужно.
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("glacier", "bay_polygon", "wetland", "strait"):
            steps = [operation for operation, _ in recipe_for(name).steps]
            axis = steps.index("label_axis")
            self.assertNotIn("buffer", steps[:axis], name)
            self.assertNotIn("simplify", steps[:axis], name)

    def test_wood_uses_polygon_labels_without_label_lines(self):
        # Лес подписывается внутри полигона, поэтому окрестные линии
        # подписи и промежуточные контуры ему больше не строятся.
        from qgis_xtopo.core.query_recipes import recipe_for

        steps = [operation for operation, _ in recipe_for("wood").steps]
        self.assertEqual(steps, ["fix", "save"])


class ProcessingImportTest(unittest.TestCase):
    def test_empty_local_processing_dir_does_not_shadow_qgis(self):
        """Пустой processing/ в корне не должен подменять пакет QGIS."""
        import sys

        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core import pipeline

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "processing").mkdir()
            saved = {
                name: module for name, module in sys.modules.items()
                if name == "processing" or name.startswith("processing.")
            }
            for name in saved:
                del sys.modules[name]
            sys.path.insert(0, directory)
            try:
                module, _Processing = pipeline._load_processing()
                self.assertTrue(hasattr(module, "core"))
            finally:
                sys.path.remove(directory)
                for name in list(sys.modules):
                    if name == "processing" or name.startswith("processing."):
                        del sys.modules[name]
                sys.modules.update(saved)


class GeometryRepairRecipeTest(unittest.TestCase):
    """Растворение воды создаёт самопересечения, ломающие difference."""

    def test_dissolved_water_is_repaired_after_singleparts(self):
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("water", "water_intermittent"):
            steps = [operation for operation, _ in recipe_for(name).steps]
            after = steps[steps.index("singleparts") + 1:]
            self.assertIn("fix", after, name)
            self.assertEqual(steps[-1], "save", name)

    def test_raw_polygon_layers_are_repaired(self):
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("bare_rock", "scree"):
            steps = [operation for operation, _ in recipe_for(name).steps]
            self.assertEqual(steps[0], "fix", name)

    def test_admin_boundaries_are_repaired_before_polygonstolines(self):
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("admin_level_2", "admin_level_4"):
            steps = [operation for operation, _ in recipe_for(name).steps]
            self.assertEqual(steps[0], "fix", name)
            self.assertEqual(steps[1], "polygonstolines", name)

    def test_admin_boundaries_keep_per_way_lines_before_dissolve(self):
        """Имена границ берутся из lines: dissolve теряет @id линий."""
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("admin_level_2", "admin_level_4"):
            steps = recipe_for(name).steps
            operations = [operation for operation, _ in steps]
            save_lines = [
                index for index, (operation, params) in enumerate(steps)
                if operation == "save" and params.get("suffix") == "_lines"
            ]
            self.assertEqual(len(save_lines), 1, name)
            index = save_lines[0]
            self.assertLess(
                operations.index("polygonstolines"), index, name
            )
            self.assertLess(index, operations.index("dissolve"), name)

    def test_admin_queries_skip_buildings(self):
        """Здания с admin_level не попадают в административные слои."""
        from qgis_xtopo.core.resources import read_query

        for name in (
            "admin_level_2", "admin_level_4",
            "admin_level_2_relation", "admin_level_4_relation",
            "place_admin_centre_2", "place_admin_centre_4",
            "place_admin_centre_6",
        ):
            for line in read_query(name).splitlines():
                if "admin_level" in line:
                    self.assertIn('[!"building"]', line, name)

    def test_admin_queries_skip_historic_and_disputed_boundaries(self):
        """Исторические и спорные границы не должны попадать на карту."""
        from qgis_xtopo.core.resources import read_query

        for name in (
            "admin_level_2", "admin_level_4",
            "admin_level_2_relation", "admin_level_4_relation",
        ):
            for line in read_query(name).splitlines():
                if "admin_level" not in line:
                    continue
                self.assertIn('["boundary"!="historic"]', line, name)
                self.assertIn('["boundary"!="disputed"]', line, name)
                self.assertIn('["disputed"!="yes"]', line, name)

    def test_camp_site_query_skips_protected_areas(self):
        """Кемпинг с boundary=protected_area не попадает в слой кемпингов."""
        from qgis_xtopo.core.pbf_source import filter_features
        from qgis_xtopo.core.resources import read_query

        text = read_query("camp_site")
        protected = {
            "properties": {
                "tourism": "camp_site",
                "boundary": "protected_area",
                "@type": "relation",
            },
        }
        camp = {
            "properties": {"tourism": "camp_site", "@type": "node"},
        }
        self.assertEqual(filter_features([protected], text), [])
        self.assertEqual(filter_features([camp], text), [camp])

    def test_admin_relation_rings_are_oriented(self):
        """Кольца отношений ориентируются до подписи по границе."""
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in ("admin_level_2_relation", "admin_level_4_relation"):
            steps = [operation for operation, _ in recipe_for(name).steps]
            self.assertEqual(steps[0], "save", name)
            self.assertEqual(steps[-1], "orient_rings", name)

    def test_barrier_repairs_invalid_relations(self):
        """Крепостные стены — вложенные мультиполигоны, QGIS их отбрасывает."""
        from qgis_xtopo.core.query_recipes import recipe_for

        steps = recipe_for("barrier").steps
        self.assertEqual(steps[0][0], "fix")
        # Слой смешанный: GeoPackage объявил бы его линейным и предупредил
        # о полигонах, поэтому промежуточный файл пишется в GeoJSON.
        self.assertEqual(steps[0][1].get("extension"), "geojson")
        self.assertEqual(steps[1][0], "save")

    def test_centroid_inputs_are_repaired(self):
        """Самопересечение в полигоне роняло native:centroids."""
        from qgis_xtopo.core.query_recipes import POINT_CENTROID, recipe_for

        names = set(POINT_CENTROID) | {
            "highway_main_bridge", "waterfall", "weir",
            "monastery_christian", "place_of_worship_christian",
            "place_of_worship_christian_ruins", "ford",
            "railway_stop_names", "railway_station_icons",
            "railway_halt_icons", "aerialway_station",
            "building_train_station",
        }
        for name in sorted(names):
            steps = [operation for operation, _ in recipe_for(name).steps]
            centroid = steps.index("centroid")
            self.assertIn("fix", steps[:centroid], name)

    def test_centroid_base_is_saved_before_fix(self):
        """Базовый площадной слой не должен стать MultiPolygon."""
        from qgis_xtopo.core.query_recipes import recipe_for

        for name in (
            "power_plant", "monastery_christian",
            "place_of_worship_christian",
            "place_of_worship_christian_ruins",
        ):
            steps = [
                operation for operation, _ in recipe_for(name).steps
            ]
            self.assertEqual(
                steps[:4], ["save", "fix", "centroid", "save"], name
            )


class InvalidGeometryRetryTest(unittest.TestCase):
    def test_error_messages_are_recognized(self):
        from qgis_xtopo.core.pipeline import (
            PipelineError, _is_invalid_geometry_error,
        )

        messages = (
            "native:centroids failed: Объект (1) из \"power_plant_source\" "
            "содержит некорректную геометрию.",
            "Feature (1) has invalid geometry.",
            "Self-intersection at or near point 1 2",
            "TopologyException: side location conflict",
            "Too few points in geometry component",
        )
        for message in messages:
            self.assertTrue(
                _is_invalid_geometry_error(PipelineError(message)), message
            )
        self.assertFalse(_is_invalid_geometry_error(
            PipelineError("native:centroids produced an empty layer")
        ))

    def test_step_is_retried_after_repair(self):
        from unittest import mock

        from qgis_xtopo.core.pipeline import Pipeline, PipelineError

        pipeline = Pipeline(mock.Mock(), None, mock.Mock())
        calls = []

        def step(name, current, operation, parameters):
            calls.append(operation)
            if operation == "centroid" and current == "source":
                raise PipelineError(
                    "native:centroids failed: объект содержит "
                    "некорректную геометрию"
                )
            if operation == "fix":
                return "fixed"
            return current

        with mock.patch.object(pipeline, "_step", side_effect=step):
            result = pipeline._step_with_repair(
                "power_plant", "source", "centroid", {}
            )
        self.assertEqual(result, "fixed")
        self.assertEqual(calls, ["centroid", "fix", "centroid"])


class PolygonToLinesFallbackTest(unittest.TestCase):
    """Слой из одних линий не должен теряться на polygonstolines."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config(
            qgis_projects_dir=self.directory.name, project_name="logic"
        )
        self.config.ensure_directories()

    def _layer(self, geometry_type, coordinates, name="lines.geojson"):
        path = self.config.temp_dir / name
        path.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"id": 1},
                    "geometry": {
                        "type": geometry_type,
                        "coordinates": coordinates,
                    },
                }],
            }),
            encoding="utf-8",
        )
        return path

    def test_line_only_layer_keeps_lines(self):
        path = self._layer("LineString", [[1, 2], [1.1, 2.1]])
        calls = []

        def run(parameters):
            calls.append(parameters)
            return {"OUTPUT": parameters["OUTPUT"]}

        pipeline = Pipeline(
            self.config, BBox(1, 2, 3, 4), _FakeRunner(run)
        )
        result = pipeline._step(
            "admin_level_2", str(path), "polygonstolines", {}
        )
        self.assertEqual(result, str(path))
        self.assertEqual(calls, [])

    def test_mixed_layer_keeps_lines(self):
        """В смешанном слое контуры полигонов и линии сохраняются оба."""
        path = self.config.temp_dir / "mixed.geojson"
        path.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": 1},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[
                                [0, 0], [0, 1], [1, 1], [1, 0], [0, 0],
                            ]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": 2},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[2, 0], [3, 1]],
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )
        calls = []

        def run(parameters):
            calls.append(parameters)
            return {"OUTPUT": parameters["OUTPUT"]}

        pipeline = Pipeline(
            self.config, BBox(1, 2, 3, 4), _FakeRunner(run)
        )
        result = pipeline._step(
            "admin_level_2", str(path), "polygonstolines", {}
        )
        # Смешанный слой обрабатывается без native:polygonstolines.
        self.assertEqual(calls, [])
        dataset = ogr.Open(result)
        layer = dataset.GetLayer(0)
        shapes = {
            feature.GetField("id"): feature.GetGeometryRef().Clone()
            for feature in layer
        }
        self.assertEqual(sorted(shapes), [1, 2])
        for geometry in shapes.values():
            self.assertEqual(geometry.GetGeometryName(), "MULTILINESTRING")
            self.assertFalse(geometry.IsEmpty())

    def test_mixed_layer_preserves_ring_direction(self):
        """Контур полигона сохраняет направление кольца.

        Сторона штриховки обрыва задана направлением way: разворот
        кольца на этом шаге отправил бы штрихи внутрь.
        """
        path = self.config.temp_dir / "mixed_ring.geojson"
        ring = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]
        path.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": 1},
                        "geometry": {"type": "Polygon", "coordinates": [ring]},
                    },
                    {
                        "type": "Feature",
                        "properties": {"id": 2},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[2, 0], [3, 1]],
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )
        pipeline = Pipeline(
            self.config, BBox(1, 2, 3, 4), _FakeRunner(lambda p: {})
        )
        result = pipeline._step(
            "cliff", str(path), "polygonstolines", {}
        )
        dataset = ogr.Open(result)
        self.assertIsNotNone(dataset)
        found = False
        for feature in dataset.GetLayer(0):
            if feature.GetField("id") != 1:
                continue
            found = True
            line = feature.GetGeometryRef().GetGeometryRef(0)
            points = [line.GetPoint(i)[:2]
                      for i in range(line.GetPointCount())]
            area = sum(
                points[i - 1][0] * points[i][1]
                - points[i][0] * points[i - 1][1]
                for i in range(len(points))
            ) / 2
            self.assertGreater(area, 0, "кольцо развернулось")
        self.assertTrue(found)
        dataset = None

    def test_polygon_layer_is_converted(self):
        path = self._layer(
            "Polygon", [[[1, 2], [1, 2.1], [1.1, 2.1], [1, 2]]],
            name="areas.geojson",
        )
        calls = []

        def run(parameters):
            calls.append(parameters)
            _feature_collection(parameters["OUTPUT"])
            return {"OUTPUT": parameters["OUTPUT"]}

        pipeline = Pipeline(
            self.config, BBox(1, 2, 3, 4), _FakeRunner(run)
        )
        result = pipeline._step(
            "admin_level_2", str(path), "polygonstolines", {}
        )
        self.assertNotEqual(result, str(path))
        self.assertEqual(len(calls), 1)

    def test_fix_extension_controls_intermediate_format(self):
        """Смешанному слою нужен GeoJSON: GPKG ругается на полигоны."""

        def run(parameters):
            Path(parameters["OUTPUT"]).write_text("", encoding="utf-8")
            return {"OUTPUT": parameters["OUTPUT"]}

        pipeline = Pipeline(
            self.config, BBox(1, 2, 3, 4), _FakeRunner(run)
        )
        mixed = pipeline._step(
            "barrier", "source", "fix", {"extension": "geojson"}
        )
        self.assertEqual(Path(mixed).suffix, ".geojson")
        default = pipeline._step("barrier", "source", "fix", {})
        self.assertEqual(Path(default).suffix, ".gpkg")


class AdminNameFallbackTest(unittest.TestCase):
    """Названия стран собираются из замкнутых линий, если нет отношения."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config(
            qgis_projects_dir=self.directory.name, project_name="logic"
        )
        self.config.ensure_directories()
        self.target = (
            self.config.vector_dir / "admin_level_2_relation.sqlite"
        )

    def _write_lines(self, features):
        source = self.config.temp_dir / "lines.geojson"
        source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": features,
            }),
            encoding="utf-8",
        )
        save_vector(
            source,
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            "admin_level_2_dissolved",
        )

    @staticmethod
    def _feature(name, coordinates, **properties):
        values = {}
        if name is not None:
            values["name"] = name
        values.update(properties)
        return {
            "type": "Feature",
            "properties": values,
            "geometry": {
                "type": "LineString",
                "coordinates": coordinates,
            },
        }

    def test_closed_ring_becomes_name_polygon(self):
        self._write_lines([
            self._feature(
                "Closed", [[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]
            ),
            self._feature("Open", [[2, 0], [3, 1]]),
        ])
        messages = []
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None),
            progress=messages.append,
        )
        pipeline._admin_name_fallback()

        self.assertTrue(self.target.exists())
        dataset = ogr.Open(str(self.target))
        layer = dataset.GetLayer(0)
        features = list(layer)
        self.assertEqual(len(features), 1)
        self.assertEqual(features[0].GetField("name"), "Closed")
        self.assertIsNone(features[0].GetField("open_border"))
        self.assertEqual(
            features[0].GetGeometryRef().GetGeometryName(), "MULTIPOLYGON"
        )
        self.assertIn("подписи собраны", messages[-1])

    def test_closed_ring_polygon_is_counter_clockwise(self):
        """Внутренность полигона должна оставаться слева от границы."""
        from qgis_xtopo.core.pipeline import _ring_is_clockwise

        self._write_lines([
            self._feature(
                "Closed", [[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]
            ),
        ])
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        pipeline._admin_name_fallback()

        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        ring = feature.GetGeometryRef().GetGeometryRef(0).GetGeometryRef(0)
        self.assertFalse(_ring_is_clockwise(ring))

    def test_orient_rings_step_rewrites_saved_layer(self):
        """Шаг orient_rings правит уже сохранённый слой отношений."""
        from qgis_xtopo.core.pipeline import _ring_is_clockwise

        source = self.config.temp_dir / "rings.geojson"
        source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"name": "Region"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [0, 0], [0, 1], [1, 1], [1, 0], [0, 0],
                        ]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        save_vector(source, self.target, "admin_level_2_relation")
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        pipeline._step(
            "admin_level_2_relation", source, "orient_rings", {}
        )

        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        self.assertFalse(
            _ring_is_clockwise(feature.GetGeometryRef().GetGeometryRef(0))
        )
        self.assertEqual(feature.GetField("name"), "Region")

    def test_open_lines_do_not_create_names(self):
        self._write_lines([self._feature("Open", [[2, 0], [3, 1]])])
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        pipeline._admin_name_fallback()
        self.assertFalse(self.target.exists())

    def test_empty_temporary_layer_closes_as_valid_gpkg(self):
        """Пустой GPKG-слой не должен разрушаться при закрытии.

        Откат транзакции удалял таблицу вместе с rtree-триггерами, и GDAL
        писал ``no such table`` при уничтожении DataSource.
        """
        from qgis_xtopo.core.pipeline import _GpkgWriter

        self._write_lines([self._feature("Open", [[2, 0], [3, 1]])])
        source = ogr.Open(
            str(self.config.vector_dir / "admin_level_2_dissolved.sqlite")
        )
        layer = source.GetLayer(0)
        path = self.config.temp_dir / "empty.gpkg"
        writer = _GpkgWriter(
            path, "empty", layer.GetLayerDefn(), layer.GetSpatialRef()
        )
        writer.close(commit=False)
        layer = None
        source = None

        dataset = ogr.Open(str(path))
        self.assertIsNotNone(dataset)
        empty = dataset.GetLayer(0)
        self.assertIsNotNone(empty)
        self.assertEqual(empty.GetFeatureCount(), 0)

    def test_open_line_with_relation_name_becomes_name_polygon(self):
        self._write_lines([
            self._feature(
                None, [[0, 0], [0, 1]],
                **{"@id": "way/123", "maritime": "yes"},
            ),
        ])
        names = {
            "2": {
                "ways": {123: {"name": "Морская", "name:en": "Maritime"}},
                "relations": {},
                "fields": {"name", "name:en"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            self.target, "admin_level_2_relation",
            names=names, level="2",
        )
        self.assertEqual(created, 1)
        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        self.assertEqual(feature.GetField("name"), "Морская")
        self.assertEqual(feature.GetField("name:en"), "Maritime")
        self.assertEqual(feature.GetField("maritime"), "yes")
        self.assertEqual(feature.GetField("open_border"), "yes")
        geometry = feature.GetGeometryRef()
        self.assertEqual(geometry.GetGeometryName(), "MULTIPOLYGON")
        self.assertGreater(geometry.Area(), 0)
        label_line = ogr.CreateGeometryFromWkt(
            feature.GetField("label_line")
        )
        self.assertEqual(label_line.GetGeometryName(), "MULTILINESTRING")

    def test_hyphenated_relation_name_does_not_duplicate_source_field(self):
        """Тег ``name:ko-Hani`` не создаёт второй колонки ``name:ko_hani``.

        Драйвер SQLite заменяет дефис на подчёркивание.  Если исходный
        слой уже содержит ``name:ko_hani``, добавление поля из тега
        отношения с дефисом роняло создание таблицы.
        """
        self._write_lines([
            self._feature(
                None, [[0, 0], [0, 1]],
                **{
                    "@id": "way/777",
                    "name:ko_hani": "大韓民國 領海線",
                },
            ),
        ])
        names = {
            "2": {
                "ways": {
                    777: {
                        "name": "대한민국 영해선",
                        "name:ko-Hani": "大韓民國 領海線",
                    },
                },
                "relations": {},
                "fields": {"name", "name:ko-Hani"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            self.target, "admin_level_2_relation",
            names=names, level="2",
        )
        self.assertEqual(created, 1)
        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        self.assertEqual(feature.GetField("name"), "대한민국 영해선")
        self.assertEqual(
            feature.GetField("name:ko_hani"), "大韓民國 領海線"
        )
        fields = [
            feature.GetDefnRef().GetFieldDefn(index).GetName()
            for index in range(feature.GetDefnRef().GetFieldCount())
        ]
        self.assertEqual(
            len(fields), len({field.lower() for field in fields})
        )

    def test_open_land_border_gets_outside_label_marker(self):
        """Открытая сухопутная граница тоже помечается для подписи снаружи."""
        self._write_lines([
            self._feature(None, [[0, 0], [0, 1]], **{"@id": "way/321"}),
        ])
        names = {
            "2": {
                "ways": {321: {"name": "Страна"}},
                "relations": {},
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            self.target, "admin_level_2_relation",
            names=names, level="2",
        )
        self.assertEqual(created, 1)
        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        self.assertEqual(feature.GetField("name"), "Страна")
        self.assertEqual(feature.GetField("open_border"), "yes")
        self.assertLess(feature.GetDefnRef().GetFieldIndex("maritime"), 0)

    def test_shared_border_creates_label_strips_for_both_sides(self):
        """У общей границы каждая страна получает подпись на своей стороне."""
        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0]],
                **{
                    "@id": "way/500",
                    "left:country": "Turkmenistan",
                    "right:country": "Uzbekistan",
                },
            ),
        ])
        turkmenistan = {
            "admin_level": "2",
            "name": "Türkmenistan",
            "name:en": "Turkmenistan",
        }
        uzbekistan = {
            "admin_level": "2",
            "name": "Oʻzbekiston",
            "name:en": "Uzbekistan",
        }
        names = {
            "2": {
                "ways": {500: turkmenistan},
                "relations": {1: turkmenistan, 2: uzbekistan},
                "way_relations": {
                    500: [(1, turkmenistan), (2, uzbekistan)]
                },
                "fields": {"name", "name:en"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            self.target, "admin_level_2_relation",
            names=names, level="2",
        )
        self.assertEqual(created, 2)
        dataset = ogr.Open(str(self.target))
        features = {
            feature.GetField("name"): feature
            for feature in dataset.GetLayer(0)
        }
        self.assertEqual(set(features), {"Türkmenistan", "Oʻzbekiston"})
        for feature in features.values():
            self.assertEqual(feature.GetField("open_border"), "yes")
            self.assertEqual(
                feature.GetGeometryRef().GetGeometryName(), "MULTIPOLYGON"
            )
        turkmenistan_y = (
            features["Türkmenistan"].GetGeometryRef().Centroid().GetY()
        )
        uzbekistan_y = (
            features["Oʻzbekiston"].GetGeometryRef().Centroid().GetY()
        )
        self.assertGreater(turkmenistan_y, 0.0001)
        self.assertLess(uzbekistan_y, -0.0001)
        # Линия подписи направлена так, чтобы страна была слева: у
        # Туркменистана (север) направление исходное, у Узбекистана
        # (юг) — развёрнутое.
        turkmenistan_geometry = ogr.CreateGeometryFromWkt(
            features["Türkmenistan"].GetField("label_line")
        )
        uzbekistan_geometry = ogr.CreateGeometryFromWkt(
            features["Oʻzbekiston"].GetField("label_line")
        )
        turkmenistan_line = turkmenistan_geometry.GetGeometryRef(0)
        uzbekistan_line = uzbekistan_geometry.GetGeometryRef(0)
        self.assertLess(
            turkmenistan_line.GetPoint(0)[0],
            turkmenistan_line.GetPoint(
                turkmenistan_line.GetPointCount() - 1
            )[0],
        )
        self.assertGreater(
            uzbekistan_line.GetPoint(0)[0],
            uzbekistan_line.GetPoint(
                uzbekistan_line.GetPointCount() - 1
            )[0],
        )

    def test_shared_region_border_uses_province_tags(self):
        """Для регионов стороны берутся из left:province/right:province."""
        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0]],
                **{
                    "@id": "way/600",
                    "left:province": "Daşoguz",
                    "right:province": "Balkan",
                },
            ),
        ])
        dashoguz = {
            "admin_level": "4",
            "name": "Daşoguz welaýaty",
            "name:en": "Daşoguz Province",
        }
        balkan = {
            "admin_level": "4",
            "name": "Balkan welaýaty",
            "name:en": "Balkan Province",
        }
        names = {
            "4": {
                "ways": {600: dashoguz},
                "relations": {10: dashoguz, 11: balkan},
                "way_relations": {
                    600: [(10, dashoguz), (11, balkan)]
                },
                "fields": {"name", "name:en"},
            },
        }
        target = self.config.vector_dir / "admin_level_4_relation.sqlite"
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            target, "admin_level_4_relation",
            names=names, level="4",
        )
        self.assertEqual(created, 2)
        dataset = ogr.Open(str(target))
        features = {
            feature.GetField("name"): feature
            for feature in dataset.GetLayer(0)
        }
        self.assertEqual(
            set(features), {"Daşoguz welaýaty", "Balkan welaýaty"}
        )
        self.assertGreater(
            features["Daşoguz welaýaty"].GetGeometryRef().Centroid().GetY(),
            0.0001,
        )
        self.assertLess(
            features["Balkan welaýaty"].GetGeometryRef().Centroid().GetY(),
            -0.0001,
        )
        dashoguz_geometry = ogr.CreateGeometryFromWkt(
            features["Daşoguz welaýaty"].GetField("label_line")
        )
        balkan_geometry = ogr.CreateGeometryFromWkt(
            features["Balkan welaýaty"].GetField("label_line")
        )
        for geometry in (dashoguz_geometry, balkan_geometry):
            self.assertEqual(geometry.GetGeometryName(), "MULTILINESTRING")
        dashoguz_line = dashoguz_geometry.GetGeometryRef(0)
        balkan_line = balkan_geometry.GetGeometryRef(0)
        self.assertLess(
            dashoguz_line.GetPoint(0)[0],
            dashoguz_line.GetPoint(dashoguz_line.GetPointCount() - 1)[0],
        )
        self.assertGreater(
            balkan_line.GetPoint(0)[0],
            balkan_line.GetPoint(balkan_line.GetPointCount() - 1)[0],
        )

    def test_relation_tags_are_parsed_from_opl(self):
        from qgis_xtopo.core.pipeline import _parse_admin_relation_tags

        names = _parse_admin_relation_tags(
            "r60189 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=2,name=Россия,name:en=Russia "
            "Mw97376702@outer,w2@inner\n"
            "r42 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=4,name=Регион Mw5@outer"
        )
        self.assertEqual(names["2"]["relations"][60189]["name"], "Россия")
        self.assertEqual(names["2"]["ways"][97376702]["name"], "Россия")
        self.assertEqual(names["2"]["ways"][2]["name"], "Россия")
        self.assertEqual(names["4"]["ways"][5]["name"], "Регион")
        self.assertIn("name:en", names["2"]["fields"])
        self.assertEqual(
            names["2"]["way_relations"][97376702][0][0], 60189
        )

    def test_relation_polygon_rings_are_oriented(self):
        """Внешнее кольцо — против часовой, дырка — по часовой."""
        from qgis_xtopo.core.pipeline import (
            _oriented_ogr_geometry, _ring_is_clockwise,
        )

        geometry = ogr.CreateGeometryFromWkt(
            "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0),"
            " (0.2 0.2, 0.8 0.2, 0.8 0.8, 0.2 0.8, 0.2 0.2))"
        )
        self.assertTrue(_ring_is_clockwise(geometry.GetGeometryRef(0)))
        self.assertFalse(_ring_is_clockwise(geometry.GetGeometryRef(1)))
        oriented = _oriented_ogr_geometry(geometry)
        self.assertFalse(_ring_is_clockwise(oriented.GetGeometryRef(0)))
        self.assertTrue(_ring_is_clockwise(oriented.GetGeometryRef(1)))

    def test_oriented_ring_bulk_reversal_matches_pointwise(self):
        """Разворот через WKB совпадает с обходом точек побайтно."""
        import math

        from qgis_xtopo.core.pipeline import _oriented_ring, _ring_is_clockwise

        def pointwise(source):
            result = ogr.Geometry(ogr.wkbLinearRing)
            for index in range(source.GetPointCount() - 1, -1, -1):
                x, y = source.GetPoint(index)[:2]
                result.AddPoint_2D(x, y)
            return result

        def ring(points, dimension=3):
            result = ogr.Geometry(ogr.wkbLinearRing)
            for point in points:
                if dimension == 4:
                    result.AddPointZM(*point)
                elif dimension == 3:
                    result.AddPoint(*point)
                else:
                    result.AddPoint_2D(*point)
            return result

        def wkb(source):
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(source)
            return polygon.ExportToWkb()

        circle = [
            (
                round(math.cos(index * 0.002) * 10, 12),
                round(math.sin(index * 0.002) * 10, 12),
                float(index % 17),
            )
            for index in range(3000)
        ]
        circle.append(circle[0])
        cases = [
            ring([(0, 0), (0, 1), (1, 1), (1, 0), (0, 0)], 2),
            ring([(0, 0, 5), (0, 1, 6), (1, 1, 7), (1, 0, 8), (0, 0, 5)], 3),
            ring(
                [(0, 0, 5, 1), (0, 1, 6, 2), (1, 1, 7, 3),
                 (1, 0, 8, 4), (0, 0, 5, 1)],
                4,
            ),
            ring([(0, 0), (1, 1), (0, 0)], 2),
            ring([(0, 0), (0, 0), (0, 0), (0, 0)], 2),
            ring(circle, 3),
        ]
        for source in cases:
            clockwise = not _ring_is_clockwise(source)
            self.assertEqual(
                wkb(pointwise(source)),
                wkb(_oriented_ring(source, clockwise)),
            )

    def test_historic_and_disputed_relations_are_skipped(self):
        """Исторические и спорные границы не дают названий и участков."""
        from qgis_xtopo.core.pipeline import _parse_admin_relation_tags

        names = _parse_admin_relation_tags(
            "r1 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=4,boundary=historic,name=Old Mw5@outer\n"
            "r2 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=2,boundary=administrative,disputed=yes,"
            "name=Claim Mw6@outer\n"
            "r3 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=4,boundary=disputed,name=Split Mw7@outer\n"
            "r4 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=2,boundary=administrative,name=Country "
            "Mw8@outer"
        )
        self.assertNotIn(1, names.get("4", {}).get("relations", {}))
        self.assertNotIn(6, names.get("2", {}).get("ways", {}))
        self.assertNotIn(7, names.get("4", {}).get("ways", {}))
        self.assertEqual(names["2"]["ways"][8]["name"], "Country")

    def test_opl_escaped_names_are_decoded(self):
        """OPL кодирует спецсимволы и не-ASCII как ``%<hex>%``."""
        from qgis_xtopo.core.pipeline import _parse_admin_relation_tags

        names = _parse_admin_relation_tags(
            "r7 v1 dV c0 t i0 u "
            "Tadmin_level=4,name=Daşoguz%20%welaýaty,"
            "name:en=Daşoguz%20%Province,percent=A%25%B "
            "Mw5@outer\n"
            "r8 v1 dV c0 t i0 u "
            "Tadmin_level=2,name=%65e5%%672c%,"
            "name:ko=%b300%%d55c%%bbfc%%ad6d% Mw6@outer"
        )
        tags = names["4"]["relations"][7]
        self.assertEqual(tags["name"], "Daşoguz welaýaty")
        self.assertEqual(tags["name:en"], "Daşoguz Province")
        self.assertEqual(tags["percent"], "A%B")
        japanese = names["2"]["relations"][8]
        self.assertEqual(japanese["name"], "日本")
        self.assertEqual(japanese["name:ko"], "대한민국")

    def test_relation_names_are_read_from_source_pbf(self):
        from unittest import mock

        from qgis_xtopo.core import osmium_tool

        source = SimpleNamespace(
            dataset=SimpleNamespace(source_paths=["slice.osm.pbf"])
        )
        opl = (
            "r60189 v1 dV c0 t2026-01-01T00:00:00Z i0 u "
            "Tadmin_level=2,name=Россия Mw97376702@outer"
        )
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        with mock.patch.object(
            osmium_tool, "find_osmium", return_value="osmium"
        ), mock.patch.object(
            osmium_tool, "run", return_value=opl
        ) as run:
            names = pipeline._admin_relation_names(source)
        self.assertEqual(names["2"]["ways"][97376702]["name"], "Россия")
        self.assertEqual(run.call_count, 1)

    def test_relation_names_without_osmium_are_empty(self):
        from unittest import mock

        from qgis_xtopo.core import osmium_tool

        source = SimpleNamespace(
            dataset=SimpleNamespace(source_paths=["slice.osm.pbf"])
        )
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        with mock.patch.object(osmium_tool, "find_osmium", return_value=None):
            self.assertEqual(pipeline._admin_relation_names(source), {})

    def test_maritime_border_side_uses_nearest_land(self):
        """Морская граница ориентируется по ближайшему берегу."""
        from unittest import mock

        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0]],
                **{"@id": "way/200", "maritime": "yes"},
            ),
        ])
        coast = self.config.temp_dir / "coast.geojson"
        coast.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[0, -0.5], [1, -0.5]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        save_vector(
            coast, self.config.vector_dir / "coastline.sqlite",
            "coastline",
        )
        relation = {"admin_level": "2", "name": "Страна"}
        names = {
            "2": {
                "ways": {200: relation},
                "relations": {1: relation},
                "way_relations": {200: [(1, relation)]},
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        with mock.patch.object(Pipeline, "_relation_area", return_value=None):
            created = pipeline._name_polygons_from_lines(
                self.config.vector_dir / "admin_level_2_dissolved.sqlite",
                self.target, "admin_level_2_relation",
                names=names, level="2",
            )
        self.assertEqual(created, 1)
        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        label_line = ogr.CreateGeometryFromWkt(
            feature.GetField("label_line")
        )
        line = label_line.GetGeometryRef(0)
        self.assertGreater(line.GetPoint(0)[0], line.GetPoint(1)[0])

    def test_maritime_relation_area_is_requested(self):
        """Территория страны для морской границы скачивается заранее."""
        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0]],
                **{"@id": "way/200", "maritime": "yes"},
            ),
        ])
        relation = {"admin_level": "2", "name": "Страна"}
        names = {
            "2": {
                "ways": {200: relation},
                "relations": {1: relation},
                "way_relations": {200: [(1, relation)]},
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        needed = pipeline._needed_relation_ids(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            names, "2", None,
        )
        self.assertEqual(needed, {1})

    def test_foreign_land_flips_maritime_side(self):
        """Берег другого отношения не считается стороной страны."""
        from qgis.core import QgsGeometry
        from qgis_xtopo.core.pipeline import _relation_land_side

        line = ogr.CreateGeometryFromWkt("LINESTRING (0 -0.5, 1 -0.5)")
        land = QgsGeometry.fromWkt("POINT (0.5 0.5)")
        foreign = QgsGeometry.fromWkt(
            "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"
        )
        self.assertEqual(_relation_land_side(line, land), 1)
        self.assertEqual(
            _relation_land_side(
                line, land, relation_id=1,
                country_polygons=[(2, foreign)],
            ),
            -1,
        )

    def test_foreign_land_does_not_flip_own_island(self):
        """Свой замкнутый контур не делает берег чужим."""
        from qgis.core import QgsGeometry
        from qgis_xtopo.core.pipeline import _relation_land_side

        line = ogr.CreateGeometryFromWkt("LINESTRING (0 -0.5, 1 -0.5)")
        land = QgsGeometry.fromWkt("POINT (0.5 0.5)")
        own = QgsGeometry.fromWkt(
            "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"
        )
        self.assertEqual(
            _relation_land_side(
                line, land, relation_id=1,
                country_polygons=[(1, own)],
            ),
            1,
        )

    def test_foreign_island_keeps_country_label_on_own_side(self):
        """Чужой остров рядом с границей не переворачивает подпись."""
        from unittest import mock

        coast = self.config.temp_dir / "coast.geojson"
        coast.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Point",
                        "coordinates": [0.5, 0.5],
                    },
                }],
            }),
            encoding="utf-8",
        )
        save_vector(
            coast, self.config.vector_dir / "coastline.sqlite",
            "coastline",
        )
        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]],
                **{"@id": "way/2"},
            ),
            self._feature(
                None, [[0, -0.5], [1, -0.5]],
                **{"@id": "way/1", "maritime": "yes"},
            ),
        ])
        relation_a = {"admin_level": "2", "name": "A"}
        relation_b = {"admin_level": "2", "name": "B"}
        names = {
            "2": {
                "ways": {1: relation_a, 2: relation_b},
                "relations": {1: relation_a, 2: relation_b},
                "way_relations": {
                    1: [(1, relation_a)],
                    2: [(2, relation_b)],
                },
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        with mock.patch.object(Pipeline, "_relation_area", return_value=None):
            created = pipeline._name_polygons_from_lines(
                self.config.vector_dir / "admin_level_2_dissolved.sqlite",
                self.target, "admin_level_2_relation",
                names=names, level="2",
            )
        self.assertEqual(created, 2)

        dataset = ogr.Open(str(self.target))
        for feature in dataset.GetLayer(0):
            if feature.GetField("name") != "A":
                continue
            label_line = ogr.CreateGeometryFromWkt(
                feature.GetField("label_line")
            )
            line = label_line.GetGeometryRef(0)
            self.assertGreater(line.GetPoint(0)[0], line.GetPoint(1)[0])
            break
        else:
            self.fail("relation A not found")

    def test_foreign_coast_on_own_side_does_not_flip_label(self):
        """Чужой берег на стороне страны не переворачивает подпись.

        Воды у берега соседа: вырез может не содержать собственный берег
        (Сомали), и ближайшим оказывается чужой.  Территория страны из
        полного отношения важнее: она на той же стороне, что и чужой
        берег, а не напротив него.
        """
        from unittest import mock

        from qgis.core import QgsGeometry
        from qgis_xtopo.core.admin_relations import CountryArea

        coast = self.config.temp_dir / "coast.geojson"
        coast.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Point",
                        "coordinates": [0.5, 0.5],
                    },
                }],
            }),
            encoding="utf-8",
        )
        save_vector(
            coast, self.config.vector_dir / "coastline.sqlite",
            "coastline",
        )
        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]],
                **{"@id": "way/2"},
            ),
            self._feature(
                None, [[0, -0.5], [1, -0.5]],
                **{"@id": "way/1", "maritime": "yes"},
            ),
        ])
        relation_a = {"admin_level": "2", "name": "A"}
        relation_b = {"admin_level": "2", "name": "B"}
        names = {
            "2": {
                "ways": {1: relation_a, 2: relation_b},
                "relations": {1: relation_a, 2: relation_b},
                "way_relations": {
                    1: [(1, relation_a)],
                    2: [(2, relation_b)],
                },
                "fields": {"name"},
            },
        }
        area = CountryArea(QgsGeometry.fromWkt(
            "POLYGON ((0 -0.5, 1 -0.5, 1 0, 0 0, 0 -0.5))"
        ))
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        with mock.patch.object(
            Pipeline, "_relation_area", return_value=area
        ):
            created = pipeline._name_polygons_from_lines(
                self.config.vector_dir / "admin_level_2_dissolved.sqlite",
                self.target, "admin_level_2_relation",
                names=names, level="2",
            )
        self.assertEqual(created, 2)

        dataset = ogr.Open(str(self.target))
        for feature in dataset.GetLayer(0):
            if feature.GetField("name") != "A":
                continue
            label_line = ogr.CreateGeometryFromWkt(
                feature.GetField("label_line")
            )
            line = label_line.GetGeometryRef(0)
            self.assertLess(line.GetPoint(0)[0], line.GetPoint(1)[0])
            break
        else:
            self.fail("relation A not found")

    def test_country_territory_wins_over_nearest_foreign_islet(self):
        """Территория страны важнее ближайшего чужого островка.

        В Малаккском проливе ближайшая суша у морской границы Малайзии —
        индонезийский остров, а собственный берег лежит дальше.  По
        ближайшему берегу подпись ушла бы на чужую сторону; территория
        страны из полного отношения возвращает её на место.
        """
        from unittest import mock

        from qgis.core import QgsGeometry
        from qgis_xtopo.core.admin_relations import CountryArea

        coast = self.config.temp_dir / "coast.geojson"
        coast.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Point",
                        "coordinates": [0.5, 0.5],
                    },
                }],
            }),
            encoding="utf-8",
        )
        save_vector(
            coast, self.config.vector_dir / "coastline.sqlite",
            "coastline",
        )
        self._write_lines([
            self._feature(
                None, [[0, 0], [1, 0]],
                **{"@id": "way/1", "maritime": "yes"},
            ),
        ])
        relation = {"admin_level": "2", "name": "A"}
        names = {
            "2": {
                "ways": {1: relation},
                "relations": {1: relation},
                "way_relations": {1: [(1, relation)]},
                "fields": {"name"},
            },
        }
        # Страна лежит ниже линии, островок наверху принадлежит соседу.
        area = CountryArea(QgsGeometry.fromWkt(
            "POLYGON ((0 -1, 1 -1, 1 0, 0 0, 0 -1))"
        ))
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        with mock.patch.object(
            Pipeline, "_relation_area", return_value=area
        ):
            created = pipeline._name_polygons_from_lines(
                self.config.vector_dir / "admin_level_2_dissolved.sqlite",
                self.target, "admin_level_2_relation",
                names=names, level="2",
            )
        self.assertEqual(created, 1)

        dataset = ogr.Open(str(self.target))
        feature = next(iter(dataset.GetLayer(0)))
        label_line = ogr.CreateGeometryFromWkt(
            feature.GetField("label_line")
        )
        line = label_line.GetGeometryRef(0)
        self.assertGreater(line.GetPoint(0)[0], line.GetPoint(1)[0])

    def test_existing_relation_is_kept(self):
        relation = self.config.temp_dir / "relation.geojson"
        relation.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"name": "France"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [0, 0], [0, 1], [1, 1], [1, 0], [0, 0],
                        ]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        save_vector(relation, self.target, "admin_level_2_relation")
        self._write_lines([
            self._feature(
                "Closed", [[0, 0], [0, 2], [2, 2], [2, 0], [0, 0]]
            ),
        ])
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        pipeline._admin_name_fallback()

        dataset = ogr.Open(str(self.target))
        features = list(dataset.GetLayer(0))
        self.assertEqual(len(features), 1)
        self.assertEqual(features[0].GetField("name"), "France")

    def test_missing_regions_are_detected_in_partial_layer(self):
        """Частично заполненный слой не скрывает выброшенные регионы."""
        relation = self.config.temp_dir / "relation.geojson"
        relation.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "relation/1",
                        "name": "Region A",
                    },
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [[[
                            [0, 0], [0, 1], [1, 1], [1, 0], [0, 0],
                        ]]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        target = self.config.vector_dir / "admin_level_4_relation.sqlite"
        save_vector(relation, target, "admin_level_4_relation")
        names = {
            "4": {
                "relations": {
                    1: {"admin_level": "4", "name": "Region A"},
                    2: {"admin_level": "4", "name": "Region B"},
                },
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        missing = pipeline._admin_missing_relations(names)
        # Для уровня 2 нет ни слоя названий, ни линий: собирать полосы
        # не из чего, поэтому уровень не попадает в fallback.
        self.assertNotIn("2", missing)
        self.assertEqual(missing["4"], {2})

    def test_missing_regions_ignore_relations_outside_bbox(self):
        """Отношение без линий в вырезе не считается отсутствующим.

        Иначе fallback тянул бы через osmium границы всей выгрузки,
        хотя в охвате нет ни одной их линии.
        """
        pipeline, _source, _target, names = self._partial_region_case()
        names["4"]["relations"][3] = {
            "admin_level": "4", "name": "Region C",
        }
        missing = pipeline._admin_missing_relations(names)
        self.assertEqual(missing["4"], {2})

    def test_empty_name_layer_without_lines_skips_fallback(self):
        """Без линий и членов отношений собирать названия не из чего."""
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        self.assertEqual(pipeline._admin_missing_relations({}), {})

    def test_empty_layer_with_untagged_relation_members_is_missing(self):
        """Отношение без собственного admin_level у way не теряется.

        В национальных наборах участки границы — это way-члены
        отношения без собственных тегов.  Слой линий тогда пуст, но
        название страны всё равно нужно собрать.
        """
        tags = {"admin_level": "2", "name": "Россия"}
        names = {
            "2": {
                "relations": {60189: tags},
                "ways": {100: tags},
                "way_relations": {100: [(60189, tags)]},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        missing = pipeline._admin_missing_relations(names)
        self.assertIsNone(missing.get("2"))

    def test_empty_admin_layer_gets_names_from_untagged_members(self):
        """Пустой слой стран собирается из way-членов отношений.

        В национальном наборе way границы может не иметь собственного
        ``admin_level``: тег есть только у отношения.  Тогда обычный
        запрос не даёт ни одной линии, но названия стран всё равно
        должны появиться из членов отношения.
        """
        from unittest import mock

        russia = {"admin_level": "2", "name": "Россия"}
        azerbaijan = {"admin_level": "2", "name": "Azərbaycan"}
        way_tags = {
            "admin_level": "2",
            "boundary": "administrative",
            "name": "Россия",
        }
        names = {
            "2": {
                "relations": {1: russia, 2: azerbaijan},
                "ways": {100: way_tags},
                "way_relations": {
                    100: [(1, russia), (2, azerbaijan)],
                },
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 2, 2), _FakeRunner(None)
        )
        missing = pipeline._admin_missing_relations(names)
        self.assertIsNone(missing.get("2"))

        line = ogr.Geometry(ogr.wkbLineString)
        line.AddPoint_2D(0, 0)
        line.AddPoint_2D(1, 0)
        pipeline._member_way_geometries = lambda *args: {100: line}
        pipeline._needed_relation_ids = lambda *args: set()
        pipeline._relation_sides = lambda geometry, relations: {
            1: 1, 2: -1,
        }
        source = SimpleNamespace(dataset=SimpleNamespace(
            source_paths=["fake.pbf"]
        ))
        with mock.patch(
            "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
            return_value="osmium",
        ):
            pipeline._admin_border_members(source, names, missing=missing)
            pipeline._admin_name_fallback(names=names, missing=missing)

        lines = self.config.vector_dir / "admin_level_2_lines.sqlite"
        display = self.config.vector_dir / "admin_level_2_dissolved.sqlite"
        for path in (lines, display):
            self.assertTrue(path.exists(), path)
            dataset = ogr.Open(str(path))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = next(iter(layer))
            self.assertEqual(feature.GetField("name"), "Россия")
            self.assertEqual(feature.GetField("@id"), "way/100")
            self.assertEqual(
                feature.GetGeometryRef().GetGeometryName(),
                "MULTILINESTRING",
            )
            dataset = None

        dataset = ogr.Open(str(self.target))
        features = {
            feature.GetField("name"): feature
            for feature in dataset.GetLayer(0)
        }
        self.assertEqual(set(features), {"Россия", "Azərbaycan"})
        for feature in features.values():
            self.assertEqual(feature.GetField("open_border"), "yes")
            self.assertIsNotNone(feature.GetField("label_line"))
        dataset = None

    def _partial_region_case(self):
        """Слой названий с готовым регионом A и линией границы A/B."""
        relation = self.config.temp_dir / "relation.geojson"
        relation.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "relation/1",
                        "name": "Region A",
                    },
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [[[
                            [-1, 0], [-1, 1], [0, 1], [0, 0], [-1, 0],
                        ]]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        target = self.config.vector_dir / "admin_level_4_relation.sqlite"
        save_vector(relation, target, "admin_level_4_relation")
        lines = self.config.temp_dir / "admin_lines.geojson"
        lines.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "way/100",
                        "left:province": "Region A",
                        "right:province": "Region B",
                    },
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[0, 0], [0, 1]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        source = self.config.vector_dir / "admin_level_4_lines.sqlite"
        save_vector(lines, source, "admin_level_4_lines")
        relation_a = {"admin_level": "4", "name": "Region A"}
        relation_b = {"admin_level": "4", "name": "Region B"}
        names = {
            "4": {
                "ways": {100: relation_a},
                "relations": {1: relation_a, 2: relation_b},
                "way_relations": {
                    100: [(1, relation_a), (2, relation_b)]
                },
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        return pipeline, source, target, names

    def _assert_partial_region_layer(self, target):
        dataset = ogr.Open(str(target))
        features = {
            feature.GetField("name"): feature
            for feature in dataset.GetLayer(0)
        }
        self.assertEqual(set(features), {"Region A", "Region B"})
        self.assertIsNone(features["Region A"].GetField("open_border"))
        self.assertEqual(
            features["Region B"].GetField("open_border"), "yes"
        )
        self.assertIsNotNone(features["Region B"].GetField("label_line"))

    def test_partial_layer_gets_only_missing_region(self):
        """Готовый регион остаётся, недостающий получает полосу.

        Полосу для готового региона не строим: иначе у границы было бы
        две подписи одного названия.
        """
        pipeline, source, target, names = self._partial_region_case()
        created = pipeline._name_polygons_from_lines(
            source, target, "admin_level_4_relation",
            names=names, level="4", existing_relations={1},
        )
        self.assertEqual(created, 1)
        self._assert_partial_region_layer(target)

    def test_way_strip_does_not_hide_shared_relation(self):
        """Полоса вдоль way не считается готовым отношением целиком.

        Один участок границы входит сразу в два отношения.  Полоса,
        построенная для одного из них, не должна скрывать второе: иначе
        его название остаётся только на этом участке, а остальная граница
        без подписи.
        """
        region_a = {"admin_level": "4", "name": "Region A"}
        region_b = {"admin_level": "4", "name": "Region B"}
        existing = self.config.temp_dir / "existing_relations.geojson"
        existing.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "@id": "relation/1",
                            "name": "Region A",
                        },
                        "geometry": {
                            "type": "MultiPolygon",
                            "coordinates": [[[
                                [0, 0], [0, 1], [1, 1], [1, 0], [0, 0],
                            ]]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {
                            "@id": "way/100",
                            "name": "Region B",
                            "open_border": "yes",
                            "label_line":
                                "MULTILINESTRING ((0 0, 0.2 0))",
                        },
                        "geometry": {
                            "type": "MultiPolygon",
                            "coordinates": [[[
                                [0, 0], [0.2, 0], [0.2, -0.001],
                                [0, -0.001], [0, 0],
                            ]]],
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )
        save_vector(existing, self.target, "admin_level_4_relation")
        lines = self.config.temp_dir / "shared_border.geojson"
        lines.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "@id": "way/100",
                            "left:province": "Region A",
                            "right:province": "Region B",
                        },
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[0, 0], [0.2, 0]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {
                            "@id": "way/101",
                            "left:province": "Region A",
                            "right:province": "Region B",
                        },
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[0.2, 0], [0.4, 0]],
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )
        source = self.config.vector_dir / "admin_level_4_lines.sqlite"
        save_vector(lines, source, "admin_level_4_lines")
        names = {
            "4": {
                "ways": {100: region_b, 101: region_b},
                "relations": {1: region_a, 2: region_b},
                "way_relations": {
                    100: [(1, region_a), (2, region_b)],
                    101: [(2, region_b)],
                },
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            source, self.target, "admin_level_4_relation",
            names=names, level="4", existing_relations={1},
        )
        self.assertEqual(created, 1)
        dataset = ogr.Open(str(self.target))
        features = {
            feature.GetField("name"): feature
            for feature in dataset.GetLayer(0)
        }
        self.assertEqual(set(features), {"Region A", "Region B"})
        self.assertEqual(
            features["Region B"].GetField("open_border"), "yes"
        )
        label_line = ogr.CreateGeometryFromWkt(
            features["Region B"].GetField("label_line")
        )
        self.assertEqual(label_line.GetGeometryCount(), 2)
        dataset = None

    def test_same_name_region_gets_its_own_band(self):
        """Одинаковое название у разных отношений не скрывает второе."""
        relation = self.config.temp_dir / "same_name.geojson"
        relation.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "relation/1",
                        "name": "Region A",
                    },
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [[[
                            [0, 0], [0, 1], [1, 1], [1, 0], [0, 0],
                        ]]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        target = self.config.vector_dir / "admin_level_4_relation.sqlite"
        save_vector(relation, target, "admin_level_4_relation")
        lines = self.config.temp_dir / "same_name_lines.geojson"
        lines.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "way/100",
                        "left:province": "Region A",
                    },
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[0, 0], [0, 1]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        source = self.config.vector_dir / "admin_level_4_lines.sqlite"
        save_vector(lines, source, "admin_level_4_lines")
        tags = {"admin_level": "4", "name": "Region A"}
        names = {
            "4": {
                "ways": {100: tags},
                "relations": {1: tags, 3: tags},
                "way_relations": {100: [(3, tags)]},
                "fields": {"name"},
            },
        }
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        created = pipeline._name_polygons_from_lines(
            source, target, "admin_level_4_relation",
            names=names, level="4", existing_relations={1},
        )
        self.assertEqual(created, 1)
        dataset = ogr.Open(str(target))
        features = list(dataset.GetLayer(0))
        self.assertEqual(len(features), 2)
        self.assertEqual(
            sum(
                1 for feature in features
                if feature.GetField("open_border") == "yes"
            ),
            1,
        )
        dataset = None

    def test_fallback_adds_missing_region_to_partial_layer(self):
        """``missing`` дополняет непустой слой названий, а не заменяет его."""
        pipeline, _source, target, names = self._partial_region_case()
        pipeline._admin_name_fallback(
            names=names, missing={"4": {2}}
        )
        self._assert_partial_region_layer(target)


class AdminMemberBorderTest(unittest.TestCase):
    """Недостающие члены отношений добавляются в линии границы."""

    def test_opl_member_geometry_is_rebuilt_from_nodes(self):
        text = (
            "n1 v1 dV c0 t i0 u T x10.0 y20.0\n"
            "n2 v1 dV c0 t i0 u T x11.0 y21.0\n"
            "w7 v1 dV c0 t i0 u T Nn1,n2\n"
        )
        geometries = _opl_line_geometries(text)
        self.assertIn(7, geometries)
        line = geometries[7]
        self.assertEqual(line.GetGeometryName(), "LINESTRING")
        self.assertEqual(line.GetPointCount(), 2)
        self.assertEqual(tuple(line.GetPoint(0)[:2]), (10.0, 20.0))

    def _entries(self):
        return [{
            "start": (0.0, 0.0),
            "end": (1.0, 1.0),
            "way_id": 1,
            "values": {
                "@id": "way/1",
                "left:country": "Uzbekistan",
                "right:country": "Kyrgyzstan",
            },
        }]

    def _entry(self):
        return {
            "ways": {2: {"name": "Border Kyrgyzstan - Uzbekistan"}},
            "way_relations": {
                1: [(10, {"name": "Кыргызстан"})],
                2: [(10, {"name": "Кыргызстан"})],
            },
        }

    def test_member_continues_neighbour_and_copies_sides(self):
        line = ogr.Geometry(ogr.wkbLineString)
        line.AddPoint_2D(1.0, 1.0)
        line.AddPoint_2D(2.0, 0.0)
        geometry, values = _member_border_values(
            line, 2, "2", self._entry(), self._entries()
        )
        self.assertEqual(values["left:country"], "Uzbekistan")
        self.assertEqual(values["right:country"], "Kyrgyzstan")
        self.assertEqual(tuple(geometry.GetPoint(0)[:2]), (1.0, 1.0))
        self.assertEqual(tuple(geometry.GetPoint(1)[:2]), (2.0, 0.0))

    def test_member_is_reversed_to_continue_neighbour(self):
        line = ogr.Geometry(ogr.wkbLineString)
        line.AddPoint_2D(2.0, 0.0)
        line.AddPoint_2D(1.0, 1.0)
        geometry, values = _member_border_values(
            line, 2, "2", self._entry(), self._entries()
        )
        self.assertEqual(values["left:country"], "Uzbekistan")
        self.assertEqual(tuple(geometry.GetPoint(0)[:2]), (1.0, 1.0))
        self.assertEqual(tuple(geometry.GetPoint(1)[:2]), (2.0, 0.0))

    def test_member_without_neighbour_keeps_relation_name(self):
        line = ogr.Geometry(ogr.wkbLineString)
        line.AddPoint_2D(5.0, 5.0)
        line.AddPoint_2D(6.0, 6.0)
        geometry, values = _member_border_values(
            line, 2, "2", self._entry(), []
        )
        self.assertEqual(values["name"], "Border Kyrgyzstan - Uzbekistan")

    def test_missing_member_is_appended_to_border_layers(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="logic"
            )
            config.ensure_directories()
            source = config.temp_dir / "lines.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "way/1",
                        "name": "Border Kyrgyzstan - Uzbekistan",
                        "left:country": "Uzbekistan",
                        "right:country": "Kyrgyzstan",
                    },
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[0, 0], [1, 1]],
                    },
                }],
            }), encoding="utf-8")
            lines_source = config.temp_dir / "lines_multi.geojson"
            lines_source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "way/1",
                        "name": "Border Kyrgyzstan - Uzbekistan",
                        "left:country": "Uzbekistan",
                        "right:country": "Kyrgyzstan",
                    },
                    "geometry": {
                        "type": "MultiLineString",
                        "coordinates": [[[0, 0], [1, 1]]],
                    },
                }],
            }), encoding="utf-8")
            lines_path = config.vector_dir / "admin_level_2_lines.sqlite"
            display_path = (
                config.vector_dir / "admin_level_2_dissolved.sqlite"
            )
            save_vector(lines_source, lines_path, "admin_level_2_lines")
            save_vector(source, display_path, "admin_level_2_dissolved")

            pipeline = Pipeline(
                config, BBox(0, 0, 3, 2), _FakeRunner(None)
            )
            member = ogr.Geometry(ogr.wkbLineString)
            member.AddPoint_2D(2, 0)
            member.AddPoint_2D(1, 1)
            pipeline._member_way_geometries = lambda *args: {2: member}
            names = {"2": {
                "ways": {2: {"name": "Кыргызстан"}},
                "way_relations": {
                    1: [(10, {"name": "Кыргызстан"})],
                    2: [(10, {"name": "Кыргызстан"})],
                },
            }}
            with mock.patch(
                "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
                return_value="osmium",
            ):
                pipeline._admin_border_members(
                    SimpleNamespace(dataset=SimpleNamespace(
                        source_paths=["fake.pbf"]
                    )),
                    names,
                )

            for path in (lines_path, display_path):
                dataset = ogr.Open(str(path))
                layer = dataset.GetLayer(0)
                ids = {
                    feature["@id"] for feature in layer
                }
                self.assertIn("way/2", ids, path.name)
                layer.ResetReading()
                feature = next(
                    item for item in layer if item["@id"] == "way/2"
                )
                self.assertEqual(feature["left:country"], "Uzbekistan")
                self.assertEqual(feature["right:country"], "Kyrgyzstan")
                self.assertEqual(
                    feature.GetGeometryRef().GetGeometryName(),
                    "MULTILINESTRING"
                    if "lines" in path.name else "LINESTRING",
                )

    def _layer_with_line(self, config, name, identifier, coordinates):
        source = config.temp_dir / f"{name}.geojson"
        source.write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {"@id": identifier},
                "geometry": {
                    "type": "LineString",
                    "coordinates": coordinates,
                },
            }],
        }), encoding="utf-8")
        path = config.vector_dir / f"{name}.sqlite"
        save_vector(source, path, name)
        return path

    def test_both_levels_get_missing_members(self):
        """Уровень 4 не пропускается после дописывания уровня 2."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="logic"
            )
            config.ensure_directories()
            lines2 = self._layer_with_line(
                config, "admin_level_2_lines", "way/1", [[0, 0], [1, 1]]
            )
            lines4 = self._layer_with_line(
                config, "admin_level_4_lines", "way/3", [[0, 1], [1, 2]]
            )
            pipeline = Pipeline(
                config, BBox(0, 0, 3, 3), _FakeRunner(None)
            )
            member2 = ogr.Geometry(ogr.wkbLineString)
            member2.AddPoint_2D(1, 1)
            member2.AddPoint_2D(2, 2)
            member4 = ogr.Geometry(ogr.wkbLineString)
            member4.AddPoint_2D(1, 2)
            member4.AddPoint_2D(2, 3)
            members = {2: member2, 4: member4}
            pipeline._member_way_geometries = (
                lambda _exe, _paths, ids: {
                    way_id: members[way_id] for way_id in ids
                }
            )
            country = {"name": "Страна"}
            region = {"name": "Регион"}
            names = {
                "2": {
                    "ways": {2: country},
                    "way_relations": {
                        1: [(10, country)], 2: [(10, country)],
                    },
                },
                "4": {
                    "ways": {4: region},
                    "way_relations": {
                        3: [(20, region)], 4: [(20, region)],
                    },
                },
            }
            with mock.patch(
                "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
                return_value="osmium",
            ):
                pipeline._admin_border_members(
                    SimpleNamespace(dataset=SimpleNamespace(
                        source_paths=["fake.pbf"]
                    )),
                    names,
                )
            for path, identifier in ((lines2, "way/2"), (lines4, "way/4")):
                dataset = ogr.Open(str(path))
                ids = {
                    feature["@id"] for feature in dataset.GetLayer(0)
                }
                self.assertIn(identifier, ids, path.name)
                dataset = None

    def test_member_with_same_way_id_is_not_appended(self):
        """``@id`` линии и член отношения сравниваются как ``way/123``."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="logic"
            )
            config.ensure_directories()
            lines_path = self._layer_with_line(
                config, "admin_level_2_lines", "way/2", [[0, 0], [1, 1]]
            )
            pipeline = Pipeline(
                config, BBox(0, 0, 3, 2), _FakeRunner(None)
            )
            names = {"2": {"ways": {2: {"name": "Кыргызстан"}}}}
            with mock.patch(
                "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
                return_value="osmium",
            ), mock.patch.object(
                pipeline, "_member_way_geometries"
            ) as geometries:
                pipeline._admin_border_members(
                    SimpleNamespace(dataset=SimpleNamespace(
                        source_paths=["fake.pbf"]
                    )),
                    names,
                )
            geometries.assert_not_called()
            dataset = ogr.Open(str(lines_path))
            self.assertEqual(dataset.GetLayer(0).GetFeatureCount(), 1)
            dataset = None

    def test_member_covered_by_relation_outline_is_not_appended(self):
        """Контур отношения в ``_lines`` уже содержит те же участки."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="logic"
            )
            config.ensure_directories()
            lines_path = self._layer_with_line(
                config, "admin_level_2_lines", "relation/10",
                [[0, 0], [2, 0]],
            )
            pipeline = Pipeline(
                config, BBox(0, 0, 3, 2), _FakeRunner(None)
            )
            member = ogr.Geometry(ogr.wkbLineString)
            member.AddPoint_2D(1, 0)
            member.AddPoint_2D(2, 0)
            pipeline._member_way_geometries = lambda *args: {2: member}
            names = {"2": {"ways": {2: {"name": "Страна"}}}}
            with mock.patch(
                "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
                return_value="osmium",
            ):
                pipeline._admin_border_members(
                    SimpleNamespace(dataset=SimpleNamespace(
                        source_paths=["fake.pbf"]
                    )),
                    names,
                )
            dataset = ogr.Open(str(lines_path))
            ids = [feature["@id"] for feature in dataset.GetLayer(0)]
            self.assertEqual(ids, ["relation/10"])
            dataset = None

    def test_level_4_member_on_country_border_is_not_appended(self):
        """Участок государственной границы не возвращается в слой регионов."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="logic"
            )
            config.ensure_directories()
            lines_path = self._layer_with_line(
                config, "admin_level_4_lines", "way/1", [[0, 0], [1, 1]]
            )
            self._layer_with_line(
                config, "admin_level_2_dissolved", "way/2",
                [[0, 0], [2, 0]],
            )
            pipeline = Pipeline(
                config, BBox(0, 0, 3, 2), _FakeRunner(None)
            )
            member = ogr.Geometry(ogr.wkbLineString)
            member.AddPoint_2D(0, 0)
            member.AddPoint_2D(2, 0)
            pipeline._member_way_geometries = lambda *args: {2: member}
            names = {"4": {"ways": {2: {"name": "Область"}}}}
            with mock.patch(
                "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
                return_value="osmium",
            ):
                pipeline._admin_border_members(
                    SimpleNamespace(dataset=SimpleNamespace(
                        source_paths=["fake.pbf"]
                    )),
                    names,
                )
            dataset = ogr.Open(str(lines_path))
            ids = [feature["@id"] for feature in dataset.GetLayer(0)]
            self.assertEqual(ids, ["way/1"])
            dataset = None

    def test_member_is_trimmed_to_missing_part(self):
        """Из дописываемого участка вычитается уже имеющаяся граница."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="logic"
            )
            config.ensure_directories()
            lines_path = self._layer_with_line(
                config, "admin_level_4_lines", "way/1", [[0, 0], [1, 0]]
            )
            self._layer_with_line(
                config, "admin_level_2_dissolved", "way/2",
                [[0, 0], [1, 0]],
            )
            pipeline = Pipeline(
                config, BBox(0, 0, 3, 2), _FakeRunner(None)
            )
            member = ogr.Geometry(ogr.wkbLineString)
            member.AddPoint_2D(0, 0)
            member.AddPoint_2D(2, 0)
            pipeline._member_way_geometries = lambda *args: {2: member}
            names = {"4": {"ways": {2: {"name": "Область"}}}}
            with mock.patch(
                "qgis_xtopo.core.pipeline.osmium_tool.find_osmium",
                return_value="osmium",
            ):
                pipeline._admin_border_members(
                    SimpleNamespace(dataset=SimpleNamespace(
                        source_paths=["fake.pbf"]
                    )),
                    names,
                )
            dataset = ogr.Open(str(lines_path))
            feature = next(
                item for item in dataset.GetLayer(0)
                if item["@id"] == "way/2"
            )
            part = feature.GetGeometryRef()
            if part.GetGeometryName() == "MULTILINESTRING":
                part = part.GetGeometryRef(0)
            self.assertEqual(
                sorted([
                    round(part.GetPoint(0)[0], 7),
                    round(part.GetPoint(1)[0], 7),
                ]),
                [1.0, 2.0],
            )
            dataset = None


class SinglePartsFallbackTest(unittest.TestCase):
    """Пустой singleparts у admin-границ не должен терять весь слой."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config(
            qgis_projects_dir=self.directory.name, project_name="logic"
        )
        self.config.ensure_directories()
        self.source = self.config.temp_dir / "lines.geojson"
        self.source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"name": "Line"},
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[0, 0], [1, 1]],
                    },
                }],
            }),
            encoding="utf-8",
        )

    @staticmethod
    def _runner(parameters):
        output = Path(parameters["OUTPUT"])
        output.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(output))
        dataset.CreateLayer("empty", geom_type=ogr.wkbUnknown)
        dataset = None
        return {"OUTPUT": str(output)}

    def test_admin_layer_keeps_multipart_input(self):
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(self._runner)
        )
        result = pipeline._step(
            "admin_level_2", str(self.source), "singleparts", {}
        )
        self.assertEqual(Path(result), self.source)
        self.assertTrue(pipeline.warnings)

    def test_other_layer_still_raises(self):
        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(self._runner)
        )
        with self.assertRaises(PipelineError):
            pipeline._step("wood", str(self.source), "singleparts", {})


class CoastlineIntermediateTest(unittest.TestCase):
    """Промежуточные слои береговой линии и полоса поиска океана."""

    def _recorded(self, closed_only=False, with_water=False, with_island=False):
        from unittest import mock

        from qgis_xtopo.core import coastline, pipeline

        recorded = {}
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            vector_dir = base / "vector"
            temp_dir = base / "tmp"
            vector_dir.mkdir()
            temp_dir.mkdir()
            (vector_dir / "coastline.sqlite").write_bytes(b"")
            if with_water:
                (vector_dir / "water_dissolved.sqlite").write_bytes(b"")
            if with_island:
                (vector_dir / "island.sqlite").write_bytes(b"")
            crop = base / "crop.geojson"
            crop.write_text("{}", encoding="utf-8")
            config = SimpleNamespace(
                vector_dir=vector_dir,
                temp_dir=temp_dir,
                crop_path=crop,
            )

            class FakeRunner:
                def __init__(self, *args, **kwargs):
                    pass

                def run(self, algorithm, parameters):
                    recorded[algorithm] = parameters
                    calls.append((algorithm, parameters))
                    output = parameters.get("OUTPUT")
                    if output:
                        return {"OUTPUT": f"memory:/{Path(output).name}"}
                    return {"OUTPUT": f"memory:{algorithm}"}

            def write_lines(source, destination, open_only=False):
                name = "open_lines.geojson" if open_only else "lines.geojson"
                return base / name

            def write_selected(source, destination, closed):
                if closed:
                    return base / "rings.geojson"
                return None if closed_only else base / "open_parts.geojson"

            def largest(source, destination):
                return destination

            with mock.patch.object(pipeline, "ProcessingRunner", FakeRunner), \
                    mock.patch.object(pipeline, "save_vector"), \
                    mock.patch.object(
                        coastline, "_write_lines", side_effect=write_lines,
                    ), \
                    mock.patch.object(
                        coastline, "_write_selected_lines",
                        side_effect=write_selected,
                    ), \
                    mock.patch.object(
                        coastline, "_extend_open_lines",
                        side_effect=lambda source, destination, distance,
                        bbox=None: destination,
                    ), \
                    mock.patch.object(
                        coastline, "_largest_polygon", side_effect=largest,
                    ), \
                    mock.patch.object(
                        coastline, "_line_length", return_value=10.0,
                    ), \
                    mock.patch.object(
                        coastline, "_counted_faces",
                        return_value=([(10, 1.0)], 10, 1.0),
                    ), \
                    mock.patch.object(
                        coastline, "_faces_by_votes",
                        side_effect=lambda source, destination, threshold,
                        min_density=0.0, **kwargs: destination,
                    ), \
                    mock.patch.object(
                        coastline, "_write_polygons",
                        side_effect=lambda source, destination: destination,
                    ), \
                    mock.patch.object(coastline, "_has_features", return_value=True):
                messages = []
                self.assertTrue(
                    coastline.prepare_coastline(
                        config, None, progress=messages.append
                    ),
                    messages,
                )
        return recorded, calls

    def test_intersection_area_ignores_non_surface_parts(self):
        """Пересечение полигонов бывает линией: GetArea у неё не зовётся."""
        from osgeo import gdal, ogr

        from qgis_xtopo.core.coastline import _geometry_area

        messages = []

        def handler(_cls, _number, message):
            if "OGR_G_Area" in message:
                messages.append(message)

        line = ogr.CreateGeometryFromWkt("LINESTRING (0 0, 1 1)")
        collection = ogr.CreateGeometryFromWkt(
            "GEOMETRYCOLLECTION ("
            "POLYGON ((0 0, 1 0, 1 1, 0 0)),"
            "LINESTRING (0 0, 2 2))"
        )
        gdal.PushErrorHandler(handler)
        try:
            self.assertEqual(_geometry_area(line), 0.0)
            self.assertAlmostEqual(_geometry_area(collection), 0.5)
        finally:
            gdal.PopErrorHandler()
        self.assertEqual(messages, [])

    def test_split_and_side_strip_are_geopackages(self):
        recorded, _calls = self._recorded()
        for algorithm in (
            "native:polygonize", "native:clip", "native:pointsalonglines",
        ):
            self.assertEqual(
                Path(recorded[algorithm]["OUTPUT"]).suffix, ".gpkg", algorithm
            )

    def test_split_uses_only_open_parts(self):
        """Кольца островов не режут охват: они вычитаются площадями."""
        recorded, _calls = self._recorded()
        layers = [
            Path(item).name
            for item in recorded["native:mergevectorlayers"]["LAYERS"]
        ]
        self.assertIn("coastline_open_clipped.gpkg", layers)
        self.assertIn("native:dissolve", recorded)
        self.assertIn("native:polygonize", recorded)

    def test_open_parts_are_extended_to_the_crop_edge(self):
        """Берег, оборванный внутри охвата, должен дойти до его края."""
        _recorded, calls = self._recorded()
        clip = next(
            index
            for index, (algorithm, parameters) in enumerate(calls)
            if algorithm == "native:clip"
            and "coastline_open_clipped" in str(parameters["OUTPUT"])
        )
        self.assertEqual(
            Path(calls[clip][1]["INPUT"]).name,
            "coastline_open_extended.gpkg",
        )
        merge = next(
            index
            for index, (algorithm, parameters) in enumerate(calls)
            if algorithm == "native:mergevectorlayers"
            and any(
                "coastline_open_clipped" in str(layer)
                for layer in parameters["LAYERS"]
            )
        )
        self.assertLess(clip, merge)

    def test_extension_follows_the_line_tail(self):
        """У границы выгрузки последний сегмент идёт вдоль неё, не по берегу."""
        from osgeo import ogr

        from qgis_xtopo.core.coastline import _extended_end

        line = ogr.Geometry(ogr.wkbLineString)
        for x, y in (
            (0.30, 0.20), (0.20, 0.10), (0.12, 0.02),
            (0.10, 0.0), (0.0998, 0.0001), (0.1001, 0.0002),
        ):
            line.AddPoint_2D(x, y)
        x, y = _extended_end(line, False, 1.0, 0.01)
        self.assertLess(x, 0.0)
        self.assertLess(y, 0.0)

    def test_outside_end_is_not_extended(self):
        """Хвост берега вне охвата не должен разворачиваться внутрь.

        Западный берег Чеджу обрывается южнее рамки, но его хвост смотрит
        на северо-запад.  Продление такого конца резало море диагональю.
        """
        from osgeo import ogr

        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import _extend_open_lines

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "open.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("coastline", geom_type=ogr.wkbLineString)
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in (
                (126.40, 33.49), (126.45, 33.47),
                (126.55, 33.47), (126.60, 33.55),
            ):
                line.AddPoint_2D(x, y)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
            dataset = None

            bbox = BBox(125.5, 33.5016, 127.0, 35.0)
            result = _extend_open_lines(
                source, base / "extended.gpkg", 3.0, bbox
            )
            dataset = ogr.Open(str(result))
            feature = dataset.GetLayer(0).GetNextFeature()
            geometry = feature.GetGeometryRef().Clone()
            feature = None
            count = geometry.GetPointCount()
            self.assertEqual(count, line.GetPointCount() + 1)
            # Внешний конец остался на месте, внутренний продлён.
            self.assertEqual(geometry.GetPoint(0)[:2], (126.40, 33.49))
            self.assertGreater(geometry.GetY(count - 1), 33.55)
            self.assertGreater(geometry.GetX(count - 1), 126.60)
            dataset = None

    def test_crossing_line_is_kept_without_extension(self):
        """Берег, пересекающий охват целиком, остаётся в слое без продления."""
        from osgeo import ogr

        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import _extend_open_lines

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "open.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("coastline", geom_type=ogr.wkbLineString)
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in ((0.5, -0.5), (0.8, 0.4), (1.5, 0.6)):
                line.AddPoint_2D(x, y)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
            dataset = None

            bbox = BBox(0.0, 0.0, 1.0, 1.0)
            result = _extend_open_lines(
                source, base / "extended.gpkg", 2.0, bbox
            )
            self.assertIsNotNone(result)
            dataset = ogr.Open(str(result))
            feature = dataset.GetLayer(0).GetNextFeature()
            geometry = feature.GetGeometryRef().Clone()
            feature = None
            count = geometry.GetPointCount()
            self.assertEqual(count, line.GetPointCount())
            self.assertEqual(geometry.GetPoint(0)[:2], (0.5, -0.5))
            self.assertEqual(geometry.GetPoint(count - 1)[:2], (1.5, 0.6))
            dataset = None

    def test_short_fragment_inside_bbox_is_not_extended(self):
        """Короткий обрывок берега не режет охват через всё море.

        На атолле несколько незамкнутых колец маленьких островов длиной
        30–150 м продлевались до края охвата и делили океан на части.
        """
        from osgeo import ogr

        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import _extend_open_lines

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "open.gpkg"
            dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(source))
            layer = dataset.CreateLayer("coastline", geom_type=ogr.wkbLineString)
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in ((72.8000, 3.4870), (72.8005, 3.4875),
                         (72.8010, 3.4880)):
                line.AddPoint_2D(x, y)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
            dataset = None

            bbox = BBox(72.645, 3.4689, 73.095, 3.9211)
            result = _extend_open_lines(
                source, base / "extended.gpkg", 2.0, bbox
            )
            dataset = ogr.Open(str(result))
            feature = dataset.GetLayer(0).GetNextFeature()
            geometry = feature.GetGeometryRef().Clone()
            feature = None
            self.assertEqual(geometry.GetPointCount(), line.GetPointCount())
            self.assertEqual(geometry.GetPoint(0)[:2], (72.8000, 3.4870))
            self.assertEqual(
                geometry.GetPoint(geometry.GetPointCount() - 1)[:2],
                (72.8010, 3.4880),
            )
            dataset = None

    def test_inland_water_is_not_dissolved_into_ocean(self):
        """Озеро у берега не должно сливаться с океаном.

        После растворения озеро становится частью полигона океана, а
        вырезание острова из этого полигона убирает озеро с карты.
        """
        _recorded, calls = self._recorded(with_water=True)
        water_merge = next(
            index
            for index, (algorithm, parameters) in enumerate(calls)
            if algorithm == "native:mergevectorlayers"
            and any(
                "coastline_existing_water" in str(layer)
                for layer in parameters["LAYERS"]
            )
        )
        after = [algorithm for algorithm, _ in calls[water_merge + 1:]]
        self.assertIn("native:multiparttosingleparts", after)
        self.assertNotIn("native:dissolve", after)

    def test_islands_are_clipped_before_difference(self):
        """Материк обрезается по охвату до вычитания из океана."""
        _recorded, calls = self._recorded(with_island=True)
        clip_index = next(
            index
            for index, (algorithm, parameters) in enumerate(calls)
            if algorithm == "native:clip"
            and "coastline_islands_clipped" in str(parameters["OUTPUT"])
        )
        difference_index = next(
            index
            for index, (algorithm, parameters) in enumerate(calls)
            if algorithm == "native:difference"
            and "coastline_ocean_islands" in str(parameters["OUTPUT"])
        )
        self.assertLess(clip_index, difference_index)

    def test_closed_rings_are_subtracted_not_split(self):
        recorded, calls = self._recorded(closed_only=True)
        algorithms = [algorithm for algorithm, _parameters in calls]
        self.assertNotIn("native:splitwithlines", algorithms)
        self.assertNotIn("native:offsetline", algorithms)
        self.assertIn("native:polygonize", algorithms)
        self.assertIn("native:difference", algorithms)
        self.assertEqual(
            Path(recorded["native:polygonize"]["INPUT"]).name, "rings.geojson"
        )

    def test_ocean_point_spacing_clamps(self):
        """Шаг точек ограничен, чтобы число точек не зависело от охвата."""
        from qgis_xtopo.core.coastline import (
            OCEAN_POINT_MAX, OCEAN_POINT_MIN, OCEAN_POINT_TARGET,
            _ocean_point_spacing,
        )

        self.assertEqual(_ocean_point_spacing(OCEAN_POINT_MIN / 2),
                         OCEAN_POINT_MIN)
        self.assertEqual(
            _ocean_point_spacing(OCEAN_POINT_TARGET * OCEAN_POINT_MAX * 2),
            OCEAN_POINT_MAX,
        )
        middle = (OCEAN_POINT_MIN + OCEAN_POINT_MAX) / 2
        self.assertAlmostEqual(
            _ocean_point_spacing(OCEAN_POINT_TARGET * middle), middle
        )

    def test_side_offset_goes_to_the_right(self):
        """Для воды справа смещение отрицательное (offsetline: плюс — влево)."""
        recorded, _calls = self._recorded()
        self.assertLess(recorded["native:offsetline"]["DISTANCE"], 0)

    def test_side_offset_uses_undissolved_open_lines(self):
        """Dissolve теряет направление линий и сторону воды."""
        recorded, calls = self._recorded()
        self.assertEqual(
            Path(recorded["native:offsetline"]["INPUT"]).name,
            "open_lines.geojson",
        )
        dissolves = [
            parameters for algorithm, parameters in calls
            if algorithm == "native:dissolve"
        ]
        inputs = [Path(item["INPUT"]).name for item in dissolves]
        self.assertIn("lines.geojson", inputs)
        self.assertNotIn("open_lines.geojson", inputs)

    @staticmethod
    def _faces_layer(directory, faces):
        from osgeo import ogr, osr

        path = Path(directory) / "faces.gpkg"
        dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer("faces", srs, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn("vcount", ogr.OFTInteger))
        for (x0, y0, x1, y1), votes in faces:
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)):
                ring.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("vcount", votes)
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
        dataset = None
        return path

    def test_counted_faces_sums_votes_and_area(self):
        from qgis_xtopo.core.coastline import _counted_faces

        with tempfile.TemporaryDirectory() as directory:
            source = self._faces_layer(directory, [
                ((0, 0, 0.5, 0.2), 100),
                ((0.5, 0, 1.5, 1.0), 10),
            ])
            faces, total, area = _counted_faces(source)
            self.assertEqual(len(faces), 2)
            self.assertEqual(total, 110)
            self.assertAlmostEqual(area, 1.1)

    def test_faces_by_votes_rejects_sparse_land(self):
        """Крупная суша с редкими точками не попадает в океан."""
        from qgis_xtopo.core.coastline import _faces_by_votes

        with tempfile.TemporaryDirectory() as directory:
            source = self._faces_layer(directory, [
                ((0, 0, 0.5, 0.2), 1000),   # море: 10000 голосов на градус²
                ((0.5, 0, 1.5, 1.0), 10),   # суша: 10 голосов на градус²
                ((1.5, 0, 1.6, 0.1), 1),    # случайная точка ниже порога
            ])
            destination = Path(directory) / "ocean.gpkg"
            result = _faces_by_votes(
                source, destination, threshold=10, min_density=100,
            )
            self.assertEqual(result, destination)
            from osgeo import ogr

            dataset = ogr.Open(str(destination))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 1)
            feature = layer.GetNextFeature()
            self.assertAlmostEqual(
                feature.GetGeometryRef().GetArea(), 0.1
            )
            dataset = None

    def test_faces_by_votes_accepts_small_dense_water(self):
        """Небольшая бухта ниже общего порога голосов остаётся водой."""
        from qgis_xtopo.core.coastline import _faces_by_votes

        with tempfile.TemporaryDirectory() as directory:
            source = self._faces_layer(directory, [
                ((0, 0, 1, 1), 1000),        # море: 1000 голосов на градус²
                ((1, 0, 1.1, 0.1), 42),      # бухта: 4200 голосов на градус²
                ((1.1, 0, 2, 0.1), 10),      # суша: 111 голосов на градус²
            ])
            destination = Path(directory) / "ocean.gpkg"
            result = _faces_by_votes(
                source, destination, threshold=100, min_density=10,
                small_votes=5, small_density=500,
            )
            self.assertEqual(result, destination)
            from osgeo import ogr

            dataset = ogr.Open(str(destination))
            layer = dataset.GetLayer(0)
            self.assertEqual(layer.GetFeatureCount(), 2)
            areas = sorted(
                feature.GetGeometryRef().GetArea() for feature in layer
            )
            self.assertAlmostEqual(areas[0], 0.01)
            self.assertAlmostEqual(areas[1], 1.0)
            dataset = None

    def test_faces_by_votes_returns_none_without_candidates(self):
        from qgis_xtopo.core.coastline import _faces_by_votes

        with tempfile.TemporaryDirectory() as directory:
            source = self._faces_layer(directory, [
                ((0, 0, 1.0, 0.5), 2),
            ])
            destination = Path(directory) / "ocean.gpkg"
            self.assertIsNone(
                _faces_by_votes(source, destination, threshold=10)
            )
            self.assertFalse(destination.exists())


class LandlockedCoastlineTest(unittest.TestCase):
    """Полностью сухопутный охват не должен получать океан."""

    def test_empty_coastline_keeps_inland_water(self):
        from qgis_xtopo.core.coastline import prepare_coastline

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="landlocked",
            )
            config.ensure_directories()
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(
                str(config.vector_dir / "coastline.sqlite")
            )
            dataset.CreateLayer("coastline", srs, ogr.wkbLineString)
            dataset = None
            water = config.vector_dir / "water_dissolved.sqlite"
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
                ring.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(water))
            layer = dataset.CreateLayer("water_dissolved", srs, ogr.wkbPolygon)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None
            before = water.read_bytes()

            messages = []
            self.assertFalse(
                prepare_coastline(
                    config, BBox(0, 0, 1, 1), progress=messages.append
                )
            )
            self.assertEqual(water.read_bytes(), before)
            self.assertTrue(
                any("нет данных" in message for message in messages), messages
            )


class EmptySourceOutputsTest(unittest.TestCase):
    """Пустой источник не считается пропавшей зависимостью."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config(
            qgis_projects_dir=self.directory.name, project_name="logic"
        )
        self.config.ensure_directories()
        self.pipeline = Pipeline(
            self.config, BBox(1, 2, 3, 4), _FakeRunner(None)
        )

    def test_empty_source_marks_recipe_outputs(self):
        source = SimpleNamespace(
            dataset=SimpleNamespace(feature_files={}), files={}
        )
        self.assertTrue(
            self.pipeline._run_layer("monastery_christian", source, 0, 0)
        )
        self.assertIn(
            "monastery_christian_centroids_buffered",
            self.pipeline.empty_outputs,
        )
        self.assertEqual(self.pipeline.warnings, [])

    def test_empty_overlay_is_silent_and_ignores_stale_file(self):
        stale = (
            self.config.vector_dir
            / "monastery_christian_centroids_buffered.sqlite"
        )
        stale.write_bytes(b"")
        self.pipeline.empty_outputs.add(
            "monastery_christian_centroids_buffered"
        )
        self.pipeline._missing_layer(
            "place_of_worship_christian",
            "monastery_christian_centroids_buffered",
        )
        self.assertEqual(self.pipeline.warnings, [])
        self.assertIsNone(
            self.pipeline._overlay_path(
                "monastery_christian_centroids_buffered"
            )
        )

    def test_missing_overlay_still_warns(self):
        self.pipeline._missing_layer(
            "place_of_worship_christian", "monastery_christian"
        )
        self.assertEqual(len(self.pipeline.warnings), 1)
        self.assertIn("не найден", self.pipeline.warnings[0])


class DissolveFieldsTest(unittest.TestCase):
    """Растворение по пустому или отсутствующему полю не сливает слой."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        config = Config(
            qgis_projects_dir=self.directory.name, project_name="logic"
        )
        config.ensure_directories()
        self.pipeline = Pipeline(
            config, BBox(1, 1, 3, 3), _FakeRunner(None)
        )
        self.counter = 0

    def _layer(self, field_names, rows):
        from osgeo import ogr

        ogr.RegisterAll()
        self.counter += 1
        path = Path(self.directory.name) / f"source_{self.counter}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        layer = dataset.CreateLayer("data", None, ogr.wkbPoint)
        for name in field_names:
            layer.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for name, value in row.items():
                if value is not None:
                    feature.SetField(name, value)
            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint(0, 0)
            feature.SetGeometry(point)
            layer.CreateFeature(feature)
        dataset = None
        return path

    def test_missing_field_falls_back_to_id(self):
        path = self._layer(["@id", "highway"], [
            {"@id": "node/1", "highway": "ford"},
            {"@id": "node/2", "highway": "ford"},
        ])
        self.assertEqual(self.pipeline._dissolve_fields(path, ["name"]), ["@id"])

    def test_empty_field_falls_back_to_id(self):
        path = self._layer(["@id", "name"], [
            {"@id": "node/1", "name": None},
            {"@id": "node/2", "name": ""},
        ])
        self.assertEqual(self.pipeline._dissolve_fields(path, ["name"]), ["@id"])

    def test_field_with_values_is_kept(self):
        path = self._layer(["@id", "name"], [
            {"@id": "way/1", "name": "Бартуй"},
            {"@id": "way/2", "name": None},
        ])
        self.assertEqual(self.pipeline._dissolve_fields(path, ["name"]), ["name"])

    def test_empty_field_list_stays_empty(self):
        path = self._layer(["@id"], [{"@id": "way/1"}])
        self.assertEqual(self.pipeline._dissolve_fields(path, []), [])


class StagingTest(unittest.TestCase):
    """Слои готовятся отдельно: прежний проект переживает сбой."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config(
            qgis_projects_dir=self.directory.name, project_name="demo"
        )
        self.config.ensure_directories()
        self.vector = self.config.vector_dir / "roads.sqlite"
        self.vector.write_text("old", encoding="utf-8")
        self.project = self.config.project_dir / "demo.qgz"
        self.project.write_text("old", encoding="utf-8")

    def test_staging_keeps_previous_layers(self):
        stage = begin_staging(self.config)
        self.assertTrue(stage.exists())
        self.assertTrue(self.vector.exists())
        self.assertTrue(self.project.exists())
        self.assertNotEqual(self.config.vector_dir, self.config.project_dir / "vector")

    def test_commit_replaces_layers(self):
        stage = begin_staging(self.config)
        (stage / "vector" / "rivers.sqlite").write_text("new", encoding="utf-8")
        (stage / "demo.qgz").write_text("new", encoding="utf-8")
        commit_staging(self.config)
        self.assertFalse(self.vector.exists())
        self.assertTrue(
            (self.config.vector_dir / "rivers.sqlite").exists()
        )
        self.assertEqual(
            self.project.read_text(encoding="utf-8"), "new"
        )

    def test_failed_commit_restores_previous_project(self):
        """Сбой на втором шаге возвращает и слои, и старый .qgz."""
        from unittest import mock

        from qgis_xtopo.core import project as project_module

        self.config.raster_dir.mkdir(parents=True, exist_ok=True)
        raster = self.config.raster_dir / "slope.tif"
        raster.write_text("old raster", encoding="utf-8")
        stage = begin_staging(self.config)
        (stage / "vector" / "rivers.sqlite").write_text("new", encoding="utf-8")
        (stage / "raster" / "slope.tif").write_text(
            "new raster", encoding="utf-8")
        (stage / "demo.qgz").write_text("new", encoding="utf-8")

        real_replace = project_module.os.replace

        def failing(source, destination):
            if (Path(source).parent == stage
                    and Path(destination).name == "raster"):
                raise OSError("simulated lock")
            return real_replace(source, destination)

        with mock.patch.object(
            project_module.os, "replace", side_effect=failing,
        ):
            with self.assertRaises(OSError):
                commit_staging(self.config)

        self.assertEqual(self.vector.read_text(encoding="utf-8"), "old")
        self.assertEqual(raster.read_text(encoding="utf-8"), "old raster")
        self.assertEqual(self.project.read_text(encoding="utf-8"), "old")
        self.assertFalse(
            (self.config.project_dir / ".xtopo_old_vector").exists())
        discard_staging(self.config)

    def test_discard_keeps_previous_layers(self):
        stage = begin_staging(self.config)
        (stage / "vector" / "rivers.sqlite").write_text("new", encoding="utf-8")
        discard_staging(self.config)
        self.assertFalse(stage.exists())
        self.assertTrue(self.vector.exists())
        self.assertEqual(self.project.read_text(encoding="utf-8"), "old")


class _PeakConfig:
    def __init__(self, root, source="srtm"):
        self.vector_dir = Path(root) / "vector"
        self.raster_dir = Path(root) / "raster"
        self.terrain_cache_dir = Path(root) / "srtm-cache"
        self.terrain_result_cache_dir = Path(root) / "terrain-cache"
        self._source = source

    def resolved_terrain_source(self):
        return self._source


class _FlatDem:
    """Рельеф: ровная поверхность на заданной высоте."""

    def __init__(self, value):
        self.value = value

    def window(self, lon, lat, half_x, half_y):
        import numpy as np

        return np.full(
            (2 * half_y + 1, 2 * half_x + 1), self.value, dtype="float32",
        )


class PeakFilterTest(unittest.TestCase):
    BBOX = BBox(30.0, 35.99, 30.01, 36.0)

    @staticmethod
    def _write_dem(path, value=1000.0, size=60, step=1.0 / 3600.0):
        import numpy as np
        from osgeo import gdal, osr

        gdal.UseExceptions()
        driver = gdal.GetDriverByName("GTiff")
        dataset = driver.Create(str(path), size, size, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((30.0, step, 0.0, 36.0, 0.0, -step))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        dataset.SetProjection(srs.ExportToWkt())
        dataset.GetRasterBand(1).WriteArray(
            np.full((size, size), value, dtype="float32")
        )
        dataset = None

    @staticmethod
    def _write_layer(path, peaks):
        from osgeo import ogr, osr

        ogr.UseExceptions()
        path = Path(path)
        path.unlink(missing_ok=True)
        driver = ogr.GetDriverByName("SQLite")
        dataset = driver.CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer("peak", srs, ogr.wkbPoint)
        for name in ("name", "@id", "ele"):
            layer.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        for peak in peaks:
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("@id", peak["id"])
            if peak.get("name"):
                feature.SetField("name", peak["name"])
            if peak.get("ele") is not None:
                feature.SetField("ele", str(peak["ele"]))
            geometry = ogr.Geometry(ogr.wkbPoint)
            geometry.AddPoint_2D(peak["lon"], peak["lat"])
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    def _root(self, directory):
        root = Path(directory)
        (root / "vector").mkdir()
        (root / "raster").mkdir()
        return root

    def test_removes_false_peaks_and_updates_ele(self):
        from unittest import mock

        from qgis_xtopo.core import peak_filter, peak_placement

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            self._write_dem(root / "raster" / "merged_dem.tif")
            self._write_layer(root / "vector" / "peak.sqlite", [
                {"id": "node/1", "ele": 900, "lon": 30.005, "lat": 35.995},
                {"id": "node/2", "ele": 1000, "lon": 30.006, "lat": 35.996},
                {"id": "node/3", "name": "Named", "ele": 500,
                 "lon": 30.007, "lat": 35.997},
                {"id": "node/4", "ele": None, "lon": 30.008, "lat": 35.998},
            ])
            messages = []

            def fake_measure(_peak, _dem, _radii, _thresholds):
                return type("Metrics", (), {"dem": 1000.0})()

            def fake_classify(peak, _metrics, _thresholds, neighbour=None):
                if peak.osm_id in ("node/2", "node/4"):
                    return "error", [], None
                return "ok", [], None

            with mock.patch.object(peak_placement, "measure", fake_measure), \
                    mock.patch.object(peak_placement, "classify", fake_classify):
                stats = peak_filter.filter_peak_layer(
                    _PeakConfig(root), self.BBOX, progress=messages.append
                )

            self.assertEqual(stats, {
                "checked": 3, "removed": 2, "ele_fixed": 1, "no_data": 0,
            })
            self.assertIn(
                "Пики: проверено 3, удалено 2, исправлено ele 1", messages
            )
            import sqlite3

            database = sqlite3.connect(root / "vector" / "peak.sqlite")
            identifiers = {
                row[0] for row in database.execute('select "@id" from peak')
            }
            self.assertEqual(identifiers, {"node/1", "node/3"})
            ele = database.execute(
                'select ele from peak where "@id" = ?', ("node/1",)
            ).fetchone()[0]
            self.assertEqual(ele, "1000")
            database.close()

    def test_cached_result_is_reapplied(self):
        """Повторный прогон с тем же рельефом и пиками не считает метрики."""
        from unittest import mock

        from qgis_xtopo.core import peak_filter, peak_placement

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            self._write_dem(root / "raster" / "merged_dem.tif")
            peaks = [
                {"id": "node/1", "ele": 900, "lon": 30.005, "lat": 35.995},
                {"id": "node/2", "ele": 1000, "lon": 30.006, "lat": 35.996},
                {"id": "node/3", "name": "Named", "ele": 500,
                 "lon": 30.007, "lat": 35.997},
                {"id": "node/4", "ele": None, "lon": 30.008, "lat": 35.998},
            ]
            layer_path = root / "vector" / "peak.sqlite"
            self._write_layer(layer_path, peaks)

            def fake_measure(_peak, _dem, _radii, _thresholds):
                return type("Metrics", (), {"dem": 1000.0})()

            def fake_classify(peak, _metrics, _thresholds, neighbour=None):
                if peak.osm_id in ("node/2", "node/4"):
                    return "error", [], None
                return "ok", [], None

            with mock.patch.object(peak_placement, "measure", fake_measure), \
                    mock.patch.object(peak_placement, "classify", fake_classify):
                first = peak_filter.filter_peak_layer(
                    _PeakConfig(root), self.BBOX, dem_key="dem-1"
                )
            self.assertEqual(first, {
                "checked": 3, "removed": 2, "ele_fixed": 1, "no_data": 0,
            })

            self._write_layer(layer_path, peaks)
            messages = []
            with mock.patch.object(
                    peak_placement, "measure",
                    side_effect=AssertionError("метрики не должны считаться"),
            ), mock.patch.object(
                    peak_placement, "classify",
                    side_effect=AssertionError("классификация не должна считаться"),
            ):
                second = peak_filter.filter_peak_layer(
                    _PeakConfig(root), self.BBOX, dem_key="dem-1",
                    progress=messages.append,
                )
            self.assertEqual(second, first)
            self.assertIn(
                "Пики: проверено 3, удалено 2, исправлено ele 1", messages
            )
            import sqlite3

            database = sqlite3.connect(layer_path)
            identifiers = {
                row[0] for row in database.execute('select "@id" from peak')
            }
            self.assertEqual(identifiers, {"node/1", "node/3"})
            ele = database.execute(
                'select ele from peak where "@id" = ?', ("node/1",)
            ).fetchone()[0]
            self.assertEqual(ele, "1000")
            database.close()

    def test_ele_mismatch_is_corrected_not_removed(self):
        from unittest import mock

        from qgis_xtopo.core import peak_filter, peak_placement

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            self._write_dem(root / "raster" / "merged_dem.tif")
            self._write_layer(root / "vector" / "peak.sqlite", [
                {"id": "node/1", "ele": 500, "lon": 30.005, "lat": 35.995},
            ])
            metrics = peak_placement.Metrics()
            metrics.dem = 1000.0
            metrics.ele_diff = 50.0
            metrics.ele_below = -50.0

            with mock.patch.object(peak_placement, "measure",
                                   lambda *_args: metrics):
                stats = peak_filter.filter_peak_layer(
                    _PeakConfig(root), self.BBOX
                )

            self.assertEqual(stats["removed"], 0)
            self.assertEqual(stats["ele_fixed"], 1)
            import sqlite3

            database = sqlite3.connect(root / "vector" / "peak.sqlite")
            ele = database.execute("select ele from peak").fetchone()[0]
            self.assertEqual(ele, "1000")
            database.close()

    def test_srtm_check_runs_in_several_threads(self):
        """Проверка пиков на SRTM идёт в несколько потоков.

        Раньше общий доступ был только у растра проекта, и весь перебор
        на SRTM (источник по умолчанию) шёл в один поток.
        """
        import time
        from unittest import mock

        from qgis_xtopo.core import peak_filter, peak_placement
        from qgis_xtopo.core.cpu import cpu_workers

        if cpu_workers(limit=4) < 2:
            self.skipTest("нужно несколько ядер")

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            self._write_dem(root / "raster" / "merged_dem.tif")
            self._write_layer(root / "vector" / "peak.sqlite", [
                {
                    "id": f"node/{index}", "ele": 900,
                    "lon": 30.005 + index * 0.001, "lat": 35.995,
                }
                for index in range(8)
            ])
            threads = set()
            lock = threading.Lock()

            def fake_measure(_peak, _dem, _radii, _thresholds):
                with lock:
                    threads.add(threading.get_ident())
                time.sleep(0.05)
                return type("Metrics", (), {"dem": 1000.0})()

            def fake_classify(_peak, _metrics, _thresholds, neighbour=None):
                return "ok", [], None

            with mock.patch.object(
                    peak_placement, "measure", fake_measure,
            ), mock.patch.object(
                    peak_placement, "classify", fake_classify,
            ):
                stats = peak_filter.filter_peak_layer(
                    _PeakConfig(root), self.BBOX
                )

        self.assertEqual(stats["checked"], 8)
        self.assertGreater(len(threads), 1)

    def test_negative_ele_keeps_the_sign_of_the_difference(self):
        """Высота ниже нуля не переворачивает знак процента."""
        from qgis_xtopo.core import peak_placement

        metrics = peak_placement.Metrics()
        metrics.dem = -420.0
        peak = peak_placement.PeakPoint(
            osm_id="node/1", lon=35.5, lat=31.5, ele=-400.0,
        )
        result = peak_placement.measure(
            peak, _FlatDem(-420.0), [1500], peak_placement.thresholds_for_source(
                "srtm"
            ),
        )
        self.assertTrue(result.ele_below > 0)
        self.assertAlmostEqual(result.ele_below, 5.0, places=6)

    def test_no_terrain_skips(self):
        from qgis_xtopo.core import peak_filter

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            self._write_layer(root / "vector" / "peak.sqlite", [
                {"id": "node/1", "lon": 30.005, "lat": 35.995},
            ])
            messages = []
            stats = peak_filter.filter_peak_layer(
                _PeakConfig(root), self.BBOX, progress=messages.append
            )
            self.assertIsNone(stats)
            self.assertTrue(
                any("рельеф не подготовлен" in message for message in messages)
            )

    def test_dem_height_uses_center_cell(self):
        """Высота пика — центральная ячейка, а не юго-западный блок 2×2."""
        import numpy as np

        from qgis_xtopo.core import peak_filter, peak_placement

        class OffsetDem:
            def window(self, _lon, _lat, half_x, half_y):
                array = np.full(
                    (2 * half_y + 1, 2 * half_x + 1),
                    10.0,
                    dtype="float32",
                )
                array[half_y, half_x] = 100.0
                array[half_y - 1, half_x - 1] = 0.0
                return array

        peak = peak_placement.PeakPoint(
            osm_id="node/1", lon=30.005, lat=35.995,
        )
        metrics = peak_placement.measure(
            peak, OffsetDem(), [1500],
            peak_placement.thresholds_for_source("srtm"),
        )
        self.assertEqual(metrics.dem, 100.0)
        values = peak_filter._sample_dem_values(
            OffsetDem(), [peak], None, None,
        )
        self.assertEqual(values["node/1"], 100.0)

    def test_project_dem_window(self):
        from qgis_xtopo.core import peak_filter

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            path = root / "raster" / "merged_dem.tif"
            self._write_dem(path, value=1234.0, size=30)
            dem = peak_filter.ProjectDem(path)
            try:
                self.assertTrue(dem.covers(self.BBOX))
                window = dem.window(30.005, 35.995, 2, 2)
                self.assertEqual(window.shape, (5, 5))
                self.assertTrue((window == 1234.0).all())
            finally:
                dem.close()

    def test_resampled_window(self):
        from qgis_xtopo.core import peak_filter

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory)
            path = root / "raster" / "merged_dem.tif"
            self._write_dem(path, value=500.0, size=30, step=1.0 / 1200.0)
            dem = peak_filter.ProjectDem(path)
            try:
                self.assertFalse(dem.direct)
                window = dem.window(30.005, 35.995, 2, 2)
                self.assertEqual(window.shape, (5, 5))
                self.assertTrue((window == 500.0).all())
            finally:
                dem.close()


class PoiRecipeCrsTest(unittest.TestCase):
    """Слои со значками POI остаются в EPSG:4326.

    Расстояние подавления значков задано в градусах.  Рецепт, который
    перепроецирует слой в EPSG:3857, ломает сравнение: overlay_nearest
    начнёт мерить метры, и соседи не находятся.
    """

    ICON_RECIPES = (
        "mountain_pass",
        "railway_station_icons",
        "railway_halt_icons",
        "aerialway_station",
    )

    def test_icon_recipes_do_not_reproject(self):
        from qgis_xtopo.core.query_recipes import RECIPES

        for name in self.ICON_RECIPES:
            operations = [operation for operation, _params in RECIPES[name].steps]
            self.assertNotIn("reproject", operations, name)

    def test_mountain_pass_file_keeps_plain_name(self):
        from qgis_xtopo.core.query_recipes import RECIPES

        saves = [
            params for operation, params in RECIPES["mountain_pass"].steps
            if operation == "save"
        ]
        self.assertTrue(saves)
        self.assertEqual(saves[-1].get("suffix"), "")


class PlacesQuerySplitTest(unittest.TestCase):
    """city и town отделены от остальных населённых пунктов."""

    def test_major_query_has_only_city_and_town(self):
        from qgis_xtopo.core.resources import read_query

        major = read_query("places_main_major")
        for place in ("city", "town"):
            self.assertIn(f'["place"="{place}"]', major)
        for place in (
            "suburb", "quarter", "neighbourhood", "village", "hamlet",
            "isolated_dwelling",
        ):
            self.assertNotIn(f'["place"="{place}"]', major)

    def test_minor_query_excludes_city_and_town(self):
        from qgis_xtopo.core.resources import read_query

        minor = read_query("places_main")
        for place in ("city", "town"):
            self.assertNotIn(f'["place"="{place}"]', minor)
        for place in (
            "suburb", "quarter", "neighbourhood", "village", "hamlet",
        ):
            self.assertIn(f'["place"="{place}"]', minor)


class OsmTagAuditQueryTest(unittest.TestCase):
    """Исправления аудита OSM-тегов 2026-12-13."""

    @staticmethod
    def _feature(**tags):
        properties = {"@type": "way", "@id": "way/1"}
        properties.update(tags)
        return {"type": "Feature", "properties": properties, "geometry": None}

    def test_path_and_track_do_not_duplicate_bridges(self):
        from qgis_xtopo.core.pbf_source import filter_features

        for layer, bridges in (
            ("path", ("path_bridge",)),
            ("track", ("track_bridge",)),
        ):
            highway = "path" if layer == "path" else "track"
            feature = self._feature(highway=highway, bridge="boardwalk")
            self.assertEqual(
                filter_features([feature], read_query(layer)), [], layer
            )
            for bridge_layer in bridges:
                self.assertEqual(
                    len(filter_features([feature], read_query(bridge_layer))),
                    1, bridge_layer,
                )
            self.assertTrue(
                filter_features(
                    [self._feature(highway=highway, bridge="no")],
                    read_query(layer),
                ), layer,
            )

    def test_seasonal_water_is_intermittent(self):
        from qgis_xtopo.core.pbf_source import filter_features

        feature = self._feature(waterway="river", seasonal="yes")
        self.assertEqual(
            filter_features([feature], read_query("river")), []
        )
        self.assertEqual(
            len(filter_features([feature], read_query("river_intermittent"))),
            1,
        )
        lake = self._feature(natural="water", seasonal="yes")
        self.assertEqual(
            filter_features([lake], read_query("water")), []
        )
        self.assertEqual(
            len(filter_features([lake], read_query("water_intermittent"))),
            1,
        )

    def test_crevasse_uses_natural_crevasse(self):
        from qgis_xtopo.core.pbf_source import filter_features

        feature = self._feature(natural="crevasse")
        self.assertEqual(
            len(filter_features([feature], read_query("crevasse"))), 1
        )
        # Старая схема остаётся запасным вариантом.
        self.assertIn(
            '["glacial"="crevasse_zone"]', read_query("crevasse_zone")
        )

    def test_protected_area_is_a_nature_reserve(self):
        from qgis_xtopo.core.pbf_source import filter_features

        feature = self._feature(boundary="protected_area")
        self.assertEqual(
            len(filter_features([feature], read_query("nature_reserve"))),
            1,
        )

    def test_reservoir_nodes_use_their_point_layer(self):
        from qgis_xtopo.core.pbf_source import filter_features

        feature = self._feature(landuse="reservoir")
        feature["properties"]["@type"] = "node"
        feature["properties"]["@id"] = "node/1"
        self.assertEqual(
            len(filter_features([feature], read_query("reservoir_point"))),
            1,
        )

    def test_lifecycle_objects_reach_their_layers(self):
        from qgis_xtopo.core.pbf_source import filter_features

        building = self._feature(**{"abandoned:building": "yes"})
        self.assertEqual(
            len(filter_features([building], read_query("building"))), 1
        )
        station = self._feature(**{"disused:railway": "station"})
        self.assertEqual(
            len(filter_features([station], read_query("railway_station_icons"))),
            1,
        )
        mine = self._feature(**{"abandoned:man_made": "adit"})
        self.assertEqual(
            len(filter_features([mine], read_query("mineshaft_abandoned"))),
            1,
        )
        church_ruin = self._feature(**{
            "abandoned:amenity": "place_of_worship",
            "religion": "christian",
            "ruins": "yes",
        })
        self.assertEqual(
            filter_features(
                [church_ruin], read_query("place_of_worship_christian")
            ),
            [],
        )
        self.assertEqual(
            len(filter_features(
                [church_ruin], read_query("place_of_worship_christian_ruins")
            )),
            1,
        )

    def test_railway_all_keeps_only_styled_values(self):
        from qgis_xtopo.core.pbf_source import filter_features

        for value, expected in (
            ("rail", True),
            ("funicular", True),
            ("narrow_gauge", True),
            ("monorail", True),
            ("preserved", True),
            ("tram", False),
            ("subway", False),
            ("light_rail", False),
            ("construction", False),
            ("disused", False),
        ):
            feature = self._feature(railway=value)
            matched = bool(
                filter_features([feature], read_query("railway_all"))
            )
            self.assertEqual(matched, expected, value)

    def test_disused_railway_is_loaded_as_disused(self):
        from qgis_xtopo.core.pbf_source import filter_features

        feature = self._feature(railway="disused")
        self.assertEqual(
            len(filter_features([feature], read_query("railway_disused"))),
            1,
        )

    def test_admin_level_6_query_is_gone(self):
        self.assertNotIn("admin_level_6", query_names())

    def test_default_queries_include_audit_layers(self):
        selected = set(default_queries())
        for name in (
            "crevasse", "power_substation_node", "reef_point", "beach_point",
            "reservoir_point",
        ):
            self.assertIn(name, selected)


class LifecycleNormalizeTest(unittest.TestCase):
    """Lifecycle-префиксы попадают в поля, которые читает стиль."""

    def test_abandoned_and_disused_buildings(self):
        from qgis_xtopo.core import lifecycle

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "building.sqlite"
            connection = sqlite3.connect(path)
            connection.execute(
                'CREATE TABLE building (fid INTEGER PRIMARY KEY, '
                '"building" TEXT, "abandoned:building" TEXT, '
                '"disused:building" TEXT)'
            )
            connection.executemany(
                'INSERT INTO building (fid, "building", '
                '"abandoned:building", "disused:building") '
                "VALUES (?, ?, ?, ?)",
                (
                    (1, None, "yes", None),
                    (2, "house", None, "yes"),
                    (3, None, "no", None),
                    (4, None, "", None),
                ),
            )
            connection.commit()
            connection.close()

            self.assertGreater(
                lifecycle.normalize(directory, "building", ("building",)), 0
            )

            connection = sqlite3.connect(path)
            rows = connection.execute(
                'SELECT "building", "abandoned", "disused" '
                "FROM building ORDER BY fid"
            ).fetchall()
            connection.close()
            self.assertEqual(rows[0], ("yes", "yes", None))
            self.assertEqual(rows[1], ("house", None, "yes"))
            self.assertEqual(rows[2], (None, None, None))
            self.assertEqual(rows[3], (None, None, None))


class RailwayQueryTest(unittest.TestCase):
    """Фуникулёр и грузовая канатная дорога попадают в запросы подготовки."""

    def test_funicular_bridges_and_tunnels(self):
        from qgis_xtopo.core.resources import read_query

        for name, tag in (
            ("rail_bridge", "bridge"), ("rail_tunnel", "tunnel"),
        ):
            selector = f'way["railway"="funicular"]["{tag}"]["{tag}"!="no"];'
            self.assertIn(selector, read_query(name), name)

    def test_monorail_bridges_and_tunnels(self):
        from qgis_xtopo.core.resources import read_query

        for name, tag in (
            ("rail_bridge", "bridge"), ("rail_tunnel", "tunnel"),
        ):
            selector = f'way["railway"="monorail"]["{tag}"]["{tag}"!="no"];'
            self.assertIn(selector, read_query(name), name)

    def test_stop_names_keep_monorail(self):
        from qgis_xtopo.core.query_recipes import recipe_for

        dissolve = next(
            params for operation, params in recipe_for(
                "railway_stop_names").steps
            if operation == "dissolve"
        )
        self.assertEqual(
            dissolve["field"], ["name", "monorail"],
        )

    def test_station_icons_keep_monorail(self):
        from qgis_xtopo.core import field_subset

        selected = field_subset.select(
            "railway_station_icons",
            ["name", "railway", "monorail", "station"],
        )
        self.assertIn("monorail", selected)

    def test_goods_aerialway_uses_cableway_layer(self):
        from qgis_xtopo.core.resources import read_query

        self.assertIn(
            'way["aerialway"="goods"];',
            read_query("aerialway_cable_car_gondola"),
        )


def _write_polygon_layer(path, layer_name, geometries, name="upper"):
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
    layer = dataset.CreateLayer(layer_name, srs, ogr.wkbUnknown)
    layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
    for index, wkt in enumerate(geometries):
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetField("name", f"{name}{index}")
        feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
        layer.CreateFeature(feature)
    dataset = None


def _read_geometries(path):
    dataset = ogr.Open(str(path))
    layer = dataset.GetLayer(0)
    result = [feature.GetGeometryRef().Clone() for feature in layer]
    dataset = None
    return result


def _interior_rings(geometry):
    if geometry.GetGeometryName() == "MULTIPOLYGON":
        return sum(
            max(0, geometry.GetGeometryRef(index).GetGeometryCount() - 1)
            for index in range(geometry.GetGeometryCount())
        )
    return max(0, geometry.GetGeometryCount() - 1)


class PolygonOverlapTest(unittest.TestCase):
    """Меньший полигон вырезается из большего, но не наоборот."""

    def _config(self, directory):
        config = Config(
            qgis_projects_dir=directory,
            project_name="demo",
            array_queries=["farmland", "grass"],
        )
        config.ensure_directories()
        return config

    def test_smaller_polygon_is_cut_out(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "farmland.sqlite",
                "farmland",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "farmland.sqlite"
            )[0]
        self.assertEqual(results, [("farmland", "grass", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_cemetery_is_cut_out_of_wood(self):
        """Кладбище внутри леса: лес получает дырку под кладбищем."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "wood.sqlite",
                "wood",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "cemetery.sqlite",
                "cemetery",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            wood = _read_geometries(config.vector_dir / "wood.sqlite")[0]
            cemetery = _read_geometries(
                config.vector_dir / "cemetery.sqlite"
            )[0]
        self.assertEqual(
            results,
            [("wood", "cemetery", 1), ("cemetery", "wood", 0)],
        )
        self.assertAlmostEqual(wood.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(wood), 1)
        self.assertAlmostEqual(cemetery.Area(), 4.0, places=6)
        self.assertEqual(_interior_rings(cemetery), 0)

    def test_wood_is_cut_out_of_cemetery(self):
        """Роща внутри кладбища: кладбище получает дырку под рощей."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "wood.sqlite",
                "wood",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            _write_polygon_layer(
                config.vector_dir / "cemetery.sqlite",
                "cemetery",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            results = resolve_polygon_overlaps(config)
            wood = _read_geometries(config.vector_dir / "wood.sqlite")[0]
            cemetery = _read_geometries(
                config.vector_dir / "cemetery.sqlite"
            )[0]
        self.assertEqual(
            results,
            [("wood", "cemetery", 0), ("cemetery", "wood", 1)],
        )
        self.assertAlmostEqual(wood.Area(), 4.0, places=6)
        self.assertEqual(_interior_rings(wood), 0)
        self.assertAlmostEqual(cemetery.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(cemetery), 1)

    def test_small_overlap_is_kept(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "farmland.sqlite",
                "farmland",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((0 0,0 0.00005,0.00005 0.00005,0.00005 0,0 0))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "farmland.sqlite"
            )[0]
        self.assertEqual(results, [("farmland", "grass", 0)])
        self.assertAlmostEqual(geometry.Area(), 100.0, places=6)
        self.assertEqual(_interior_rings(geometry), 0)

    def test_progress_is_one_compact_line(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "farmland.sqlite",
                "farmland",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            messages = []
            resolve_polygon_overlaps(config, progress=messages.append)
        self.assertEqual(len(messages), 1)
        self.assertIn("изменено 1 объектов", messages[0])
        self.assertIn("farmland/grass — 1", messages[0])

    def test_progress_reports_nothing_changed(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "farmland.sqlite",
                "farmland",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((0 0,0 20,20 20,20 0,0 0))"],
            )
            messages = []
            resolve_polygon_overlaps(config, progress=messages.append)
        self.assertEqual(
            messages, ["Вырезание пересечений: изменений нет"],
        )

    def test_larger_lower_polygon_is_not_cut(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "farmland.sqlite",
                "farmland",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((0 0,0 20,20 20,20 0,0 0))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "farmland.sqlite"
            )[0]
        self.assertEqual(results, [("farmland", "grass", 0)])
        self.assertAlmostEqual(geometry.Area(), 4.0, places=6)
        self.assertEqual(_interior_rings(geometry), 0)

    def test_water_uses_dissolved_layer(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "water_dissolved.sqlite",
                "water_dissolved",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "island.sqlite",
                "island",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "water_dissolved.sqlite"
            )[0]
        self.assertEqual(results, [("water", "island", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_water_is_cut_around_sand(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "water_dissolved.sqlite",
                "water_dissolved",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "sand.sqlite",
                "sand",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "water_dissolved.sqlite"
            )[0]
        self.assertEqual(results, [("water", "sand", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_grass_is_cut_around_sand(self):
        """Песок внутри луга не должен прятаться под ним."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "sand.sqlite",
                "sand",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "grass.sqlite"
            )[0]
        self.assertEqual(results, [("grass", "sand", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_grass_is_cut_around_bare_rock(self):
        """Скалы внутри луга не должны прятаться под ним."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "bare_rock.sqlite",
                "bare_rock",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "grass.sqlite"
            )[0]
        self.assertEqual(results, [("grass", "bare_rock", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_grass_is_cut_around_scree(self):
        """Осыпь внутри луга не должна прятаться под ним."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "scree.sqlite",
                "scree",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "grass.sqlite"
            )[0]
        self.assertEqual(results, [("grass", "scree", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_wetland_is_cut_around_water_intermittent(self):
        """Пересыхающий водоём не должен прятаться под болотом."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "wetland.sqlite",
                "wetland",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
            )
            _write_polygon_layer(
                config.vector_dir / "water_intermittent_dissolved.sqlite",
                "water_intermittent_dissolved",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            results = resolve_polygon_overlaps(config)
            geometry = _read_geometries(
                config.vector_dir / "wetland.sqlite"
            )[0]
        self.assertEqual(results, [("wetland", "water_intermittent", 1)])
        self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
        self.assertEqual(_interior_rings(geometry), 1)

    def test_alps_pairs_are_cut(self):
        """Пары, отобранные по охвату Альп, вырезают нижний полигон."""
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        pairs = (
            ("wood", "bare_rock"),
            ("scree", "bare_rock"),
            ("scrub", "bare_rock"),
            ("wood", "shingle"),
            ("grass", "shingle"),
            ("wood", "industrial"),
            ("farmland", "greenhouse_horticulture"),
            ("farmyard", "greenhouse_horticulture"),
            ("landuse_residential", "sand"),
            ("scrub", "plant_nursery"),
            ("wood", "plant_nursery"),
            ("farmland", "plant_nursery"),
        )
        for upper, lower in pairs:
            with self.subTest(upper=upper, lower=lower):
                with tempfile.TemporaryDirectory() as directory:
                    config = self._config(directory)
                    _write_polygon_layer(
                        config.vector_dir / f"{upper}.sqlite",
                        upper,
                        ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
                    )
                    _write_polygon_layer(
                        config.vector_dir / f"{lower}.sqlite",
                        lower,
                        ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
                    )
                    results = resolve_polygon_overlaps(config)
                    geometry = _read_geometries(
                        config.vector_dir / f"{upper}.sqlite"
                    )[0]
                self.assertEqual(results, [(upper, lower, 1)])
                self.assertAlmostEqual(geometry.Area(), 96.0, places=6)
                self.assertEqual(_interior_rings(geometry), 1)

    def test_landcover_pairs_are_configured(self):
        """Пары, отобранные по охватам Исландии и Альп, остаются в списке."""
        from qgis_xtopo.core.polygon_overlaps import DEFAULT_PAIRS

        expected = {
            ("water", "bare_rock"),
            ("water", "beach"),
            ("water", "shingle"),
            ("wetland", "sand"),
            ("wetland", "shingle"),
            ("wetland", "scrub"),
            ("wetland", "water_intermittent"),
            ("grass", "beach"),
            ("grass", "shingle"),
            ("glacier", "bare_rock"),
            ("farmland", "allotments"),
            ("farmland", "greenhouse_horticulture"),
            ("farmland", "plant_nursery"),
            ("wood", "landuse_residential"),
            ("wood", "bare_rock"),
            ("wood", "shingle"),
            ("wood", "industrial"),
            ("wood", "plant_nursery"),
            ("wood", "cemetery"),
            ("cemetery", "wood"),
            ("scrub", "bare_rock"),
            ("scrub", "plant_nursery"),
            ("scree", "bare_rock"),
            ("farmyard", "greenhouse_horticulture"),
            ("landuse_residential", "sand"),
        }
        missing = expected - set(DEFAULT_PAIRS)
        self.assertFalse(missing, f"нет пар: {sorted(missing)}")

    def test_parallel_candidate_check_matches_serial(self):
        """Параллельный отсев кандидатов не меняет результат."""
        from unittest import mock

        from qgis_xtopo.core import polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            upper = "POLYGON((0 0,0 10,10 10,10 0,0 0))"
            lowers = []
            for index in range(80):
                x = 0.1 + (index % 10) * 0.9
                y = 0.1 + (index // 10) * 1.1
                size = 0.1 if index % 2 == 0 else 0.00005
                lowers.append(
                    f"POLYGON(({x} {y},{x} {y + size},"
                    f"{x + size} {y + size},{x + size} {y},{x} {y}))"
                )
            serial_path = config.vector_dir / "upper_serial.sqlite"
            parallel_path = config.vector_dir / "upper_parallel.sqlite"
            _write_polygon_layer(serial_path, "upper", [upper])
            _write_polygon_layer(parallel_path, "upper", [upper])
            lower_path = config.vector_dir / "lowers.sqlite"
            _write_polygon_layer(lower_path, "lowers", lowers)
            pair = [("lowers", lower_path, 100.0)]
            with mock.patch.object(
                polygon_overlaps, "PARALLEL_INTERSECTIONS_MIN", 10 ** 9
            ):
                serial = polygon_overlaps._cut_layer(
                    serial_path, pair, None
                )
            with mock.patch.object(
                polygon_overlaps, "PARALLEL_INTERSECTIONS_MIN", 1
            ):
                parallel = polygon_overlaps._cut_layer(
                    parallel_path, pair, None
                )
            serial_geometry = _read_geometries(serial_path)[0]
            parallel_geometry = _read_geometries(parallel_path)[0]
        self.assertEqual(serial, parallel)
        self.assertEqual(serial["lowers"], 40)
        self.assertEqual(
            serial_geometry.ExportToWkb(), parallel_geometry.ExportToWkb()
        )

    def test_worker_gdal_warnings_are_counted(self):
        """Предупреждения GDAL из потоков пересечений попадают в сводку."""
        import threading
        from unittest import mock

        from osgeo import gdal

        from qgis_xtopo.core import gdal_log, polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            for name in ("farmland", "grass", "wetland", "sand"):
                _write_polygon_layer(
                    config.vector_dir / f"{name}.sqlite",
                    name,
                    ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
                )

            def cut(*_args, **_kwargs):
                threads.append(threading.current_thread())
                gdal.Error(
                    gdal.CE_Warning, 1,
                    "Non closed ring detected. Test warning",
                )
                return {}

            threads = []
            log = gdal_log.GdalLog()
            with mock.patch.object(gdal_log, "LOG", log), \
                    mock.patch.object(polygon_overlaps, "_cut_layer", cut):
                polygon_overlaps.resolve_polygon_overlaps(config)
        self.assertTrue(
            any(thread is not threading.main_thread() for thread in threads)
        )
        self.assertEqual(sum(log.counts().values()), len(threads))
        self.assertIn(
            "незамкнутые кольца в данных OSM (GDAL закрывает их сам)",
            log.counts(),
        )

    def test_attributes_are_preserved(self):
        from qgis_xtopo.core.polygon_overlaps import resolve_polygon_overlaps

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            _write_polygon_layer(
                config.vector_dir / "farmland.sqlite",
                "farmland",
                ["POLYGON((0 0,0 10,10 10,10 0,0 0))"],
                name="field",
            )
            _write_polygon_layer(
                config.vector_dir / "grass.sqlite",
                "grass",
                ["POLYGON((4 4,4 6,6 6,6 4,4 4))"],
            )
            resolve_polygon_overlaps(config)
            dataset = ogr.Open(str(config.vector_dir / "farmland.sqlite"))
            feature = next(iter(dataset.GetLayer(0)))
            name = feature.GetField("name")
            dataset = None
        self.assertEqual(name, "field0")


    def test_lower_cache_budget_follows_memory(self):
        from unittest import mock

        from qgis_xtopo.core import memory, polygon_overlaps

        mib = 1024 * 1024
        with mock.patch.object(
            memory, "memory_budget", return_value=64 * mib
        ):
            self.assertEqual(
                polygon_overlaps._lower_cache_budget(), 8 * mib,
            )
        with mock.patch.object(
            memory, "memory_budget", return_value=32 * 1024 * mib
        ):
            self.assertEqual(
                polygon_overlaps._lower_cache_budget(),
                polygon_overlaps.LOWER_CACHE_TOTAL_BYTES,
            )


class PointDifferenceTest(unittest.TestCase):
    """Точечная разность не запускает native:difference по всем полигонам."""

    def _pipeline(self, directory):
        config = Config(
            qgis_projects_dir=directory,
            project_name="points",
            bbox="0,0,20,20",
            array_queries=["island_node"],
        )
        config.ensure_directories()
        return config, Pipeline(config, BBox(0, 0, 20, 20), _FakeRunner(None))

    @staticmethod
    def _write(path, features):
        path.write_text(
            json.dumps({"type": "FeatureCollection", "features": features}),
            encoding="utf-8",
        )
        return path

    def test_points_inside_overlay_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            config, pipeline = self._pipeline(directory)
            source = self._write(config.temp_dir / "points.geojson", [
                {
                    "type": "Feature",
                    "properties": {"@id": "node/1"},
                    "geometry": {"type": "Point", "coordinates": [5, 5]},
                },
                {
                    "type": "Feature",
                    "properties": {"@id": "node/2"},
                    "geometry": {"type": "Point", "coordinates": [15, 15]},
                },
            ])
            overlay = self._write(config.temp_dir / "overlay.geojson", [{
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [10, 0], [10, 10],
                                     [0, 10], [0, 0]]],
                },
            }])
            result = pipeline._difference_points(
                "island_node", source, overlay,
            )
            self.assertIsNotNone(result)
            dataset = ogr.Open(str(result))
            layer = dataset.GetLayer(0)
            rows = []
            for feature in layer:
                geometry = feature.GetGeometryRef()
                position = None if geometry is None or geometry.IsEmpty() else (
                    geometry.GetX(), geometry.GetY(),
                )
                rows.append((feature.GetField("@id"), position))
            dataset = None
        self.assertEqual(
            rows, [("node/1", (0.0, 0.0)), ("node/2", (15.0, 15.0))]
        )

    def test_non_point_layer_is_left_to_native(self):
        with tempfile.TemporaryDirectory() as directory:
            config, pipeline = self._pipeline(directory)
            source = self._write(config.temp_dir / "lines.geojson", [{
                "type": "Feature",
                "properties": {"@id": "way/1"},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[0, 0], [10, 10]],
                },
            }])
            overlay = self._write(config.temp_dir / "overlay.geojson", [{
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [10, 0], [10, 10],
                                     [0, 10], [0, 0]]],
                },
            }])
            result = pipeline._difference_points("island_node", source, overlay)
        self.assertIsNone(result)


class GeofabrikMergedFallbackTest(unittest.TestCase):
    """Склеенный osmium файл не читается — читаем карты по отдельности."""

    def test_retry_uses_separate_maps_without_osmium(self):
        from types import SimpleNamespace
        from unittest import mock

        from qgis_xtopo.core import sources
        from qgis_xtopo.core.bbox import parse_bbox

        config = Config(
            project_name="fallback",
            bbox="41.8,42.9,43.2,43.6",
            array_queries=["places_main"],
            source_mode="geofabrik",
            geofabrik_maps=["georgia", "north-caucasus-fed-district"],
        )
        maps = [SimpleNamespace(id="georgia"),
                SimpleNamespace(id="north-caucasus-fed-district")]
        state = SimpleNamespace(
            index=SimpleNamespace(maps=maps), warning="")
        paths = [Path("/tmp/georgia.osm.pbf"),
                 Path("/tmp/north-caucasus.osm.pbf")]
        dataset = SimpleNamespace(warnings=[], notes=[], feature_files={})
        calls = []

        def prepare(_config, _bbox, _names, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError()
            return dataset

        with mock.patch.object(
                sources.geofabrik, "fetch_index", return_value=state,
        ), mock.patch.object(
                sources, "_selected_maps", return_value=maps,
        ), mock.patch.object(
                sources.osmium_tool, "find_osmium",
                return_value="/usr/bin/osmium",
        ), mock.patch.object(
                sources.geofabrik, "local_ready", return_value=True,
        ), mock.patch.object(
                sources.geofabrik, "source_paths", return_value=paths,
        ), mock.patch.object(
                sources.geofabrik, "local_maps", return_value=paths,
        ), mock.patch.object(
                sources.pbf_source, "prepare_dataset", side_effect=prepare,
        ):
            result = sources.prepare_sources(
                config, parse_bbox(config.bbox), ["places_main"])

        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[1].get("use_osmium", True))
        self.assertEqual(calls[1]["sources"], paths)
        self.assertTrue(any("по отдельности" in item
                            for item in result.warnings))


class FlowAccumulationTest(unittest.TestCase):
    """Водосбор считается по D8: сток не отдаёт воду соседям."""

    def test_pit_does_not_flow_to_north_west(self):
        """Яма — сток: вода из неё никуда не уходит.

        Раньше направление по умолчанию было северо-западным, и яма
        отдавала воду соседу: водоразделы и ручьи считались неверно.
        """
        import numpy as np

        from qgis_xtopo.core import peak_placement

        surface = np.full((5, 5), 100.0)
        surface[2, 2] = 90.0  # яма в центре
        area = peak_placement.flow_accumulation(surface, 43.0)
        # Яма — сток: в неё стекают восемь соседей, но из неё вода
        # никуда не уходит.
        self.assertEqual(area[2, 2], 9.0)
        # Северо-западный сосед не получил воду из ямы.
        self.assertEqual(area[1, 1], 1.0)

    def test_slope_collects_water(self):
        """Склон собирает воду с верхних ячеек."""
        import numpy as np

        from qgis_xtopo.core import peak_placement

        surface = np.array([
            [100.0, 100.0, 100.0],
            [100.0, 90.0, 80.0],
            [100.0, 80.0, 70.0],
        ])
        area = peak_placement.flow_accumulation(surface, 43.0)
        self.assertGreater(area[2, 2], 1.0)
        self.assertGreater(area[1, 2], 1.0)


class IconAngleTest(unittest.TestCase):
    """Угол поворота значка перевала считается при подготовке."""

    @staticmethod
    def _write(path, crs, geometry):
        from osgeo import ogr, osr

        ogr.UseExceptions()
        path.unlink(missing_ok=True)
        driver = ogr.GetDriverByName("SQLite")
        dataset = driver.CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(crs)
        layer = dataset.CreateLayer("layer", srs, ogr.wkbUnknown)
        for kind, points in geometry:
            feature = ogr.Feature(layer.GetLayerDefn())
            if kind == "point":
                geometry = ogr.Geometry(ogr.wkbPoint)
                geometry.AddPoint_2D(*points)
            else:
                geometry = ogr.Geometry(ogr.wkbLineString)
                for x, y in points:
                    geometry.AddPoint_2D(x, y)
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    def test_angle_matches_nearest_ridge(self):
        from qgis_xtopo.core import icon_angles

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            # Гребень идёт по экватору на восток: азимут 90°.
            self._write(
                vector / "ridge_exploded.sqlite", 3857,
                [("line", [(0.0, 0.0), (1000.0, 0.0)])],
            )
            self._write(
                vector / "mountain_pass.sqlite", 4326,
                [("point", (0.001, 0.0))],
            )

            class _Config:
                vector_dir = vector

            done = icon_angles.compute_icon_angles(_Config())
            self.assertEqual(done, 1)

            from osgeo import ogr

            ogr.UseExceptions()
            dataset = ogr.Open(str(vector / "mountain_pass.sqlite"))
            layer = dataset.GetLayer(0)
            index = layer.FindFieldIndex(icon_angles.FIELD, True)
            self.assertGreaterEqual(index, 0)
            feature = layer.GetNextFeature()
            self.assertEqual(feature.GetField(index), 90)
            dataset = None

    def test_far_pass_is_not_rotated(self):
        """Перевал дальше 200 м от гребня не поворачивается."""
        from qgis_xtopo.core import icon_angles

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            self._write(
                vector / "ridge_exploded.sqlite", 3857,
                [("line", [(0.0, 0.0), (1000.0, 0.0)])],
            )
            # 0.01° по широте — около 1.1 км от гребня.
            self._write(
                vector / "mountain_pass.sqlite", 4326,
                [("point", (0.0, 0.01))],
            )

            class _Config:
                vector_dir = vector

            self.assertEqual(icon_angles.compute_icon_angles(_Config()), 1)

            from osgeo import ogr

            ogr.UseExceptions()
            dataset = ogr.Open(str(vector / "mountain_pass.sqlite"))
            layer = dataset.GetLayer(0)
            index = layer.FindFieldIndex(icon_angles.FIELD, True)
            feature = layer.GetNextFeature()
            self.assertTrue(feature.IsFieldNull(index))
            dataset = None


class CemeteryIconBuildTest(unittest.TestCase):
    """Точки значков кладбищ строятся из площадок при подготовке."""

    @classmethod
    def setUpClass(cls):
        from tests import qgis_app

        cls.app = qgis_app()

    @staticmethod
    def _write(path, area=True):
        from osgeo import ogr, osr

        ogr.UseExceptions()
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer("cemetery", srs, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn("@id", ogr.OFTString))
        layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
        if area:
            layer.CreateField(ogr.FieldDefn("area_m2", ogr.OFTReal))
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetField("@id", "way/1")
        feature.SetField("name", "Test cemetery")
        if area:
            feature.SetField("area_m2", 1000.0)
        feature.SetGeometry(ogr.CreateGeometryFromWkt(
            "POLYGON ((6.9 46.05, 6.91 46.05, 6.91 46.052, "
            "6.9 46.052, 6.9 46.05))"))
        layer.CreateFeature(feature)
        dataset = None

    def test_points_keep_anchor_angle_and_area(self):
        from qgis.core import QgsExpression, QgsExpressionContext, QgsFeature
        from qgis.core import QgsGeometry

        from qgis_xtopo.core import cemetery_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            self._write(vector / "cemetery.sqlite")

            class _Config:
                pass

            config = _Config()
            config.vector_dir = vector
            count = cemetery_icons.build_cemetery_icons(config)
            self.assertEqual(count, 1)

            dataset = ogr.Open(str(vector / "cemetery_icons.sqlite"))
            layer = dataset.GetLayer(0)
            feature = layer.GetNextFeature()
            point = feature.GetGeometryRef()
            self.assertEqual(point.GetGeometryName(), "POINT")
            self.assertEqual(feature.GetField("@id"), "way/1")
            self.assertEqual(feature.GetField("name"), "Test cemetery")
            self.assertEqual(feature.GetField("area_m2"), 1000.0)

            shape = QgsFeature()
            shape.setGeometry(QgsGeometry.fromWkt(
                "POLYGON ((6.9 46.05, 6.91 46.05, 6.91 46.052, "
                "6.9 46.052, 6.9 46.05))"))
            context = QgsExpressionContext()
            context.setFeature(shape)
            expression = QgsExpression("main_angle($geometry)")
            expected = int(round(expression.evaluate(context)))
            self.assertEqual(feature.GetField(cemetery_icons.ANGLE_FIELD),
                             expected)
            dataset = None
            self.assertFalse(
                (vector / "cemetery_icons.part.sqlite").exists())

    def test_missing_area_field_is_computed(self):
        from qgis_xtopo.core import area_field, cemetery_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            self._write(vector / "cemetery.sqlite", area=False)

            class _Config:
                pass

            config = _Config()
            config.vector_dir = vector
            self.assertEqual(
                cemetery_icons.build_cemetery_icons(config), 1,
            )

            dataset = ogr.Open(str(vector / "cemetery_icons.sqlite"))
            feature = dataset.GetLayer(0).GetNextFeature()
            expected = 0.01 * 0.002 * area_field.DEGREE_TO_METER ** 2
            self.assertAlmostEqual(
                feature.GetField("area_m2"), expected, places=3,
            )
            dataset = None

    def test_missing_source_removes_old_target(self):
        from qgis_xtopo.core import cemetery_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            (vector / cemetery_icons.TARGET_FILE).write_text("stale")

            class _Config:
                pass

            config = _Config()
            config.vector_dir = vector
            self.assertEqual(
                cemetery_icons.build_cemetery_icons(config), 0,
            )
            self.assertFalse(
                (vector / cemetery_icons.TARGET_FILE).exists())


class BridgeIconTest(unittest.TestCase):
    """Точки значков мостов строятся из линий при подготовке."""

    @classmethod
    def setUpClass(cls):
        from tests import qgis_app

        cls.app = qgis_app()

    @staticmethod
    def _write(path):
        from osgeo import ogr, osr

        ogr.UseExceptions()
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(
            "highway_main_bridge_dissolved", srs, ogr.wkbUnknown,
        )
        layer.CreateField(ogr.FieldDefn("@id", ogr.OFTString))
        layer.CreateField(ogr.FieldDefn("highway", ogr.OFTString))
        layer.CreateField(ogr.FieldDefn("icon_hide", ogr.OFTString))
        layer.CreateField(ogr.FieldDefn("hide", ogr.OFTString))

        east = ogr.Feature(layer.GetLayerDefn())
        east.SetField("@id", "way/1")
        east.SetField("highway", "tertiary")
        east.SetField("icon_hide", "1;2")
        east.SetGeometry(ogr.CreateGeometryFromWkt(
            "LINESTRING (6.9000 46.0500, 6.9000 46.0510)"))
        layer.CreateFeature(east)

        multi = ogr.Feature(layer.GetLayerDefn())
        multi.SetField("@id", "way/2")
        multi.SetField("highway", "primary")
        multi.SetGeometry(ogr.CreateGeometryFromWkt(
            "MULTILINESTRING ((6.91 46.05, 6.92 46.05), "
            "(6.93 46.05, 6.93 46.06))"))
        layer.CreateFeature(multi)

        diagonal = ogr.Feature(layer.GetLayerDefn())
        diagonal.SetField("@id", "way/4")
        diagonal.SetField("highway", "tertiary")
        diagonal.SetGeometry(ogr.CreateGeometryFromWkt(
            "LINESTRING (6.96 46.05, 6.961 46.051)"))
        layer.CreateFeature(diagonal)

        polygon = ogr.Feature(layer.GetLayerDefn())
        polygon.SetField("@id", "way/3")
        polygon.SetGeometry(ogr.CreateGeometryFromWkt(
            "POLYGON ((6.94 46.05, 6.95 46.05, 6.95 46.06, "
            "6.94 46.06, 6.94 46.05))"))
        layer.CreateFeature(polygon)
        dataset = None

    def test_points_keep_midpoint_angle_and_length(self):
        from qgis_xtopo.core import bridge_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            self._write(
                vector / "highway_main_bridge_dissolved.sqlite",
            )
            config = SimpleNamespace(vector_dir=vector)
            count = bridge_icons.build_bridge_icons(config)
            self.assertEqual(count, 4)

            path = vector / "highway_main_bridge_icons.sqlite"
            dataset = ogr.Open(str(path))
            layer = dataset.GetLayer(0)
            fields = {
                layer.GetLayerDefn().GetFieldDefn(index).GetName()
                for index in range(layer.GetLayerDefn().GetFieldCount())
            }
            self.assertIn(bridge_icons.ANGLE_FIELD, fields)
            self.assertIn(bridge_icons.LENGTH_FIELD, fields)
            self.assertNotIn("icon_hide", fields)
            self.assertNotIn("hide", fields)
            rows = {}
            for feature in layer:
                rows.setdefault(feature.GetField("@id"), []).append(feature)
            dataset = None
            self.assertEqual(set(rows), {"way/1", "way/2", "way/4"})
            north = rows["way/1"][0]
            self.assertEqual(north.GetField("highway"), "tertiary")
            self.assertEqual(north.GetField(bridge_icons.ANGLE_FIELD), -90)
            self.assertAlmostEqual(
                north.GetField(bridge_icons.LENGTH_FIELD), 0.001, places=6,
            )
            point = north.GetGeometryRef()
            self.assertAlmostEqual(point.GetY(), 46.0505, places=6)
            # MultiLineString даёт точку на каждой части.
            self.assertEqual(len(rows["way/2"]), 2)
            self.assertEqual(
                sorted(
                    row.GetField(bridge_icons.ANGLE_FIELD)
                    for row in rows["way/2"]
                ),
                [-90, 0],
            )
            # Диагональ 45° в градусах на широте 46° выглядит на экране
            # круче: EPSG:3857 растягивает широту в 1/cos(φ) раз.
            self.assertEqual(
                rows["way/4"][0].GetField(bridge_icons.ANGLE_FIELD), -55,
            )

    def test_missing_sources_remove_old_targets(self):
        from qgis_xtopo.core import bridge_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            stale = vector / "track_bridge_icons.sqlite"
            stale.write_text("stale")
            config = SimpleNamespace(vector_dir=vector)
            self.assertEqual(bridge_icons.build_bridge_icons(config), 0)
            self.assertFalse(stale.exists())


class StationIconBuildTest(unittest.TestCase):
    """Значки станций: тег и поворот считаются при подготовке.

    Значок вокзала ставится, когда станция не подземная, здание
    вокзала не дальше 100 м, а сама станция стоит на наземных
    рельсах.  Всё это считается при подготовке, в шаблоне остаётся
    только обращение к полю.
    """

    LAT = 46.0
    LON = 7.0

    @classmethod
    def setUpClass(cls):
        from tests import qgis_app

        cls.app = qgis_app()

    @classmethod
    def _transform(cls, source, target):
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(source)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        other = osr.SpatialReference()
        other.ImportFromEPSG(target)
        other.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return osr.CoordinateTransformation(srs, other)

    @classmethod
    def _ground(cls, meters):
        """Смещение в EPSG:3857, равное `meters` метрам на земле."""
        import math

        return meters / math.cos(math.radians(cls.LAT))

    @classmethod
    def _station(cls, east=0.0, north=0.0):
        """Станция в EPSG:4326 по смещению от опорной точки."""
        x, y = cls._metric(east, north)
        point = cls._transform(3857, 4326).TransformPoint(x, y)
        return (point[0], point[1])

    @classmethod
    def _metric(cls, east=0.0, north=0.0):
        """Опорная точка в EPSG:3857 плюс смещение."""
        base = cls._transform(4326, 3857).TransformPoint(cls.LON, cls.LAT)
        return base[0] + east, base[1] + north

    @staticmethod
    def _write_points(path, crs, items, fields=()):
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(crs)
        layer = dataset.CreateLayer(path.stem, srs, ogr.wkbPoint)
        for name, kind in fields:
            layer.CreateField(ogr.FieldDefn(name, kind))
        for item in items:
            feature = ogr.Feature(layer.GetLayerDefn())
            for key, value in item.get("fields", {}).items():
                feature.SetField(key, value)
            geometry = ogr.Geometry(ogr.wkbPoint)
            geometry.AddPoint(item["xy"][0], item["xy"][1])
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _write_lines(path, crs, items):
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(crs)
        layer = dataset.CreateLayer(path.stem, srs, ogr.wkbLineString)
        for item in items:
            feature = ogr.Feature(layer.GetLayerDefn())
            geometry = ogr.Geometry(ogr.wkbLineString)
            for point in item["xy"]:
                geometry.AddPoint(point[0], point[1])
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    def _build(self, stations, buildings, expected_count=None):
        """Строит слой значков; возвращает строки по именам станций."""
        from qgis_xtopo.core import station_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            self._write_points(
                vector / "railway_station_icons_raw.sqlite", 4326,
                stations, (
                    ("name", ogr.OFTString),
                    ("location", ogr.OFTString),
                ),
            )
            self._write_points(
                vector / "building_train_station_reproj.sqlite", 3857,
                buildings,
            )
            start = self._metric(-1000.0, 0.0)
            end = self._metric(1000.0, 0.0)
            self._write_lines(
                vector / "railway_all_exploded.sqlite", 3857,
                [{"xy": [start, end]}],
            )
            config = SimpleNamespace(vector_dir=vector)
            count = station_icons.build_station_icons(config)
            self.assertEqual(
                count,
                len(stations) if expected_count is None else expected_count,
            )
            dataset = ogr.Open(str(vector / station_icons.TARGET_FILE))
            layer = dataset.GetLayer(0)
            fields = {
                layer.GetLayerDefn().GetFieldDefn(index).GetName()
                for index in range(layer.GetLayerDefn().GetFieldCount())
            }
            self.assertIn(station_icons.ICON_FIELD, fields)
            self.assertIn(station_icons.ANGLE_FIELD, fields)
            self.assertNotIn("hide", fields)
            rows = {}
            for feature in layer:
                rows[feature.GetField("name")] = {
                    "icon": feature.GetField(station_icons.ICON_FIELD),
                    "angle": feature.GetField(station_icons.ANGLE_FIELD),
                }
            dataset = None
            return rows

    def test_station_on_rails_with_building_gets_building_icon(self):
        """Станция на рельсах у здания вокзала: особый значок."""
        from qgis_xtopo.core import station_icons

        rows = self._build(
            [{"xy": self._station(), "fields": {"name": "A"}}],
            [{"xy": self._metric(self._ground(50.0), 0.0)}],
        )
        self.assertEqual(rows["A"]["icon"], station_icons.BUILDING_ICON)
        self.assertIsNotNone(rows["A"]["angle"])

    def test_station_far_from_building_keeps_plain_icon(self):
        """Здание вокзала дальше 100 м: обычный значок станции."""
        from qgis_xtopo.core import station_icons

        rows = self._build(
            [{"xy": self._station(), "fields": {"name": "A"}}],
            [{"xy": self._metric(self._ground(200.0), 0.0)}],
        )
        self.assertEqual(rows["A"]["icon"], station_icons.STATION_ICON)

    def test_underground_station_keeps_plain_icon(self):
        """Подземная станция: значок вокзала не ставится."""
        from qgis_xtopo.core import station_icons

        rows = self._build(
            [{"xy": self._station(), "fields": {
                "name": "A", "location": "underground",
            }}],
            [{"xy": self._metric(self._ground(50.0), 0.0)}],
        )
        self.assertEqual(rows["A"]["icon"], station_icons.STATION_ICON)

    def test_station_away_from_rails_keeps_plain_icon(self):
        """Станция не на рельсах: значок вокзала не ставится."""
        from qgis_xtopo.core import station_icons

        rows = self._build(
            [{"xy": self._station(0.0, self._ground(60.0)),
              "fields": {"name": "A"}}],
            [{"xy": self._metric(self._ground(50.0), self._ground(60.0))}],
        )
        self.assertEqual(rows["A"]["icon"], station_icons.STATION_ICON)

    def test_station_far_from_rails_is_dropped(self):
        """Станция дальше 200 м от рельсов не попадает в слой значков."""
        from qgis_xtopo.core import station_icons

        rows = self._build(
            [
                {"xy": self._station(), "fields": {"name": "A"}},
                {"xy": self._station(0.0, self._ground(201.0)),
                 "fields": {"name": "B"}},
            ],
            [], expected_count=1,
        )
        self.assertIn("A", rows)
        self.assertNotIn("B", rows)

    def test_missing_source_removes_old_target(self):
        from qgis_xtopo.core import station_icons

        with tempfile.TemporaryDirectory() as directory:
            vector = Path(directory)
            stale = vector / station_icons.TARGET_FILE
            stale.write_text("stale")
            config = SimpleNamespace(vector_dir=vector)
            self.assertEqual(
                station_icons.build_station_icons(config), 0,
            )
            self.assertFalse(stale.exists())


class PeakHillConversionTest(unittest.TestCase):
    """Пики ниже 10 м переносятся в слой холмов как natural=hill."""

    FIELDS = (
        ("name", ogr.OFTString),
        ("@id", ogr.OFTString),
        ("ele", ogr.OFTString),
        ("natural", ogr.OFTString),
        ("hide", ogr.OFTString),
    )

    @staticmethod
    def _write_points(path, layer_name, items):
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(layer_name, srs, ogr.wkbPoint)
        for name, kind in PeakHillConversionTest.FIELDS:
            layer.CreateField(ogr.FieldDefn(name, kind))
        for item in items:
            feature = ogr.Feature(layer.GetLayerDefn())
            for key, value in item.items():
                if key == "xy":
                    continue
                feature.SetField(key, value)
            geometry = ogr.Geometry(ogr.wkbPoint)
            geometry.AddPoint(item["xy"][0], item["xy"][1])
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _read(path, layer_name):
        dataset = ogr.Open(str(path))
        layer = dataset.GetLayer(0)
        rows = {}
        for feature in layer:
            rows[feature.GetField("name")] = {
                "ele": feature.GetField("ele"),
                "natural": feature.GetField("natural"),
            }
        dataset = None
        return rows

    def test_low_peaks_become_hills(self):
        from types import SimpleNamespace

        from qgis_xtopo.core import peak_hills

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_points(root / "peak.sqlite", "peak", [
                {"name": "A", "ele": "5", "natural": "peak",
                 "xy": (7.0, 46.0)},
                {"name": "B", "ele": "25", "natural": "peak",
                 "xy": (7.1, 46.0)},
                {"name": "C", "ele": "9.9 m", "natural": "peak",
                 "xy": (7.2, 46.0)},
                {"name": "D", "ele": "10", "natural": "peak",
                 "xy": (7.3, 46.0)},
            ])
            count = peak_hills.convert_low_peaks(
                SimpleNamespace(vector_dir=root)
            )
            self.assertEqual(count, 2)
            peaks = self._read(root / "peak.sqlite", "peak")
            hills = self._read(root / "hill.sqlite", "hill")
            self.assertEqual(sorted(peaks), ["B", "D"])
            self.assertEqual(sorted(hills), ["A", "C"])
            for row in hills.values():
                self.assertEqual(row["natural"], "hill")

    def test_existing_hill_layer_is_appended(self):
        from types import SimpleNamespace

        from qgis_xtopo.core import peak_hills

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_points(root / "peak.sqlite", "peak", [
                {"name": "A", "ele": "4", "natural": "peak",
                 "xy": (7.0, 46.0)},
            ])
            self._write_points(root / "hill.sqlite", "hill", [
                {"name": "H", "ele": "12", "natural": "hill",
                 "xy": (7.5, 46.0)},
            ])
            self.assertEqual(
                peak_hills.convert_low_peaks(
                    SimpleNamespace(vector_dir=root)
                ),
                1,
            )
            hills = self._read(root / "hill.sqlite", "hill")
            self.assertEqual(sorted(hills), ["A", "H"])
            self.assertEqual(hills["A"]["natural"], "hill")
            self.assertEqual(
                self._read(root / "peak.sqlite", "peak"), {},
            )

    def test_empty_hill_file_is_recreated(self):
        from types import SimpleNamespace

        from qgis_xtopo.core import peak_hills

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_points(root / "peak.sqlite", "peak", [
                {"name": "A", "ele": "3", "natural": "peak",
                 "xy": (7.0, 46.0)},
            ])
            (root / "hill.sqlite").touch()
            self.assertEqual(
                peak_hills.convert_low_peaks(
                    SimpleNamespace(vector_dir=root)
                ),
                1,
            )
            self.assertEqual(
                sorted(self._read(root / "hill.sqlite", "hill")), ["A"],
            )

    def test_missing_peak_layer_is_a_no_op(self):
        from types import SimpleNamespace

        from qgis_xtopo.core import peak_hills

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(
                peak_hills.convert_low_peaks(
                    SimpleNamespace(vector_dir=root)
                ),
                0,
            )
            self.assertFalse((root / "hill.sqlite").exists())


class PeakHillStageOrderTest(unittest.TestCase):
    """Превращение пиков в холмы идёт до значков и подписей."""

    def test_conversion_runs_after_layers_and_before_icons(self):
        import inspect

        from qgis_xtopo.core import pipeline

        source = inspect.getsource(pipeline.run_project)
        self.assertLess(
            source.index("pipeline.run("),
            source.index("peak_hills.convert_low_peaks"),
        )
        self.assertLess(
            source.index("peak_hills.convert_low_peaks"),
            source.index("poi_icons.build_poi_icons"),
        )


class CemeteryStageOrderTest(unittest.TestCase):
    """Площадь и точки кладбища готовы до расчёта вытеснения значков."""

    def test_area_fields_and_points_come_before_poi_icons(self):
        import inspect

        from qgis_xtopo.core import pipeline

        source = inspect.getsource(pipeline.run_project)
        area = source.index("area_field.ensure_area_fields")
        bridge = source.index("bridge_icons.build_bridge_icons")
        cemetery = source.index("cemetery_icons.build_cemetery_icons")
        station = source.index("station_icons.build_station_icons")
        poi = source.index("poi_icons.build_poi_icons")
        self.assertLess(area, bridge)
        self.assertLess(bridge, cemetery)
        self.assertLess(cemetery, station)
        self.assertLess(station, poi)


class WordRulesTest(unittest.TestCase):
    """Правила замены слов в названиях."""

    def test_replaces_whole_word_only(self):
        from qgis_xtopo.core.word_rules import apply_rules, build_rules

        rules = build_rules((("остров", "о."), ("лесничество", "леснич.")))
        text, _low, _folded = apply_rules("Островский лесничество", rules)
        self.assertEqual(text, "Островский леснич.")

    def test_skips_name_of_one_word(self):
        from qgis_xtopo.core.word_rules import apply_rules, build_rules

        rules = build_rules((("остров", "о."),), skip_whole=True)
        text, _low, _folded = apply_rules("Остров", rules)
        self.assertEqual(text, "Остров")
        rules = build_rules((("остров", "о."),))
        text, _low, _folded = apply_rules("Остров", rules)
        self.assertEqual(text, "о.")

    def test_keeps_other_words_untouched(self):
        from qgis_xtopo.core.word_rules import apply_rules, build_rules

        rules = build_rules((("река", "р."),))
        text, _low, _folded = apply_rules("Река Тихая", rules)
        self.assertEqual(text, "р. Тихая")

    def test_lowercase_stays_in_sync(self):
        from qgis_xtopo.core.word_rules import apply_rules, build_rules

        rules = build_rules((("река", "р."),))
        text, low, folded = apply_rules("Река Тихая", rules)
        self.assertEqual(low, text.lower())
        self.assertEqual(folded, text.casefold())


class ExpressionSpeedUpTest(unittest.TestCase):
    """Функции выражений вызываются без разбора сигнатуры.

    QGIS на каждый вызов разбирает сигнатуру функции (`inspect.signature`),
    это около 7 мкс.  Вызовов на кадр тысячи, поэтому подпись разбирается
    один раз — при регистрации.
    """

    @classmethod
    def setUpClass(cls):
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core.expressions import load_expressions, speed_up_functions

        load_expressions()
        speed_up_functions()

    def _function(self, name):
        from qgis.core import QgsExpression

        found = [
            function for function in QgsExpression.Functions()
            if str(function.name()) == name
        ]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_functions_use_the_fast_wrapper(self):
        self.assertEqual(
            type(self._function("format_place_name")).__name__,
            "FastExpressionFunction",
        )
        self.assertEqual(
            type(self._function("pick_name_part")).__name__,
            "FastExpressionFunction",
        )

    def test_second_call_changes_nothing(self):
        from qgis_xtopo.core.expressions import speed_up_functions

        self.assertEqual(speed_up_functions(), 0)

    def test_function_still_evaluates(self):
        from qgis.core import QgsExpression, QgsExpressionContext

        expression = QgsExpression("format_place_name('Нижний Новгород', 999, 'ru')")
        context = QgsExpressionContext()
        expression.prepare(context)
        self.assertEqual(expression.evaluate(context), "Ниж. Новгород")


class RenderFieldsStageOrderTest(unittest.TestCase):
    """Поля для шаблона считаются после упаковки слоёв.

    Длина и периметр должны считаться по итоговой геометрии (после
    `pack_all`), иначе значения разойдутся с `$length`/`$perimeter`
    в рендере.
    """

    def test_fields_come_after_packing(self):
        import inspect

        from qgis_xtopo.core import pipeline

        source = inspect.getsource(pipeline.run_project)
        packing = source.index("road_packing.pack_all")
        fields = source.index("render_fields.ensure_render_fields")
        empty = source.index('report("Удаление пустых слоёв")')
        self.assertLess(packing, fields)
        self.assertLess(fields, empty)


class PoiSuppressionTest(unittest.TestCase):
    """Вытеснение значков: расстояние и диапазоны масштаба."""

    @staticmethod
    def _point(lon, lat, rank, size=2.8, band=0):
        from qgis_xtopo.core.poi_icons import _Point

        return _Point(
            rank=rank,
            lon=lon,
            lat=lat,
            bands={band: 3},
            sizes={band: size},
        )

    def test_high_latitude_neighbour_is_not_lost(self):
        """Расстояние считается с cos(широты), как в выражении шаблона.

        На 70° с.ш. градус долготы короче почти втрое, и без cos
        служебный слой терял точки-подавители: значки накладывались.
        """
        from qgis_xtopo.core.poi_icons import _prune_band

        scale = 178571.0
        top = self._point(10.0, 70.0, rank=3)
        bottom = self._point(10.008, 70.0, rank=9)
        kept = _prune_band([top, bottom], 0, scale, 70.0)
        # Расстояние между точками около 300 м: подавитель должен уцелеть.
        self.assertIn(top, kept)
        self.assertNotIn(bottom, kept)

    def test_far_neighbour_is_still_dropped(self):
        from qgis_xtopo.core.poi_icons import _prune_band

        top = self._point(10.0, 70.0, rank=3)
        far = self._point(10.2, 70.0, rank=9)
        self.assertEqual(_prune_band([top, far], 0, 178571.0, 70.0), [])

    def test_early_stop_keeps_coarse_level_threshold(self):
        """Кандидат высокого LOD не прекращает поиск порога уровня 2.

        Ближний подавитель уровня 5 (800 м) не должен останавливать
        обход: порог уровня 2 ищется по своим кандидатам, и более
        далёкий (2,5 км) обязан попасть в результат.
        """
        from qgis_xtopo.core.poi_icons import _nearest_thresholds

        cell_lat = 1000.0 / 111320.0
        cell_lon = cell_lat
        grid = {}

        def add(meters, lod):
            lon = meters / 111320.0
            grid.setdefault((int(lon // cell_lon), 0), []).append(
                (lon, 0.0, 111320.0, lod)
            )

        add(800.0, 5)
        add(2500.0, 2)
        thresholds = _nearest_thresholds(
            grid, 0.0, 0.0, 3000.0, cell_lon, cell_lat,
        )
        self.assertAlmostEqual(thresholds[2], 2500.0, places=6)
        self.assertAlmostEqual(thresholds[5], 800.0, places=6)


class PoiRuleScaleTest(unittest.TestCase):
    """Диапазон масштаба проверяется до вычисления фильтра."""

    class _Expression:
        def __init__(self, text):
            self.text = text

        def evaluate(self, context):
            context.calls.append(self.text)
            return context.values.get(self.text, False)

        def hasEvalError(self):
            return False

    class _Context:
        def __init__(self, values, calls):
            self.values = values
            self.calls = calls

        def setFeature(self, feature):
            pass

    def _evaluator(self, values):
        from qgis_xtopo.core import poi_icons

        evaluator = poi_icons._RuleEvaluator.__new__(poi_icons._RuleEvaluator)
        calls = []
        evaluator._expression_class = self._Expression
        evaluator._expressions = {}
        evaluator._contexts = {
            level: self._Context(values, calls)
            for level in poi_icons.LOD_LEVELS
        }
        evaluator.calls = calls
        return evaluator

    @staticmethod
    def _tree():
        """Группа: ветка вне масштаба, обычное правило и ELSE."""
        from qgis_xtopo.core.poi_icons import PoiRule

        return PoiRule(children=[
            PoiRule(filter="far", minimum=0.0, maximum=1000.0),
            PoiRule(filter="near", minimum=0.0, maximum=0.0, size=3.0),
            PoiRule(filter="ELSE", minimum=0.0, maximum=0.0, size=5.0),
        ])

    @staticmethod
    def _old_descend(evaluator, rule, feature, level, scale):
        """Прежний порядок: фильтр считается раньше проверки масштаба."""
        if rule.children:
            matched = False
            best = 0.0
            for child in rule.children:
                if child.filter.strip().upper() == "ELSE":
                    allowed = not matched
                else:
                    allowed = evaluator._matches(child, feature, level)
                    if allowed:
                        matched = True
                if allowed:
                    size = PoiRuleScaleTest._old_descend(
                        evaluator, child, feature, level, scale
                    )
                    if size > best:
                        best = size
            return best
        if rule.size <= 0:
            return 0.0
        if rule.minimum and scale < rule.minimum:
            return 0.0
        if rule.maximum and scale > rule.maximum:
            return 0.0
        return rule.size

    def test_filter_out_of_scale_is_not_evaluated(self):
        evaluator = self._evaluator({"near": True})
        size = evaluator.icon_size(self._tree(), None, 3, 5000.0)
        self.assertEqual(size, 3.0)
        self.assertNotIn("far", evaluator.calls)
        self.assertIn("near", evaluator.calls)

    def test_out_of_scale_branch_does_not_block_else(self):
        evaluator = self._evaluator({})
        size = evaluator.icon_size(self._tree(), None, 3, 5000.0)
        self.assertEqual(size, 5.0)

    def test_result_is_the_same_when_all_branches_are_in_scale(self):
        """В пределах масштаба результат не изменился."""
        from qgis_xtopo.core.poi_icons import PoiRule

        tree = PoiRule(children=[
            PoiRule(filter="first", minimum=0.0, maximum=0.0, size=2.0),
            PoiRule(filter="second", minimum=0.0, maximum=0.0, size=4.0),
            PoiRule(filter="ELSE", minimum=0.0, maximum=0.0, size=6.0),
        ])
        for values in ({"first": True}, {"second": True}, {}):
            evaluator = self._evaluator(values)
            new = evaluator.icon_size(tree, None, 3, 5000.0)
            old = self._old_descend(evaluator, tree, None, 3, 5000.0)
            self.assertEqual(new, old)


class MemoryLimiterTest(unittest.TestCase):
    """Ожидание бюджета памяти прерываемо."""

    def test_wait_is_cancelled(self):
        from qgis_xtopo.core.memory import MemoryLimiter

        limiter = MemoryLimiter(100)
        limiter.acquire(80)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            limiter.acquire(50, cancel=cancel)

    def test_wait_times_out(self):
        from qgis_xtopo.core.memory import MemoryLimiter

        limiter = MemoryLimiter(100)
        limiter.acquire(80)
        with self.assertRaises(TimeoutError):
            limiter.acquire(50, timeout=0.05)

    def test_reservation_passes_cancellation(self):
        from qgis_xtopo.core.memory import MemoryLimiter

        limiter = MemoryLimiter(100)
        limiter.acquire(80)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            with limiter.reservation(50, cancel=cancel):
                pass
        # Место не занималось: acquire не дошёл до броска.
        self.assertEqual(limiter.used, 80)


class FieldSubsetTest(unittest.TestCase):
    """Тяжёлые слои пишутся без сотен неиспользуемых тегов OSM."""

    def test_select_keeps_labels_and_style_fields(self):
        available = [
            "ogc_fid", "@id", "name", "name:en", "name:zh", "alt_name",
            "ref", "addr:street", "building", "amenity", "height",
        ]
        selected = field_subset.select("building", available)
        for field in ("@id", "name", "name:en", "name:zh", "alt_name", "ref",
                      "building", "amenity"):
            self.assertIn(field, selected)
        for field in ("ogc_fid", "addr:street", "height"):
            self.assertNotIn(field, selected)

    def test_highway_preset_keeps_integrity_dependencies(self):
        available = [
            "highway", "service", "surface", "smoothness", "tracktype",
            "ice_road", "winter_road", "embankment", "layer",
            "highway_integrity", "name", "name:ru", "ref", "maxspeed",
            "oneway", "junction", "access", "living_street",
        ]
        selected = field_subset.select("highway_main", available)
        for field in ("surface", "smoothness", "tracktype", "highway",
                      "highway_integrity", "oneway", "junction",
                      "name:ru", "ref", "access", "living_street"):
            self.assertIn(field, selected)
        self.assertNotIn("maxspeed", selected)

    def test_industrial_preset_keeps_only_style_and_names(self):
        selected = field_subset.select(
            "industrial",
            ["landuse", "name", "name:en", "alt_name", "ref", "@id",
             "@type", "addr:city", "phone", "website", "building"],
        )
        for field in ("landuse", "name", "name:en", "alt_name", "ref",
                      "@id"):
            self.assertIn(field, selected)
        for field in ("addr:city", "phone", "website", "building"):
            self.assertNotIn(field, selected)

    def test_water_preset_keeps_riverbank_tag(self):
        # По waterway=riverbank шаг riverbank_names отличает устаревший
        # речной полигон от обычного natural=water.
        selected = field_subset.select(
            "water",
            ["natural", "water", "waterway", "intermittent", "name:ru"],
        )
        self.assertIn("waterway", selected)
        self.assertIn("water", selected)

    def test_select_keeps_settlement_priority_fields(self):
        selected = field_subset.select(
            "places_main",
            ["place", "population", "hide", "name:ru", "addr:city"],
        )
        self.assertEqual(
            set(selected), {"place", "population", "hide", "name:ru"})
        selected = field_subset.select(
            "track",
            ["highway", "highway_integrity", "surface", "smoothness",
             "tracktype", "name", "maxspeed", "access"],
        )
        for field in ("highway_integrity", "surface", "smoothness",
                      "tracktype", "name", "access"):
            self.assertIn(field, selected)
        self.assertNotIn("maxspeed", selected)

    def test_template_selection_drops_unused_fields(self):
        selected = field_subset.select_for_path(
            "/tmp/vector/industrial.sqlite",
            ["landuse", "name", "name:en", "ref", "@id", "@type",
             "addr:city", "phone", "website"],
        )
        self.assertIn("name", selected)
        self.assertIn("@id", selected)
        for field in ("addr:city", "phone", "website"):
            self.assertNotIn(field, selected)
        self.assertIsNone(field_subset.select_for_path(
            "/tmp/vector/not_in_template.sqlite", ["name", "phone"]
        ))

    def test_template_selection_keeps_common_style_fields(self):
        selected = field_subset.select_for_path(
            "/tmp/vector/barrier.sqlite",
            ["name", "barrier", "layer", "addr:city", "phone", "access"],
            include_common=True,
        )
        self.assertIn("barrier", selected)
        self.assertIn("layer", selected)
        self.assertIn("access", selected)
        self.assertNotIn("addr:city", selected)
        self.assertNotIn("phone", selected)

    def test_template_references_include_dd_and_subset_string(self):
        """Поля из data-defined выражений и subsetString не вырезаются."""
        import zipfile
        from unittest import mock

        block = (
            '<maplayer type="vector">'
            '<datasource>./vector/demo.sqlite|layerid=0</datasource>'
            '<Option name="expression" value="&quot;population&quot; * 2"/>'
            '<subsetString>hide = 1</subsetString>'
            '</maplayer>'
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "template.qgz"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("template.qgs", f"<qgis>{block}</qgis>")
            field_subset._TEMPLATE_REFERENCES = None
            try:
                with mock.patch.object(
                    field_subset, "template_path", return_value=str(path)
                ):
                    references = field_subset._read_template_references()
            finally:
                field_subset._TEMPLATE_REFERENCES = None
        self.assertIn("population", references["demo"])
        self.assertIn("hide", references["demo"])

    def test_template_references_are_parsed_once_from_threads(self):
        """Одновременный первый разбор шаблона не повторяется в потоках.

        ``lru_cache`` допускает несколько вычислений при промахе: восемь
        слоёв по очереди разбирали один и тот же проект и держали GIL.
        """
        import time
        from unittest import mock

        calls = []
        results = []
        barrier = threading.Barrier(8)

        def slow_read():
            calls.append(threading.get_ident())
            time.sleep(0.05)
            return {"layer": {"field"}}

        def worker():
            barrier.wait(timeout=5)
            results.append(field_subset.template_references())

        field_subset._TEMPLATE_REFERENCES = None
        try:
            with mock.patch.object(
                field_subset, "_read_template_references",
                side_effect=slow_read,
            ):
                threads = [threading.Thread(target=worker) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)
        finally:
            field_subset._TEMPLATE_REFERENCES = None
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 8)
        for result in results:
            self.assertEqual(result, {"layer": {"field"}})

    def test_save_vector_prunes_industrial_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "industrial.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "landuse": "industrial",
                        "name": "ТЭЦ",
                        "addr:city": "Farg'ona",
                        "phone": "123",
                        "ref": "1",
                        "@id": "way/1",
                    },
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[0, 0], [0, 1], [1, 1],
                                         [1, 0], [0, 0]]],
                    },
                }],
            }), encoding="utf-8")
            destination = (
                Path(directory) / "vector" / "industrial.sqlite"
            )
            save_vector(
                source, destination, "industrial", fields="industrial"
            )
            dataset = ogr.Open(str(destination))
            layer = dataset.GetLayer(0)
            definition = layer.GetLayerDefn()
            names = {
                definition.GetFieldDefn(index).GetName()
                for index in range(definition.GetFieldCount())
            }
            self.assertIn("landuse", names)
            self.assertIn("name", names)
            self.assertIn("ref", names)
            self.assertNotIn("addr:city", names)
            self.assertNotIn("phone", names)

    def test_recipes_request_subsets(self):
        steps = dict(recipe_for("building").steps)
        self.assertEqual(steps["save"]["fields"], "building")
        self.assertIn(
            "lifecycle",
            [operation for operation, _params in recipe_for("building").steps],
        )
        steps = dict(recipe_for("highway_main").steps)
        self.assertEqual(steps["split_layer"]["fields"], "highway_main")
        steps = dict(recipe_for("industrial").steps)
        self.assertEqual(steps["save"]["fields"], "industrial")
        for name in ("places_main", "path", "track"):
            steps = dict(recipe_for(name).steps)
            self.assertEqual(steps["save"]["fields"], name, name)
        steps = dict(recipe_for("water").steps)
        self.assertEqual(steps["save"]["fields"], "water")
        steps = dict(recipe_for("place_locality_node").steps)
        self.assertEqual(
            steps["save"]["fields"], "place_locality_point")
        steps = dict(recipe_for("peak").steps)
        self.assertEqual(steps["save"]["fields"], "peak")

    def test_save_vector_writes_only_selected_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "building.geojson"
            source.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {
                        "@id": "way/333333", "name": "x",
                        "addr:street": "y", "building": "yes", "height": 3,
                    },
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[7, 46], [7.1, 46],
                                         [7.1, 46.1], [7, 46]]],
                    },
                }],
            }), encoding="utf-8")
            destination = Path(directory) / "building.sqlite"
            save_vector(
                source, destination, "building", fields="building")
            dataset = ogr.Open(str(destination))
            try:
                layer = dataset.GetLayer(0)
                names = {
                    layer.GetLayerDefn().GetFieldDefn(index).GetName()
                    for index in range(layer.GetLayerDefn().GetFieldCount())
                }
                self.assertEqual(names, {"@id", "name", "building"})
            finally:
                dataset = None


class RouteHikingTest(unittest.TestCase):
    def test_not_prepared(self):
        """route_hiking не готовится: ни запроса, ни рецепта, ни в умолчаниях."""
        self.assertNotIn("route_hiking", query_names())
        self.assertNotIn("route_hiking", RECIPES)
        self.assertNotIn("route_hiking", default_queries())


class MudQueryTest(unittest.TestCase):
    def test_mud_is_prepared_and_fixed(self):
        self.assertIn("mud", query_names())
        self.assertIn("mud", default_queries())
        self.assertIn('natural"="mud', read_query("mud"))
        self.assertEqual(
            [operation for operation, _params in recipe_for("mud").steps],
            ["fix", "save"],
        )


class HighwayIntegrityTest(unittest.TestCase):
    """Интегритет дорог считается при подготовке, а не на каждом кадре."""

    def test_materialized_formula_matches_legacy(self):
        cases = [
            (("track", "", "", ""), 33),
            (("path", None, None, None), 33),
            (("motorway", "", "", ""), 33),
            (("footway", None, None, None), 33),
            (("track", "", "", "grade2"), 1),
            (("track", "", "", "grade5"), 5),
            (("track", "gravel", "", ""), 4),
            (("track", "", "bad", ""), 3),
            (("track", "", "excellent", ""), 2),
            (("track", "", "very_horrible", ""), 6),
            (("residential", "paved", "good", ""), 0),
            (("residential", "chipseal", "", ""), 1),
            (("residential", "cobblestone", "", ""), 2),
            (("residential", "dirt", "", ""), 3),
            (("residential", "grass", "", ""), 4),
            (("residential", "laterite", "", ""), 3),
            (("residential", "clay", "", ""), 3),
            (("residential", "grass;ground", "", ""), 4),
            (("residential", "gravel;ground", "", ""), 4),
            (("residential", "asphalt;mud", "", ""), 6),
            (("residential", "soil", "", ""), 3),
            (("residential", "dirt/sand", "", ""), 3),
            (("residential", "bare_rock", "", ""), 4),
            (("residential", "woodchips", "", ""), 1),
            (("residential", "tarmac", "very_bad", ""), 4),
            (("residential", "sand", "excellent", ""), 3),
            (("residential", "asphalt", "very_bad", ""), 4),
            (("residential", "", "horrible", ""), 3),
            (("primary", "", "impassable", ""), 4),
            (("primary", "asphalt", "impassable", ""), 8),
            (("path", "gravel", "", "", "", ""), 4),
            (("path", "gravel", "", "", "designated", None), 0),
            (("path", "gravel", "", "", None, "designated"), 0),
            ((None, None, None, None), 0),
        ]
        for arguments, expected in cases:
            self.assertEqual(
                highway_integrity.calculate(*arguments), expected, arguments)

    def test_surface_aliases_match_their_target(self):
        """Переименования rendering_types.xml дают баллы целевого surface."""
        for alias, target in [
            ("soil", "ground"), ("grit", "gravel"), ("hard", "compacted"),
            ("bare_rock", "stone"), ("granite", "stone"),
            ("rocks", "stone"), ("rock", "stone"),
            ("woodchips", "wood"), ("boardwalk", "wood"),
            ("metal_grid", "metal"), ("dirt/sand", "dirt"),
            ("moss", "grass"), ("grass;earth", "grass;ground"),
            ("laterite", "ground"), ("clay", "ground"),
            ("cement", "concrete"), ("brick", "cobblestone"),
            ("cobblestone:flattened", "sett"),
            ("unhewn_cobblestone", "cobblestone"),
            ("paving_stones:20", "paving_stones"),
            ("stepping_stones", "paving_stones"),
            ("brick_weave", "paving_stones"), ("shells", "paved"),
        ]:
            self.assertEqual(
                highway_integrity.calculate("unclassified", alias, "", ""),
                highway_integrity.calculate("unclassified", target, "", ""),
                alias)

    def test_mixed_surface_scores_roughest_part(self):
        for mixed, target in [
            ("grass;ground", "grass"), ("ground;grass", "grass"),
            ("gravel;ground", "gravel"), ("asphalt;mud", "mud"),
        ]:
            self.assertEqual(
                highway_integrity.calculate("unclassified", mixed, "", ""),
                highway_integrity.calculate("unclassified", target, "", ""),
                mixed)

    def _roads(self, directory, name, rows):
        connection = sqlite3.connect(str(Path(directory) / f"{name}.sqlite"))
        connection.execute(
            'CREATE TABLE "roads" (ogc_fid INTEGER PRIMARY KEY, '
            "highway TEXT, surface TEXT, smoothness TEXT, tracktype TEXT)")
        connection.executemany(
            'INSERT INTO "roads" (ogc_fid, highway, surface, smoothness, '
            "tracktype) VALUES (?, ?, ?, ?, ?)", rows)
        connection.commit()
        connection.close()

    def _values(self, directory, name):
        connection = sqlite3.connect(str(Path(directory) / f"{name}.sqlite"))
        values = dict(connection.execute(
            'SELECT "ogc_fid", "highway_integrity" FROM "roads"'))
        connection.close()
        return values

    def test_store_adds_field_and_keeps_it_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            self._roads(directory, "track", [
                (1, "track", "", "", ""),
                (2, "track", "gravel", "", ""),
                (3, "residential", "paved", "good", ""),
            ])
            self.assertEqual(highway_integrity.store(directory, "track")[0], 3)
            self.assertEqual(
                self._values(directory, "track"), {1: 33, 2: 4, 3: 0})
            # Повторный запуск не ошибка и не меняет значения.
            self.assertEqual(highway_integrity.store(directory, "track")[0], 0)
            self.assertEqual(
                self._values(directory, "track"), {1: 33, 2: 4, 3: 0})

    def test_store_reads_bicycle_and_foot(self):
        with tempfile.TemporaryDirectory() as directory:
            connection = sqlite3.connect(str(Path(directory) / "path.sqlite"))
            connection.execute(
                'CREATE TABLE "roads" (ogc_fid INTEGER PRIMARY KEY, '
                "highway TEXT, surface TEXT, smoothness TEXT, "
                "tracktype TEXT, bicycle TEXT, foot TEXT)")
            connection.executemany(
                'INSERT INTO "roads" (ogc_fid, highway, surface, smoothness, '
                "tracktype, bicycle, foot) VALUES (?, ?, ?, ?, ?, ?, ?)", [
                    (1, "path", "gravel", "", "", "", ""),
                    (2, "path", "gravel", "", "", "designated", ""),
                    (3, "path", "gravel", "", "", "", "designated"),
                ])
            connection.commit()
            connection.close()
            self.assertEqual(highway_integrity.store(directory, "path")[0], 3)
            self.assertEqual(
                self._values(directory, "path"), {1: 4, 2: 0, 3: 0})

    def test_highway_main_covers_layer_split_files(self):
        with tempfile.TemporaryDirectory() as directory:
            for suffix in ("", "_layer_1", "_layer_-1"):
                self._roads(directory, f"highway_main{suffix}", [
                    (1, "primary", "", "", ""),
                ])
            self.assertEqual(
                highway_integrity.store(directory, "highway_main")[0], 3)

    def test_highway_main_bridge_covers_dissolved_file(self):
        """Стиль мостов читает интеграцию из растворённого файла."""
        with tempfile.TemporaryDirectory() as directory:
            self._roads(
                directory, "highway_main_bridge_dissolved",
                [(1, "primary", "paved", "", "")],
            )
            self.assertEqual(
                highway_integrity.store(directory, "highway_main_bridge")[0],
                1)

    def test_recipes_store_field_after_saving(self):
        for name in highway_integrity.INTEGRITY_LAYERS:
            operations = [
                operation for operation, _parameters in recipe_for(name).steps
            ]
            self.assertIn("highway_integrity", operations, name)
            position = operations.index("highway_integrity")
            self.assertTrue(
                "save" in operations[:position]
                or "split_layer" in operations[:position],
                f"{name}: поле пишется до сохранения слоя")


class OnewayTest(unittest.TestCase):
    """Подготовка оставляет yes/-1, явный no очищается."""

    def test_normalize_osm_values(self):
        cases = [
            ("yes", None, "yes"),
            ("1", None, "yes"),
            ("true", None, "yes"),
            ("YES", None, "yes"),
            ("-1", None, "-1"),
            ("no", None, ""),
            ("", None, ""),
            (None, None, ""),
            ("reversible", None, ""),
            ("", "roundabout", "yes"),
            (None, "circular", "yes"),
            ("no", "roundabout", ""),
            ("reversible", "roundabout", ""),
        ]
        for value, junction, expected in cases:
            self.assertEqual(
                oneway.normalize(value, junction), expected,
                (value, junction),
            )

    def test_arrow_scales_follow_road_rank(self):
        self.assertEqual(oneway.arrow_scale("motorway"), 50000)
        self.assertEqual(oneway.arrow_scale("primary"), 40000)
        self.assertEqual(oneway.arrow_scale("tertiary"), 25000)
        self.assertEqual(oneway.arrow_scale("residential"), 16000)
        self.assertEqual(oneway.arrow_scale("service"), 12000)
        self.assertEqual(oneway.arrow_scale("pedestrian"), 0)

    def _roads(self, directory, name, rows):
        connection = sqlite3.connect(str(Path(directory) / f"{name}.sqlite"))
        connection.execute(
            'CREATE TABLE "roads" (ogc_fid INTEGER PRIMARY KEY, '
            "highway TEXT, oneway TEXT, junction TEXT)")
        connection.executemany(
            'INSERT INTO "roads" (ogc_fid, highway, oneway, junction) '
            "VALUES (?, ?, ?, ?)", rows)
        connection.commit()
        connection.close()

    def _values(self, directory, name):
        connection = sqlite3.connect(str(Path(directory) / f"{name}.sqlite"))
        values = dict(connection.execute(
            'SELECT "ogc_fid", "oneway" FROM "roads"'))
        connection.close()
        return values

    def test_store_normalizes_values(self):
        with tempfile.TemporaryDirectory() as directory:
            self._roads(directory, "highway_main", [
                (1, "primary", "yes", ""),
                (2, "primary", "-1", ""),
                (3, "service", None, "roundabout"),
                (4, "residential", "no", ""),
                (5, "service", "reversible", ""),
            ])
            self.assertEqual(oneway.store(directory, "highway_main")[0], 5)
            self.assertEqual(self._values(directory, "highway_main"), {
                1: "yes",
                2: "-1",
                3: "yes",
                4: "",
                5: "",
            })
            # Повторный запуск ничего не меняет.
            self.assertEqual(oneway.store(directory, "highway_main")[0], 5)
            self.assertEqual(self._values(directory, "highway_main"), {
                1: "yes",
                2: "-1",
                3: "yes",
                4: "",
                5: "",
            })

    def test_highway_main_covers_layer_split_files(self):
        with tempfile.TemporaryDirectory() as directory:
            for suffix in ("", "_layer_1", "_layer_-1"):
                self._roads(directory, f"highway_main{suffix}", [
                    (1, "primary", "yes", ""),
                ])
            self.assertEqual(
                oneway.store(directory, "highway_main")[0], 3)

    def test_recipes_store_oneway_after_saving(self):
        for name in oneway.ONEWAY_LAYERS:
            operations = [
                operation for operation, _parameters in recipe_for(name).steps
            ]
            self.assertIn("oneway", operations, name)
            position = operations.index("oneway")
            self.assertTrue(
                "save" in operations[:position]
                or "split_layer" in operations[:position],
                f"{name}: oneway пишется до сохранения слоя",
            )


class RoadPackingTest(unittest.TestCase):
    """Упаковка дорог сохраняет направление и поля."""

    FIELDS = (
        ("highway", ogr.OFTString),
        ("railway", ogr.OFTString),
        ("usage", ogr.OFTString),
        ("highway_integrity", ogr.OFTInteger),
        ("name", ogr.OFTString),
        ("name:de", ogr.OFTString),
        ("ref", ogr.OFTString),
        ("service", ogr.OFTString),
        ("embankment", ogr.OFTString),
        ("winter_road", ogr.OFTString),
        ("ice_road", ogr.OFTString),
        ("layer", ogr.OFTString),
        ("oneway", ogr.OFTString),
        ("surface", ogr.OFTString),
        ("access", ogr.OFTString),
        ("living_street", ogr.OFTString),
    )

    def _source(self, directory, rows, name="highway_main"):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(
            name, srs, ogr.wkbLineString
        )
        for name, field_type in self.FIELDS:
            layer.CreateField(ogr.FieldDefn(name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for name, _field_type in self.FIELDS:
                value = row.get(name, "")
                if value is not None:
                    feature.SetField(name, value)
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in row["coords"]:
                line.AddPoint_2D(x, y)
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
        dataset = None
        return path

    @staticmethod
    def _features(directory, name="highway_main"):
        dataset = ogr.Open(str(Path(directory) / f"{name}.sqlite"))
        layer = dataset.GetLayer(0)
        return dataset, layer, list(layer)

    @staticmethod
    def _points(geometry):
        return [
            (geometry.GetX(index), geometry.GetY(index))
            for index in range(geometry.GetPointCount())
        ]

    def test_named_two_way_segments_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "",
                    "coords": [(0, 0), (1, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "",
                    "coords": [(1, 0), (2, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "",
                    "coords": [(10, 0), (11, 0)],
                },
            ])
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 2
            )
            dataset, layer, features = self._features(directory)
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiLineString)
            merged = [
                feature for feature in features
                if feature.GetGeometryRef().GetGeometryRef(0).GetPointCount() == 3
            ]
            self.assertEqual(len(merged), 1)
            points = self._points(
                merged[0].GetGeometryRef().GetGeometryRef(0)
            )
            self.assertEqual(points, [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)])
            self.assertEqual(merged[0].GetField("name"), "Main")
            self.assertEqual(merged[0].GetField("surface"), "")
            dataset = None

    def test_named_oneway_keeps_line_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Forward", "oneway": "yes",
                    "coords": [(0, 0), (1, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Forward", "oneway": "yes",
                    "coords": [(1, 0), (2, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Backtrack", "oneway": "yes",
                    "coords": [(0, 1), (1, 1)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Backtrack", "oneway": "yes",
                    "coords": [(1, 1), (0, 1)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Reverse", "oneway": "-1",
                    "coords": [(0, 2), (1, 2)],
                },
            ])
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 4
            )
            dataset, _layer, features = self._features(directory)
            forward = [
                feature for feature in features
                if feature.GetField("name") == "Forward"
            ]
            self.assertEqual(len(forward), 1)
            points = self._points(
                forward[0].GetGeometryRef().GetGeometryRef(0)
            )
            self.assertEqual(points, [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)])
            backtrack = [
                feature for feature in features
                if feature.GetField("name") == "Backtrack"
            ]
            self.assertEqual(len(backtrack), 2)
            reverse = [
                feature for feature in features
                if feature.GetField("name") == "Reverse"
            ]
            self.assertEqual(len(reverse), 1)
            self.assertEqual(
                self._points(reverse[0].GetGeometryRef().GetGeometryRef(0)),
                [(0.0, 2.0), (1.0, 2.0)],
            )
            dataset = None

    def test_unnamed_packing_groups_by_oneway_and_keeps_parts(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "service", "highway_integrity": 10,
                    "oneway": "", "coords": [(0, 0), (0.01, 0)],
                },
                {
                    "highway": "service", "highway_integrity": 10,
                    "oneway": "", "coords": [(0.01, 0.01), (0.02, 0.01)],
                },
                {
                    "highway": "service", "highway_integrity": 10,
                    "oneway": "yes", "coords": [(0, 0.02), (0.01, 0.02)],
                },
                {
                    "highway": "service", "highway_integrity": 10,
                    "oneway": "yes", "coords": [(0.02, 0.02), (0.01, 0.02)],
                },
                {
                    "highway": "service", "highway_integrity": 10,
                    "oneway": "-1", "coords": [(0.01, 0.03), (0.02, 0.03)],
                },
            ])
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 3
            )
            dataset, _layer, features = self._features(directory)
            two_way = [
                feature for feature in features
                if feature.GetField("oneway") == ""
            ]
            self.assertEqual(len(two_way), 1)
            geometry = two_way[0].GetGeometryRef()
            self.assertEqual(geometry.GetGeometryCount(), 2)
            first = self._points(geometry.GetGeometryRef(0))
            self.assertEqual(first, [(0.0, 0.0), (0.01, 0.0)])
            yes = [
                feature for feature in features
                if feature.GetField("oneway") == "yes"
            ]
            reverse = [
                feature for feature in features
                if feature.GetField("oneway") == "-1"
            ]
            self.assertEqual(len(yes), 1)
            self.assertEqual(len(reverse), 1)
            yes_geometry = yes[0].GetGeometryRef()
            self.assertEqual(yes_geometry.GetGeometryCount(), 2)
            self.assertEqual(
                self._points(yes_geometry.GetGeometryRef(0)),
                [(0.0, 0.02), (0.01, 0.02)],
            )
            self.assertEqual(
                self._points(yes_geometry.GetGeometryRef(1)),
                [(0.02, 0.02), (0.01, 0.02)],
            )
            self.assertEqual(
                self._points(reverse[0].GetGeometryRef().GetGeometryRef(0)),
                [(0.01, 0.03), (0.02, 0.03)],
            )
            dataset = None

    def test_name_variant_without_name_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "", "name:de": "Nur Deutsch", "oneway": "",
                    "coords": [(0, 0), (1, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "", "name:de": "", "oneway": "",
                    "coords": [(0, 0.01), (1, 0.01)],
                },
            ])
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 2
            )
            dataset, _layer, features = self._features(directory)
            named = [
                feature for feature in features
                if feature.GetField("name:de") == "Nur Deutsch"
            ]
            self.assertEqual(len(named), 1)
            self.assertEqual(named[0].GetField("name"), "")
            unnamed = [
                feature for feature in features
                if not feature.GetField("name:de")
            ]
            self.assertEqual(len(unnamed), 1)
            dataset = None

    def test_path_and_track_ignore_integrity_and_oneway(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "path", "highway_integrity": 10,
                    "name": "Trail", "oneway": "yes",
                    "coords": [(0, 0), (1, 0)],
                },
                {
                    "highway": "path", "highway_integrity": 20,
                    "name": "Trail", "oneway": "-1",
                    "coords": [(1, 0), (2, 0)],
                },
            ], name="path")
            self.assertEqual(road_packing.pack(directory, "path"), 1)
            dataset, _layer, features = self._features(directory, "path")
            self.assertEqual(len(features), 1)
            self.assertEqual(
                self._points(features[0].GetGeometryRef().GetGeometryRef(0)),
                [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)],
            )
            dataset = None

            # У трека интегритет входит в ключ упаковки: в стиле трека
            # 67 фильтров по highway_integrity, и без него группа получала
            # символ одного случайного представителя.
            self._source(directory, [
                {
                    "highway": "track", "highway_integrity": 10,
                    "name": "", "oneway": "yes",
                    "coords": [(0, 1), (1, 1)],
                },
                {
                    "highway": "track", "highway_integrity": 20,
                    "name": "", "oneway": "-1",
                    "coords": [(0, 1.01), (1, 1.01)],
                },
            ], name="track")
            self.assertEqual(road_packing.pack(directory, "track"), 2)
            dataset, _layer, features = self._features(directory, "track")
            self.assertEqual(len(features), 2)
            dataset = None

    def test_road_keys_include_winter_ice_and_access_flags(self):
        for name in ("highway_main", "path", "track"):
            for field in ("embankment", "winter_road", "ice_road", "access"):
                self.assertIn(field, road_packing.KEY_FIELDS[name], name)
        self.assertIn(
            "living_street", road_packing.KEY_FIELDS["highway_main"]
        )
        with tempfile.TemporaryDirectory() as directory:
            rows = []
            for value in ({}, {"winter_road": "yes"}, {"ice_road": "yes"}):
                row = {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "", "oneway": "",
                    "coords": [(0, len(rows) * 0.01), (1, len(rows) * 0.01)],
                }
                row.update(value)
                rows.append(row)
            self._source(directory, rows)
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 3
            )

    def test_different_access_is_not_packed_together(self):
        """Сегменты с разным access остаются раздельными.

        Стиль рисует запрет доступа по полю access: слитая группа
        получила бы тег одного случайного сегмента.
        """
        with tempfile.TemporaryDirectory() as directory:
            rows = []
            for access in ("private", "no", "yes", ""):
                rows.append({
                    "highway": "residential", "highway_integrity": 10,
                    "name": "", "oneway": "", "access": access,
                    "coords": [
                        (0, len(rows) * 0.01),
                        (1, len(rows) * 0.01),
                    ],
                })
            self._source(directory, rows)
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 4
            )

    def test_living_street_is_not_packed_with_residential(self):
        """Сегменты с разным living_street остаются раздельными.

        Стиль исключает residential + living_street=yes из обзора, а
        упаковка иначе взяла бы тег одного случайного сегмента.
        """
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "",
                    "living_street": "yes",
                    "coords": [(0, 0), (1, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "",
                    "living_street": "",
                    "coords": [(1, 0), (2, 0)],
                },
            ])
            self.assertEqual(
                road_packing.pack(directory, "highway_main"), 2
            )
            dataset, _layer, features = self._features(directory)
            self.assertEqual(
                sorted(feature.GetField("living_street")
                       for feature in features),
                ["", "yes"],
            )
            dataset = None

    def test_bridge_dissolve_keeps_living_street(self):
        """Мост с разным living_street не растворяется в один объект."""
        recipe = recipe_for("highway_main_bridge")
        dissolve_steps = [
            parameters for operation, parameters in recipe.steps
            if operation == "dissolve"
        ]
        self.assertTrue(dissolve_steps)
        self.assertIn("living_street", dissolve_steps[0]["field"])

    def test_railway_key_ignores_names_and_packs_by_type(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "railway": "rail", "service": "", "usage": "main",
                    "name": "First", "coords": [(0, 0), (1, 0)],
                },
                {
                    "railway": "rail", "service": "", "usage": "main",
                    "name": "Second", "coords": [(0, 0.01), (1, 0.01)],
                },
                {
                    "railway": "rail", "service": "", "usage": "industrial",
                    "name": "Freight", "coords": [(0, 0.02), (1, 0.02)],
                },
            ], name="railway_all")
            self.assertEqual(road_packing.pack(directory, "railway_all"), 2)
            dataset, _layer, features = self._features(
                directory, "railway_all"
            )
            self.assertEqual(len(features), 2)
            main = next(
                feature for feature in features
                if feature.GetField("usage") == "main"
            )
            self.assertEqual(main.GetGeometryRef().GetGeometryCount(), 2)
            self.assertEqual(main.GetField("name"), "First")
            dataset = None

    def test_pack_is_idempotent_and_keeps_index(self):
        with tempfile.TemporaryDirectory() as directory:
            self._source(directory, [
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "yes",
                    "coords": [(0, 0), (1, 0)],
                },
                {
                    "highway": "residential", "highway_integrity": 10,
                    "name": "Main", "oneway": "yes",
                    "coords": [(1, 0), (2, 0)],
                },
            ])
            first = road_packing.pack(directory, "highway_main")
            second = road_packing.pack(directory, "highway_main")
            self.assertEqual(first, second)
            connection = sqlite3.connect(
                str(Path(directory) / "highway_main.sqlite")
            )
            indexes = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'idx_%'"
            ).fetchall()
            connection.close()
            self.assertTrue(indexes)

    def test_recipes_pack_roads_after_preparation(self):
        for name in ("highway_main", "path", "track", "railway_all"):
            operations = [
                operation for operation, _parameters
                in recipe_for(name).steps
            ]
            self.assertIn("pack_roads", operations, name)
            self.assertGreater(
                operations.index("pack_roads"), 0, name
            )
        operations = [
            operation for operation, _parameters
            in recipe_for("highway_main").steps
        ]
        self.assertLess(
            operations.index("oneway"), operations.index("pack_roads")
        )


class PackedGeometryTest(unittest.TestCase):
    """Площади и простые линии пакуются без слияния частей."""

    POLYGON_FIELDS = (
        ("name", ogr.OFTString),
        ("name:de", ogr.OFTString),
        ("residential", ogr.OFTString),
        ("area_m2", ogr.OFTReal),
        ("wood:damage", ogr.OFTString),
        ("wood:age", ogr.OFTString),
        ("wood:density", ogr.OFTString),
        ("abandoned", ogr.OFTString),
        ("disused", ogr.OFTString),
        ("building", ogr.OFTString),
        ("ruins", ogr.OFTString),
        ("historic", ogr.OFTString),
    )
    LINE_FIELDS = (
        ("name", ogr.OFTString),
        ("waterway", ogr.OFTString),
    )
    POINT_FIELDS = (
        ("name", ogr.OFTString),
        ("species", ogr.OFTString),
    )

    @staticmethod
    def _square(x, y, size=0.002):
        return [
            (x, y), (x + size, y), (x + size, y + size),
            (x, y + size), (x, y),
        ]

    def _polygon_source(self, directory, rows, name="grass"):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(name, srs, ogr.wkbPolygon)
        for field_name, field_type in self.POLYGON_FIELDS:
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name, _field_type in self.POLYGON_FIELDS:
                if field_name in row:
                    feature.SetField(field_name, row[field_name])
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in row["coords"]:
                ring.AddPoint_2D(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
        dataset = None
        return path

    def _line_source(self, directory, rows, name="stream"):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(name, srs, ogr.wkbLineString)
        for field_name, field_type in self.LINE_FIELDS:
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name, _field_type in self.LINE_FIELDS:
                if field_name in row:
                    feature.SetField(field_name, row[field_name])
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in row["coords"]:
                line.AddPoint_2D(x, y)
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
        dataset = None
        return path

    def _point_source(self, directory, rows, name="tree"):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(name, srs, ogr.wkbPoint)
        for field_name, field_type in self.POINT_FIELDS:
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name, _field_type in self.POINT_FIELDS:
                if field_name in row:
                    feature.SetField(field_name, row[field_name])
            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint_2D(row["x"], row["y"])
            feature.SetGeometry(point)
            layer.CreateFeature(feature)
        dataset = None
        return path

    @staticmethod
    def _features(directory, name):
        dataset = ogr.Open(str(Path(directory) / f"{name}.sqlite"))
        layer = dataset.GetLayer(0)
        return dataset, layer, list(layer)

    def test_unnamed_polygons_pack_by_tile(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {"coords": self._square(0.001, 0.001)},
                {"coords": self._square(0.005, 0.005)},
            ])
            self.assertEqual(
                road_packing.pack(directory, "grass"), 1
            )
            dataset, layer, features = self._features(directory, "grass")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPolygon)
            self.assertEqual(len(features), 1)
            self.assertEqual(
                features[0].GetGeometryRef().GetGeometryCount(), 2
            )
            dataset = None

    def test_named_polygons_stay_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {"name": "First", "coords": self._square(0.001, 0.001)},
                {"name": "Second", "coords": self._square(0.005, 0.005)},
            ])
            self.assertEqual(
                road_packing.pack(directory, "grass"), 2
            )
            dataset, _layer, features = self._features(directory, "grass")
            self.assertEqual(
                sorted(feature.GetField("name") for feature in features),
                ["First", "Second"],
            )
            dataset = None

    def test_landuse_key_splits_residential(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "residential": "rural",
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "residential": "urban",
                    "coords": self._square(0.005, 0.005),
                },
            ], name="landuse_residential")
            self.assertEqual(
                road_packing.pack(directory, "landuse_residential"), 2
            )
            dataset, _layer, features = self._features(
                directory, "landuse_residential"
            )
            self.assertEqual(
                sorted(
                    feature.GetField("residential")
                    for feature in features
                ),
                ["rural", "urban"],
            )
            dataset = None

    def test_area_class_splits_wood(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "area_m2": 5000.0,
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "area_m2": 100000.0,
                    "coords": self._square(0.005, 0.005),
                },
            ], name="wood")
            self.assertEqual(
                road_packing.pack(directory, "wood"), 2
            )
            dataset, _layer, features = self._features(directory, "wood")
            self.assertEqual(len(features), 2)
            dataset = None

    def test_area_pack_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {"coords": self._square(0.001, 0.001)},
                {"coords": self._square(0.005, 0.005)},
            ])
            first = road_packing.pack(directory, "grass")
            second = road_packing.pack(directory, "grass")
            self.assertEqual(first, second)
            dataset, layer, _features = self._features(directory, "grass")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPolygon)
            dataset = None

    def test_stream_packs_by_waterway_without_names(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_source(directory, [
                {
                    "name": "First", "waterway": "stream",
                    "coords": [(0.001, 0.001), (0.005, 0.001)],
                },
                {
                    "name": "Second", "waterway": "ditch",
                    "coords": [(0.001, 0.005), (0.005, 0.005)],
                },
            ])
            self.assertEqual(
                road_packing.pack(directory, "stream"), 2
            )
            dataset, layer, features = self._features(directory, "stream")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiLineString)
            self.assertEqual(
                sorted(feature.GetField("waterway") for feature in features),
                ["ditch", "stream"],
            )
            dataset = None

    def _stream_source(self, directory, rows, name="stream"):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        layer = dataset.CreateLayer(name, srs, ogr.wkbLineString)
        for field_name, field_type in (
            ("name", ogr.OFTString),
            ("waterway", ogr.OFTString),
            ("dry_rank", ogr.OFTInteger),
        ):
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name in ("name", "waterway", "dry_rank"):
                if field_name in row:
                    feature.SetField(field_name, row[field_name])
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in row["coords"]:
                line.AddPoint_2D(x, y)
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
        dataset = None
        return path

    def test_stream_packs_by_dry_rank_and_projected_tile(self):
        with tempfile.TemporaryDirectory() as directory:
            self._stream_source(directory, [
                {
                    "waterway": "stream", "dry_rank": 0,
                    "coords": [(0, 0), (100, 0)],
                },
                {
                    "waterway": "stream", "dry_rank": 0,
                    "coords": [(100, 0), (200, 0)],
                },
                {
                    "waterway": "stream", "dry_rank": 3,
                    "coords": [(300, 0), (400, 0)],
                },
            ])
            self.assertEqual(road_packing.pack(directory, "stream"), 2)
            dataset, _layer, features = self._features(directory, "stream")
            ranks = sorted(feature.GetField("dry_rank") for feature in features)
            self.assertEqual(ranks, [0, 3])
            zero = next(
                feature for feature in features
                if feature.GetField("dry_rank") == 0
            )
            self.assertEqual(zero.GetGeometryRef().GetGeometryCount(), 2)
            dataset = None

    def test_intermittent_stream_is_packed(self):
        with tempfile.TemporaryDirectory() as directory:
            self._stream_source(directory, [
                {
                    "waterway": "stream", "dry_rank": 0,
                    "coords": [(0, 0), (100, 0)],
                },
                {
                    "waterway": "stream", "dry_rank": 0,
                    "coords": [(100, 0), (200, 0)],
                },
            ], name="stream_intermittent")
            self.assertEqual(
                road_packing.pack(directory, "stream_intermittent"), 1
            )
            dataset, layer, features = self._features(
                directory, "stream_intermittent"
            )
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiLineString)
            self.assertEqual(len(features), 1)
            self.assertEqual(features[0].GetField("dry_rank"), 0)
            dataset = None

    def test_tree_packs_points_by_tile(self):
        with tempfile.TemporaryDirectory() as directory:
            self._point_source(directory, [
                {"name": "First", "species": "oak", "x": 0.001, "y": 0.001},
                {"name": "Second", "species": "pine", "x": 0.005, "y": 0.005},
                {"name": "Third", "species": "oak", "x": 0.03, "y": 0.03},
            ])
            self.assertEqual(
                road_packing.pack(directory, "tree"), 2
            )
            dataset, layer, features = self._features(directory, "tree")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPoint)
            counts = sorted(
                feature.GetGeometryRef().GetGeometryCount()
                for feature in features
            )
            self.assertEqual(counts, [1, 2])
            self.assertIsNone(features[0].GetField("name"))
            self.assertIsNone(features[0].GetField("species"))
            dataset = None

    def test_pack_all_runs_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            self._point_source(directory, [
                {"name": "First", "x": 0.001, "y": 0.001},
            ])
            self.assertEqual(
                road_packing.pack_all(directory), 1
            )
            dataset, layer, _features = self._features(directory, "tree")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPoint)
            dataset = None

    def test_building_uses_lod_and_style_thresholds(self):
        self.assertEqual(
            road_packing.AREA_THRESHOLDS["building"],
            (50, 100, 175, 300, 1000, 2000),
        )
        self.assertEqual(
            road_packing.AREA_KEY_FIELDS["building"],
            ("abandoned", "disused", "building", "ruins", "historic"),
        )

    def test_building_keeps_key_fields_and_drops_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "building": "yes", "area_m2": 150.0,
                    "residential": "rural",
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "building": "yes", "area_m2": 150.0,
                    "coords": self._square(0.005, 0.005),
                },
            ], name="building")
            self.assertEqual(
                road_packing.pack(directory, "building"), 1
            )
            dataset, layer, features = self._features(
                directory, "building"
            )
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPolygon)
            self.assertEqual(len(features), 1)
            feature = features[0]
            self.assertEqual(feature.GetField("building"), "yes")
            self.assertEqual(feature.GetField("area_m2"), 150.0)
            self.assertIsNone(feature.GetField("residential"))
            self.assertEqual(
                feature.GetGeometryRef().GetGeometryCount(), 2
            )
            dataset = None

    def test_building_key_splits_abandoned(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "building": "yes", "abandoned": "yes",
                    "area_m2": 150.0,
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "building": "yes", "area_m2": 150.0,
                    "coords": self._square(0.005, 0.005),
                },
            ], name="building")
            self.assertEqual(
                road_packing.pack(directory, "building"), 2
            )
            dataset, _layer, features = self._features(
                directory, "building"
            )
            self.assertEqual(
                sorted(
                    feature.GetFieldAsString("abandoned")
                    for feature in features
                ),
                ["", "yes"],
            )
            dataset = None

    def test_farmland_uses_area_thresholds(self):
        self.assertEqual(
            road_packing.AREA_THRESHOLDS["farmland"],
            (500000,),
        )

    def test_farmland_splits_by_area_class(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "area_m2": 400000.0,
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "area_m2": 600000.0,
                    "coords": self._square(0.005, 0.005),
                },
            ], name="farmland")
            self.assertEqual(
                road_packing.pack(directory, "farmland"), 2
            )
            dataset, _layer, features = self._features(
                directory, "farmland"
            )
            self.assertEqual(len(features), 2)
            dataset = None

    def test_building_area_classes_follow_lod_thresholds(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "building": "yes", "area_m2": 90.0,
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "building": "yes", "area_m2": 110.0,
                    "coords": self._square(0.005, 0.005),
                },
            ], name="building")
            self.assertEqual(
                road_packing.pack(directory, "building"), 2
            )
            dataset, _layer, features = self._features(
                directory, "building"
            )
            self.assertEqual(
                sorted(
                    feature.GetField("area_m2") for feature in features
                ),
                [90.0, 110.0],
            )
            dataset = None

    def test_named_building_keeps_all_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "name": "First", "name:de": "Erste",
                    "residential": "rural", "area_m2": 90.0,
                    "coords": self._square(0.001, 0.001),
                },
                {
                    "name": "Second", "name:de": "Zweite",
                    "residential": "urban", "area_m2": 110.0,
                    "coords": self._square(0.005, 0.005),
                },
            ], name="building")
            self.assertEqual(
                road_packing.pack(directory, "building"), 2
            )
            dataset, _layer, features = self._features(
                directory, "building"
            )
            self.assertEqual(
                sorted(
                    (feature.GetField("name"),
                     feature.GetField("name:de"),
                     feature.GetField("residential"))
                    for feature in features
                ),
                [
                    ("First", "Erste", "rural"),
                    ("Second", "Zweite", "urban"),
                ],
            )
            dataset = None

    def test_pack_all_runs_building(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {
                    "building": "yes", "area_m2": 150.0,
                    "coords": self._square(0.001, 0.001),
                },
            ], name="building")
            self.assertEqual(
                road_packing.pack_all(directory), 1
            )
            dataset, layer, _features = self._features(
                directory, "building"
            )
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPolygon)
            dataset = None

    def test_pack_all_runs_post_pass_layers(self):
        with tempfile.TemporaryDirectory() as directory:
            self._polygon_source(directory, [
                {"coords": self._square(0.001, 0.001)},
            ], name="grass")
            self._line_source(directory, [
                {
                    "waterway": "stream",
                    "coords": [(0.001, 0.001), (0.005, 0.001)],
                },
            ])
            self.assertEqual(
                road_packing.pack_all(directory), 2
            )
            dataset, layer, _features = self._features(directory, "grass")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiPolygon)
            dataset = None
            dataset, layer, _features = self._features(directory, "stream")
            self.assertEqual(layer.GetGeomType(), ogr.wkbMultiLineString)
            dataset = None


class StreamDryingTest(unittest.TestCase):
    """Подсыхание ручьёв и защита у источников."""

    FIELDS = (
        ("waterway", ogr.OFTString),
        ("name", ogr.OFTString),
        ("intermittent", ogr.OFTString),
        ("tunnel", ogr.OFTString),
        ("layer", ogr.OFTString),
        ("@id", ogr.OFTString),
    )

    @staticmethod
    def _line_layer(directory, name, rows, epsg=3857):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        layer = dataset.CreateLayer(name, srs, ogr.wkbLineString)
        for field_name, field_type in StreamDryingTest.FIELDS:
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name, _field_type in StreamDryingTest.FIELDS:
                value = row.get(field_name, "")
                if value is not None:
                    feature.SetField(field_name, value)
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in row["coords"]:
                line.AddPoint_2D(x, y)
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _point_layer(directory, points):
        path = Path(directory) / "spring.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        layer = dataset.CreateLayer("spring", srs, ogr.wkbPoint)
        layer.CreateField(ogr.FieldDefn("natural", ogr.OFTString))
        for x, y in points:
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("natural", "spring")
            geometry = ogr.Geometry(ogr.wkbPoint)
            geometry.AddPoint_2D(x, y)
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _polygon_layer(directory, name, boxes):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        layer = dataset.CreateLayer(name, srs, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn("natural", ogr.OFTString))
        for min_x, min_y, max_x, max_y in boxes:
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("natural", "water")
            polygon = ogr.Geometry(ogr.wkbPolygon)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in (
                (min_x, min_y), (max_x, min_y), (max_x, max_y),
                (min_x, max_y), (min_x, min_y),
            ):
                ring.AddPoint_2D(x, y)
            polygon.AddGeometry(ring)
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _ranks(directory, name="stream"):
        dataset = ogr.Open(str(Path(directory) / f"{name}.sqlite"))
        layer = dataset.GetLayer(0)
        result = [
            (feature.GetField("name"), feature.GetField("dry_rank"))
            for feature in layer
        ]
        dataset = None
        return result

    def test_main_stays_through_confluence_and_short_tributary_dries(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (2000, 0)], "name": "main"},
                {"coords": [(1000, 800), (1000, 0)], "name": "trib"},
                {"coords": [(3000, 0), (3000, 100)], "name": "short"},
            ])
            self._line_layer(directory, "stream_intermittent", [])
            stats = stream_drying.apply(directory)
            self.assertEqual(stats["branches"], 8)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["trib"], 2)
            self.assertEqual(ranks["short"], 0)
            self.assertEqual(
                sorted(rank for _name, rank in self._ranks(directory)),
                [0, 0, 0, 1, 1, 2, 2, 2],
            )

    def test_standalone_chain_uses_total_length(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {
                    "coords": [(0, 0), (550, 0)], "name": "first",
                    "waterway": "stream",
                },
                {
                    "coords": [(550, 0), (1100, 0)], "name": "second",
                    "waterway": "ditch",
                },
            ])
            stream_drying.apply(directory)
            self.assertEqual(
                [rank for _name, rank in self._ranks(directory)],
                [0, 1, 1, 2],
            )

    def test_path_length_does_not_depend_on_osm_segments(self):
        def profile(rows):
            with tempfile.TemporaryDirectory() as directory:
                self._line_layer(directory, "stream", rows)
                stream_drying.apply(directory)
                dataset = ogr.Open(
                    str(Path(directory) / "stream.sqlite")
                )
                layer = dataset.GetLayer(0)
                totals = {}
                for feature in layer:
                    rank = feature.GetField("dry_rank")
                    totals[rank] = (
                        totals.get(rank, 0.0)
                        + feature.GetGeometryRef().Length()
                    )
                dataset = None
            return {
                rank: round(length) for rank, length in totals.items()
            }

        segmented = profile([
            {
                "coords": [(0, 0), (600, 0)], "name": "first",
                "waterway": "stream",
            },
            {
                "coords": [(600, 0), (1200, 0)], "name": "second",
                "waterway": "ditch",
            },
        ])
        whole = profile([
            {
                "coords": [(0, 0), (1200, 0)], "name": "whole",
                "waterway": "stream",
            },
        ])
        self.assertEqual(segmented, whole)
        self.assertEqual(segmented, {0: 250, 1: 450, 2: 500})

    def test_t_junction_is_split_into_branches(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (2000, 0)], "name": "main"},
                {"coords": [(1000, 800), (1000, 0)], "name": "trib"},
            ])
            stream_drying.apply(directory)
            self.assertEqual(len(self._ranks(directory)), 7)
            self.assertEqual(
                sorted(rank for _name, rank in self._ranks(directory)),
                [0, 0, 1, 1, 2, 2, 2],
            )

    def test_spring_protects_only_one_main_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (100, 0)], "name": "small"},
                {"coords": [(0, 80), (200, 80)], "name": "main"},
            ])
            self._point_layer(directory, [(50, 40)])
            stream_drying.apply(directory)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["main"], 2)
            self.assertEqual(ranks["small"], 0)

    def test_spring_protection_continues_downstream(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (800, 0)], "name": "upstream"},
                {"coords": [(800, 0), (1000, 0)], "name": "downstream"},
                {"coords": [(800, 200), (800, 0)], "name": "trib"},
            ])
            self._point_layer(directory, [(800, 190)])
            stream_drying.apply(directory)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["trib"], 2)
            self.assertEqual(ranks["downstream"], 2)
            self.assertEqual(ranks["upstream"], 2)

    def test_water_outlet_protects_one_main_stream_only(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(50, 100), (50, 300)], "name": "short"},
                {"coords": [(20, 100), (20, 500)], "name": "main"},
                {"coords": [(50, -100), (50, 0)], "name": "inlet"},
            ])
            self._polygon_layer(
                directory, "water_without_riverbanks",
                [(0, 0, 100, 100)],
            )
            stream_drying.apply(directory)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["main"], 2)
            self.assertEqual(ranks["short"], 0)
            self.assertEqual(ranks["inlet"], 0)

    def test_wetland_outlet_is_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(50, 50), (50, 200)], "name": "outlet"},
                {"coords": [(50, -200), (50, 0)], "name": "inlet"},
            ])
            self._polygon_layer(directory, "wetland", [(0, 0, 100, 100)])
            stream_drying.apply(directory)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["outlet"], 2)
            self.assertEqual(ranks["inlet"], 0)

    def test_geographic_layer_uses_metres(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(10.0, 50.0), (10.02, 50.0)],
                 "name": "main"},
                {"coords": [(10.01, 50.012), (10.01, 50.0)],
                 "name": "trib"},
                {"coords": [(10.03, 50.0), (10.03, 50.002)],
                 "name": "short"},
            ], epsg=4326)
            stream_drying.apply(directory)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["trib"], 2)
            self.assertEqual(ranks["short"], 0)
            dataset = ogr.Open(str(Path(directory) / "stream.sqlite"))
            layer = dataset.GetLayer(0)
            srs = layer.GetSpatialRef()
            self.assertEqual(srs.GetAuthorityCode(None), "4326")
            dataset = None

    def test_merged_label_layer_keeps_dry_rank_and_split_parts(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (2000, 0)], "name": "main"},
            ])
            stats = stream_drying.apply(directory)
            self.assertEqual(stats["merged"], 3)
            dataset = ogr.Open(
                str(Path(directory) / "stream_merged.sqlite")
            )
            layer = dataset.GetLayer(0)
            definition = layer.GetLayerDefn()
            self.assertGreaterEqual(
                definition.GetFieldIndex("dry_rank"), 0,
            )
            self.assertGreaterEqual(definition.GetFieldIndex("name"), 0)
            rows = []
            for feature in layer:
                self.assertEqual(
                    ogr.GT_Flatten(
                        feature.GetGeometryRef().GetGeometryType()
                    ),
                    ogr.wkbMultiLineString,
                )
                rows.append((
                    feature.GetField("dry_rank"),
                    round(feature.GetGeometryRef().Length()),
                ))
            dataset = None
            self.assertEqual(
                sorted(rows), [(0, 250), (1, 450), (2, 1300)],
            )

    def test_arrow_layer_gets_worst_rank_by_osm_id(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {
                    "coords": [(0, 0), (2000, 0)], "name": "main",
                    "@id": "way/main",
                },
                {
                    "coords": [(800, 800), (800, 0)], "name": "trib",
                    "@id": "way/trib",
                },
            ])
            self._line_layer(directory, "stream_smoothed", [
                {
                    "coords": [(0, 0), (2000, 0)], "name": "arrow-main",
                    "@id": "way/main",
                },
                {
                    "coords": [(800, 800), (800, 0)], "name": "arrow-trib",
                    "@id": "way/trib",
                },
                {
                    "coords": [(5000, 0), (5100, 0)], "name": "unknown",
                    "@id": "way/unknown",
                },
            ])
            stats = stream_drying.apply(directory)
            self.assertEqual(stats["arrows"], 3)
            ranks = dict(self._ranks(directory, "stream_smoothed"))
            self.assertEqual(ranks["arrow-main"], 0)
            self.assertEqual(ranks["arrow-trib"], 0)
            self.assertEqual(ranks["unknown"], 0)

    def test_detached_mouth_inherits_upstream_rank(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (1000, 0)], "name": "main"},
                {"coords": [(1016, 0), (1100, 0)], "name": "mouth"},
            ])
            stats = stream_drying.apply(directory)
            self.assertEqual(stats["mouths"], 1)
            ranks = dict(self._ranks(directory))
            self.assertEqual(ranks["main"], 2)
            self.assertEqual(ranks["mouth"], 2)

    def test_missing_source_layers_do_not_block_drying(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (1000, 0)], "name": "main"},
                {"coords": [(500, 1100), (500, 0)], "name": "trib"},
            ])
            stats = stream_drying.apply(directory)
            self.assertNotIn("warning", stats)
            self.assertEqual(dict(self._ranks(directory))["trib"], 2)

    def test_second_run_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (1000, 0)], "name": "main"},
                {"coords": [(500, 200), (500, 0)], "name": "trib"},
            ])
            stream_drying.apply(directory)
            first = sorted(self._ranks(directory))
            stream_drying.apply(directory)
            second = sorted(self._ranks(directory))
            self.assertEqual(first, second)

    def test_drystream_is_not_processed(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (1000, 0)], "name": "main"},
            ])
            self._line_layer(directory, "drystream", [
                {"coords": [(0, 100), (100, 100)], "name": "dry"},
            ])
            stream_drying.apply(directory)
            dataset = ogr.Open(str(Path(directory) / "drystream.sqlite"))
            definition = dataset.GetLayer(0).GetLayerDefn()
            self.assertEqual(definition.GetFieldIndex("dry_rank"), -1)
            dataset = None

    def test_cycle_terminates(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {
                    "coords": [(0, 0), (300, 0), (300, 300),
                               (0, 300), (0, 0)],
                    "name": "loop",
                },
            ])
            stream_drying.apply(directory)
            self.assertEqual(dict(self._ranks(directory))["loop"], 2)

    @staticmethod
    def _cycle_branches(cycle_length):
        def branch(up, down, length):
            item = stream_drying._Branch()
            item.up = up
            item.down = down
            item.length = length
            item.points = [(0.0, 0.0), (1.0, 0.0)]
            return item

        return [
            branch(0, 1, 100.0),
            branch(1, 2, cycle_length),
            branch(2, 1, cycle_length),
            branch(2, 3, 1000.0),
        ]

    def test_positive_cycle_saturates_connected_component(self):
        # Прежний расчёт крутил значения по циклу, пока они не упирались
        # в общую длину связной компоненты: 100 + 200 + 200 + 1000.
        branches = self._cycle_branches(200.0)
        groups, totals = stream_drying._components(branches)
        values = stream_drying._upstream_values(
            branches, {0: [0], 1: [1], 2: [2, 3]}, groups, totals,
        )
        self.assertEqual(values, [100.0, 1500.0, 1500.0, 1500.0])

    def test_zero_length_cycle_keeps_path_values(self):
        # Цикл из нулевых ветвей ничего не добавляет к пути.
        branches = self._cycle_branches(0.0)
        groups, totals = stream_drying._components(branches)
        values = stream_drying._upstream_values(
            branches, {0: [0], 1: [1], 2: [2, 3]}, groups, totals,
        )
        self.assertEqual(values, [100.0, 100.0, 100.0, 1100.0])

    def test_ensure_visible_sets_all_ranks(self):
        with tempfile.TemporaryDirectory() as directory:
            self._line_layer(directory, "stream", [
                {"coords": [(0, 0), (100, 0)], "name": "short"},
            ])
            stream_drying.ensure_visible(directory)
            self.assertEqual(dict(self._ranks(directory))["short"], 2)


class RiverbankNameTest(unittest.TestCase):
    """Имя речного полигона не дублирует подпись линии реки."""

    WATER_FIELDS = (
        ("name", ogr.OFTString),
        ("name:ru", ogr.OFTString),
        ("name:en", ogr.OFTString),
        ("alt_name", ogr.OFTString),
        ("water", ogr.OFTString),
        ("waterway", ogr.OFTString),
        ("natural", ogr.OFTString),
    )
    RIVER_FIELDS = (
        ("name", ogr.OFTString),
        ("name:ru", ogr.OFTString),
        ("name:en", ogr.OFTString),
        ("alt_name", ogr.OFTString),
        ("waterway", ogr.OFTString),
    )
    POLYGON = "POLYGON ((0 0, 0 0.01, 0.01 0.01, 0.01 0, 0 0))"
    LINE = "LINESTRING (-0.005 0.005, 0.015 0.005)"

    @staticmethod
    def _layer(directory, name, fields, geometry_type, rows):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(name, srs, geometry_type)
        for field_name, field_type in fields:
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name, _field_type in fields:
                value = row.get(field_name)
                if value is not None:
                    feature.SetField(field_name, value)
            feature.SetGeometry(ogr.CreateGeometryFromWkt(row["wkt"]))
            layer.CreateFeature(feature)
        dataset = None

    def _water(self, directory, values):
        row = {"wkt": self.POLYGON, "natural": "water"}
        row.update(values)
        self._layer(
            directory, "water", self.WATER_FIELDS, ogr.wkbPolygon, [row],
        )

    def _river(self, directory, values, name="river"):
        row = {"wkt": self.LINE, "waterway": "river"}
        row.update(values)
        self._layer(
            directory, name, self.RIVER_FIELDS, ogr.wkbLineString, [row],
        )

    @staticmethod
    def _rows(directory, name):
        dataset = ogr.Open(str(Path(directory) / f"{name}.sqlite"))
        layer = dataset.GetLayer(0)
        definition = layer.GetLayerDefn()
        fields = [
            definition.GetFieldDefn(position).GetName()
            for position in range(definition.GetFieldCount())
        ]
        rows = [
            {field: feature.GetField(field) for field in fields}
            for feature in layer
        ]
        dataset = None
        return rows

    def test_clears_matching_riverbank_name(self):
        with tempfile.TemporaryDirectory() as directory:
            self._water(directory, {
                "name": "Сырдарья",
                "name:ru": "Сырдарья",
                "name:en": "Syr Darya",
                "alt_name": "Сыр-Дарья",
                "water": "river",
            })
            self._river(directory, {
                "name": "Sirdaryo",
                "name:ru": "Сырдарья",
            })
            stats = riverbank_names.apply(directory)
            self.assertEqual(stats["cleared"], 1)
            row = self._rows(directory, "water")[0]
            for field in ("name", "name:ru", "name:en", "alt_name"):
                self.assertFalse(row[field], field)
            self.assertEqual(row["water"], "river")

    def test_keeps_other_riverbank_name(self):
        with tempfile.TemporaryDirectory() as directory:
            self._water(directory, {
                "name": "Старица",
                "water": "river",
            })
            self._river(directory, {"name": "Сырдарья"})
            stats = riverbank_names.apply(directory)
            self.assertEqual(stats["cleared"], 0)
            self.assertEqual(
                self._rows(directory, "water")[0]["name"], "Старица"
            )

    def test_keeps_plain_water_name(self):
        # У natural=water без речного тега линия вырезается из river,
        # поэтому подпись полигона остаётся единственной.
        with tempfile.TemporaryDirectory() as directory:
            self._water(directory, {"name": "Сырдарья"})
            self._river(directory, {"name": "Сырдарья"})
            stats = riverbank_names.apply(directory)
            self.assertEqual(stats["cleared"], 0)
            self.assertEqual(
                self._rows(directory, "water")[0]["name"], "Сырдарья"
            )

    def test_clears_legacy_riverbank_name(self):
        with tempfile.TemporaryDirectory() as directory:
            self._water(directory, {
                "name": "Сырдарья",
                "waterway": "riverbank",
            })
            self._river(directory, {"name": "Сырдарья"})
            stats = riverbank_names.apply(directory)
            self.assertEqual(stats["cleared"], 1)
            self.assertFalse(self._rows(directory, "water")[0]["name"])

    def test_ignores_far_river(self):
        with tempfile.TemporaryDirectory() as directory:
            self._water(directory, {
                "name": "Волга",
                "water": "river",
            })
            self._river(directory, {
                "name": "Волга",
                "wkt": "LINESTRING (10 10, 11 10)",
            })
            stats = riverbank_names.apply(directory)
            self.assertEqual(stats["cleared"], 0)
            self.assertEqual(
                self._rows(directory, "water")[0]["name"], "Волга"
            )

    def test_matches_intermittent_river(self):
        with tempfile.TemporaryDirectory() as directory:
            self._water(directory, {
                "name": "Сырдарья",
                "water": "river",
            })
            self._river(
                directory, {"name": "Сырдарья"},
                name="river_intermittent",
            )
            stats = riverbank_names.apply(directory)
            self.assertEqual(stats["cleared"], 1)

    def test_enabled_requires_water_and_river(self):
        self.assertTrue(riverbank_names.enabled(SimpleNamespace(
            array_queries=["water", "river"],
        )))
        self.assertFalse(riverbank_names.enabled(SimpleNamespace(
            array_queries=["water"],
        )))
        self.assertFalse(riverbank_names.enabled(SimpleNamespace(
            array_queries=["river"],
        )))

    def test_missing_layers_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                riverbank_names.apply(directory),
                {"checked": 0, "cleared": 0},
            )


class PoiNameTest(unittest.TestCase):
    """Названия туристических объектов: описание снимается, имя остаётся."""

    FIELDS = (
        ("name", ogr.OFTString),
        ("name:ru", ogr.OFTString),
        ("name:en", ogr.OFTString),
    )

    @staticmethod
    def _layer(directory, name, rows, fields=None):
        path = Path(directory) / f"{name}.sqlite"
        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(name, srs, ogr.wkbPoint)
        definitions = list(PoiNameTest.FIELDS) + list(fields or ())
        for field_name, field_type in definitions:
            layer.CreateField(ogr.FieldDefn(field_name, field_type))
        for row in rows:
            feature = ogr.Feature(layer.GetLayerDefn())
            for field_name, _field_type in definitions:
                value = row.get(field_name)
                if value is not None:
                    feature.SetField(field_name, value)
            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint_2D(0.001, 0.001)
            feature.SetGeometry(point)
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _rows(directory, name):
        dataset = ogr.Open(str(Path(directory) / f"{name}.sqlite"))
        layer = dataset.GetLayer(0)
        fields = [layer.GetLayerDefn().GetFieldDefn(index).GetName()
                  for index in range(layer.GetLayerDefn().GetFieldCount())]
        rows = [
            {field: feature.GetField(field) for field in fields}
            for feature in layer
        ]
        dataset = None
        return rows

    def test_description_cleared_and_original_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "spring", [
                {"name": "Родник"},
                {"name": "Çeşme"},
                {"name:ru": "вода есть 01.04.2026"},
            ])
            stats = poi_names.apply(directory)
            self.assertEqual(stats["cleared"], 2)
            self.assertEqual(stats["changed"], 2)
            rows = self._rows(directory, "spring")
            self.assertIsNone(rows[0]["name"])
            self.assertEqual(rows[0]["name_original"], "Родник")
            self.assertEqual(rows[1]["name"], "Çeşme")
            self.assertIsNone(rows[1]["name_original"])
            self.assertIsNone(rows[2]["name:ru"])
            self.assertEqual(rows[2]["name_original:ru"], "вода есть 01.04.2026")

    def test_water_absent_removes_feature(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "spring", [
                {"name": "No water, broken"},
                {"name": "Чистая вода"},
            ])
            stats = poi_names.apply(directory)
            self.assertEqual(stats["water_absent"], 1)
            rows = self._rows(directory, "spring")
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["name"])

    def test_dry_toponyms_keep_feature(self):
        """«Сухой ручей» и «Dry Creek» — названия, а не описание воды."""
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "spring", [
                {"name": "Сухой"},
                {"name": "Сухой ручей"},
                {"name": "Dry Creek"},
                {"name:en": "Dry"},
            ])
            stats = poi_names.apply(directory)
            self.assertEqual(stats["water_absent"], 0)
            names = [row["name"] for row in self._rows(directory, "spring")]
            self.assertEqual(names, ["Сухой", "Сухой ручей", "Dry Creek", None])

    def test_dry_abbreviation_removes_feature(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "spring", [
                {"name": "Сух."},
                {"name": "Dry spring"},
            ])
            stats = poi_names.apply(directory)
            self.assertEqual(stats["water_absent"], 2)
            self.assertEqual(len(self._rows(directory, "spring")), 0)

    def test_capacity_moved_to_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "10 tents"},
                {"name": "поля с ровными балконами под кучу палаток"},
                {"name:en": "Place for one tent with view on a bay"},
            ])
            poi_names.apply(directory)
            rows = self._rows(directory, "camp_site")
            # Число мест — данные в теге, в имени его больше нет.
            self.assertEqual(
                [row["capacity:tents"] for row in rows], ["10", "2+", "1"],
            )
            self.assertIsNone(rows[0]["name"])
            self.assertIsNone(rows[1]["name"])
            self.assertIsNone(rows[2]["name:en"])
            self.assertEqual(rows[0]["name_original"], "10 tents")

    def test_skip_when_no_name_field(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spring.sqlite"
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            layer = dataset.CreateLayer("spring", srs, ogr.wkbPoint)
            layer.CreateField(ogr.FieldDefn("natural", ogr.OFTString))
            dataset = None
            self.assertEqual(poi_names.apply(directory)["changed"], 0)

    def test_second_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "Смотровая площадка на горе"},
                {"name": "Danzi Camping"},
            ])
            poi_names.apply(directory)
            again = poi_names.apply(directory)
            self.assertEqual(again["changed"], 0)

    def test_enabled_by_requested_layers(self):
        def config(*queries):
            return SimpleNamespace(array_queries=list(queries))

        self.assertTrue(poi_names.enabled(config("camp_site")))
        self.assertTrue(poi_names.enabled(config("spring")))
        self.assertTrue(poi_names.enabled(config("peak")))
        self.assertTrue(poi_names.enabled(config("volcano")))
        self.assertTrue(poi_names.enabled(config("volcano_dirt")))
        self.assertFalse(poi_names.enabled(config("highway_main")))
        self.assertFalse(poi_names.enabled(config()))

    def test_capacity_written_to_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "10 tents"},
                {"name": "5+ палаток"},
                {"name": "1-2 палатки"},
            ])
            stats = poi_names.apply(directory)
            self.assertEqual(stats["capacity"], 3)
            rows = self._rows(directory, "camp_site")
            # Диапазон и «плюс» пишутся как есть: 1-2 и 5+.
            self.assertEqual(
                [row["capacity:tents"] for row in rows], ["10", "5+", "1-2"],
            )
            # В имени числа нет: подпись собирается из тега.
            for row in rows:
                self.assertIsNone(row["name"])

    def test_capacity_tag_wins_over_name(self):
        fields = (
            ("capacity", ogr.OFTString),
            ("capacity:tents", ogr.OFTString),
        )
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "2 палатки", "capacity": "12"},
                {"name": "3 палатки", "capacity": "10",
                 "capacity:tents": "5"},
            ], fields=fields)
            poi_names.apply(directory)
            rows = self._rows(directory, "camp_site")
            self.assertEqual(rows[0]["capacity:tents"], "12")
            self.assertIsNone(rows[0]["name"])
            self.assertEqual(rows[0]["name_original"], "2 палатки")
            self.assertEqual(rows[1]["capacity:tents"], "5")
            self.assertIsNone(rows[1]["name"])

    def test_capacity_from_tag_without_number_in_name(self):
        fields = (("capacity", ogr.OFTString),)
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "Danzi Camping", "capacity": "20"},
            ], fields=fields)
            poi_names.apply(directory)
            rows = self._rows(directory, "camp_site")
            self.assertEqual(rows[0]["capacity:tents"], "20")
            self.assertEqual(rows[0]["name"], "Danzi Camping")
            self.assertIsNone(rows[0]["name_original"])

    def test_other_caption_gets_original_field(self):
        fields = (("official_name", ogr.OFTString),)
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "Место под палатку", "official_name": "Лагерь"},
            ], fields=fields)
            poi_names.apply(directory)
            rows = self._rows(directory, "camp_site")
            self.assertIsNone(rows[0]["name"])
            self.assertEqual(
                rows[0]["name_original:official_name"], "Лагерь",
            )

    def test_few_tents_are_open_value(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "Поляна на несколько палаток с костровищем"},
                {"name": "Поляна на пару палаток"},
            ])
            poi_names.apply(directory)
            rows = self._rows(directory, "camp_site")
            # Число не названо — известен только минимум.
            self.assertEqual(
                [row["capacity:tents"] for row in rows], ["2+", "2+"],
            )
            self.assertIsNone(rows[0]["name"])
            self.assertIsNone(rows[1]["name"])

    def test_description_names_cleared(self):
        """Слово-тип и оборот положения без имени — описание, не название."""
        names = (
            # node/8025078392 — «защищенная от ветра» описывает качество.
            "Защищенная от ветра",
            # node/11067050607 — «полянка для ночевки» не название.
            "Полянка для ночевки",
            "стоянка в кармане ледника",
            "Стоянки в кармане морены",
            "Стоянки у родника",
            "Ночёвки у ледника",
            "Ночёвки напротив чёрных скал",
            "Бивуак",
            "домик",
            "глэмпинг",
            "база отдыха",
            "не очень ровно",
            "наша стоянка",
        )
        for name in names:
            self.assertEqual(
                poi_names.clean_name(name, "camp_site"), "", name,
            )
        # «Несколько десятков» — известен минимум, а не «несколько палаток».
        self.assertEqual(
            poi_names.clean_name_and_capacity(
                "Площадка под несколько десятков палаток. С водой сложно.",
                "camp_site",
            ),
            ("", "20+"),
        )

    def test_real_camp_names_kept(self):
        """Слова-типы не должны съедать настоящие имена кемпингов."""
        names = (
            "Стоянка Лемура",
            "Стоянки под Кичи-Муруджу",
            "Ночевки 3000",
            "Стоянки 3900",
            "ночевки 5030",
            'Турбаза "Лесная Поляна"',
            "База отдыха «У Махмуда»",
            "Ночёвки у Мертвого озера",
            'Кемпинг-бивуак "Терскол"',
            "Полянка хурзук",
        )
        for name in names:
            self.assertEqual(
                poi_names.clean_name(name, "camp_site"), name,
            )

    def test_tens_capacity_written_to_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "Площадка под несколько десятков палаток. "
                         "С водой сложно."},
            ])
            poi_names.apply(directory)
            rows = self._rows(directory, "camp_site")
            self.assertEqual(rows[0]["capacity:tents"], "20+")
            self.assertIsNone(rows[0]["name"])
            self.assertEqual(
                rows[0]["name_original"],
                "Площадка под несколько десятков палаток. С водой сложно.",
            )

    def test_peak_keeps_mountain_name(self):
        self.assertEqual(
            poi_names.clean_name(
                "Смотровая площадка на горе Тюнектепе", "peak",
            ),
            "Тюнектепе",
        )
        self.assertEqual(
            poi_names.clean_name(
                "Оглядовий майданчик на горі Тюнектепе", "peak",
            ),
            "Тюнектепе",
        )
        # Описание без имени горы — не имя вершины.
        self.assertEqual(
            poi_names.clean_name("Смотровая площадка на горе", "peak"), "",
        )
        self.assertEqual(poi_names.clean_name("Вид на море", "peak"), "")
        # Прилагательное-топоним — настоящее имя горы, а не мусор:
        # гора Лесная и гора Водопроводная называются именно так.
        for name in ("Водопроводная", "Лесная", "Круглая", "Пик Четырёх"):
            self.assertEqual(poi_names.clean_name(name, "peak"), name)
        # Имя из одних цифр — это высота.
        self.assertEqual(poi_names.clean_name("195", "peak"), "")
        self.assertEqual(poi_names.clean_name("3153 м", "peak"), "")

    def test_peak_layer_cleaned(self):
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "peak", [
                {"name": "Tünek Tepe",
                 "name:ru": "Смотровая площадка на горе Тюнектепе"},
                {"name": "195"},
                {"name": "Водопроводная"},
            ])
            stats = poi_names.apply(directory)
            self.assertEqual(stats["layers"], 1)
            self.assertEqual(stats["cleared"], 1)
            rows = self._rows(directory, "peak")
            # Имя горы остаётся, описание площадки уходит в оригинал.
            self.assertEqual(rows[0]["name"], "Tünek Tepe")
            self.assertEqual(rows[0]["name:ru"], "Тюнектепе")
            self.assertEqual(
                rows[0]["name_original:ru"],
                "Смотровая площадка на горе Тюнектепе",
            )
            self.assertIsNone(rows[1]["name"])
            self.assertEqual(rows[1]["name_original"], "195")
            # Настоящее имя вершины не трогается.
            self.assertEqual(rows[2]["name"], "Водопроводная")
            self.assertIsNone(rows[2]["name_original"])

    def test_water_in_campsite_goes_to_tag(self):
        fields = (("drinking_water", ogr.OFTString),)
        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "camp_site", [
                {"name": "Можно встать на ночь есть вода."},
                {"name": "есть вода", "drinking_water": "no"},
            ], fields=fields)
            stats = poi_names.apply(directory)
            self.assertEqual(stats["water_tag"], 1)
            rows = self._rows(directory, "camp_site")
            self.assertIsNone(rows[0]["name"])
            self.assertEqual(rows[0]["drinking_water"], "yes")
            # Существующий тег главнее имени.
            self.assertEqual(rows[1]["drinking_water"], "no")


class AreaFieldTest(unittest.TestCase):
    """Поле площади заполняется в SQL и не считается при каждом кадре."""

    @staticmethod
    def _polygon(path):
        path.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"id": 1},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [7.0, 46.0], [7.001, 46.0],
                            [7.001, 46.001], [7.0, 46.001],
                            [7.0, 46.0],
                        ]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        return path

    def test_adds_and_fills_area(self):
        from qgis_xtopo.core.area_field import (
            DEGREE_TO_METER, add_area_field,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            destination = root / "demo.sqlite"
            save_vector(source, destination, "demo")
            self.assertTrue(add_area_field(destination))
            with sqlite3.connect(destination) as connection:
                value = connection.execute(
                    'SELECT "area_m2" FROM demo').fetchone()[0]
            expected = 1e-6 * DEGREE_TO_METER ** 2
            self.assertAlmostEqual(value, expected, delta=expected * 0.01)
            # Повторный вызов не переписывает готовый слой.
            self.assertFalse(add_area_field(destination))

    def test_adds_geodesic_area(self):
        from tests import qgis_app
        qgis_app()
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsCoordinateTransformContext,
            QgsDistanceArea, QgsGeometry,
        )
        from qgis_xtopo.core.area_field import (
            LABEL_AREA_FIELD, add_geodesic_area_field,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            destination = root / "demo.sqlite"
            save_vector(source, destination, "demo")
            self.assertTrue(add_geodesic_area_field(destination))
            with sqlite3.connect(destination) as connection:
                value = connection.execute(
                    f'SELECT "{LABEL_AREA_FIELD}" FROM demo').fetchone()[0]
            distance = QgsDistanceArea()
            distance.setSourceCrs(
                QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsCoordinateTransformContext())
            distance.setEllipsoid("WGS84")
            shape = QgsGeometry.fromWkt(
                "POLYGON((7 46,7.001 46,7.001 46.001,7 46.001,7 46))")
            expected = distance.measureArea(shape)
            self.assertGreater(expected, 0)
            self.assertAlmostEqual(value, expected, delta=expected * 0.001)
            # Повторный вызов не переписывает готовый слой.
            self.assertFalse(add_geodesic_area_field(destination))

    def test_water_dissolved_gets_geodesic_area(self):
        from tests import qgis_app
        qgis_app()
        from qgis_xtopo.core.area_field import ensure_area_fields
        from qgis_xtopo.core.pipeline import save_vector

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            save_vector(
                source, root / "water_dissolved.sqlite", "water_dissolved")
            self.assertIn("water_dissolved", ensure_area_fields(root))
            with sqlite3.connect(root / "water_dissolved.sqlite") as connection:
                value = connection.execute(
                    'SELECT "area_geodesic" FROM water_dissolved'
                ).fetchone()[0]
            self.assertGreater(value, 0)

    def test_farmyard_gets_planar_area(self):
        from qgis_xtopo.core.area_field import ensure_area_fields

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            destination = root / "farmyard.sqlite"
            save_vector(source, destination, "farmyard")
            self.assertIn("farmyard", ensure_area_fields(root))
            with sqlite3.connect(destination) as connection:
                value = connection.execute(
                    'SELECT "area_m2" FROM farmyard').fetchone()[0]
            self.assertGreater(value, 0)

    def test_farmland_gets_planar_area(self):
        from qgis_xtopo.core.area_field import ensure_area_fields

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            destination = root / "farmland.sqlite"
            save_vector(source, destination, "farmland")
            self.assertIn("farmland", ensure_area_fields(root))
            with sqlite3.connect(destination) as connection:
                value = connection.execute(
                    'SELECT "area_m2" FROM farmland').fetchone()[0]
            self.assertGreater(value, 0)

    def test_overview_landuse_gets_planar_area(self):
        from qgis_xtopo.core.area_field import ensure_area_fields

        names = (
            "archaeological_site", "military_dissolved", "sand", "shingle",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            for name in names:
                save_vector(
                    source, root / f"{name}.sqlite", name,
                )
            changed = ensure_area_fields(root)
            for name in names:
                self.assertIn(name, changed)
                with sqlite3.connect(root / f"{name}.sqlite") as connection:
                    value = connection.execute(
                        f'SELECT "area_m2" FROM "{name}"'
                    ).fetchone()[0]
                self.assertGreater(value, 0, name)

    def test_power_substation_gets_planar_area(self):
        from qgis_xtopo.core.area_field import ensure_area_fields

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            destination = root / "power_substation.sqlite"
            save_vector(source, destination, "power_substation")
            self.assertIn("power_substation", ensure_area_fields(root))
            with sqlite3.connect(destination) as connection:
                value = connection.execute(
                    'SELECT "area_m2" FROM power_substation').fetchone()[0]
            self.assertGreater(value, 0)

    def test_object_and_landuse_layers_get_planar_area(self):
        from qgis_xtopo.core.area_field import ensure_area_fields

        names = (
            "allotments_dissolved", "attraction", "barrier", "breakwater",
            "camp_site", "castle", "dam", "greenhouse_horticulture",
            "industrial", "marketplace", "observatory", "pier",
            "power_plant", "prison", "resort", "ruins", "spoil_heap",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._polygon(root / "polygon.geojson")
            for name in names:
                save_vector(source, root / f"{name}.sqlite", name)
            changed = ensure_area_fields(root)
            for name in names:
                self.assertIn(name, changed)
                with sqlite3.connect(root / f"{name}.sqlite") as connection:
                    value = connection.execute(
                        f'SELECT "area_m2" FROM "{name}"'
                    ).fetchone()[0]
                self.assertGreater(value, 0, name)

    def test_missing_layers_are_skipped(self):
        from qgis_xtopo.core.area_field import ensure_area_fields

        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                ensure_area_fields(Path(directory) / "missing"), [])


class FieldCancelTest(unittest.TestCase):
    """Отмена на финальных стадиях не оставляет частичные поля."""

    @staticmethod
    def _polygon_layer(root):
        source = Path(root) / "polygon.geojson"
        source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"id": 1},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [7, 46], [7.001, 46],
                            [7.001, 46.001], [7, 46.001], [7, 46],
                        ]],
                    },
                }],
            }),
            encoding="utf-8",
        )
        destination = Path(root) / "farmyard.sqlite"
        save_vector(source, destination, "farmyard")
        return destination

    @staticmethod
    def _has_field(path, field):
        from osgeo import gdal

        gdal.UseExceptions()
        dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
        try:
            return dataset.GetLayer(0).GetLayerDefn().GetFieldIndex(
                field) >= 0
        finally:
            dataset = None

    def test_geodesic_area_stops_on_cancel(self):
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core.area_field import add_geodesic_area_field

        event = threading.Event()
        event.set()
        with tempfile.TemporaryDirectory() as directory:
            destination = self._polygon_layer(directory)
            with self.assertRaises(InterruptedError):
                add_geodesic_area_field(destination, cancel=event)
            self.assertFalse(self._has_field(destination, "area_geodesic"))

    def test_render_fields_stops_on_cancel(self):
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core import render_fields

        event = threading.Event()
        event.set()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "peak.geojson"
            source.write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"name": "P"},
                        "geometry": {
                            "type": "Point",
                            "coordinates": [7, 46],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            destination = root / "vector" / "peak.sqlite"
            destination.parent.mkdir(parents=True, exist_ok=True)
            save_vector(source, destination, "peak")
            config = SimpleNamespace(
                vector_dir=root / "vector", raster_dir=root / "raster")
            with self.assertRaises(InterruptedError):
                render_fields.ensure_render_fields(config, cancel=event)
            self.assertFalse(
                self._has_field(destination, render_fields.ELEVATION_FIELD))


class RenderFieldsTest(unittest.TestCase):
    """Длины, периметры и высоты считаются при подготовке."""

    @staticmethod
    def _layer(root, name, geometry, coordinates):
        source = Path(root) / f"{name}.geojson"
        source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"id": 1},
                    "geometry": {
                        "type": geometry,
                        "coordinates": coordinates,
                    },
                }],
            }),
            encoding="utf-8",
        )
        destination = Path(root) / f"{name}.sqlite"
        save_vector(source, destination, name)
        return destination

    @staticmethod
    def _mixed_layer(root, name, features):
        """Слой с объектами разных типов геометрии."""
        source = Path(root) / f"{name}.geojson"
        source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": index},
                        "geometry": {
                            "type": geometry,
                            "coordinates": coordinates,
                        },
                    }
                    for index, (geometry, coordinates)
                    in enumerate(features, start=1)
                ],
            }),
            encoding="utf-8",
        )
        destination = Path(root) / f"{name}.sqlite"
        save_vector(source, destination, name)
        return destination

    @staticmethod
    def _config(root):
        return SimpleNamespace(
            vector_dir=Path(root), raster_dir=Path(root) / "raster")

    @staticmethod
    def _values(path, field):
        from osgeo import gdal

        gdal.UseExceptions()
        dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
        try:
            layer = dataset.GetLayer(0)
            return [feature.GetField(field) for feature in layer]
        finally:
            dataset = None

    @staticmethod
    def _has_field(path, field):
        from osgeo import gdal

        gdal.UseExceptions()
        dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
        try:
            layer = dataset.GetLayer(0)
            return layer.GetLayerDefn().GetFieldIndex(field) >= 0
        finally:
            dataset = None

    def test_line_length_matches_distance_area(self):
        from tests import qgis_app

        qgis_app()
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsCoordinateTransformContext,
            QgsDistanceArea, QgsGeometry,
        )
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            path = self._layer(
                directory, "cliff", "LineString", [[1.0, 2.0], [1.01, 2.0]])
            self.assertIn(
                "cliff",
                render_fields.ensure_render_fields(self._config(directory)),
            )
            values = self._values(path, "len_m")
        distance = QgsDistanceArea()
        distance.setSourceCrs(
            QgsCoordinateReferenceSystem("EPSG:4326"),
            QgsCoordinateTransformContext())
        distance.setEllipsoid("WGS84")
        expected = distance.measureLength(
            QgsGeometry.fromWkt("LINESTRING(1 2,1.01 2)"))
        self.assertEqual(len(values), 1)
        self.assertAlmostEqual(values[0], expected, delta=expected * 0.001)

    def test_point_layer_has_no_length(self):
        """У точки длины нет, поэтому и поля в файле не будет."""
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            path = self._layer(directory, "cliff", "Point", [1.0, 2.0])
            render_fields.ensure_render_fields(self._config(directory))
            self.assertFalse(self._has_field(path, "len_m"))

    def test_point_in_mixed_layer_has_no_length(self):
        """В слое с точками и линиями длина есть только у линий.

        Так бывает в `cliff` и `strait`: `natural=cliff` и `natural=strait`
        задаются и узлом, и линией.
        """
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            path = self._mixed_layer(directory, "cliff", [
                ("Point", [1.0, 2.0]),
                ("LineString", [[1.0, 2.0], [1.01, 2.0]]),
            ])
            render_fields.ensure_render_fields(self._config(directory))
            self.assertTrue(self._has_field(path, "len_m"))
            values = self._values(path, "len_m")
        self.assertEqual(len(values), 2)
        self.assertIsNone(values[0])
        self.assertGreater(values[1], 0)

    def test_polygon_perimeter_matches_distance_area(self):
        from tests import qgis_app

        qgis_app()
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsCoordinateTransformContext,
            QgsDistanceArea, QgsGeometry,
        )
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            ring = [[1.0, 2.0], [1.001, 2.0], [1.001, 2.001],
                    [1.0, 2.001], [1.0, 2.0]]
            path = self._layer(directory, "spoil_heap", "Polygon", [ring])
            self.assertIn(
                "spoil_heap",
                render_fields.ensure_render_fields(self._config(directory)),
            )
            values = self._values(path, "perim_m")
        distance = QgsDistanceArea()
        distance.setSourceCrs(
            QgsCoordinateReferenceSystem("EPSG:4326"),
            QgsCoordinateTransformContext())
        distance.setEllipsoid("WGS84")
        expected = distance.measurePerimeter(QgsGeometry.fromWkt(
            "POLYGON((1 2,1.001 2,1.001 2.001,1 2.001,1 2))"))
        self.assertEqual(len(values), 1)
        self.assertAlmostEqual(values[0], expected, delta=expected * 0.001)

    def test_elevation_without_dem_is_minus_9999(self):
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            path = self._layer(directory, "peak", "Point", [1.0, 2.0])
            self.assertIn(
                "peak",
                render_fields.ensure_render_fields(self._config(directory)),
            )
            values = self._values(path, render_fields.ELEVATION_FIELD)
        self.assertEqual(values, [-9999])

    def test_second_run_changes_nothing(self):
        from tests import qgis_app

        qgis_app()
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            self._layer(directory, "cliff", "LineString",
                        [[1.0, 2.0], [1.01, 2.0]])
            self._layer(directory, "peak", "Point", [1.0, 2.0])
            config = self._config(directory)
            self.assertTrue(render_fields.ensure_render_fields(config))
            self.assertEqual(render_fields.ensure_render_fields(config), [])

    def test_missing_layers_are_skipped(self):
        from qgis_xtopo.core import render_fields

        with tempfile.TemporaryDirectory() as directory:
            config = SimpleNamespace(
                vector_dir=Path(directory) / "missing",
                raster_dir=Path(directory) / "missing",
            )
            self.assertEqual(render_fields.ensure_render_fields(config), [])


class PromoteGeometryTest(unittest.TestCase):
    """Склейка разности с нетронутыми объектами сохраняет мульти-тип."""

    def _line(self):
        line = ogr.Geometry(ogr.wkbLineString)
        line.AddPoint_2D(0, 0)
        line.AddPoint_2D(1, 0)
        return line

    def test_line_becomes_multi(self):
        result = _promote_geometry(self._line(), ogr.wkbMultiLineString)
        self.assertEqual(result.GetGeometryName(), "MULTILINESTRING")
        self.assertEqual(result.GetGeometryCount(), 1)

    def test_polygon_becomes_multi(self):
        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in ((0, 0), (0, 1), (1, 1), (1, 0), (0, 0)):
            ring.AddPoint_2D(x, y)
        polygon = ogr.Geometry(ogr.wkbPolygon)
        polygon.AddGeometry(ring)
        result = _promote_geometry(polygon, ogr.wkbMultiPolygon)
        self.assertEqual(result.GetGeometryName(), "MULTIPOLYGON")

    def test_unknown_type_is_kept(self):
        result = _promote_geometry(self._line(), ogr.wkbUnknown)
        self.assertEqual(result.GetGeometryName(), "LINESTRING")

    def test_single_target_keeps_geometry(self):
        result = _promote_geometry(self._line(), ogr.wkbLineString)
        self.assertEqual(result.GetGeometryName(), "LINESTRING")


class AdminRelationSideTest(unittest.TestCase):
    """Сторона общей границы определяется по территории страны.

    У линий общей границы нет тегов ``left:``/``right:`` — их
    импортировали из национальных наборов.  Территория страны берётся
    из полного отношения: кольцо границы даёт полигон, а проба точек по
    обе стороны линии говорит, где страна.
    """

    RELATION_XML = """<?xml version='1.0' encoding='UTF-8'?>
<osm version='0.6' generator='test'>
 <relation id='10'>
  <member type='way' ref='1' role='outer'/>
  <member type='way' ref='2' role='outer'/>
  <member type='way' ref='3' role='outer'/>
  <member type='way' ref='4' role='outer'/>
  <tag k='name' v='Страна'/>
  <tag k='admin_level' v='2'/>
 </relation>
 <node id='1' lon='0.0' lat='0.0'/>
 <node id='2' lon='0.0' lat='1.0'/>
 <node id='3' lon='1.0' lat='1.0'/>
 <node id='4' lon='1.0' lat='0.0'/>
 <way id='1'><nd ref='1'/><nd ref='2'/></way>
 <way id='2'><nd ref='3'/><nd ref='2'/></way>
 <way id='3'><nd ref='4'/><nd ref='3'/></way>
 <way id='4'><nd ref='1'/><nd ref='4'/></way>
</osm>
"""

    def _relation_file(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "relation_10.osm"
        path.write_text(self.RELATION_XML, encoding="utf-8")
        return path

    @staticmethod
    def _area(x_min, y_min, x_max, y_max):
        from qgis.core import QgsGeometry, QgsPointXY

        from qgis_xtopo.core.admin_relations import CountryArea

        points = [
            QgsPointXY(x_min, y_min),
            QgsPointXY(x_min, y_max),
            QgsPointXY(x_max, y_max),
            QgsPointXY(x_max, y_min),
            QgsPointXY(x_min, y_min),
        ]
        return CountryArea(QgsGeometry.fromPolygonXY([points]))

    @staticmethod
    def _line(coords):
        line = ogr.Geometry(ogr.wkbLineString)
        for x, y in coords:
            line.AddPoint_2D(x, y)
        return line

    def test_ring_is_glued_from_way_members(self):
        """Кольцо склеивается по общим концам, направление way не важно."""
        from qgis_xtopo.core import admin_relations

        nodes, ways, members = admin_relations.parse_relation(
            self._relation_file(), 10
        )
        ring = admin_relations.ring_from_members(members, ways)
        self.assertEqual(ring[0], ring[-1])
        self.assertEqual(len(ring), 5)
        self.assertEqual(len(nodes), 4)
        self.assertEqual(len(ways), 4)

    def test_country_area_covers_the_relation_ring(self):
        from qgis.core import QgsGeometry, QgsPointXY

        from qgis_xtopo.core import admin_relations

        nodes, ways, members = admin_relations.parse_relation(
            self._relation_file(), 10
        )
        ring = admin_relations.ring_from_members(members, ways)
        self.assertTrue(ring)
        points = [QgsPointXY(*nodes[node_id]) for node_id in ring[:-1]]
        area = admin_relations.CountryArea(
            QgsGeometry.fromPolygonXY([points])
        )
        self.assertTrue(area.contains(0.5, 0.9))
        self.assertFalse(area.contains(0.5, -0.1))

    def test_country_area_keeps_all_closed_rings(self):
        """У страны с островами территория — все замкнутые кольца."""
        from qgis_xtopo.core import admin_relations

        xml = """<?xml version='1.0' encoding='UTF-8'?>
<osm version='0.6' generator='test'>
 <relation id='10'>
  <member type='way' ref='1' role='outer'/>
  <member type='way' ref='2' role='outer'/>
  <member type='way' ref='3' role='outer'/>
  <member type='way' ref='4' role='outer'/>
  <member type='way' ref='5' role='outer'/>
  <member type='way' ref='6' role='outer'/>
  <member type='way' ref='7' role='outer'/>
  <member type='way' ref='8' role='outer'/>
  <tag k='name' v='Страна'/>
  <tag k='admin_level' v='2'/>
 </relation>
 <node id='1' lon='0.0' lat='0.0'/>
 <node id='2' lon='0.0' lat='1.0'/>
 <node id='3' lon='1.0' lat='1.0'/>
 <node id='4' lon='1.0' lat='0.0'/>
 <node id='5' lon='2.0' lat='0.0'/>
 <node id='6' lon='2.0' lat='1.0'/>
 <node id='7' lon='3.0' lat='1.0'/>
 <node id='8' lon='3.0' lat='0.0'/>
 <way id='1'><nd ref='1'/><nd ref='2'/></way>
 <way id='2'><nd ref='3'/><nd ref='2'/></way>
 <way id='3'><nd ref='4'/><nd ref='3'/></way>
 <way id='4'><nd ref='1'/><nd ref='4'/></way>
 <way id='5'><nd ref='5'/><nd ref='6'/></way>
 <way id='6'><nd ref='7'/><nd ref='6'/></way>
 <way id='7'><nd ref='8'/><nd ref='7'/></way>
 <way id='8'><nd ref='5'/><nd ref='8'/></way>
</osm>
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "relation_10.osm"
            path.write_text(xml, encoding="utf-8")
            area = admin_relations.country_area(10, directory)
        self.assertIsNotNone(area)
        self.assertTrue(area.contains(0.5, 0.5))
        self.assertTrue(area.contains(2.5, 0.5))
        self.assertFalse(area.contains(1.5, 0.5))

    def test_side_follows_the_country_territory(self):
        """Страна сверху от линии — она слева, когда линия идёт на восток."""
        from qgis_xtopo.core import admin_relations

        area = self._area(0.0, 0.5, 1.0, 1.0)
        eastward = self._line([(0.0, 0.5), (1.0, 0.5)])
        westward = self._line([(1.0, 0.5), (0.0, 0.5)])
        self.assertEqual(admin_relations.border_side(area, eastward), 1)
        self.assertEqual(admin_relations.border_side(area, westward), -1)

    def test_line_inside_the_country_has_no_side(self):
        """Линия внутри территории не даёт стороны."""
        from qgis_xtopo.core import admin_relations

        area = self._area(-1.0, -1.0, 1.0, 1.0)
        line = self._line([(0.0, 0.0), (0.0, 1.0)])
        self.assertEqual(admin_relations.border_side(area, line), 0)

    def _write_lines(self, features):
        source = self.config.temp_dir / "lines.geojson"
        source.write_text(
            json.dumps({
                "type": "FeatureCollection",
                "features": features,
            }),
            encoding="utf-8",
        )
        save_vector(
            source,
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            "admin_level_2_dissolved",
        )

    def _pipeline(self, areas):
        """Подготовка с подменёнными территориями стран."""
        from unittest import mock

        pipeline = Pipeline(
            self.config, BBox(0, 0, 1, 1), _FakeRunner(None)
        )
        patcher = mock.patch.object(
            Pipeline, "_relation_area",
            side_effect=lambda relation_id: areas.get(relation_id),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return pipeline

    def _names(self):
        return {
            "2": {
                "way_relations": {
                    1: [
                        (10, {"name": "Страна А"}),
                        (20, {"name": "Страна Б"}),
                    ],
                },
                "relations": {},
                "fields": {"name"},
            },
        }

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config(
            qgis_projects_dir=self.directory.name, project_name="logic"
        )
        self.config.ensure_directories()
        self.target = (
            self.config.vector_dir / "admin_level_2_relation.sqlite"
        )

    def test_shared_border_gets_a_label_band_for_each_country(self):
        """Общая граница даёт две полосы: по одной у каждой страны."""
        self._write_lines([{
            "type": "Feature",
            "properties": {"@id": "way/1"},
            "geometry": {
                "type": "LineString",
                "coordinates": [[0, 0], [0, 1]],
            },
        }])
        # Страна А — западнее линии, значит она слева от неё.
        pipeline = self._pipeline({10: self._area(-1.0, 0.0, 0.0, 1.0)})
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            self.target, "admin_level_2_relation",
            names=self._names(), level="2",
        )
        self.assertEqual(created, 2)
        dataset = ogr.Open(str(self.target))
        features = {
            feature.GetField("name"): feature
            for feature in dataset.GetLayer(0)
        }
        self.assertEqual(set(features), {"Страна А", "Страна Б"})
        first = features["Страна А"].GetGeometryRef().GetEnvelope()
        second = features["Страна Б"].GetGeometryRef().GetEnvelope()
        # Полосы прилегают к границе с разных сторон.
        self.assertAlmostEqual(first[1], 0.0, places=6)
        self.assertAlmostEqual(second[0], 0.0, places=6)
        self.assertLess(first[0], 0.0)
        self.assertGreater(second[1], 0.0)

    def test_shared_border_without_territory_is_skipped(self):
        """Без территории страны сторона неизвестна — линия пропускается."""
        self._write_lines([{
            "type": "Feature",
            "properties": {"@id": "way/1"},
            "geometry": {
                "type": "LineString",
                "coordinates": [[0, 0], [0, 1]],
            },
        }])
        pipeline = self._pipeline({})
        created = pipeline._name_polygons_from_lines(
            self.config.vector_dir / "admin_level_2_dissolved.sqlite",
            self.target, "admin_level_2_relation",
            names=self._names(), level="2",
        )
        self.assertEqual(created, 0)
        self.assertFalse(self.target.exists())

    @staticmethod
    def _cached(directory, relation_id=10):
        from qgis_xtopo.core import admin_relations

        path = admin_relations.cache_path(directory, relation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("<osm version='0.6'/>", encoding="utf-8")
        return path

    def test_fresh_relation_is_not_downloaded_again(self):
        """Свежий кэш не дёргает сеть."""
        from unittest import mock

        from qgis_xtopo.core import admin_relations

        with tempfile.TemporaryDirectory() as directory:
            path = self._cached(directory)
            with mock.patch(
                "qgis_xtopo.core.admin_relations.urllib.request.urlopen",
                side_effect=AssertionError("сеть не нужна"),
            ):
                result = admin_relations.download_relation(10, directory)
            self.assertEqual(result, path)

    def test_stale_relation_is_used_when_network_fails(self):
        """Устаревший кэш остаётся, если обновить его не удалось."""
        from unittest import mock

        from qgis_xtopo.core import admin_relations

        with tempfile.TemporaryDirectory() as directory:
            path = self._cached(directory)
            old = time.time() - admin_relations.CACHE_TTL - 60
            os.utime(path, (old, old))
            errors = []
            with mock.patch(
                "qgis_xtopo.core.admin_relations.urllib.request.urlopen",
                side_effect=OSError("нет сети"),
            ):
                result = admin_relations.download_relation(
                    10, directory, on_stale=errors.append,
                )
            self.assertEqual(result, path)
            self.assertEqual(len(errors), 1)

    def test_missing_relation_without_network_raises(self):
        """Без кэша и без сети отношение не получить."""
        from unittest import mock

        from qgis_xtopo.core import admin_relations

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch(
                "qgis_xtopo.core.admin_relations.urllib.request.urlopen",
                side_effect=OSError("нет сети"),
            ):
                with self.assertRaises(admin_relations.RelationError):
                    admin_relations.download_relation(10, directory)


if __name__ == "__main__":
    unittest.main()
