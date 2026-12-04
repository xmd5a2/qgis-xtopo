import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from qgis_xtopo.core.bbox import BBox
from qgis_xtopo.core.terrain import srtm_tile_names


class TerrainTest(unittest.TestCase):
    def test_water_mask_keeps_land_depressions(self):
        """Маска воды не трогает отрицательные высоты на суше."""
        from osgeo import gdal, ogr, osr

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="mask")
            config.ensure_directories()
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            path = config.raster_dir / "merged_dem.tif"
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(path), 10, 10, 1, gdal.GDT_Float32
            )
            dataset.SetGeoTransform((0, 1, 0, 10, 0, -1))
            dataset.SetProjection(srs.ExportToWkt())
            values = [[100.0] * 10 for _ in range(10)]
            for row in range(3):
                values[row] = [-5000.0] * 10
            values[5][0] = -50.0
            import array

            band = dataset.GetRasterBand(1)
            for row, line in enumerate(values):
                band.WriteRaster(
                    0, row, 10, 1,
                    array.array("f", [float(v) for v in line]).tobytes(),
                )
            band.SetNoDataValue(-32768)
            dataset = None

            water_path = config.vector_dir / "water_dissolved.sqlite"
            water = ogr.GetDriverByName("SQLite").CreateDataSource(
                str(water_path)
            )
            layer = water.CreateLayer(
                "water_dissolved", srs, geom_type=ogr.wkbPolygon
            )
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(ogr.CreateGeometryFromWkt(
                "POLYGON((0 7,0 10,10 10,10 7,0 7))"
            ))
            layer.CreateFeature(feature)
            water = None

            messages = []
            changed = terrain.mask_dem_by_water(
                config, progress=messages.append
            )
            self.assertGreater(changed, 0)
            dataset = gdal.Open(str(path))
            array = dataset.GetRasterBand(1).ReadAsArray()
            dataset = None
            self.assertTrue((array[:3] == -32768).all())
            self.assertEqual(array[5][0], -50.0)
            self.assertEqual(array[9][9], 100.0)

    def test_tiles(self):
        names = srtm_tile_names(BBox(44.7, 42.7, 45.1, 42.9))
        self.assertEqual(names, ["N42E044", "N42E045"])

    def test_southern(self):
        names = srtm_tile_names(BBox(-1.05, -1.05, -1.01, -1.01))
        self.assertEqual(names, ["S02W002"])

    def test_stac_items_outside_window_are_skipped(self):
        """STAC отдаёт тайлы на градус южнее/западнее — их не подписываем."""
        from qgis_xtopo.core import terrain

        bbox = BBox(41.0, 42.0, 44.0, 44.0)
        self.assertTrue(terrain._item_overlaps(
            {"bbox": [41.0, 42.0, 42.0, 43.0]}, bbox))
        self.assertFalse(terrain._item_overlaps(
            {"bbox": [40.0, 41.0, 41.0, 42.0]}, bbox))
        self.assertFalse(terrain._item_overlaps(
            {"bbox": [44.0, 44.0, 45.0, 45.0]}, bbox))

    def test_single_dem_tile_is_not_merged(self):
        from unittest import mock

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            tile = config.terrain_input_dir / "N42E044.hgt"
            tile.write_bytes(b"dem")
            config.project_dir.joinpath("crop.geojson").write_text(
                "{}", encoding="utf-8"
            )
            gdal = mock.Mock()
            gdal.WarpOptions.side_effect = lambda **options: options

            def warp(output, *args, **kwargs):
                Path(output).write_bytes(b"raster")
                return mock.Mock()

            gdal.Warp.side_effect = warp
            messages = []
            with mock.patch.object(
                terrain, "_gdal", return_value=(gdal, None, None)
            ):
                terrain.build_dem(config, BBox(44.7, 42.7, 44.8, 42.8), messages.append)
            gdal.BuildVRT.assert_not_called()
            self.assertEqual(gdal.Warp.call_args_list[0].args[1], str(tile))
            self.assertFalse(any("Merging" in message for message in messages))

    def test_dem_is_built_without_projected_copy(self):
        """Копия DEM в EPSG:3857 не нужна и убирается из старых проектов."""
        from unittest import mock

        from osgeo import gdal, osr

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            tile = config.terrain_input_dir / "N42E044.tif"
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(tile), 20, 20, 1, gdal.GDT_Float32
            )
            dataset.SetGeoTransform((44.7, 0.001, 0, 42.8, 0, -0.001))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            dataset.SetProjection(srs.ExportToWkt())
            dataset.GetRasterBand(1).Fill(1000)
            dataset = None
            config.project_dir.joinpath("crop.geojson").write_text(
                '{"type":"FeatureCollection","features":[{"type":"Feature",'
                '"properties":{},"geometry":{"type":"Polygon","coordinates":'
                '[[[44.7,42.78],[44.72,42.78],[44.72,42.8],'
                '[44.7,42.8],[44.7,42.78]]]}}]}',
                encoding="utf-8",
            )
            bbox = BBox(44.7, 42.78, 44.72, 42.8)
            with mock.patch.object(gdal, "Warp", wraps=gdal.Warp) as warp:
                terrain.build_dem(config, bbox)
                self.assertEqual(warp.call_count, 1)
                self.assertTrue((config.raster_dir / "merged_dem.tif").exists())
                self.assertFalse(
                    (config.raster_dir / "merged_dem_3857.tif").exists()
                )

                stale = config.raster_dir / "merged_dem_3857.tif"
                marker = config.raster_dir / "merged_dem_3857.tif.sha256"
                stale.write_bytes(b"old")
                marker.write_text("old", encoding="ascii")
                terrain.build_dem(config, bbox)
                self.assertEqual(warp.call_count, 2)
                self.assertFalse(stale.exists())
                self.assertFalse(marker.exists())

    def test_download_srtm_uses_cache(self):
        from qgis_xtopo.core import terrain

        bbox = BBox(37.5, 55.7, 37.7, 55.8)
        tile = terrain.srtm_tile_names(bbox)[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            destination = root / "input_terrain"
            cached = terrain._cached_tile(cache, tile)
            cached.parent.mkdir(parents=True, exist_ok=True)
            payload = b"cached tile" + b"\0" * (1201 * 1201 * 2 - 11)
            cached.write_bytes(payload)
            messages = []
            terrain.download_srtm(
                bbox,
                destination,
                progress=messages.append,
                cache_dir=cache,
            )
            target = destination / f"{tile}.hgt"
            self.assertTrue(target.exists())
            self.assertEqual(target.stat().st_size, len(payload))
            self.assertEqual(target.read_bytes()[:11], b"cached tile")
            self.assertTrue(any("cached" in item for item in messages))

    def test_download_srtm_skips_ocean_tiles(self):
        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            destination = root / "input_terrain"
            land = terrain.dem_sources.tile_name(0, 0)
            cached = terrain._cached_tile(cache, land)
            cached.parent.mkdir(parents=True, exist_ok=True)
            payload = b"cached tile" + b"\0" * (1201 * 1201 * 2 - 11)
            cached.write_bytes(payload)

            terrain.download_srtm(
                BBox(0.0, 0.0, 2.0, 1.0),
                destination,
                cache_dir=cache,
                required_tiles={(0, 0)},
            )
            self.assertEqual(
                sorted(path.name for path in destination.iterdir()),
                [f"{land}.hgt"],
            )

    def test_cache_dir_is_shared_between_projects(self):
        from qgis_xtopo.core.config import Config

        config = Config(qgis_projects_dir="/tmp/projects")
        self.assertEqual(
            config.terrain_cache_dir,
            Path("/tmp/projects") / "qgisxtopo-cache" / "srtm",
        )

    def test_contours_are_cut_by_water(self):
        from osgeo import ogr, osr

        ogr.RegisterAll()
        from qgis_xtopo.core.terrain import _subtract_water_from_layer

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        with tempfile.TemporaryDirectory() as directory:
            water_path = Path(directory) / "water.geojson"
            water_dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(str(water_path))
            water_layer = water_dataset.CreateLayer("water", srs, ogr.wkbPolygon)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(water_layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            water_layer.CreateFeature(feature)
            water_dataset = None

            target_srs = srs.Clone()
            target_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            dataset = ogr.GetDriverByName("Memory").CreateDataSource("contours")
            layer = dataset.CreateLayer("isolines", target_srs, ogr.wkbLineString)
            layer.CreateField(ogr.FieldDefn("ELEV", ogr.OFTInteger))
            for elevation, points in (
                (100, ((-1, 0.5), (2, 0.5))),
                (200, ((0.2, 0.2), (0.8, 0.8))),
                (300, ((2, 2), (3, 3))),
            ):
                line = ogr.Geometry(ogr.wkbLineString)
                for x, y in points:
                    line.AddPoint(x, y)
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("ELEV", elevation)
                feature.SetGeometry(line)
                layer.CreateFeature(feature)

            changed = _subtract_water_from_layer(layer, [water_path], target_srs)
            self.assertEqual(changed, 2)
            self.assertEqual(layer.GetFeatureCount(), 3)
            geometries = {}
            for feature in layer:
                geometries.setdefault(feature.GetField("ELEV"), []).append(
                    feature.GetGeometryRef().Clone()
                )
            self.assertNotIn(200, geometries)
            self.assertEqual(len(geometries[100]), 2)
            self.assertAlmostEqual(
                sum(geometry.Length() for geometry in geometries[100]), 2.0
            )
            self.assertAlmostEqual(geometries[300][0].Length(), 2 ** 0.5)


    def test_water_subtraction_can_limit_to_touched_sources(self):
        """Обзорный слой проверяет воду только по обрезанным линиям."""
        from osgeo import ogr, osr

        ogr.RegisterAll()
        from qgis_xtopo.core.terrain import _subtract_water_from_layer

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        with tempfile.TemporaryDirectory() as directory:
            water_path = Path(directory) / "water.geojson"
            water_dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                str(water_path)
            )
            water_layer = water_dataset.CreateLayer(
                "water", srs, ogr.wkbPolygon
            )
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(water_layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            water_layer.CreateFeature(feature)
            water_dataset = None

            def make_layer():
                dataset = ogr.GetDriverByName("Memory").CreateDataSource(
                    "contours"
                )
                layer = dataset.CreateLayer(
                    "isolines", srs, ogr.wkbLineString
                )
                layer.CreateField(ogr.FieldDefn("ID", ogr.OFTInteger))
                layer.CreateField(ogr.FieldDefn("SRC", ogr.OFTInteger))
                for index, points in enumerate((
                    ((-1, 0.5), (2, 0.5)),
                    ((0.2, 0.2), (0.8, 0.8)),
                    ((2, 2), (3, 3)),
                )):
                    line = ogr.Geometry(ogr.wkbLineString)
                    for x, y in points:
                        line.AddPoint(x, y)
                    item = ogr.Feature(layer.GetLayerDefn())
                    item.SetField("ID", index)
                    item.SetField("SRC", index)
                    item.SetGeometry(line)
                    layer.CreateFeature(item)
                return dataset, layer

            detail_dataset, detail = make_layer()
            touched = set()
            changed = _subtract_water_from_layer(
                detail, [water_path], srs, touched_out=touched
            )
            self.assertEqual(changed, 2)
            self.assertEqual(touched, {0, 1})

            overview_dataset, overview = make_layer()
            changed = _subtract_water_from_layer(
                overview, [water_path], srs, only_keys={0}
            )
            self.assertEqual(changed, 1)
            geometries = {
                feature.GetField("SRC"): feature.GetGeometryRef().Clone()
                for feature in overview
            }
            self.assertAlmostEqual(geometries[1].Length(), 2 ** 0.5 * 0.6)

    def test_parallel_water_subtraction_matches_sequential(self):
        """Потоковая резка даёт те же линии, что и последовательная."""
        from osgeo import ogr, osr

        ogr.RegisterAll()
        from qgis_xtopo.core.terrain import _subtract_water_from_layer

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        with tempfile.TemporaryDirectory() as directory:
            water_path = Path(directory) / "water.geojson"
            water_dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                str(water_path)
            )
            water_layer = water_dataset.CreateLayer(
                "water", srs, ogr.wkbPolygon
            )
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(water_layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            water_layer.CreateFeature(feature)
            water_dataset = None

            def make_layer():
                dataset = ogr.GetDriverByName("Memory").CreateDataSource(
                    "contours"
                )
                layer = dataset.CreateLayer(
                    "isolines", srs, ogr.wkbLineString
                )
                layer.CreateField(ogr.FieldDefn("ID", ogr.OFTInteger))
                for index in range(600):
                    y = -0.5 + index * 0.0025
                    line = ogr.Geometry(ogr.wkbLineString)
                    line.AddPoint(-1, y)
                    line.AddPoint(2, y)
                    item = ogr.Feature(layer.GetLayerDefn())
                    item.SetField("ID", index)
                    item.SetGeometry(line)
                    layer.CreateFeature(item)
                return dataset, layer

            def run(max_workers):
                dataset, layer = make_layer()
                touched = set()
                changed = _subtract_water_from_layer(
                    layer, [water_path], srs, touched_out=touched,
                    max_workers=max_workers,
                )
                geometries = [
                    item.GetGeometryRef().ExportToWkb()
                    for item in layer
                    if item.GetGeometryRef() is not None
                ]
                dataset = None
                return changed, touched, sorted(geometries)

            self.assertEqual(run(1), run(0))

    def test_contours_are_cut_by_intermittent_water(self):
        """По пересыхающей воде (intermittent=yes) изолинии тоже режутся.

        Без этого срезания контуры шли по площади сухих озёр — например,
        по relation/3969167 (Chott el Djerid).
        """
        import numpy
        from osgeo import gdal, ogr, osr

        ogr.RegisterAll()
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.terrain import generate_isolines

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            config.isolines_step = 10

            # Пересыхающее озеро: полоса поперёк склона.
            water_path = config.vector_dir / "water_intermittent.sqlite"
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(water_path))
            layer = dataset.CreateLayer("water_intermittent", srs, ogr.wkbPolygon)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0.55, 0.0), (1.45, 0.0), (1.45, 4.0), (0.55, 4.0), (0.55, 0.0)):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None

            # Склон: высоты растут с запада на восток.
            size = 40
            array = numpy.zeros((size, size), dtype="float32")
            for column in range(size):
                array[:, column] = column * 10.0 + 3.0
            raster = gdal.GetDriverByName("GTiff").Create(
                str(config.raster_dir / "merged_dem.tif"), size, size, 1, gdal.GDT_Float32
            )
            raster.SetGeoTransform((0.0, 0.1, 0.0, 4.0, 0.0, -0.1))
            raster.SetProjection(srs.ExportToWkt())
            raster.GetRasterBand(1).WriteArray(array)
            raster.FlushCache()
            raster = None

            generate_isolines(config, BBox(0.0, 0.0, 4.0, 4.0))

            result = ogr.Open(str(config.vector_dir / "isolines_full.sqlite"))
            contours = [
                feature.GetGeometryRef().Clone() for feature in result.GetLayer(0)
            ]
            result = None
            self.assertTrue(contours)
            water = ogr.CreateGeometryFromWkt(
                "POLYGON ((0.55 0, 1.45 0, 1.45 4, 0.55 4, 0.55 0))"
            )
            for contour in contours:
                self.assertFalse(contour.Intersects(water))

    def test_download_srtm_reports_speed(self):
        import gzip
        from unittest import mock

        from qgis_xtopo.core import terrain

        payload = gzip.compress(b"0" * (1201 * 1201 * 2))

        class FakeResponse:
            def __init__(self, data):
                self._data = data
                self._position = 0

            def read(self, size):
                chunk = self._data[self._position:self._position + size]
                self._position += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *arguments):
                return False

        original = terrain._Speed
        messages = []
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                terrain.urllib.request, "urlopen",
                return_value=FakeResponse(payload),
            ):
                with mock.patch.object(
                    terrain, "_Speed", lambda: original(window=0.0)
                ):
                    terrain.download_srtm(
                        BBox(44.7, 42.7, 44.8, 42.8),
                        Path(directory),
                        status=messages.append,
                    )
            self.assertTrue((Path(directory) / "N42E044.hgt").exists())
        self.assertTrue(messages)
        self.assertIn("МБ/с", messages[-1])
        self.assertIn("Загрузка рельефа", messages[-1])

    def test_speed_meter_counts_bytes(self):
        import time as time_module

        from qgis_xtopo.core.terrain import _Speed

        meter = _Speed(window=0.0)
        self.assertTrue(meter.add(1048576))
        self.assertEqual(meter.total, 1048576)
        self.assertGreater(meter.speed, 0)
        meter2 = _Speed(window=60.0)
        self.assertFalse(meter2.add(1024))
        self.assertEqual(meter2.speed, 0.0)

    def test_speed_guard_marks_slow_download(self):
        """Нулевой прирост файлов слоя за окно — набор слишком медленный."""
        from qgis_xtopo.core import terrain

        size = [0]
        guard = terrain._SpeedGuard(
            measure=lambda: size[0], window=0.0, threshold=1024
        )
        self.assertTrue(guard.check())
        self.assertIn("КБ/с", guard.reason())

    def test_speed_guard_accepts_fast_download(self):
        from qgis_xtopo.core import terrain

        size = [0]
        guard = terrain._SpeedGuard(
            measure=lambda: size[0], window=0.0, threshold=1024
        )
        size[0] = 10 * 1024
        self.assertFalse(guard.check())
        self.assertFalse(guard.slow)

    def test_speed_guard_counts_only_growth(self):
        """Уже записанные файлы слоя не засчитываются как скорость."""
        from qgis_xtopo.core import terrain

        size = [1024 * 1024]
        guard = terrain._SpeedGuard(
            measure=lambda: size[0], window=0.0, threshold=1024
        )
        size[0] += 2 * 1024
        self.assertFalse(guard.check())
        self.assertGreater(guard.speed, 1024)
        self.assertFalse(guard.slow)

    def test_speed_guard_counts_read_bytes(self):
        from qgis_xtopo.core import terrain

        guard = terrain._SpeedGuard(window=0.0, threshold=1024)
        with self.assertRaises(terrain.SlowDownload):
            guard.add(0)
        self.assertTrue(guard.slow)

    def test_speed_guard_ignores_wait_before_first_byte(self):
        """Ожидание сборки выреза не считается медленной загрузкой."""
        from unittest import mock

        from qgis_xtopo.core import download_speed

        clock = [0.0]
        guard = download_speed.SpeedGuard(window=60.0, threshold=1024)
        with mock.patch.object(
            download_speed.time, "monotonic",
            side_effect=lambda: clock[0],
        ):
            clock[0] = 120.0
            guard.add(16 * 1024)
        self.assertFalse(guard.slow)

    def test_speed_guard_trips_after_a_minute_of_slow_transfer(self):
        from unittest import mock

        from qgis_xtopo.core import download_speed

        clock = [0.0]
        guard = download_speed.SpeedGuard(
            window=60.0, threshold=100 * 1024
        )
        with mock.patch.object(
            download_speed.time, "monotonic",
            side_effect=lambda: clock[0],
        ):
            guard.add(1024)
            clock[0] = 61.0
            with self.assertRaises(download_speed.SlowDownload):
                guard.add(1024)
        self.assertTrue(guard.slow)

    def test_speed_guard_stays_silent_when_almost_done(self):
        """Остаток мал: сторож не считает источник медленным."""
        from qgis_xtopo.core import download_speed

        guard = download_speed.SpeedGuard(window=0.0, threshold=1024 ** 4)
        guard.add(1024, left=10, total=100)
        self.assertFalse(guard.slow)

    def test_near_completion_by_fraction(self):
        """Остаток меньше пятой части объёма — закачка почти закончена."""
        from qgis_xtopo.core import download_speed

        self.assertTrue(download_speed.near_completion(20, 100))
        self.assertFalse(download_speed.near_completion(21, 100))
        # Без известного объёма долю остатка посчитать нельзя.
        self.assertFalse(download_speed.near_completion(20, 0))

    def test_near_completion_by_time(self):
        """Остаток меньше 10 секунд по измеренной скорости."""
        from qgis_xtopo.core import download_speed

        self.assertTrue(download_speed.near_completion(50, 100, speed=5))
        self.assertFalse(download_speed.near_completion(50, 100, speed=4))
        self.assertTrue(download_speed.near_completion(50, 100, seconds=9))
        self.assertFalse(download_speed.near_completion(50, 100, seconds=11))

    def test_warp_remainder(self):
        """Остаток сборки растра известен по доле собранного."""
        from qgis_xtopo.core import terrain

        state = {"start": time.monotonic() - 600.0}
        left, seconds = terrain._warp_remainder(0.9, state)
        self.assertAlmostEqual(left, 0.1, 6)
        self.assertLess(seconds, 120.0)
        left, _seconds = terrain._warp_remainder(0.5, state)
        self.assertAlmostEqual(left, 0.5, 6)

    def test_glacier_isolines_are_clipped_by_glaciers(self):
        from osgeo import ogr, osr

        ogr.RegisterAll()
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.terrain import _generate_glacier_isolines

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()

            # Полигон ледника в отдельном слое
            glacier_path = config.vector_dir / "glacier.sqlite"
            driver = ogr.GetDriverByName("SQLite")
            glacier_dataset = driver.CreateDataSource(str(glacier_path))
            glacier_layer = glacier_dataset.CreateLayer("glacier", srs, ogr.wkbPolygon)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(glacier_layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            glacier_layer.CreateFeature(feature)
            glacier_dataset = None

            # Линии контуров
            shape_path = config.temp_dir / "isolines_full.shp"
            shape_dataset = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(
                str(shape_path)
            )
            layer = shape_dataset.CreateLayer("isolines", srs, ogr.wkbLineString)
            layer.CreateField(ogr.FieldDefn("ELEV", ogr.OFTInteger))
            for elevation, points in (
                (100, ((-1, 0.5), (2, 0.5))),
                (300, ((2, 2), (3, 3))),
            ):
                line = ogr.Geometry(ogr.wkbLineString)
                for x, y in points:
                    line.AddPoint(x, y)
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("ELEV", elevation)
                feature.SetGeometry(line)
                layer.CreateFeature(feature)
            shape_dataset = None

            messages = []
            result = _generate_glacier_isolines(
                config, shape_path, progress=messages.append
            )
            self.assertIsNotNone(result)
            self.assertTrue((config.vector_dir / "isolines_glacier.sqlite").exists())
            dataset = ogr.Open(str(result))
            clipped = dataset.GetLayer(0)
            self.assertEqual(clipped.GetFeatureCount(), 1)
            features = list(clipped)
            self.assertEqual(len(features), 1)
            self.assertEqual(features[0].GetField("ELEV"), 100)
            self.assertAlmostEqual(
                features[0].GetGeometryRef().Length(), 1.0, places=6
            )
            # Длина пересчитана после разрезания: 1° по широте 0.5°.
            self.assertAlmostEqual(
                features[0].GetField("len_m"), 111315.3, delta=50.0
            )
            self.assertTrue(any("Glacier" in item for item in messages))

            # Обычные изолинии на площади ледника убираются: там рисуются
            # ледниковые (синие).
            regular_path = config.vector_dir / "isolines_regular.sqlite"
            self.assertTrue(regular_path.exists())
            regular_dataset = ogr.Open(str(regular_path))
            regular = regular_dataset.GetLayer(0)
            regular_features = list(regular)
            # Контур 100 м: две части вне ледника; контур 300 м: целиком.
            self.assertEqual(len(regular_features), 3)
            lengths = sorted(
                feature.GetGeometryRef().Length() for feature in regular_features
            )
            self.assertAlmostEqual(lengths[0], 1.0, places=6)
            self.assertAlmostEqual(lengths[1], 1.0, places=6)
            self.assertAlmostEqual(lengths[2], 2 ** 0.5, places=6)
            regular_dataset = None

    def test_glacier_isolines_handle_multiline_intersection(self):
        """Контур, входящий в ледник дважды, даёт несколько отрезков.

        Пересечение возвращает MULTILINESTRING, части которого нельзя
        брать ссылкой на родителя: после его освобождения указатель
        становится недействительным и GDAL падает.
        """
        from osgeo import ogr, osr

        ogr.RegisterAll()
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.terrain import _generate_glacier_isolines

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()

            glacier_path = config.vector_dir / "glacier.sqlite"
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(glacier_path))
            layer = dataset.CreateLayer("glacier", srs, ogr.wkbPolygon)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((0, 0), (10, 0), (10, 10), (0, 10), (0, 0)):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None

            shape_path = config.temp_dir / "isolines_full.shp"
            dataset = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(str(shape_path))
            layer = dataset.CreateLayer("isolines", srs, ogr.wkbLineString)
            layer.CreateField(ogr.FieldDefn("ELEV", ogr.OFTInteger))
            # Линия входит в ледник, выходит и входит снова.
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y in ((-1, 2), (11, 2), (11, 8), (-1, 8)):
                line.AddPoint(x, y)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("ELEV", 100)
            feature.SetGeometry(line)
            layer.CreateFeature(feature)
            dataset = None

            result = _generate_glacier_isolines(config, shape_path)
            self.assertIsNotNone(result)
            dataset = ogr.Open(str(result))
            clipped = dataset.GetLayer(0)
            features = list(clipped)
            self.assertEqual(len(features), 2)
            lengths = sorted(round(item.GetGeometryRef().Length(), 6) for item in features)
            self.assertEqual(lengths, [10.0, 10.0])
            for item in features:
                self.assertEqual(item.GetField("ELEV"), 100)

    def test_glacier_isolines_skipped_without_glacier_layer(self):
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.terrain import _generate_glacier_isolines

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config(qgis_projects_dir=str(root / "projects"))
            config.ensure_directories()
            result = _generate_glacier_isolines(
                config, config.temp_dir / "missing.shp"
            )
            self.assertIsNone(result)
            self.assertFalse(
                (config.vector_dir / "isolines_glacier.sqlite").exists()
            )


class DemMissingCellsTest(unittest.TestCase):
    """Проверка неполного DEM не считает пустыми пограничные тайлы."""

    def test_tile_outside_raster_is_not_missing(self):
        import array

        from osgeo import gdal, osr

        from qgis_xtopo.core.terrain import _dem_missing_cells

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dem.tif"
            width = height = 40
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(path), width, height, 1, gdal.GDT_Int16
            )
            # Охват 9.5–10.5° по долготе: тайл 9 попадает в растр
            # краем, тайл 10 — целиком, тайл 11 лежит вне растра.
            dataset.SetGeoTransform((9.5, 0.025, 0, 60.5, 0, -0.025))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            dataset.SetProjection(srs.ExportToWkt())
            values = [[100] * width for _ in range(height)]
            for row in values:
                for column in range(20, width):
                    row[column] = -32768
            band = dataset.GetRasterBand(1)
            band.WriteRaster(
                0, 0, width, height,
                array.array(
                    "h", [v for row in values for v in row]
                ).tobytes(),
            )
            band.SetNoDataValue(-32768)
            dataset = None

            missing = _dem_missing_cells(
                str(path), {(59, 9), (59, 10), (59, 11)}
            )
            # Тайл 9 покрыт данными в своей части охвата, тайл 10 пуст,
            # тайл 11 растр вообще не задевает.
            self.assertEqual(missing, [(59, 10)])

    def test_projected_dem_uses_lon_lat_axis_order(self):
        """Проекционный DEM не путает широту и долготу при пересчёте."""
        import array

        from osgeo import gdal, osr

        from qgis_xtopo.core.terrain import _dem_missing_cells

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dem.tif"
            width = height = 100
            projected = osr.SpatialReference()
            projected.ImportFromEPSG(32639)
            projected.SetAxisMappingStrategy(
                osr.OAMS_TRADITIONAL_GIS_ORDER
            )
            geographic = osr.SpatialReference()
            geographic.ImportFromEPSG(4326)
            geographic.SetAxisMappingStrategy(
                osr.OAMS_TRADITIONAL_GIS_ORDER
            )
            change = osr.CoordinateTransformation(geographic, projected)
            east, north = change.TransformPoint(39.5, 45.5)[:2]
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(path), width, height, 1, gdal.GDT_Int16
            )
            dataset.SetGeoTransform(
                (east - 5000, 100, 0, north + 5000, 0, -100)
            )
            dataset.SetProjection(projected.ExportToWkt())
            band = dataset.GetRasterBand(1)
            band.WriteRaster(
                0, 0, width, height,
                array.array(
                    "h", [-32768] * (width * height)
                ).tobytes(),
            )
            band.SetNoDataValue(-32768)
            dataset = None

            missing = _dem_missing_cells(str(path), {(45, 39)})
            self.assertEqual(missing, [(45, 39)])


class GlacierIsolinesWaterTest(unittest.TestCase):
    """Изолинии ледников прерываются на воде, как и обычные.

    Синтетический склон: высоты растут с запада на восток, поэтому
    изолинии идут полосами с запада на восток.  Ледник занимает часть
    склона, вода — поперечную полосу, пересекающую и ледник, и обычные
    изолинии.
    """

    # Границы полос в координатах DEM.
    GLACIER = (1.0, 2.0)
    WATER = (1.2, 1.6)

    def _srs(self):
        from osgeo import osr

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return srs

    def _polygon(self, srs, x_from, x_to):
        """Полоса во всю высоту растра."""
        from osgeo import ogr

        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in (
            (x_from, 0.0), (x_to, 0.0), (x_to, 4.0), (x_from, 4.0), (x_from, 0.0)
        ):
            ring.AddPoint(x, y)
        polygon = ogr.Geometry(ogr.wkbPolygon)
        polygon.AddGeometry(ring)
        return polygon

    def _write_layer(self, path, srs, geometry):
        """Слой с одним полигоном."""
        from osgeo import ogr

        dataset = ogr.GetDriverByName("SQLite").CreateDataSource(str(path))
        layer = dataset.CreateLayer(path.stem, srs, ogr.wkbPolygon)
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(geometry)
        layer.CreateFeature(feature)
        dataset = None

    def _write_dem(self, config, srs, axis="x"):
        """Склон: высоты растут с запада на восток или с севера на юг."""
        import numpy
        from osgeo import gdal

        size = 40
        array = numpy.zeros((size, size), dtype="float32")
        if axis == "y":
            for row in range(size):
                array[row, :] = row * 10.0 + 3.0
        else:
            for column in range(size):
                array[:, column] = column * 10.0 + 3.0
        raster = gdal.GetDriverByName("GTiff").Create(
            str(config.raster_dir / "merged_dem.tif"), size, size, 1, gdal.GDT_Float32
        )
        raster.SetGeoTransform((0.0, 0.1, 0.0, 4.0, 0.0, -0.1))
        raster.SetProjection(srs.ExportToWkt())
        raster.GetRasterBand(1).WriteArray(array)
        raster.FlushCache()
        raster = None

    def _prepare(self, directory, water_name=None, axis="x"):
        """Проект со склоном, ледником и (по желанию) водой."""
        from qgis_xtopo.core.config import Config

        config = Config(qgis_projects_dir=str(Path(directory) / "projects"))
        config.ensure_directories()
        config.isolines_step = 10
        srs = self._srs()
        self._write_dem(config, srs, axis=axis)
        self._write_layer(
            config.vector_dir / "glacier.sqlite",
            srs,
            self._polygon(srs, *self.GLACIER),
        )
        if water_name:
            self._write_layer(
                config.vector_dir / water_name,
                srs,
                self._polygon(srs, *self.WATER),
            )
        return config, srs

    def _isolines(self, config, name):
        """Линии слоя изолиний."""
        from osgeo import ogr

        dataset = ogr.Open(str(config.vector_dir / name))
        layer = dataset.GetLayer(0)
        lines = [
            feature.GetGeometryRef().Clone()
            for feature in layer
            if feature.GetGeometryRef() is not None
            and not feature.GetGeometryRef().IsEmpty()
        ]
        dataset = None
        return lines

    def _length_inside(self, line, polygon):
        """Длина части линии внутри полигона."""
        outside = line.Difference(polygon)
        return line.Length() - (outside.Length() if outside is not None else 0.0)

    def _line_endpoints(self, config, name):
        """Концы незамкнутых линий слоя: (x, y, высота)."""
        from osgeo import ogr

        dataset = ogr.Open(str(config.vector_dir / name))
        layer = dataset.GetLayer(0)
        points = set()
        for feature in layer:
            geometry = feature.GetGeometryRef()
            if geometry is None or geometry.IsEmpty():
                continue
            elevation = round(feature.GetField("ELEV"), 6)
            parts = (
                [geometry.GetGeometryRef(index)
                 for index in range(geometry.GetGeometryCount())]
                if geometry.GetGeometryName() == "MULTILINESTRING"
                else [geometry]
            )
            for line in parts:
                if line is None or line.GetPointCount() < 2:
                    continue
                start = (line.GetX(0), line.GetY(0))
                end = (
                    line.GetX(line.GetPointCount() - 1),
                    line.GetY(line.GetPointCount() - 1),
                )
                if start == end:
                    continue
                for x, y in (start, end):
                    points.add((round(x, 6), round(y, 6), elevation))
        dataset = None
        return points

    def test_glacier_boundary_isolines_join_regular_lines(self):
        """Концы ледниковых изолиний совпадают с обычными на границе."""
        from qgis_xtopo.core.terrain import generate_isolines

        with tempfile.TemporaryDirectory() as directory:
            config, _srs = self._prepare(directory, axis="y")
            generate_isolines(config, BBox(0.0, 0.0, 4.0, 4.0))
            glacier = self._line_endpoints(config, "isolines_glacier.sqlite")
            regular = self._line_endpoints(config, "isolines_regular.sqlite")
            self.assertTrue(glacier)
            self.assertFalse(
                glacier - regular,
                "ледниковые изолинии не стыкуются с обычными",
            )

    def _assert_cut_by_water(self, water_name):
        from qgis_xtopo.core.terrain import generate_isolines

        with tempfile.TemporaryDirectory() as directory:
            config, srs = self._prepare(directory, water_name)
            generate_isolines(config, BBox(0.0, 0.0, 4.0, 4.0))

            water = self._polygon(srs, *self.WATER)
            for name in ("isolines_glacier.sqlite", "isolines_regular.sqlite"):
                lines = self._isolines(config, name)
                self.assertTrue(lines, f"пустой слой {name}")
                for line in lines:
                    self.assertLessEqual(
                        self._length_inside(line, water),
                        1e-9,
                        f"{name}: изолиния заходит на воду",
                    )

    def test_glacier_isolines_are_cut_by_water(self):
        """Постоянная вода режет и ледниковые изолинии."""
        self._assert_cut_by_water("water.sqlite")

    def test_glacier_isolines_are_cut_by_intermittent_water(self):
        """Пересыхающая вода режет и ледниковые изолинии."""
        self._assert_cut_by_water("water_intermittent.sqlite")

    def test_without_water_glacier_isolines_cross_the_band(self):
        """Контроль: без воды изолинии ледников шли бы через полосу.

        Показывает, что проверка выше не пустая: изолинии режет именно
        вода.
        """
        from qgis_xtopo.core.terrain import generate_isolines

        with tempfile.TemporaryDirectory() as directory:
            config, srs = self._prepare(directory)
            generate_isolines(config, BBox(0.0, 0.0, 4.0, 4.0))

            water = self._polygon(srs, *self.WATER)
            lines = self._isolines(config, "isolines_glacier.sqlite")
            self.assertTrue(lines)
            inside = sum(self._length_inside(line, water) for line in lines)
            self.assertGreater(inside, 0.1)


class DemSourceTest(unittest.TestCase):
    def test_tiles_do_not_include_upper_boundary(self):
        from qgis_xtopo.core import dem_sources

        self.assertEqual(
            dem_sources.tile_names(BBox(7.0, 45.9, 7.2, 46.0)),
            ["N45E007"],
        )
        self.assertEqual(
            dem_sources.tile_names(BBox(7.0, 46.0, 7.2, 46.1)),
            ["N46E007"],
        )

    def test_range_source_outside_coverage(self):
        from qgis_xtopo.core import dem_sources

        state = dem_sources._range_availability(
            dem_sources.source("srtm"), BBox(15.0, 78.0, 16.0, 79.0)
        )
        self.assertFalse(state.available)
        self.assertIn("вне покрытия", state.message)

    def test_stac_source_without_items(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        with mock.patch.object(dem_sources, "stac_items", return_value=[]):
            state = dem_sources._stac_availability(
                dem_sources.source("3dep"), BBox(7.0, 46.0, 8.0, 47.0),
                timeout=1,
            )
        self.assertFalse(state.available)
        self.assertEqual(state.total, 1)

    def test_stac_source_partial_coverage(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        item = {"bbox": [7.0, 46.0, 8.0, 47.0], "assets": {}}
        with mock.patch.object(dem_sources, "stac_items", return_value=[item]):
            state = dem_sources._stac_availability(
                dem_sources.source("cop30"),
                BBox(7.0, 45.9, 8.0, 46.9), timeout=1,
            )
        self.assertTrue(state.available)
        self.assertTrue(state.partial)
        self.assertEqual(state.total, 2)
        self.assertEqual(state.missing, 1)

    def test_stac_source_full_coverage(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        items = [
            {"bbox": [7.0, 46.0, 8.0, 47.0], "assets": {}},
            {"bbox": [7.0, 45.0, 8.0, 46.0], "assets": {}},
        ]
        with mock.patch.object(dem_sources, "stac_items", return_value=items):
            state = dem_sources._stac_availability(
                dem_sources.source("cop30"),
                BBox(7.0, 45.9, 8.0, 46.9), timeout=1,
            )
        self.assertTrue(state.available)
        self.assertFalse(state.partial)
        self.assertEqual(state.missing, 0)
        self.assertEqual(
            state.covered_tiles, frozenset({(45, 7), (46, 7)})
        )
        self.assertFalse(state.missing_tiles)

    def test_stac_source_keeps_missing_tiles(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        item = {"bbox": [7.0, 46.0, 8.0, 47.0], "assets": {}}
        with mock.patch.object(dem_sources, "stac_items", return_value=[item]):
            state = dem_sources._stac_availability(
                dem_sources.source("cop30"),
                BBox(7.0, 45.9, 8.0, 46.9), timeout=1,
            )
        self.assertEqual(state.covered_tiles, frozenset({(46, 7)}))
        self.assertEqual(state.missing_tiles, frozenset({(45, 7)}))

    def test_format_size(self):
        from qgis_xtopo.core import dem_sources

        self.assertIn("ГБ", dem_sources.format_size(2 * 1024 ** 3))
        self.assertIn("МБ", dem_sources.format_size(20 * 1024 ** 2))
        self.assertIn("КБ", dem_sources.format_size(2048))

    def test_fabdem_tile_url(self):
        from qgis_xtopo.core import dem_sources

        self.assertEqual(
            dem_sources.fabdem_tile_url(36, 36),
            "https://huggingface.co/buckets/links-ads/fabdem/resolve/tiles/"
            "N30E030-N40E040_FABDEM_V1-2/N36E036_FABDEM_V1-2.tif",
        )
        # Южное полушарие и западная долгота.
        self.assertEqual(
            dem_sources.fabdem_tile_url(-5, -5),
            "https://huggingface.co/buckets/links-ads/fabdem/resolve/tiles/"
            "S10W010-N00E000_FABDEM_V1-2/S05W005_FABDEM_V1-2.tif",
        )
        # У антимеридиана блок заканчивается на 180° и подписан «W180».
        self.assertEqual(
            dem_sources.fabdem_tile_url(71, 178),
            "https://huggingface.co/buckets/links-ads/fabdem/resolve/tiles/"
            "N70E170-N80W180_FABDEM_V1-2/N71E178_FABDEM_V1-2.tif",
        )

    def test_fabdem_source_is_registered(self):
        from qgis_xtopo.core import dem_sources

        item = dem_sources.source("fabdem")
        self.assertTrue(item.direct_tiles)
        self.assertEqual(item.datum, "EGM2008")
        self.assertIn("fabdem", dem_sources.SOURCE_KEYS)
        text, tooltip = dem_sources.describe("fabdem")
        self.assertIn("University of Bristol", text)
        self.assertIn("некоммерческое", tooltip)

    def test_fabdem_availability_uses_tile_files(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        with mock.patch.object(
            dem_sources, "tile_statuses",
            return_value={(45, 7): "missing", (46, 7): "ok"},
        ):
            state = dem_sources._direct_availability(
                dem_sources.source("fabdem"),
                BBox(7.0, 45.9, 8.0, 46.9), timeout=1,
            )
        self.assertTrue(state.available)
        self.assertTrue(state.partial)
        self.assertEqual(state.total, 2)
        self.assertEqual(state.covered_tiles, frozenset({(46, 7)}))
        self.assertEqual(state.missing_tiles, frozenset({(45, 7)}))

    def test_fabdem_availability_without_files(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        with mock.patch.object(
            dem_sources, "tile_statuses", return_value={(46, 7): "missing"}
        ):
            state = dem_sources._direct_availability(
                dem_sources.source("fabdem"),
                BBox(7.0, 46.0, 8.0, 47.0), timeout=1,
            )
        self.assertFalse(state.available)
        self.assertIn("нет данных", state.message)

    def test_fabdem_availability_network_error(self):
        """Молчащий хост — «не удалось проверить», а не «нет данных»."""
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        with mock.patch.object(
            dem_sources, "tile_statuses", return_value={(46, 7): "error"}
        ):
            state = dem_sources._direct_availability(
                dem_sources.source("fabdem"),
                BBox(7.0, 46.0, 8.0, 47.0), timeout=1,
            )
        self.assertTrue(state.available)
        self.assertFalse(state.checked)
        self.assertIn("не удалось проверить", state.message)

    def test_fabdem_outside_coverage(self):
        from qgis_xtopo.core import dem_sources

        state = dem_sources._direct_availability(
            dem_sources.source("fabdem"), BBox(15.0, 82.0, 16.0, 83.0),
            timeout=1,
        )
        self.assertFalse(state.available)
        self.assertIn("вне покрытия", state.message)

    def test_describe_shows_download_size(self):
        from qgis_xtopo.core import dem_sources

        state = dem_sources.Availability(
            available=True, checked=True,
            message="весь охват, тайлов: 1",
            size_bytes=1024 ** 3,
        )
        text, tooltip = dem_sources.describe("srtm", state)
        size = dem_sources.format_size(1024 ** 3)
        self.assertIn(f"к загрузке: {size}", text)
        self.assertIn(f"Будет скачано: {size}", tooltip)

    def test_preferred_source_ignores_ocean_tiles(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(-76.2538, 35.8625, -63.1295, 36.6597)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        land = frozenset({(35, -77), (35, -76), (36, -77), (36, -76)})
        availability = {
            "3dep": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
                missing_tiles=required - land,
            ),
            "alos": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
            ),
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
            ),
        }
        self.assertEqual(
            dem_sources.preferred_source(bbox, availability), "3dep"
        )
        shown = dem_sources.display_availability(
            "3dep", bbox, availability
        )
        self.assertFalse(shown.partial)
        self.assertIn("океан", shown.message)

    def test_preferred_source_ignores_ocean_tile_with_land_mask(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(-80.2101, 26.07, -79.1259, 26.6067)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        land = frozenset({(26, -81)})
        availability = {
            "3dep": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required,
                covered_tiles=land,
                missing_tiles=required - land,
            ),
            "alos": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        with mock.patch.object(
            dem_sources, "_world_map_land_tiles", return_value=land
        ):
            self.assertEqual(
                dem_sources.preferred_source(bbox, availability), "3dep"
            )
            shown = dem_sources.display_availability(
                "3dep", bbox, availability
            )
        self.assertIn("океан", shown.message)

    def test_world_map_land_mask_skips_ocean(self):
        from qgis_xtopo.core import dem_sources

        if dem_sources._world_map_path() is None:
            self.skipTest("QGIS world map is not available")
        bbox = BBox(-80.2101, 26.07, -79.1259, 26.6067)
        self.assertEqual(
            dem_sources._world_map_land_tiles(bbox),
            frozenset({(26, -81)}),
        )

    def test_world_map_land_area_skips_ocean(self):
        """Оценка рельефа должна видеть острова, а не целые тайлы."""
        from qgis_xtopo.core import dem_sources

        if dem_sources._world_map_path() is None:
            self.skipTest("QGIS world map is not available")
        bbox = BBox(-152.6578, -18.2298, -147.8138, -13.8628)
        area = dem_sources.land_area_km2(bbox)
        self.assertIsNotNone(area)
        # Таити и Муреа вместе — около 1,5 тыс. км², а не 90 тыс. км²
        # площади затронутых тайлов 1°×1°.
        self.assertTrue(1000 < area < 2000, area)
        self.assertEqual(
            dem_sources.land_area_km2(BBox(0.0, 0.0, 3.0, 2.0)), 0.0
        )

    def test_preferred_source_requires_land_coverage(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(-76.2538, 35.8625, -63.1295, 36.6597)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        land = frozenset({(35, -77), (35, -76), (36, -77), (36, -76)})
        covered = land - {(36, -77)}
        availability = {
            "3dep": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=covered,
                missing_tiles=required - covered,
            ),
            "alos": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
            ),
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
            ),
        }
        self.assertIsNone(dem_sources.preferred_source(bbox, availability))

    def test_preferred_source_without_land_mask_is_strict(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 45.9, 8.0, 46.9)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        partial = dem_sources.Availability(
            available=True, checked=True,
            required_tiles=required,
            covered_tiles=frozenset({(45, 7)}),
            missing_tiles=frozenset({(46, 7)}),
        )
        self.assertIsNone(
            dem_sources.preferred_source(bbox, {"3dep": partial})
        )
        full = dem_sources.Availability(
            available=True, checked=True,
            required_tiles=required, covered_tiles=required,
            message="весь охват",
        )
        self.assertEqual(
            dem_sources.preferred_source(bbox, {"3dep": full}), "3dep"
        )
        shown = dem_sources.display_availability(
            "3dep", bbox, {"3dep": full}
        )
        self.assertEqual(shown.message, "весь охват")

    def test_source_warning_only_for_other_sources(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 45.9, 8.0, 46.9)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "3dep": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
            "alos": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        self.assertIn(
            "3DEP", dem_sources.source_warning("srtm", bbox, availability)
        )
        self.assertEqual(
            dem_sources.source_warning("3dep", bbox, availability), ""
        )
        self.assertEqual(
            dem_sources.source_warning(
                dem_sources.MANUAL_SOURCE, bbox, availability
            ),
            "",
        )
        self.assertEqual(dem_sources.source_warning("srtm", bbox, {}), "")

    def test_auto_plan_land_only_skips_ocean_tiles(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(0.0, 0.0, 2.0, 1.0)
        availability = {
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                covered_tiles=frozenset({(0, 0), (0, 1)}),
            ),
        }
        with mock.patch.object(
            dem_sources, "_world_map_land_tiles",
            return_value=frozenset({(0, 1)}),
        ):
            plan = dem_sources.auto_plan(
                bbox, availability, priority=("cop30",), land_only=True,
            )
        self.assertEqual(plan, {(0, 1): "cop30"})

    def test_osm_land_tiles_keeps_atolls_missing_from_natural_earth(self):
        import json
        from types import SimpleNamespace

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coastline.ndjson"
            path.write_text(
                json.dumps({
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[0.5, 0.5], [1.5, 0.5]],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            source = SimpleNamespace(
                dataset=SimpleNamespace(
                    feature_files={"coastline": str(path)}
                )
            )
            self.assertEqual(
                terrain.osm_land_tiles(source, BBox(0.0, 0.0, 2.0, 1.0)),
                {(0, 0), (0, 1)},
            )

    def test_auto_plan_prefers_better_datasets(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "3dep": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
            "srtm": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        plan = dem_sources.auto_plan(bbox, availability, (46, 7))
        self.assertEqual(plan, {(46, 7): "3dep"})

    def test_auto_plan_falls_back_to_background(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        plan = dem_sources.auto_plan(bbox, availability, ())
        self.assertEqual(plan, {(46, 7): "cop30"})

    def test_auto_plan_sonny_wins_over_background(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        plan = dem_sources.auto_plan(bbox, availability, ((46, 7),))
        self.assertEqual(plan, {(46, 7): "sonny"})

    def test_auto_plan_priority_can_be_changed(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "3dep": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        plan = dem_sources.auto_plan(
            bbox, availability, ((46, 7),),
            priority=(dem_sources.SONNY_SOURCE, "cop30"),
        )
        self.assertEqual(plan, {(46, 7): "sonny"})

    def test_auto_plan_prefers_alos_in_mountains(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(85.0, 28.0, 86.0, 29.0)  # Непал
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("alos", "cop30")
        }
        plan = dem_sources.auto_plan(bbox, availability, ())
        self.assertEqual(plan, {(28, 85): "alos"})
        self.assertIn("alos", dem_sources.auto_priority(bbox))

    def test_auto_plan_keeps_copernicus_on_plains(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(70.0, 48.0, 71.0, 49.0)  # степь Казахстана, вне Sonny
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("alos", "cop30")
        }
        plan = dem_sources.auto_plan(bbox, availability, ())
        self.assertEqual(plan, {(48, 70): "cop30"})
        self.assertNotIn("alos", dem_sources.auto_priority(bbox))

    def test_auto_plan_prefers_fabdem_over_background(self):
        """На равнине FABDEM идёт фоном раньше Copernicus GLO-30."""
        from qgis_xtopo.core import dem_sources

        bbox = BBox(70.0, 48.0, 71.0, 49.0)  # степь Казахстана, вне Sonny
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("fabdem", "cop30")
        }
        plan = dem_sources.auto_plan(bbox, availability, ())
        self.assertEqual(plan, {(48, 70): "fabdem"})

    def test_auto_plan_prefers_alos_over_fabdem_in_mountains(self):
        """ALOS резче на склонах и остаётся выше FABDEM."""
        from qgis_xtopo.core import dem_sources

        bbox = BBox(85.0, 28.0, 86.0, 29.0)  # Непал
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("alos", "fabdem", "cop30")
        }
        plan = dem_sources.auto_plan(bbox, availability, ())
        self.assertEqual(plan, {(28, 85): "alos"})

    def test_auto_priority_puts_fabdem_above_glo30(self):
        from qgis_xtopo.core import dem_sources

        for order in (dem_sources.AUTO_PRIORITY, dem_sources.MOUNTAIN_PRIORITY):
            self.assertLess(
                order.index("fabdem"), order.index("cop30"),
                f"FABDEM должен идти раньше GLO-30: {order}",
            )
            self.assertLess(order.index("3dep"), order.index("fabdem"))
        self.assertLess(
            dem_sources.MOUNTAIN_PRIORITY.index("alos"),
            dem_sources.MOUNTAIN_PRIORITY.index("fabdem"),
        )

    def test_auto_coverage_checks_fabdem(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        seen = []

        def fake_check(item, bbox, timeout, sonny_tiles=(), force=False):
            seen.append(item.key)
            return dem_sources.Availability(available=True, checked=True)

        bbox = BBox(7.0, 45.0, 8.0, 46.0)
        with mock.patch.object(dem_sources, "_check_one", side_effect=fake_check):
            dem_sources.auto_coverage(bbox, sonny_tiles=((45, 7),))
        self.assertIn("fabdem", seen)

    def test_auto_attribution_includes_fabdem(self):
        from qgis_xtopo.core import dem_sources

        text = dem_sources.attribution_for(dem_sources.AUTO_SOURCE)
        self.assertIn("FABDEM", text)

    def test_sonny_wins_on_plains_too(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(9.0, 56.0, 10.0, 57.0)  # Дания, равнина
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("sonny", "alos", "cop30")
        }
        plan = dem_sources.auto_plan(bbox, availability, ((56, 9),))
        self.assertEqual(plan, {(56, 9): "sonny"})

    def test_auto_plan_keeps_3dep_and_sonny_above_alos(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)  # Швейцария, горы
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("3dep", "alos", "cop30")
        }
        self.assertEqual(
            dem_sources.auto_plan(bbox, availability, ()),
            {(46, 7): "3dep"},
        )
        availability.pop("3dep")
        self.assertEqual(
            dem_sources.auto_plan(bbox, availability, ((46, 7),)),
            {(46, 7): "sonny"},
        )

    def test_auto_availability_counts_alos(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(85.0, 28.0, 86.0, 29.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            )
            for key in ("alos", "cop30")
        }
        state = dem_sources.auto_availability(bbox, availability, ())
        self.assertIn("ALOS", state.message)
        self.assertNotIn("Copernicus", state.message)

    def test_auto_availability_counts_datasets(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        state = dem_sources.auto_availability(bbox, availability, ())
        self.assertTrue(state.available)
        self.assertIn("Copernicus GLO-30", state.message)

    def test_mixed_datum_warning_for_mosaic(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 45.9, 8.0, 46.9)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        availability = {
            "cop30": dem_sources.Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=required,
            ),
        }
        warning = dem_sources.source_warning(
            dem_sources.AUTO_SOURCE, bbox, availability, ((46, 7),)
        )
        self.assertIn("EGM2008", warning)
        self.assertEqual(
            dem_sources.source_warning(
                dem_sources.AUTO_SOURCE, bbox, availability, ()
            ),
            "",
        )

    def test_sonny_availability_from_catalogue(self):
        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        state = dem_sources.sonny_availability(bbox, ((46, 7),))
        self.assertTrue(state.available)
        self.assertFalse(state.partial)
        # Пустой список — это «ещё не загружен», а не «нет данных»:
        # набор остаётся доступным для выбора.
        empty = dem_sources.sonny_availability(bbox, ())
        self.assertTrue(empty.available)
        self.assertFalse(empty.checked)
        self.assertIn("не загружен", empty.message)

    def test_attribution_lists_mosaic_members(self):
        from qgis_xtopo.core import dem_sources

        attribution = dem_sources.attribution_for(dem_sources.AUTO_SOURCE)
        self.assertIn("Copernicus", attribution)
        self.assertIn("Sonny", attribution)
        keys = dem_sources.attribution_for_keys(["sonny"])
        self.assertEqual(keys, dem_sources.attribution_for("sonny"))

    def test_check_availability_adds_auto_mode(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        full = dem_sources.Availability(
            available=True, checked=True,
            required_tiles=required, covered_tiles=required,
        )

        def fake_stac(item, bbox, timeout=30, retries=2):
            return full

        with mock.patch.object(dem_sources, "_stac_availability", fake_stac):
            availability = dem_sources.check_availability(
                bbox, timeout=1, sonny_tiles=()
            )
        self.assertIn(dem_sources.AUTO_SOURCE, availability)
        self.assertTrue(availability[dem_sources.AUTO_SOURCE].available)
        # 3DEP имеет приоритет над остальными наборами.
        self.assertIn("3DEP", availability[dem_sources.AUTO_SOURCE].message)

    def test_failed_check_keeps_source_selectable(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        with mock.patch.object(
            dem_sources, "_stac_availability",
            side_effect=OSError("network is unreachable"),
        ):
            state = dem_sources._check_one(
                dem_sources.source("3dep"), bbox, timeout=1, force=True
            )
        # Ошибка сети — не повод отключать набор: он может скачаться,
        # когда сеть заработает.
        self.assertTrue(state.available)
        self.assertFalse(state.checked)
        self.assertIn("не удалось проверить", state.message)
        self.assertIn("кнопкой обновления", state.detail)

    def test_cop30_check_falls_back_to_direct_files(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        fallback = dem_sources.Availability(
            available=True, checked=True, message="по файлам",
            required_tiles=frozenset({(46, 7)}),
            covered_tiles=frozenset({(46, 7)}),
        )
        with mock.patch.object(
            dem_sources, "_stac_availability", side_effect=OSError("down"),
        ), mock.patch.object(
            dem_sources, "_cop30_file_availability", return_value=fallback,
        ):
            state = dem_sources._check_one(
                dem_sources.source("cop30"), bbox, timeout=1, force=True
            )
        self.assertIs(state, fallback)

    def test_availability_results_are_cached(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        full = dem_sources.Availability(
            available=True, checked=True,
            required_tiles=required, covered_tiles=required,
        )

        def fake_stac(item, bbox, timeout=30, retries=2):
            return full

        dem_sources.clear_check_cache()
        self.addCleanup(dem_sources.clear_check_cache)
        with mock.patch.object(
            dem_sources, "_stac_availability", side_effect=fake_stac
        ) as stac:
            dem_sources.check_availability(bbox, timeout=1)
            first = stac.call_count
            self.assertGreater(first, 0)
            dem_sources.check_availability(bbox, timeout=1)
            self.assertEqual(stac.call_count, first)
            dem_sources.check_availability(bbox, timeout=1, force=True)
            self.assertGreater(stac.call_count, first)

    def test_availability_checks_run_in_parallel(self):
        import time
        from unittest import mock

        from qgis_xtopo.core import dem_sources

        bbox = BBox(7.0, 46.0, 8.0, 47.0)

        def slow_check(item, bbox, timeout, sonny_tiles=(), force=False):
            time.sleep(0.2)
            return dem_sources.Availability(available=True, checked=True)

        dem_sources.clear_check_cache()
        self.addCleanup(dem_sources.clear_check_cache)
        with mock.patch.object(dem_sources, "_check_one", slow_check):
            started = time.monotonic()
            dem_sources.check_availability(bbox, timeout=1)
            elapsed = time.monotonic() - started
        # Последовательная проверка семи источников заняла бы 1,4 с.
        self.assertLess(elapsed, 0.8)

    def test_dns_answer_parser(self):
        import struct

        from qgis_xtopo.core import dem_sources

        query_id = 0x1234
        header = struct.pack("!HHHHHH", query_id, 0x8180, 1, 1, 0, 0)
        question = b"\x07example\x03com\x00" + struct.pack("!HH", 1, 1)
        answer = (
            b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4)
            + bytes([1, 2, 3, 4])
        )
        addresses = dem_sources._parse_dns_a(
            header + question + answer, query_id
        )
        self.assertEqual(addresses, ["1.2.3.4"])
        # Чужой идентификатор — ответ не наш.
        self.assertEqual(
            dem_sources._parse_dns_a(header + question + answer, 0x4321),
            [],
        )


class ReliefTypeTest(unittest.TestCase):
    """Встроенная сетка 1° определяет горные регионы для приоритета ALOS."""

    def test_himalaya_is_mountainous(self):
        from qgis_xtopo.core import relief

        self.assertTrue(relief.is_mountainous(BBox(85.0, 28.0, 86.0, 29.0)))

    def test_denmark_is_plain(self):
        from qgis_xtopo.core import relief

        self.assertFalse(relief.is_mountainous(BBox(9.0, 56.0, 10.0, 57.0)))

    def test_country_shares(self):
        from qgis_xtopo.core import relief

        # Турция, Кавказ и Швейцария — горные; Польша — нет.
        self.assertTrue(relief.is_mountainous(BBox(26.0, 36.0, 45.0, 42.0)))
        self.assertTrue(relief.is_mountainous(BBox(38.0, 40.0, 50.0, 44.0)))
        self.assertTrue(relief.is_mountainous(BBox(5.9, 45.8, 10.5, 47.8)))
        self.assertFalse(relief.is_mountainous(BBox(14.0, 49.0, 24.2, 54.9)))

    def test_tile_relief(self):
        from qgis_xtopo.core import relief

        self.assertGreater(relief.tile_relief(28, 85), relief.MOUNTAIN_RELIEF)
        self.assertLess(relief.tile_relief(56, 9), relief.MOUNTAIN_RELIEF)
        self.assertIsNone(relief.tile_relief(0, -140))  # Тихий океан


class SonnyDatasetTest(unittest.TestCase):
    def test_tile_names(self):
        from qgis_xtopo.core import sonny

        self.assertEqual(sonny.tile_from_name("N46E009.zip"), (46, 9))
        self.assertEqual(sonny.tile_from_name("N27W016.hgt"), (27, -16))
        self.assertEqual(sonny.tile_from_name("S21W030.zip"), (-21, -30))
        self.assertIsNone(sonny.tile_from_name("readme.txt"))
        self.assertEqual(sonny.tile_name(46, 9), "N46E009")
        self.assertEqual(sonny.tile_name(-21, -30), "S21W030")

    def test_catalogue_picks_finest_dataset(self):
        from qgis_xtopo.core import sonny

        catalogue = {
            "europe-1s": {"N46E009.zip": "id1", "N47E010.zip": "id4"},
            "at-05s": {"N46E009.zip": "id05"},
        }
        with tempfile.TemporaryDirectory() as directory:
            sonny.store_catalogue(catalogue, directory)
            tiles = sonny.catalogue_tiles(directory)
            assignment = sonny.assign_datasets(catalogue, tiles)
        self.assertEqual(tiles[(46, 9)], "at-05s")
        self.assertEqual(tiles[(47, 10)], "europe-1s")
        self.assertEqual(assignment[(46, 9)], "at-05s")

    def test_catalogue_skips_unknown_datasets(self):
        from qgis_xtopo.core import sonny

        catalogue = {
            "europe-1s": {"N46E009.zip": "id1"},
            "europe-3s": {"N47E010.zip": "id3"},
        }
        with tempfile.TemporaryDirectory() as directory:
            sonny.store_catalogue(catalogue, directory)
            tiles = sonny.catalogue_tiles(directory)
        self.assertEqual(tiles, {(46, 9): "europe-1s"})

    def test_catalogue_age_and_missing_cache(self):
        from qgis_xtopo.core import sonny

        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(sonny.catalogue_age_days(directory))
            sonny.store_catalogue({"europe-1s": {}}, directory)
            age = sonny.catalogue_age_days(directory)
        self.assertIsNotNone(age)
        self.assertLess(age, 1.0)

    def test_refresh_catalogue_honours_cancel(self):
        import threading

        from qgis_xtopo.core import sonny

        with tempfile.TemporaryDirectory() as directory:
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(InterruptedError):
                sonny.refresh_catalogue(directory, cancel=cancel)

    def test_tile_paths_report_tile_progress(self):
        """Загрузчик тайлов сообщает, сколько тайлов уже готово."""
        from unittest import mock

        from qgis_xtopo.core import sonny

        catalogue = {
            "europe-1s": {"N46E009.zip": "id1", "N47E010.zip": "id2"},
        }
        seen = []

        def fake_tile(dataset, file_id, name, folder, **_kwargs):
            path = Path(folder) / (name[:-4] + ".vrt")
            path.write_text("<VRT/>", encoding="utf-8")
            return path

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                sonny, "download_tile", side_effect=fake_tile
            ):
                sonny.tile_paths(
                    catalogue, directory, "europe-1s", [(46, 9), (47, 10)],
                    on_tile=lambda done, total: seen.append((done, total)),
                )
        self.assertEqual(seen, [(0, 2), (1, 2), (2, 2)])

    def test_sonny_layers_keep_dataset_when_tiles_are_left(self):
        """Остаток тайлов мал: набор не признаётся медленным."""
        from unittest import mock

        from qgis_xtopo.core import download_speed, sonny, terrain

        def fake_tile_paths(catalogue, tile_dir, dataset_key, tiles,
                            progress=None, cancel=None, on_bytes=None,
                            on_tile=None):
            if on_tile is not None:
                on_tile(0, 2)
                on_tile(2, 2)
            if on_bytes is not None:
                on_bytes(1024)
            return []

        def fast_guard():
            return download_speed.SpeedGuard(window=0.0, threshold=1024 ** 4)

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                sonny, "assign_datasets",
                return_value={(46, 9): "europe-1s"},
            ), mock.patch.object(
                sonny, "tile_paths", side_effect=fake_tile_paths
            ), mock.patch.object(
                terrain, "_SpeedGuard", side_effect=fast_guard
            ):
                layers = terrain._sonny_layers(
                    {(46, 9)}, {}, Path(directory), BBox(0, 0, 1, 1), 10, 10,
                    Path(directory) / "out",
                )
        self.assertEqual(layers, [])

    def test_sonny_layers_drop_dataset_when_many_tiles_are_left(self):
        """Остаток тайлов велик: медленный набор всё же меняется."""
        from unittest import mock

        from qgis_xtopo.core import download_speed, sonny, terrain

        def fake_tile_paths(catalogue, tile_dir, dataset_key, tiles,
                            progress=None, cancel=None, on_bytes=None,
                            on_tile=None):
            if on_tile is not None:
                on_tile(0, 10)
            if on_bytes is not None:
                on_bytes(1024)
            return []

        def fast_guard():
            return download_speed.SpeedGuard(window=0.0, threshold=1024 ** 4)

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                sonny, "assign_datasets",
                return_value={(46, 9): "europe-1s"},
            ), mock.patch.object(
                sonny, "tile_paths", side_effect=fake_tile_paths
            ), mock.patch.object(
                terrain, "_SpeedGuard", side_effect=fast_guard
            ):
                with self.assertRaises(terrain.SlowDownload):
                    terrain._sonny_layers(
                        {(46, 9)}, {}, Path(directory), BBox(0, 0, 1, 1), 10,
                        10, Path(directory) / "out",
                    )

    def test_hgt_vrt_is_reused_until_hgt_changes(self):
        import os

        from qgis_xtopo.core import sonny

        with tempfile.TemporaryDirectory() as directory:
            hgt = Path(directory) / "N47E011.hgt"
            hgt.write_bytes(b"\x00" * 18)  # 3×3 int16
            vrt = sonny.hgt_vrt(hgt, 0.5 / 3600.0, 3)
            before = vrt.stat()
            again = sonny.hgt_vrt(hgt, 0.5 / 3600.0, 3)
            after = again.stat()
            self.assertEqual(vrt, again)
            # Свежий VRT не перезаписывается: параллельный рендер соседних
            # тайлов не должен заставать файл в момент записи.
            self.assertEqual(before.st_ino, after.st_ino)
            self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)
            # Новый .hgt (скачали заново) требует нового VRT.
            os.utime(hgt, (before.st_atime + 10, before.st_mtime + 10))
            sonny.hgt_vrt(hgt, 0.5 / 3600.0, 3)
            self.assertNotEqual(vrt.stat().st_ino, before.st_ino)

    def test_hgt_vrt_matches_srtm_georeferencing(self):
        import numpy
        from osgeo import gdal

        from qgis_xtopo.core import sonny

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hgt = root / "N47E011.hgt"
            values = numpy.arange(
                7201 * 7201, dtype=">i2"
            ).reshape(7201, 7201)
            values.tofile(str(hgt))
            vrt = sonny.hgt_vrt(hgt, 0.5 / 3600.0, 7201)
            dataset = gdal.Open(str(vrt))
            transform = dataset.GetGeoTransform()
            array = dataset.GetRasterBand(1).ReadAsArray()
            size = dataset.RasterXSize
            dataset = None
        step = 0.5 / 3600.0
        self.assertEqual(size, 7201)
        self.assertAlmostEqual(transform[0], 11.0 - step / 2.0, 9)
        self.assertAlmostEqual(transform[3], 48.0 + step / 2.0, 9)
        self.assertAlmostEqual(transform[1], step, 12)
        self.assertEqual(array[0, 0], 0)
        self.assertEqual(array[1, 2], 7201 + 2)


class PrepareTerrainSplitTest(unittest.TestCase):
    def _config(self, directory):
        from osgeo import gdal, osr

        from qgis_xtopo.core.config import Config

        config = Config(qgis_projects_dir=directory)
        config.ensure_directories()
        config.generate_terrain = True
        config.generate_terrain_hillshade_slope = False
        config.generate_terrain_isolines = True
        config.isolines_step = 50
        config.terrain_source = "manual"
        config.terrain_src_dir = Path(directory) / "dem_src"
        config.terrain_src_dir.mkdir()
        tile = config.terrain_src_dir / "N42E044.tif"
        dataset = gdal.GetDriverByName("GTiff").Create(
            str(tile), 40, 40, 1, gdal.GDT_Float32
        )
        dataset.SetGeoTransform((44.7, 0.001, 0, 42.8, 0, -0.001))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        dataset.SetProjection(srs.ExportToWkt())
        # Наклонная плоскость: у горизонталей 50 м есть что провести.
        import array

        rows = array.array(
            "f",
            [
                100.0 + row * 0.4 + column * 0.01
                for row in range(40)
                for column in range(40)
            ],
        )
        dataset.GetRasterBand(1).WriteRaster(
            0, 0, 40, 40, rows.tobytes()
        )
        dataset = None
        config.project_dir.joinpath("crop.geojson").write_text(
            '{"type":"FeatureCollection","features":[{"type":"Feature",'
            '"properties":{},"geometry":{"type":"Polygon","coordinates":'
            '[[[44.7,42.78],[44.72,42.78],[44.72,42.8],'
            '[44.7,42.8],[44.7,42.78]]]}}]}',
            encoding="utf-8",
        )
        return config

    def test_raster_then_isolines_and_cache(self):
        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            bbox = BBox(44.7, 42.78, 44.72, 42.8)
            messages = []
            dem_key = terrain.prepare_terrain_raster(
                config, bbox, messages.append
            )
            self.assertIsNotNone(dem_key)
            self.assertTrue(
                (config.raster_dir / "merged_dem.tif").exists()
            )
            terrain.prepare_terrain_isolines(
                config, bbox, dem_key, messages.append
            )
            self.assertTrue(
                (config.vector_dir / "isolines_regular.sqlite").exists()
            )
            # Повторный прогон берёт оба кэша и ничего не считает.
            messages.clear()
            dem_key2 = terrain.prepare_terrain_raster(
                config, bbox, messages.append
            )
            self.assertEqual(dem_key2, dem_key)
            self.assertIn(
                "Использован кэш рельефа: повторная обработка не требуется",
                messages,
            )
            terrain.prepare_terrain_isolines(
                config, bbox, dem_key2, messages.append
            )
            self.assertIn(
                "Использован кэш изолиний: повторная обработка не требуется",
                messages,
            )

    def test_second_run_does_not_touch_source(self):
        """Подсказка кэша отменяет копирование исходных тайлов."""
        from unittest import mock

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            bbox = BBox(44.7, 42.78, 44.72, 42.8)
            key = terrain.prepare_terrain_raster(
                config, bbox, lambda message: None
            )
            with mock.patch.object(
                terrain, "copy_dem_tiles",
                side_effect=AssertionError("источник не должен читаться"),
            ):
                messages = []
                second = terrain.prepare_terrain_raster(
                    config, bbox, messages.append
                )
            self.assertEqual(second, key)
            self.assertIn(
                "Использован кэш рельефа: повторная обработка не требуется",
                messages,
            )

    def test_wrapper_matches_split(self):
        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            bbox = BBox(44.7, 42.78, 44.72, 42.8)
            terrain.prepare_terrain(config, bbox, lambda message: None)
            self.assertTrue(
                (config.raster_dir / "merged_dem.tif").exists()
            )
            self.assertTrue(
                (config.vector_dir / "isolines_regular.sqlite").exists()
            )

    def test_water_mask_keeps_land_depression(self):
        """Затопленные тайлы не качаются, впадина на суше остаётся."""
        import array

        from osgeo import gdal, ogr, osr

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            config.generate_terrain_hillshade_slope = True
            bbox = BBox(44.7, 42.78, 44.72, 42.8)
            tile = config.terrain_src_dir / "N42E044.tif"
            dataset = gdal.Open(str(tile), gdal.GA_Update)
            band = dataset.GetRasterBand(1)
            values = band.ReadAsArray().astype("float32")
            values[:10, :] = -100.0
            values[15, 5] = -50.0
            band.WriteRaster(
                0, 0, values.shape[1], values.shape[0],
                array.array("f", values.ravel()).tobytes(),
            )
            dataset = None

            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            water = ogr.GetDriverByName("SQLite").CreateDataSource(
                str(config.vector_dir / "water_dissolved.sqlite")
            )
            layer = water.CreateLayer(
                "water_dissolved", srs, geom_type=ogr.wkbPolygon
            )
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(ogr.CreateGeometryFromWkt(
                "POLYGON((44.7 42.79,44.7 42.8,44.72 42.8,"
                "44.72 42.79,44.7 42.79))"
            ))
            layer.CreateFeature(feature)
            water = None

            terrain.prepare_terrain(
                config, bbox, lambda message: None,
                status=lambda message: None,
            )
            dataset = gdal.Open(str(config.raster_dir / "merged_dem.tif"))
            values = dataset.GetRasterBand(1).ReadAsArray()
            dataset = None
            valid = values[values != -32768]
            self.assertTrue((values[:8] == -32768).all())
            self.assertEqual(valid.min(), -50.0)
            self.assertGreater(valid.max(), 100.0)

            dataset = gdal.Open(str(config.raster_dir / "slope.tif"))
            band = dataset.GetRasterBand(1)
            self.assertEqual(band.GetNoDataValue(), 255.0)
            slope = band.ReadAsArray()
            dataset = None
            self.assertTrue((slope[:8] == 255).all())

            isolines = ogr.Open(
                str(config.vector_dir / "isolines_regular.sqlite")
            )
            layer = isolines.GetLayer(0)
            elevations = {
                feature.GetField("ELEV") for feature in layer
            }
            isolines = None
            self.assertNotIn(-100.0, elevations)


class Cop30FallbackTest(unittest.TestCase):
    def _config(self, directory):
        from qgis_xtopo.core.config import Config

        return Config(
            qgis_projects_dir=directory,
            project_name="demo",
            generate_terrain=True,
            terrain_source="cop30",
            download_terrain_tiles=True,
        )

    def test_full_coverage_uses_cog_path(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources, terrain

        bbox = BBox(7.0, 45.0, 8.0, 46.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        state = dem_sources.Availability(
            available=True, checked=True,
            required_tiles=required, covered_tiles=required,
        )
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            with mock.patch.object(
                dem_sources, "auto_coverage",
                return_value={"cop30": state, "srtm": state},
            ), mock.patch.object(
                terrain, "download_cog_dem",
                return_value=Path(directory) / "dem_cop30.tif",
            ) as cog, mock.patch.object(
                terrain, "download_auto_dem",
            ) as auto:
                used = terrain._download_cop30(config, bbox)
        self.assertEqual(used, ["cop30"])
        self.assertEqual(config.terrain_fallback, "")
        cog.assert_called_once()
        auto.assert_not_called()

    def test_partial_coverage_falls_back_to_srtm(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources, terrain

        bbox = BBox(7.0, 45.0, 9.0, 46.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        covered = frozenset({(45, 7)})
        state = dem_sources.Availability(
            available=True, checked=True,
            required_tiles=required, covered_tiles=covered,
            missing_tiles=required - covered,
        )

        def fake_auto(_bbox, _destination, **kwargs):
            kwargs["used"].extend(["srtm", "cop30"])
            kwargs["counts"].update({"srtm": 1, "cop30": 1})
            return Path(_destination) / "dem_auto.tif"

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            with mock.patch.object(
                dem_sources, "auto_coverage",
                return_value={"cop30": state, "srtm": state},
            ), mock.patch.object(
                terrain, "download_auto_dem", side_effect=fake_auto,
            ) as auto:
                used = terrain._download_cop30(config, bbox)
        self.assertEqual(used, ["srtm", "cop30"])
        self.assertIn("1 из 2", config.terrain_fallback)
        self.assertIn("SRTM v3", config.terrain_fallback)
        auto.assert_called_once()

    def test_unavailable_cop30_uses_srtm_only(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources, terrain

        bbox = BBox(7.0, 45.0, 9.0, 46.0)
        required = frozenset(dem_sources.tiles_for_bbox(bbox))
        state = dem_sources.Availability(
            available=False, checked=True,
            required_tiles=required,
        )

        def fake_auto(_bbox, _destination, **kwargs):
            kwargs["used"].append("srtm")
            kwargs["counts"].update({"srtm": 2})
            return Path(_destination) / "dem_auto.tif"

        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            with mock.patch.object(
                dem_sources, "auto_coverage",
                return_value={"cop30": state, "srtm": state},
            ), mock.patch.object(
                terrain, "download_auto_dem", side_effect=fake_auto,
            ):
                terrain._download_cop30(config, bbox)
        self.assertIn("недоступен", config.terrain_fallback)
        self.assertIn("SRTM v3", config.terrain_fallback)


class WarpRetryTest(unittest.TestCase):
    """Сетевой сбой при сборке растра не должен валить рельеф."""

    def test_retry_refreshes_signed_sources(self):
        from unittest import mock

        from qgis_xtopo.core import terrain

        calls = []

        class FakeGdal:
            @staticmethod
            def Warp(target, sources, options=None):
                calls.append(list(sources))
                if len(calls) < 3:
                    raise RuntimeError("CURL error: Operation timed out")
                return object()

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "dem.part"
            with mock.patch.object(terrain.time, "sleep", lambda seconds: None):
                result = terrain._warp_with_retry(
                    FakeGdal, target, ["old"], object(), "ALOS AW3D30",
                    progress=[].append, refresh=lambda: ["new", "fresh"],
                )
        self.assertIsNotNone(result)
        self.assertEqual(calls, [["old"], ["new", "fresh"], ["new", "fresh"]])

    def test_failure_reports_gdal_reason(self):
        from unittest import mock

        from qgis_xtopo.core import terrain

        class FakeGdal:
            @staticmethod
            def Warp(target, sources, options=None):
                raise RuntimeError("CURL error: Operation timed out")

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "dem.part"
            with mock.patch.object(terrain.time, "sleep", lambda seconds: None):
                with self.assertRaises(RuntimeError) as caught:
                    terrain._warp_with_retry(
                        FakeGdal, target, ["source"], object(), "ALOS AW3D30",
                    )
        self.assertIn("ALOS AW3D30", str(caught.exception))
        self.assertIn("Operation timed out", str(caught.exception))

    def test_slow_layer_aborts_warp_without_retry(self):
        """Медленный набор прерывает warp сразу, без повторных попыток."""
        from qgis_xtopo.core import terrain

        calls = []

        class FakeGdal:
            GDT_Int16 = 3

            @staticmethod
            def Open(source):
                return object()

            @staticmethod
            def WarpOptions(**options):
                return options

            @staticmethod
            def Warp(target, sources, options=None):
                calls.append(list(sources))
                options["callback"](0.01, "", None)
                return None

        with tempfile.TemporaryDirectory() as directory:
            guard = terrain._SpeedGuard(
                measure=lambda: 0, window=0.0, threshold=1024
            )
            with self.assertRaises(terrain.SlowDownload):
                terrain._warp_sources(
                    FakeGdal, ["/vsicurl/https://example.invalid/a.tif"],
                    terrain.BBox(0.0, 0.0, 1.0, 1.0), 10, 10,
                    Path(directory), "layer.tif", None, None, "тест",
                    guard=guard,
                )
        self.assertEqual(len(calls), 1)
        self.assertTrue(guard.slow)


class AutoMosaicTest(unittest.TestCase):
    def test_mosaic_grid_prefers_finest_that_fits(self):
        from qgis_xtopo.core import terrain

        resolution, width, height = terrain._mosaic_grid(
            1.0, 1.0, [1 / 3600.0, 1 / 10800.0]
        )
        self.assertAlmostEqual(resolution, 1 / 10800.0, 12)
        self.assertEqual(width, 10800)
        self.assertEqual(height, 10800)

    def test_mosaic_grid_reduces_large_extent(self):
        from qgis_xtopo.core import terrain

        resolution, width, height = terrain._mosaic_grid(
            10.0, 10.0, [1 / 3600.0, 1 / 10800.0]
        )
        self.assertLessEqual(width * height, terrain.MAX_DEM_PIXELS)
        self.assertGreater(resolution, 1 / 3600.0)

    def test_sonny_finest_dataset_reaches_mosaic_grid(self):
        """Sonny 0,5″ влияет на сетку мозаики, а не только на загрузку."""
        from unittest import mock

        from qgis_xtopo.core import dem_sources, sonny, terrain

        captured = {}

        def fake_grid(span_x, span_y, resolutions):
            captured["resolutions"] = list(resolutions)
            raise RuntimeError("stop")

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                dem_sources, "auto_plan", return_value={(46, 7): "sonny"}
            ), mock.patch.object(
                sonny, "load_catalogue",
                return_value={"at-05s": {"N46E007.zip": "id"}},
            ), mock.patch.object(
                sonny, "catalogue_tiles",
                return_value={(46, 7): "at-05s"},
            ), mock.patch.object(
                terrain, "_mosaic_grid", side_effect=fake_grid
            ):
                with self.assertRaises(RuntimeError):
                    terrain.download_auto_dem(
                        BBox(7.0, 46.0, 8.0, 47.0),
                        Path(directory) / "out", availability={},
                    )
        self.assertIn(0.5 / 3600.0, captured["resolutions"])

    def test_cells_window_covers_tiles(self):
        from qgis_xtopo.core import terrain

        window = terrain._cells_window({(46, 7), (46, 8), (47, 7)})
        self.assertEqual(window.lon_min, 7.0)
        self.assertEqual(window.lon_max, 9.0)
        self.assertEqual(window.lat_min, 46.0)
        self.assertEqual(window.lat_max, 48.0)

    def test_mosaic_layers_keep_priority(self):
        """Данные более позднего слоя перекрывают более ранний."""
        import numpy
        from osgeo import gdal, osr

        from qgis_xtopo.core import terrain

        def make(path, value, nodata=None):
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(path), 10, 10, 1, gdal.GDT_Float32
            )
            dataset.SetGeoTransform((7.0, 0.01, 0, 47.0, 0, -0.01))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            dataset.SetProjection(srs.ExportToWkt())
            band = dataset.GetRasterBand(1)
            if nodata is not None:
                band.SetNoDataValue(nodata)
            band.WriteArray(numpy.full((10, 10), value, dtype="float32"))
            dataset = None

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            background = root / "background.tif"
            overlay = root / "overlay.tif"
            make(background, 100.0)
            make(overlay, 250.0)
            bounds = terrain.BBox(7.0, 46.9, 7.1, 47.0)
            gdal, _o, _s = terrain._gdal()
            merged = terrain._write_layer(
                gdal, [str(background), str(overlay)], bounds, 10, 10,
                root, "merged.tif", None, None, "тест",
            )
            dataset = gdal.Open(str(merged))
            array = dataset.GetRasterBand(1).ReadAsArray()
            dataset = None
        self.assertEqual(array[0, 0], 250.0)

    def test_mosaic_layer_keeps_background_where_overlay_is_empty(self):
        """Пустота в верхнем слое не затирает данные нижнего."""
        import numpy
        from osgeo import gdal, osr

        from qgis_xtopo.core import terrain
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            background = root / "background.tif"
            overlay = root / "overlay.tif"

            def make(path, array, nodata=None):
                dataset = gdal.GetDriverByName("GTiff").Create(
                    str(path), 10, 10, 1, gdal.GDT_Float32
                )
                dataset.SetGeoTransform((7.0, 0.01, 0, 47.0, 0, -0.01))
                srs = osr.SpatialReference()
                srs.ImportFromEPSG(4326)
                dataset.SetProjection(srs.ExportToWkt())
                band = dataset.GetRasterBand(1)
                if nodata is not None:
                    band.SetNoDataValue(nodata)
                band.WriteArray(array)
                dataset = None

            make(background, numpy.full((10, 10), 100.0, dtype="float32"))
            empty = numpy.full((10, 10), -32768.0, dtype="float32")
            empty[:, 5:] = 250.0
            make(overlay, empty, nodata=-32768)
            bounds = terrain.BBox(7.0, 46.9, 7.1, 47.0)
            gdal, _o, _s = terrain._gdal()
            merged = terrain._write_layer(
                gdal, [str(background), str(overlay)], bounds, 10, 10,
                root, "merged.tif", None, None, "тест",
            )
            dataset = gdal.Open(str(merged))
            array = dataset.GetRasterBand(1).ReadAsArray()
            dataset = None
        self.assertEqual(array[0, 0], 100.0)
        self.assertEqual(array[0, 9], 250.0)

    def test_auto_replaces_failed_source_with_srtm(self):
        """Сбой набора в авторежиме не валит рельеф: тайлы добирает SRTM."""
        from unittest import mock

        from qgis_xtopo.core import dem_sources, terrain

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            srtm = root / "layer_srtm.tif"
            srtm.write_bytes(b"tif")

            messages = []
            with mock.patch.object(
                dem_sources, "auto_plan", return_value={(46, 7): "alos"}
            ), mock.patch.object(
                terrain, "_cog_layer",
                side_effect=RuntimeError("CURL error: Operation timed out"),
            ), mock.patch.object(
                terrain, "_srtm_layer", return_value=srtm
            ):
                target = terrain.download_auto_dem(
                    BBox(7.0, 46.0, 8.0, 47.0), root / "out",
                    progress=messages.append, availability={},
                )
            self.assertTrue(target.exists())
        self.assertTrue(any(
            "ALOS AW3D30" in line and "CURL error" in line
            for line in messages
        ))

    def test_auto_slow_source_replaced_by_next_priority(self):
        """Медленный набор заменяется следующим по списку приоритета."""
        from unittest import mock

        from qgis_xtopo.core import dem_sources, sonny, terrain

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        covered = frozenset({(46, 7)})
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True, covered_tiles=covered
            )
            for key in ("3dep", "alos", "srtm")
        }
        calls = []
        messages = []

        def fake_layer(key, cells, bounds, width, height, destination, **_kw):
            calls.append(key)
            if key == "3dep":
                raise terrain.SlowDownload("80 КБ/с < 100 КБ/с")
            path = Path(destination) / f"layer_{key}.tif"
            path.write_bytes(b"tif")
            return path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(
                dem_sources, "auto_plan", return_value={(46, 7): "3dep"}
            ), mock.patch.object(
                sonny, "load_catalogue", return_value={}
            ), mock.patch.object(
                sonny, "catalogue_tiles", return_value={}
            ), mock.patch.object(
                terrain, "_cog_layer", side_effect=fake_layer
            ):
                used = []
                counts = {}
                target = terrain.download_auto_dem(
                    bbox, root / "out", progress=messages.append,
                    availability=availability, used=used, counts=counts,
                    required_tiles=frozenset({(46, 7)}),
                )
            self.assertTrue(target.exists())
        self.assertEqual(calls, ["3dep", "alos"])
        self.assertEqual(used, ["alos"])
        self.assertEqual(counts, {"alos": 1})
        text = "\n".join(messages)
        self.assertIn("3DEP", text)
        self.assertIn("слишком медленно", text)
        self.assertIn("ALOS AW3D30", text)
        self.assertIn("80 КБ/с", text)

    def test_auto_slow_source_switches_only_once(self):
        """После первого переключения сторож скорости больше не меняет набор."""
        from unittest import mock

        from qgis_xtopo.core import dem_sources, sonny, terrain

        bbox = BBox(7.0, 46.0, 8.0, 47.0)
        covered = frozenset({(46, 7)})
        availability = {
            key: dem_sources.Availability(
                available=True, checked=True, covered_tiles=covered
            )
            for key in ("3dep", "alos", "cop30", "srtm")
        }
        calls = []
        guards = []

        def fake_layer(key, cells, bounds, width, height, destination, **kw):
            calls.append(key)
            guards.append(kw.get("speed_guard"))
            if key == "3dep":
                raise terrain.SlowDownload("80 КБ/с < 100 КБ/с")
            path = Path(destination) / f"layer_{key}.tif"
            path.write_bytes(b"tif")
            return path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(
                dem_sources, "auto_plan", return_value={(46, 7): "3dep"}
            ), mock.patch.object(
                sonny, "load_catalogue", return_value={}
            ), mock.patch.object(
                sonny, "catalogue_tiles", return_value={}
            ), mock.patch.object(
                terrain, "_cog_layer", side_effect=fake_layer
            ):
                used = []
                counts = {}
                target = terrain.download_auto_dem(
                    bbox, root / "out",
                    availability=availability, used=used, counts=counts,
                    required_tiles=frozenset({(46, 7)}),
                )
            self.assertTrue(target.exists())
        self.assertEqual(calls, ["3dep", "alos"])
        self.assertEqual(guards, [True, False])
        self.assertEqual(used, ["alos"])
        self.assertEqual(counts, {"alos": 1})

    def test_slow_download_threshold_is_100_kb(self):
        from qgis_xtopo.core import terrain

        self.assertEqual(terrain.SLOW_DOWNLOAD_RATE, 100 * 1024)

    def test_slow_source_cells_follow_priority(self):
        """Тайлы медленного набора расходятся по следующим в списке."""
        from qgis_xtopo.core import terrain

        cells = {(46, 7), (46, 8)}
        coverage = {
            "alos": {(46, 7)},
            "cop30": {(46, 7), (46, 8)},
            "srtm": set(cells),
        }
        groups = {"3dep": set(cells)}
        pending = []
        moved, left = terrain._replace_slow_source(
            "3dep", cells, groups, coverage,
            ("3dep", "alos", "cop30", "srtm"), pending,
        )
        self.assertEqual(moved, {"alos": {(46, 7)}, "cop30": {(46, 8)}})
        self.assertEqual(left, set())
        self.assertEqual(pending, ["alos", "cop30"])
        self.assertEqual(groups["alos"], {(46, 7)})
        self.assertEqual(groups["cop30"], {(46, 8)})

    def test_slow_source_without_cover_left_to_srtm(self):
        from qgis_xtopo.core import terrain

        cells = {(46, 7)}
        moved, left = terrain._replace_slow_source(
            "3dep", cells, {"3dep": set(cells)}, {},
            ("3dep", "alos", "srtm"), [],
        )
        self.assertEqual(moved, {})
        self.assertEqual(left, cells)

    def test_auto_empty_plan_without_land_is_quiet(self):
        """Пустой охват без суши не считает сетевой сбой отсутствием суши."""
        from unittest import mock

        from qgis_xtopo.core import sonny, terrain

        with tempfile.TemporaryDirectory() as directory:
            messages = []
            with mock.patch.object(
                sonny, "load_catalogue", return_value={}
            ), mock.patch.object(
                sonny, "catalogue_tiles", return_value={}
            ):
                result = terrain.download_auto_dem(
                    BBox(122.2, 72.5, 126.6, 74.0),
                    Path(directory) / "out",
                    progress=messages.append,
                    availability={},
                    required_tiles=frozenset(),
                )
        self.assertIsNone(result)
        self.assertEqual(messages, [])

    def test_auto_empty_plan_offline_names_connection(self):
        """Без проверки источников сообщение говорит о сети, а не о суше."""
        from unittest import mock

        from qgis_xtopo.core import dem_sources, net, sonny, terrain

        availability = {
            "cop30": dem_sources.Availability(
                available=True, checked=False
            ),
            "srtm": dem_sources.Availability(
                available=False, checked=True
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                sonny, "load_catalogue", return_value={}
            ), mock.patch.object(
                sonny, "catalogue_tiles", return_value={}
            ), mock.patch.object(
                net, "last_error",
                return_value="[Errno 111] В соединении отказано",
            ):
                with self.assertRaises(terrain.TerrainUnavailable) as caught:
                    terrain.download_auto_dem(
                        BBox(122.2, 72.5, 126.6, 74.0),
                        Path(directory) / "out",
                        availability=availability,
                        required_tiles=frozenset({(73, 124)}),
                    )
        text = str(caught.exception)
        self.assertIn("соединени", text)
        self.assertIn("В соединении отказано", text)
        self.assertNotIn("нет суши", text)
        self.assertNotIn("прокси", text)

    def test_connection_warning_mentions_proxy_only_when_enabled(self):
        """Совет про прокси появляется только при включённом прокси."""
        from unittest import mock

        from qgis_xtopo.core import net, terrain

        with mock.patch.object(net, "last_error", return_value="timeout"):
            try:
                net.set_proxy_label("")
                without = terrain._connection_warning()
                net.set_proxy_label("SOCKS5 127.0.0.1:1080")
                with_proxy = terrain._connection_warning()
            finally:
                net.set_proxy_label("")
        self.assertNotIn("прокси", without)
        self.assertIn("127.0.0.1:1080", with_proxy)
        self.assertIn("прокси", with_proxy)

    def test_offline_auto_keeps_project_without_terrain(self):
        """Нет сети: карта собирается без рельефа, в журнале — причина."""
        from unittest import mock

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            config.generate_terrain = True
            config.download_terrain_tiles = True
            config.generate_terrain_isolines = False
            config.terrain_source = "auto"
            messages = []
            with mock.patch.object(
                terrain, "download_auto_dem",
                side_effect=terrain.TerrainUnavailable(
                    "Рельеф: нет соединения с сервером"
                ),
            ):
                key = terrain.prepare_terrain_raster(
                    config, BBox(122.2, 72.5, 126.6, 74.0),
                    messages.append,
                    required_tiles=frozenset({(73, 124)}),
                )
        self.assertIsNone(key)
        self.assertTrue(any(
            line.startswith("WARNING:") and "соединени" in line
            for line in messages
        ))

    def test_manual_dem_error_keeps_project_without_terrain(self):
        """Ошибка явного источника DEM не отменяет сборку проекта."""
        from unittest import mock

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            config.generate_terrain = True
            config.generate_terrain_isolines = False
            config.terrain_source = "manual"
            config.terrain_src_dir = Path(directory) / "dem"
            config.terrain_src_dir.mkdir()
            messages = []
            with mock.patch.object(
                terrain, "copy_dem_tiles",
                side_effect=RuntimeError("no space left"),
            ):
                key = terrain.prepare_terrain_raster(
                    config, BBox(0.0, 0.0, 1.0, 1.0), messages.append,
                )
        self.assertIsNone(key)
        self.assertTrue(any(
            line.startswith("WARNING:") and "no space left" in line
            for line in messages
        ))

    def test_build_dem_error_keeps_project_without_terrain(self):
        """Ошибка GDAL при сборке DEM тоже не валит подготовку."""
        from unittest import mock

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        def copy_tiles(_bbox, _source, destination, progress=None):
            Path(destination).mkdir(parents=True, exist_ok=True)
            (Path(destination) / "N00E000.tif").write_bytes(b"tif")

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            config.generate_terrain = True
            config.generate_terrain_isolines = False
            config.terrain_source = "manual"
            config.terrain_src_dir = Path(directory) / "dem"
            config.terrain_src_dir.mkdir()
            messages = []
            with mock.patch.object(
                terrain, "copy_dem_tiles", side_effect=copy_tiles,
            ), mock.patch.object(
                terrain, "build_dem",
                side_effect=RuntimeError("corrupt tile"),
            ):
                key = terrain.prepare_terrain_raster(
                    config, BBox(0.0, 0.0, 1.0, 1.0), messages.append,
                )
        self.assertIsNone(key)
        self.assertTrue(any(
            line.startswith("WARNING:") and "corrupt tile" in line
            for line in messages
        ))

    def test_clear_terrain_input_removes_temporary_files(self):
        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            for name in ("N00E000.hgt.gz", "N00E000.tif.part"):
                (config.terrain_input_dir / name).write_bytes(b"x")
            terrain._clear_terrain_input(config)
            self.assertEqual(
                list(config.terrain_input_dir.iterdir()), [])

    def test_truncated_raster_is_not_valid(self):
        """Обрезанный TIFF открывается, но прочитать хвост нельзя."""
        import numpy as np
        from osgeo import gdal

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            full = root / "full.tif"
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(full), 2000, 2000, 1, gdal.GDT_Float32)
            dataset.GetRasterBand(1).WriteArray(
                np.arange(2000 * 2000, dtype=np.float32).reshape(
                    2000, 2000))
            dataset = None
            self.assertTrue(terrain._valid_raster(full))
            truncated = root / "truncated.tif"
            size = full.stat().st_size
            truncated.write_bytes(full.read_bytes()[:size // 10])
            self.assertFalse(terrain._valid_raster(truncated))

    def test_incomplete_srtm_is_not_cached(self):
        """Квадрат nodata не должен оставаться в кэше навсегда."""
        from unittest import mock

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory)
            config.ensure_directories()
            config.generate_terrain = True
            config.generate_terrain_isolines = False
            config.download_terrain_tiles = True
            config.terrain_source = "srtm"
            messages = []

            def fake_download(_key, _bbox, destination, **_kwargs):
                Path(destination).mkdir(parents=True, exist_ok=True)
                (Path(destination) / "N00E000.tif").write_bytes(b"tif")

            def fake_build(config_object, _bbox, **_kwargs):
                (config_object.raster_dir / "merged_dem.tif").write_bytes(
                    b"tif")

            with mock.patch.object(
                terrain, "download_dem", side_effect=fake_download,
            ), mock.patch.object(
                terrain, "build_dem", side_effect=fake_build,
            ):
                key = terrain.prepare_terrain_raster(
                    config, BBox(0.0, 0.0, 1.0, 1.0), messages.append,
                    required_tiles=frozenset({(0, 0), (0, 1)}),
                )
        self.assertIsNotNone(key)
        self.assertTrue(any(
            line.startswith("WARNING:") and "не скачано" in line
            for line in messages
        ))
        self.assertFalse((config.terrain_result_cache_dir / "dem").exists())


class CogFileCacheTest(unittest.TestCase):
    """Целые COG-файлы: кэш не меняет источники и данные."""

    def test_path_is_stable_across_signed_query(self):
        from qgis_xtopo.core import terrain

        first = terrain._cog_file_path(
            "/cache", "https://host/a/b.tif?sig=one"
        )
        second = terrain._cog_file_path(
            "/cache", "https://host/a/b.tif?sig=two"
        )
        self.assertEqual(first, second)
        self.assertEqual(first.suffix, ".tif")

    def test_cached_file_is_used_without_download(self):
        from unittest import mock

        from osgeo import gdal

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tile.tif"
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(path), 2, 2, 1, gdal.GDT_Int16
            )
            dataset.GetRasterBand(1).Fill(100)
            dataset = None
            remote = "/vsicurl/https://host/tile.tif"
            with mock.patch.object(
                terrain, "_cog_file_path", return_value=path
            ), mock.patch.object(
                terrain, "_download_cog_file"
            ) as download:
                sources = terrain._local_cog_sources([remote], directory)
        self.assertEqual(sources, [str(path)])
        download.assert_not_called()

    def test_failed_download_keeps_remote_source(self):
        from unittest import mock

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            remote = "/vsicurl/https://host/tile.tif"
            with mock.patch.object(
                terrain, "_cog_file_path",
                return_value=Path(directory) / "tile.tif",
            ), mock.patch.object(
                terrain, "_download_cog_file",
                side_effect=RuntimeError("network"),
            ):
                sources = terrain._local_cog_sources([remote], directory)
        self.assertEqual(sources, [remote])

    def test_prune_respects_count_and_total(self):
        from unittest import mock

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            folder = cache / terrain.COG_FILE_DIR
            folder.mkdir()
            for index in range(3):
                path = folder / f"{index}.tif"
                path.write_bytes(b"II*\x00" + b"x" * 4)
                path.touch()
            with mock.patch.object(
                terrain, "COG_FILE_KEEP", 2
            ), mock.patch.object(
                terrain, "COG_FILE_MAX_TOTAL", 100
            ):
                terrain._prune_cog_files(cache)
            self.assertEqual(len(list(folder.glob("*.tif"))), 2)
            with mock.patch.object(
                terrain, "COG_FILE_KEEP", 10
            ), mock.patch.object(
                terrain, "COG_FILE_MAX_TOTAL", 10
            ):
                terrain._prune_cog_files(cache)
            self.assertEqual(len(list(folder.glob("*.tif"))), 1)

    def test_prefetch_uses_auto_plan_and_skips_srtm(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources, sonny, terrain
        from qgis_xtopo.core.config import Config

        bbox = BBox(7.0, 45.0, 8.0, 46.0)
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="demo",
                generate_terrain=True,
                terrain_source="auto",
                download_terrain_tiles=True,
            )
            config.ensure_directories()
            calls = []
            messages = []

            def fake_local(sources, cache_dir, **_kwargs):
                calls.append((list(sources), Path(cache_dir)))
                return sources

            with mock.patch.object(
                dem_sources, "land_tiles",
                return_value={(45, 7), (46, 7)},
            ), mock.patch.object(
                dem_sources, "auto_priority", return_value=("cop30",)
            ), mock.patch.object(
                dem_sources, "auto_coverage", return_value={}
            ), mock.patch.object(
                dem_sources, "auto_plan",
                return_value={(45, 7): "cop30", (46, 7): "srtm"},
            ), mock.patch.object(
                sonny, "load_catalogue", return_value={}
            ), mock.patch.object(
                sonny, "catalogue_tiles", return_value={}
            ), mock.patch.object(
                terrain, "_cog_sources",
                return_value=["/vsicurl/https://host/tile.tif"],
            ), mock.patch.object(
                terrain, "_local_cog_sources", side_effect=fake_local
            ):
                terrain.prefetch_terrain_files(
                    config, bbox, progress=messages.append,
                )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["/vsicurl/https://host/tile.tif"])
        self.assertEqual(calls[0][1], config.terrain_cache_dir)
        self.assertTrue(any("предзагрузка" in line for line in messages))

    def test_prefetch_skips_manual_source(self):
        from unittest import mock

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="demo",
                generate_terrain=True,
                terrain_source="manual",
                terrain_src_dir=directory,
                download_terrain_tiles=False,
            )
            with mock.patch.object(
                terrain, "_local_cog_sources"
            ) as local:
                terrain.prefetch_terrain_files(
                    config, BBox(7.0, 45.0, 8.0, 46.0)
                )
        local.assert_not_called()


class CogDownloadTest(unittest.TestCase):
    def test_download_cog_dem_uses_cache(self):
        from unittest import mock

        import numpy
        from osgeo import gdal, osr

        from qgis_xtopo.core import terrain

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.tif"
            size = 360
            array = numpy.fromfunction(
                lambda y, x: 1000 + x + y, (size, size), dtype="float32"
            )
            dataset = gdal.GetDriverByName("GTiff").Create(
                str(source), size, size, 1, gdal.GDT_Float32
            )
            dataset.SetGeoTransform((7.0, 1 / 360, 0, 47.0, 0, -1 / 360))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            dataset.SetProjection(srs.ExportToWkt())
            dataset.GetRasterBand(1).WriteArray(array)
            dataset = None

            bbox = BBox(7.0, 46.0, 7.03, 46.03)
            cache = root / "cache"
            messages = []
            with mock.patch.object(
                terrain, "_cog_sources", return_value=[str(source)]
            ):
                first = terrain.download_cog_dem(
                    "cop30", bbox, root / "first",
                    progress=messages.append, cache_dir=cache,
                )
                second = terrain.download_cog_dem(
                    "cop30", bbox, root / "second",
                    progress=messages.append, cache_dir=cache,
                )
            self.assertTrue(first.exists())
            self.assertTrue(second.exists())
            self.assertTrue(any("Использован кэш" in item for item in messages))
            self.assertTrue(list((cache / "cog" / "cop30").glob("*.tif")))

            dataset = gdal.Open(str(first))
            band = dataset.GetRasterBand(1)
            self.assertEqual(band.GetNoDataValue(), -32768)
            values = band.ReadAsArray()
            self.assertGreater(int(values.max()), 1000)
            dataset = None


class DirectSourceTest(unittest.TestCase):
    """Наборы без каталога STAC: тайлы берутся по координатам."""

    def test_direct_sources_skip_missing_tiles(self):
        from unittest import mock

        from qgis_xtopo.core import dem_sources, terrain

        with mock.patch.object(
            dem_sources, "existing_tiles", return_value={(46, 7)}
        ):
            sources = terrain._direct_sources(
                dem_sources.source("fabdem"), BBox(7.0, 45.5, 8.0, 46.5)
            )
        self.assertEqual(len(sources), 1)
        self.assertTrue(sources[0].startswith("/vsicurl/http"))
        self.assertIn("N46E007_FABDEM_V1-2.tif", sources[0])


@unittest.skipUnless(
    os.environ.get("QGIS_XTOPO_TEST_DEM"),
    "QGIS_XTOPO_TEST_DEM is not set",
)
class LiveFabdemTest(unittest.TestCase):
    """Живая проверка FABDEM: нужна сеть."""

    def test_tile_exists_and_opens(self):
        from osgeo import gdal

        from qgis_xtopo.core import dem_sources

        url = dem_sources.fabdem_tile_url(36, 36)
        self.assertEqual(dem_sources._tile_status(url, timeout=30), "ok")
        # Нулевой тайл в Гвинейском заливе не опубликован.
        self.assertEqual(
            dem_sources._tile_status(
                dem_sources.fabdem_tile_url(0, 0), timeout=30
            ),
            "missing",
        )
        dataset = gdal.Open("/vsicurl/" + url)
        self.assertIsNotNone(dataset)
        self.assertEqual(dataset.RasterXSize, 3600)
        self.assertEqual(dataset.GetRasterBand(1).GetNoDataValue(), -9999.0)
        dataset = None


class ContourTilingTest(unittest.TestCase):
    """Контуры по тайлам совпадают с расчётом по всему DEM."""

    @classmethod
    def setUpClass(cls):
        import numpy
        from osgeo import gdal, ogr, osr

        ogr.RegisterAll()
        cls.directory = tempfile.mkdtemp()
        cls.source = Path(cls.directory) / "dem.tif"
        raster = gdal.GetDriverByName("GTiff").Create(
            str(cls.source), 600, 600, 1, gdal.GDT_Float32)
        spatial_ref = osr.SpatialReference()
        spatial_ref.ImportFromEPSG(4326)
        raster.SetProjection(spatial_ref.ExportToWkt())
        raster.SetGeoTransform((0.0, 0.001, 0.0, 0.6, 0.0, -0.001))
        ys, xs = numpy.mgrid[0:600, 0:600]
        centre = 300.0
        distance = numpy.sqrt((xs - centre) ** 2 + (ys - centre) ** 2)
        raster.GetRasterBand(1).WriteArray(
            (1000.0 - distance * 2.0).astype("float32"))
        raster = None

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.directory, ignore_errors=True)

    def _contours(self, side):
        """Контуры тайлов: уровни и суммарная длина."""
        from osgeo import gdal, ogr, osr

        from qgis_xtopo.core import terrain

        raster = gdal.Open(str(self.source))
        tiles = terrain._contour_tiles(raster, side, terrain.CONTOUR_HALO)
        raster = None
        levels = set()
        length = 0.0
        for index, tile in enumerate(tiles):
            dataset, _count = terrain._contour_tile(
                (str(self.source), tile, 50))
            layer = dataset.GetLayer(0)
            for feature in layer:
                levels.add(round(feature.GetField("ELEV"), 6))
                length += feature.GetGeometryRef().Length()
        return levels, length

    def _reference(self):
        """Контуры одним проходом по всему DEM."""
        from osgeo import gdal, ogr, osr

        raster = gdal.Open(str(self.source))
        band = raster.GetRasterBand(1)
        spatial_ref = osr.SpatialReference()
        spatial_ref.ImportFromWkt(raster.GetProjection())
        dataset = ogr.GetDriverByName("Memory").CreateDataSource("reference")
        layer = dataset.CreateLayer("isolines", spatial_ref, ogr.wkbLineString)
        layer.CreateField(ogr.FieldDefn("ID", ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn("ELEV", ogr.OFTReal))
        nodata = band.GetNoDataValue()
        if nodata is not None:
            gdal.ContourGenerate(band, 50.0, 0.0, [], 1, nodata, layer, 0, 1)
        else:
            gdal.ContourGenerate(band, 50.0, 0.0, [], 0, 0.0, layer, 0, 1)
        levels = set()
        length = 0.0
        for feature in layer:
            levels.add(round(feature.GetField("ELEV"), 6))
            length += feature.GetGeometryRef().Length()
        return levels, length

    def test_tiled_contours_match_single_pass(self):
        """Нарезка не меняет изолинии: те же уровни и та же длина."""
        reference_levels, reference_length = self._reference()
        for side in (2, 4):
            levels, length = self._contours(side)
            self.assertEqual(levels, reference_levels)
            self.assertAlmostEqual(length, reference_length, places=6)

    def test_smooth_tile_contours_native_dem(self):
        """Сглаживание работает по окну тайла и не создаёт DEM ×2."""
        from osgeo import gdal

        from qgis_xtopo.core import terrain

        raster = gdal.Open(str(self.source))
        tiles = terrain._contour_tiles(raster, 2, terrain.CONTOUR_HALO)
        raster = None
        levels = set()
        length = 0.0
        for tile in tiles:
            dataset, _count = terrain._contour_tile(
                (str(self.source), tile, 50), smooth=True
            )
            layer = dataset.GetLayer(0)
            for feature in layer:
                levels.add(round(feature.GetField("ELEV"), 6))
                length += feature.GetGeometryRef().Length()
        reference_levels, _reference_length = self._reference()
        # Сглаживание может убрать самый верхний контур у острой
        # вершины: фильтр чуть опускает одиночный пик.  Остальные уровни
        # обязаны сохраниться.
        self.assertTrue(levels)
        self.assertLessEqual(levels, reference_levels)
        self.assertGreaterEqual(len(levels), len(reference_levels) - 1)
        self.assertGreater(length, 0.0)
        self.assertFalse(
            (Path(self.directory) / "isolines_dem_x2.tif").exists()
        )

    def test_generate_isolines_merges_parallel_tiles(self):
        """Полный проход с нарезкой склеивает слои тайлов, а не числа."""
        from unittest import mock

        from osgeo import ogr

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="tiles"
            )
            config.ensure_directories()
            config.isolines_step = 50
            # Мок видит только ветку одного процесса: в дочернем
            # процессе подмена _contour_tile не наследуется.
            config.parallel_workers = 1
            shutil.copy2(
                self.source, config.raster_dir / "merged_dem.tif"
            )
            # Малый DEM принудительно режется на 4 тайла: проверяется
            # именно ветка склейки результатов.  Контуры считаются один
            # раз на оба слоя, поэтому вызовов ровно по числу тайлов.
            with mock.patch.object(
                terrain, "_contour_tile", wraps=terrain._contour_tile
            ) as contour_tile:
                with mock.patch.object(
                    terrain, "_contour_tile_side", return_value=2
                ):
                    terrain.generate_isolines(
                        config, BBox(0.0, 0.0, 0.6, 0.6)
                    )
            self.assertEqual(contour_tile.call_count, 4)
            vertices = {}
            for name in (
                "isolines_regular.sqlite",
                "isolines_regular_overview.sqlite",
            ):
                dataset = ogr.Open(str(config.vector_dir / name))
                self.assertIsNotNone(dataset, name)
                try:
                    layer = dataset.GetLayer(0)
                    self.assertGreater(layer.GetFeatureCount(), 0, name)
                    self.assertGreaterEqual(
                        layer.GetLayerDefn().GetFieldIndex("len_m"), 0,
                        f"{name}: нет поля len_m")
                    vertices[name] = 0
                    for feature in layer:
                        length = feature.GetField("len_m")
                        self.assertIsNotNone(length, name)
                        if "_overview" not in name:
                            self.assertGreater(length, 0.0, name)
                        vertices[name] += (
                            feature.GetGeometryRef().GetPointCount())
                finally:
                    dataset = None
            self.assertGreaterEqual(
                vertices["isolines_regular.sqlite"],
                vertices["isolines_regular_overview.sqlite"],
            )

            def read_levels(name, field):
                path = config.vector_dir / name
                if not path.exists():
                    return {}
                dataset = ogr.Open(str(path))
                layer = dataset.GetLayer(0)
                levels = {}
                for feature in layer:
                    key = feature.GetField(field)
                    levels.setdefault(key, set()).add(
                        round(feature.GetField("ELEV"), 6)
                    )
                dataset = None
                return levels

            detail = {}
            for name in (
                "isolines_regular.sqlite",
                "isolines_glacier.sqlite",
            ):
                for key, values in read_levels(name, "ID").items():
                    detail.setdefault(key, set()).update(values)
            for name in (
                "isolines_regular_overview.sqlite",
                "isolines_glacier_overview.sqlite",
            ):
                for key, values in read_levels(name, "SRC").items():
                    self.assertIn(key, detail)
                    self.assertEqual(values, detail[key])

    def test_generate_isolines_in_feet(self):
        """Футы: шаг в футах, поле ELEV тоже в целых футах."""
        from osgeo import ogr

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory, project_name="feet"
            )
            config.ensure_directories()
            config.isolines_step = 40
            config.isolines_units = "ft"
            config.parallel_workers = 1
            shutil.copy2(
                self.source, config.raster_dir / "merged_dem.tif"
            )
            terrain.generate_isolines(
                config, BBox(0.0, 0.0, 0.6, 0.6)
            )
            dataset = ogr.Open(
                str(config.vector_dir / "isolines_full.sqlite")
            )
            try:
                levels = [
                    feature.GetField("ELEV")
                    for feature in dataset.GetLayer(0)
                ]
            finally:
                dataset = None
        self.assertTrue(levels)
        for level in levels:
            value = int(round(level))
            self.assertEqual(level, value)
            self.assertEqual(value % 40, 0, value)

    def test_process_tiles_match_single_process(self):
        """Процессы тайлов дают те же изолинии, что один процесс."""
        from unittest import mock

        from osgeo import ogr, osr

        from qgis_xtopo.core import terrain
        from qgis_xtopo.core.config import Config

        if terrain._worker_python()[0] is None:
            self.skipTest("отдельный Python с GDAL недоступен")
        if terrain._isolines_process_workers(4) < 2:
            self.skipTest("мало ядер для процессов тайлов")

        def prepare(directory, workers):
            config = Config(
                qgis_projects_dir=str(directory), project_name="iso"
            )
            config.ensure_directories()
            config.isolines_step = 50
            config.parallel_workers = workers
            shutil.copy2(
                self.source, config.raster_dir / "merged_dem.tif"
            )
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(
                str(config.vector_dir / "glacier.sqlite")
            )
            layer = dataset.CreateLayer("glacier", srs, ogr.wkbPolygon)
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in (
                (0.15, 0.15), (0.45, 0.15), (0.45, 0.45),
                (0.15, 0.45), (0.15, 0.15),
            ):
                ring.AddPoint(x, y)
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(polygon)
            layer.CreateFeature(feature)
            dataset = None
            with mock.patch.object(
                terrain, "_contour_tile_side", return_value=2
            ), mock.patch.object(
                terrain, "_contour_workers", return_value=1
            ), mock.patch.object(
                terrain, "ISOLINE_CHUNK", 50
            ):
                terrain.generate_isolines(
                    config, BBox(0.0, 0.0, 0.6, 0.6)
                )
            return read_rows(config)

        def read_rows(config):
            result = {}
            for name in (
                "isolines_full.sqlite",
                "isolines_full_overview.sqlite",
                "isolines_regular.sqlite",
                "isolines_glacier.sqlite",
                "isolines_regular_overview.sqlite",
                "isolines_glacier_overview.sqlite",
            ):
                dataset = ogr.Open(str(config.vector_dir / name))
                self.assertIsNotNone(dataset, name)
                layer = dataset.GetLayer(0)
                definition = layer.GetLayerDefn()
                has_src = definition.GetFieldIndex("SRC") >= 0
                values = []
                for feature in layer:
                    item = [
                        feature.GetField("ID"),
                        feature.GetField("ELEV"),
                    ]
                    if has_src:
                        item.append(feature.GetField("SRC"))
                    item.append(
                        feature.GetGeometryRef().ExportToWkb().hex()
                    )
                    values.append(tuple(item))
                values.sort()
                result[name] = values
                dataset = None
            return result

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            single = prepare(root / "single", 1)
            parallel = prepare(root / "parallel", 0)
        self.assertEqual(single, parallel)

    def test_small_dem_isolines_match_single_process(self):
        """Малый DEM: процесс изолиний даёт те же файлы, что один поток."""
        from unittest import mock

        from osgeo import ogr

        from qgis_xtopo.core import memory, terrain
        from qgis_xtopo.core.config import Config

        if terrain._worker_python()[0] is None:
            self.skipTest("отдельный Python с GDAL недоступен")
        if memory.memory_budget() < memory.ISOLINE_SINGLE_BYTES:
            self.skipTest("мало памяти для отдельного процесса")

        def prepare(directory, workers, messages=None):
            config = Config(
                qgis_projects_dir=str(directory), project_name="iso"
            )
            config.ensure_directories()
            config.isolines_step = 50
            config.parallel_workers = workers
            shutil.copy2(
                self.source, config.raster_dir / "merged_dem.tif"
            )
            terrain.generate_isolines(
                config, BBox(0.0, 0.0, 0.6, 0.6),
                progress=messages.append if messages is not None else None,
            )
            rows = {}
            for name in (
                "isolines_full.sqlite",
                "isolines_full_overview.sqlite",
                "isolines_regular.sqlite",
                "isolines_regular_overview.sqlite",
            ):
                dataset = ogr.Open(str(config.vector_dir / name))
                self.assertIsNotNone(dataset, name)
                layer = dataset.GetLayer(0)
                definition = layer.GetLayerDefn()
                has_src = definition.GetFieldIndex("SRC") >= 0
                values = []
                for feature in layer:
                    item = [
                        feature.GetField("ID"),
                        feature.GetField("ELEV"),
                    ]
                    if has_src:
                        item.append(feature.GetField("SRC"))
                    item.append(
                        feature.GetGeometryRef().ExportToWkb().hex()
                    )
                    values.append(tuple(item))
                values.sort()
                rows[name] = values
                dataset = None
            return rows

        messages = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(
                terrain, "_run_workers", wraps=terrain._run_workers
            ) as run_workers:
                child = prepare(root / "child", 0, messages)
            single = prepare(root / "single", 1)
        self.assertEqual(run_workers.call_count, 1)
        self.assertFalse(
            [message for message in messages if "одним потоком" in message],
            messages,
        )
        self.assertEqual(child, single)

    def test_tile_simplification_reduces_vertices(self):
        """В тайле два слоя: подробный и упрощённый, уровни общие."""
        from osgeo import gdal

        from qgis_xtopo.core import terrain

        raster = gdal.Open(str(self.source))
        tiles = terrain._contour_tiles(raster, 2, terrain.CONTOUR_HALO)
        raster = None

        def collect(index):
            vertices = 0
            levels = set()
            for tile in tiles:
                dataset, _count = terrain._contour_tile(
                    (str(self.source), tile, 50), simplify=0.001
                )
                layer = dataset.GetLayer(index)
                for feature in layer:
                    geometry = feature.GetGeometryRef()
                    if geometry is None:
                        continue
                    vertices += geometry.GetPointCount()
                    levels.add(round(feature.GetField("ELEV"), 6))
            return vertices, levels

        plain, plain_levels = collect(0)
        simplified, simplified_levels = collect(1)
        self.assertEqual(simplified_levels, plain_levels)
        self.assertLess(simplified, plain)

    def test_simplify_tolerance_is_capped_by_step_and_crs(self):
        """Допуск обзорных контуров: min(10 м, шаг) в единицах СК."""
        from osgeo import osr

        from qgis_xtopo.core import terrain

        geographic = osr.SpatialReference()
        geographic.ImportFromEPSG(4326)
        self.assertAlmostEqual(
            terrain._contour_simplify_tolerance(geographic, 10),
            10.0 / terrain.GEOGRAPHIC_SCALE,
        )
        self.assertAlmostEqual(
            terrain._contour_simplify_tolerance(geographic, 5),
            5.0 / terrain.GEOGRAPHIC_SCALE,
        )
        self.assertAlmostEqual(
            terrain._contour_simplify_tolerance(geographic, 12),
            10.0 / terrain.GEOGRAPHIC_SCALE,
        )
        projected = osr.SpatialReference()
        projected.ImportFromEPSG(3857)
        self.assertAlmostEqual(
            terrain._contour_simplify_tolerance(projected, 10), 10.0
        )
        feet = osr.SpatialReference()
        feet.ImportFromEPSG(2225)
        self.assertAlmostEqual(
            terrain._contour_simplify_tolerance(feet, 10),
            10.0 / feet.GetLinearUnits(),
        )
        empty = osr.SpatialReference()
        self.assertAlmostEqual(
            terrain._contour_simplify_tolerance(empty, 10),
            10.0 / terrain.GEOGRAPHIC_SCALE,
        )
        self.assertEqual(
            terrain._contour_simplify_tolerance(geographic, 0), 0.0
        )

    def test_tile_side_grows_with_raster(self):
        """Тайлов тем больше, чем больше растр."""
        from qgis_xtopo.core import terrain

        self.assertEqual(terrain._contour_tile_side(1_000_000), 1)
        self.assertGreaterEqual(terrain._contour_tile_side(8_000_000), 2)
        small = terrain._contour_tile_side(8_000_000)
        large = terrain._contour_tile_side(200_000_000)
        self.assertGreater(large, small)

    def test_workers_take_three_quarters_of_cores(self):
        """Потоков — три четверти ядер, но не больше числа тайлов."""
        from qgis_xtopo.core import terrain

        from qgis_xtopo.core import memory

        cores = os.cpu_count() or 2
        expected = max(1, int(cores * terrain.CONTOUR_TILE_WORKERS_RATIO))
        expected = min(
            expected,
            memory.worker_cap(memory.CONTOUR_WORKER_BYTES, cpu_limit=expected),
        )
        self.assertEqual(terrain._contour_workers(1000), expected)
        self.assertEqual(terrain._contour_workers(1), 1)

    def test_halo_covers_neighbouring_cells(self):
        """У тайла есть запас вокруг ядра: иначе линия у края рвётся."""
        from qgis_xtopo.core import terrain

        raster = None
        from osgeo import gdal

        raster = gdal.Open(str(self.source))
        tiles = terrain._contour_tiles(raster, 2, terrain.CONTOUR_HALO)
        raster = None
        self.assertEqual(len(tiles), 4)
        for tile in tiles:
            xoff, yoff, xsize, ysize = tile["core"]
            window_xoff, window_yoff, window_xsize, window_ysize = tile["window"]
            self.assertLessEqual(window_xoff, xoff)
            self.assertLessEqual(window_yoff, yoff)
            self.assertGreaterEqual(
                window_xoff + window_xsize, xoff + xsize)
            self.assertGreaterEqual(
                window_yoff + window_ysize, yoff + ysize)


class IsolineLengthFieldTest(unittest.TestCase):
    """Длина контура пишется в поле `len_m` вместе с линией.

    Поле заменяет `$length` в фильтрах рендерера и подписях изолиний:
    без него фильтр `"len_m" > 100` вернул бы NULL и линии не нарисовались
    бы вовсе, поэтому поле обязательно во всех файлах контуров.
    """

    def test_written_length_matches_the_geometry(self):
        from osgeo import ogr, osr

        from qgis_xtopo.core.terrain_worker import _write_layer

        ogr.RegisterAll()
        spatial_ref = osr.SpatialReference()
        spatial_ref.ImportFromEPSG(32633)
        spatial_ref.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        lines = (
            ((500000, 5000000), (501000, 5000000)),
            ((500000, 5000000), (500000, 5002000)),
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "tile.sqlite"
            dataset = ogr.GetDriverByName("SQLite").CreateDataSource(
                str(source))
            layer = dataset.CreateLayer(
                "isolines", spatial_ref, ogr.wkbLineString)
            layer.CreateField(ogr.FieldDefn("ID", ogr.OFTInteger))
            layer.CreateField(ogr.FieldDefn("ELEV", ogr.OFTReal))
            for index, points in enumerate(lines):
                line = ogr.Geometry(ogr.wkbLineString)
                for x, y in points:
                    line.AddPoint(x, y)
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetField("ID", index)
                feature.SetField("ELEV", 100.0 + index)
                feature.SetGeometry(line)
                layer.CreateFeature(feature)
            dataset = None

            destination = Path(directory) / "out.sqlite"
            source_dataset = ogr.Open(str(source))
            written = _write_layer(
                destination, source_dataset.GetLayer(0),
                (("ID", ogr.OFTInteger), ("ELEV", ogr.OFTReal)),
            )
            source_dataset = None
            self.assertEqual(written, len(lines))

            result = ogr.Open(str(destination))
            try:
                output = result.GetLayer(0)
                self.assertGreaterEqual(
                    output.GetLayerDefn().GetFieldIndex("len_m"), 0)
                lengths = []
                for feature in output:
                    lengths.append(
                        (feature.GetGeometryRef().Length(),
                         feature.GetField("len_m"))
                    )
            finally:
                result = None
            self.assertEqual(len(lengths), len(lines))
            for planar, measured in lengths:
                self.assertIsNotNone(measured)
                self.assertGreater(measured, 0.0)
                # UTM: плановая длина совпадает с геодезической до 0.1 %.
                self.assertAlmostEqual(measured, planar, delta=planar * 0.001)


if __name__ == "__main__":
    unittest.main()
