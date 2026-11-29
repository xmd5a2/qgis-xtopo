import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qgis_xtopo.core import osmium_prefilter, osmium_tool
from qgis_xtopo.core.bbox import BBox


OSMIUM = osmium_tool.find_osmium()

SMALL_OSM = """<?xml version='1.0' encoding='UTF-8'?>
<osm version='0.6' generator='test'>
  <node id='1' lat='42.0000' lon='43.0000'/>
  <node id='2' lat='42.0010' lon='43.0010'/>
  <node id='3' lat='50.0000' lon='10.0000'/>
  <way id='10'>
    <nd ref='1'/>
    <nd ref='2'/>
    <tag k='highway' v='track'/>
  </way>
  <way id='11'>
    <nd ref='2'/>
    <nd ref='3'/>
    <tag k='highway' v='track'/>
  </way>
</osm>
"""

# Отношение-кольцо, разорванное между двумя выгрузками: в первой есть
# один член, во второй — другой.  Так выглядит песчаная пустыня на
# границе двух стран (например, Grand Erg Oriental, relation/3073609).
RING_FIRST = """<?xml version='1.0' encoding='UTF-8'?>
<osm version='0.6' generator='test'>
  <node id='1' lat='0.0' lon='0.0'/>
  <node id='2' lat='0.0' lon='1.0'/>
  <node id='3' lat='1.0' lon='1.0'/>
  <node id='4' lat='1.0' lon='0.0'/>
  <way id='10'>
    <nd ref='1'/>
    <nd ref='2'/>
    <nd ref='3'/>
    <nd ref='4'/>
    <nd ref='1'/>
  </way>
  <relation id='100'>
    <member type='way' ref='10' role='outer'/>
    <member type='way' ref='11' role='outer'/>
    <tag k='type' v='multipolygon'/>
    <tag k='natural' v='sand'/>
    <tag k='name' v='Песчаная пустыня'/>
  </relation>
</osm>
"""

RING_SECOND = """<?xml version='1.0' encoding='UTF-8'?>
<osm version='0.6' generator='test'>
  <node id='5' lat='2.0' lon='0.0'/>
  <node id='6' lat='2.0' lon='1.0'/>
  <node id='7' lat='3.0' lon='1.0'/>
  <node id='8' lat='3.0' lon='0.0'/>
  <way id='11'>
    <nd ref='5'/>
    <nd ref='6'/>
    <nd ref='7'/>
    <nd ref='8'/>
    <nd ref='5'/>
  </way>
</osm>
"""


class OsmiumToolTest(unittest.TestCase):
    def test_platform_tag(self):
        tag = osmium_tool.platform_tag()
        self.assertIn("-", tag)
        self.assertTrue(tag.endswith(("x86_64", "aarch64", "armv7l")))

    def test_bundled_binary_exists(self):
        # Поставленный бинарник обязан быть в пакете плагина, иначе
        # пользователю придётся ставить osmium самостоятельно.
        bundled = osmium_tool.vendor_root()
        self.assertTrue(bundled.is_dir(), f"нет каталога поставки {bundled}")
        self.assertTrue((bundled / "LICENSE").exists())
        self.assertTrue((bundled / "PROVENANCE.md").exists())

    def test_windows_bundle_complete(self):
        # Поставка для Windows: osmium.exe и его зависимые DLL.  Без них
        # бинарник на Windows не запустится, поэтому комплектность
        # проверяется тестом.
        bundle = osmium_tool.vendor_root() / "win-x86_64"
        if not bundle.is_dir():
            self.skipTest("поставка для Windows не собрана")
        for name in (
            "osmium.exe",
            "boost_program_options.dll",
            "zlib.dll",
            "libexpat.dll",
            "libbz2.dll",
            "lz4.dll",
        ):
            self.assertTrue((bundle / name).exists(), f"нет файла {name}")

    def test_windows_bundle_matches_pin(self):
        # Поставленные файлы должны совпадать с зафиксированными хешами:
        # иначе в архив попадёт не то, что проверено.
        root = osmium_tool.vendor_root()
        bundle = root / "win-x86_64"
        pin = root / "windows-build.json"
        if not bundle.is_dir() or not pin.exists():
            self.skipTest("поставка для Windows не собрана")
        record = json.loads(pin.read_text(encoding="utf-8"))
        for name, digest in record["sha256"].items():
            path = bundle / name
            self.assertTrue(path.exists(), f"нет файла {name}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual, digest, f"файл {name} не совпадает с записью")

    def test_ensure_executable_sets_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "osmium"
            target.write_bytes(b"#!/bin/sh\n")
            target.chmod(0o644)
            result = osmium_tool.ensure_executable(target, directory)
            mode = os.stat(result).st_mode
            self.assertTrue(mode & stat.S_IXUSR)

    def test_version_parsing(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "osmium"
            fake.write_text("#!/bin/sh\necho 'osmium version 1.19.0'\n")
            fake.chmod(0o755)
            self.assertEqual(osmium_tool.version_of(fake), (1, 19, 0))

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_find_osmium_returns_working_binary(self):
        found = osmium_tool.find_osmium()
        self.assertTrue(found)
        result = subprocess.run(
            [found, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"osmium version", result.stdout)

    def test_find_osmium_without_binaries(self):
        osmium_tool._cache.clear()
        with mock.patch.object(osmium_tool, "bundled_binary", return_value=None), \
                mock.patch.object(osmium_tool.shutil, "which", return_value=None):
            self.assertIsNone(osmium_tool.find_osmium())
        osmium_tool._cache.clear()

    def _script(self, directory, text):
        path = Path(directory) / "script.sh"
        path.write_text(f"#!/bin/sh\n{text}\n")
        path.chmod(0o755)
        return path

    def test_run_process_reads_large_output(self):
        """Вывод больше буфера канала не должен вводить процесс в тупик."""
        with tempfile.TemporaryDirectory() as directory:
            script = self._script(
                directory, "head -c 200000 /dev/zero | tr '\\0' 'x'"
            )
            code, stdout, stderr = osmium_tool.run_process(
                [str(script)], timeout=60
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(stdout), 200000)
        self.assertEqual(stderr, b"")

    def test_run_process_reports_error_output(self):
        with tempfile.TemporaryDirectory() as directory:
            script = self._script(directory, "echo broken >&2; exit 3")
            code, _stdout, stderr = osmium_tool.run_process(
                [str(script)], timeout=60
            )
        self.assertEqual(code, 3)
        self.assertIn("broken", stderr.decode("utf-8"))

    def test_run_process_can_be_cancelled(self):
        import threading

        with tempfile.TemporaryDirectory() as directory:
            script = self._script(directory, "sleep 30")
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(InterruptedError):
                osmium_tool.run_process([str(script)], cancel=cancel)


class OsmiumPrefilterTest(unittest.TestCase):
    def _make_pbf(self, directory):
        if not OSMIUM:
            self.skipTest("osmium недоступен")
        source = Path(directory) / "small.osm"
        source.write_text(SMALL_OSM, encoding="utf-8")
        result = Path(directory) / "small.osm.pbf"
        subprocess.run(
            [OSMIUM, "cat", "-o", str(result), str(source)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return result

    def test_padded_bbox(self):
        bbox = BBox(43.0, 42.0, 43.1, 42.1)
        lon_min, lat_min, lon_max, lat_max = osmium_prefilter.padded_bbox(bbox)
        self.assertLess(lon_min, bbox.lon_min)
        self.assertGreater(lon_max, bbox.lon_max)
        self.assertLess(lat_min, bbox.lat_min)
        self.assertGreater(lat_max, bbox.lat_max)

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_prefilter_extracts_area(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_pbf(directory)
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            paths, temporary, covering = (
                osmium_prefilter.prefilter_sources(
                    [str(source)], bbox, _config(directory)
                )
            )
            self.assertTrue(paths)
            self.assertEqual(len(temporary), len(paths))
            # Файлы горных массивов читаются без фильтра драйвера.
            self.assertEqual(len(covering), 1)
            self.assertIn("covering", covering[0])
            for path in paths:
                self.assertTrue(Path(path).exists())
                self.assertTrue(Path(path).stat().st_size > 0)

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_prefilter_reuses_extracted_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_pbf(directory)
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            config = _config(directory)
            first, _temporary, _covering = osmium_prefilter.prefilter_sources(
                [str(source)], bbox, config
            )
            with mock.patch.object(
                osmium_prefilter.osmium_tool, "run",
            ) as run:
                second, temporary, covering = (
                    osmium_prefilter.prefilter_sources(
                        [str(source)], bbox, config
                    )
                )
            run.assert_not_called()
            self.assertEqual(first, second)
            self.assertEqual(len(covering), 1)
            for path in second:
                self.assertTrue(Path(path).exists())
                self.assertTrue(Path(path).stat().st_size > 0)
            for path in temporary:
                self.assertTrue(Path(path).exists())

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_prefilter_falls_back_without_osmium(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_pbf(directory)
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            with mock.patch.object(osmium_prefilter.osmium_tool, "find_osmium",
                                   return_value=None):
                paths, temporary, covering = (
                    osmium_prefilter.prefilter_sources(
                        [str(source)], bbox, _config(directory)
                    )
                )
            self.assertEqual(paths, [str(source)])
            self.assertEqual(temporary, [])
            self.assertEqual(covering, [])

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_prefilter_skips_extract_that_does_not_fit_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_pbf(directory)
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            with mock.patch.object(
                osmium_prefilter, "osmium_extract_fits", return_value=False,
            ), mock.patch.object(
                osmium_prefilter.osmium_tool, "run",
            ) as run:
                paths, temporary, covering = (
                    osmium_prefilter.prefilter_sources(
                        [str(source)], bbox, _config(directory)
                    )
                )
            self.assertEqual(paths, [str(source)])
            self.assertEqual(temporary, [])
            self.assertEqual(covering, [])
            run.assert_not_called()

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_prefilter_falls_back_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_pbf(directory)
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            with mock.patch.object(osmium_prefilter.osmium_tool, "run",
                                   side_effect=osmium_tool.OsmiumError("сломалось")):
                paths, temporary, covering = (
                    osmium_prefilter.prefilter_sources(
                        [str(source)], bbox, _config(directory)
                    )
                )
            self.assertEqual(paths, [str(source)])
            self.assertEqual(temporary, [])
            self.assertEqual(covering, [])

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_prefilter_keeps_non_pbf_files(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "map.osm.xml"
            source.write_text(SMALL_OSM, encoding="utf-8")
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            paths, temporary, covering = osmium_prefilter.prefilter_sources(
                [str(source)], bbox, _config(directory)
            )
            self.assertEqual(paths, [str(source)])
            self.assertEqual(temporary, [])
            self.assertEqual(covering, [])

    def test_extraction_of_several_maps_runs_in_parallel(self):
        """Вырезка и поиск горных массивов разных карт идут одновременно."""
        from qgis_xtopo.core.cpu import cpu_workers

        workers = min(4, cpu_workers())
        if workers < 2:
            self.skipTest("нужно хотя бы 2 воркера")
        import threading

        from qgis_xtopo.core.bbox import BBox

        with tempfile.TemporaryDirectory() as directory:
            config = _config(directory)
            config.geofabrik_maps = []
            for name in ("first", "second"):
                (Path(directory) / f"{name}.osm.pbf").write_bytes(b"pbf")
            barrier = threading.Barrier(workers, timeout=10)
            threads = set()
            lock = threading.Lock()

            def fake_run(executable, arguments, cancel=None):
                with lock:
                    threads.add(threading.get_ident())
                if arguments[0] not in ("extract", "tags-filter"):
                    output = arguments[arguments.index("-o") + 1]
                    Path(output).write_bytes(b"pbf")
                    return ""
                barrier.wait(timeout=10)
                output = arguments[arguments.index("-o") + 1]
                Path(output).write_bytes(b"pbf")
                return ""

            with mock.patch.object(
                    osmium_prefilter.osmium_tool, "find_osmium",
                    return_value="/usr/bin/osmium"), mock.patch.object(
                    osmium_prefilter.osmium_tool, "run",
                    side_effect=fake_run):
                paths, temporary, covering = (
                    osmium_prefilter.prefilter_sources(
                        [str(Path(directory) / "first.osm.pbf"),
                         str(Path(directory) / "second.osm.pbf")],
                        BBox(43.0, 42.0, 43.1, 42.1), config,
                    )
                )
            self.assertGreaterEqual(len(threads), 2, "вырезка шла последовательно")
            self.assertEqual(len(paths), 2)
            self.assertEqual(len(covering), 1)
            for path in temporary:
                self.assertTrue(Path(path).exists())

    def _make_pbf_from(self, directory, name, text):
        source = Path(directory) / f"{name}.osm"
        source.write_text(text, encoding="utf-8")
        result = Path(directory) / f"{name}.osm.pbf"
        subprocess.run(
            [OSMIUM, "cat", "-o", str(result), str(source)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return result

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_relation_split_between_sources_is_joined(self):
        """Отношение, разорванное границей стран, должно собраться.

        В каждой выгрузке relation обрезан, и драйвер GDAL его теряет
        («Relation ... has missing ways»).  Области склеиваются — и
        отношение снова целое.
        """
        from osgeo import ogr

        with tempfile.TemporaryDirectory() as directory:
            first = self._make_pbf_from(directory, "first", RING_FIRST)
            second = self._make_pbf_from(directory, "second", RING_SECOND)
            bbox = BBox(-0.5, -0.5, 3.5, 3.5)
            paths, temporary, covering = osmium_prefilter.prefilter_sources(
                [str(first), str(second)], bbox, _config(directory)
            )
            extracts = [
                path for path in paths
                if "extract" in path and "covering" not in path
            ]
            self.assertEqual(len(extracts), 1, "области должны быть склеены")
            dataset = ogr.Open(extracts[0])
            layer = dataset.GetLayerByName("multipolygons")
            ids = [str(feature.GetField("osm_id")) for feature in layer]
            self.assertIn("100", ids)
            dataset = None

    def test_merge_keeps_one_object_version(self):
        """Склейка идёт apply-changes, а не merge: GDAL не читает history."""
        calls = []

        def run(_executable, arguments, cancel=None):
            calls.append(arguments)
            if "-o" in arguments:
                Path(arguments[arguments.index("-o") + 1]).write_bytes(b"pbf")

        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.pbf"
            second = Path(directory) / "second.pbf"
            merged = Path(directory) / "merged.pbf"
            with mock.patch.object(
                    osmium_prefilter.osmium_tool, "run", side_effect=run):
                osmium_prefilter._merge_files(
                    "/usr/bin/osmium", [str(first), str(second)],
                    str(merged))

        self.assertEqual(calls[0][0], "apply-changes")
        self.assertEqual(calls[0][-2:], [str(first), str(second)])

    def test_relation_members_are_united(self):
        """Члены отношения из разных выгрузок объединяются, а не теряются."""
        from qgis_xtopo.core.osmium_prefilter import _merge_relation_lines

        merged = _merge_relation_lines([
            "r100 v1 dV c1 t2024-01-01T00:00:00Z i1 uuser "
            "Ttype=multipolygon,natural=sand Mw10@outer",
            "r100 v1 dV c2 t2024-01-01T00:00:00Z i1 uuser "
            "Ttype=multipolygon,natural=sand Mw11@outer",
        ])
        self.assertEqual(len(merged), 1)
        self.assertIn("Mw10@outer,w11@outer", merged[0])

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_split_relation_members_survive_merge(self):
        """Обе половины отношения из разных выгрузок остаются в нём."""
        first_relation = RING_FIRST.replace(
            "<member type='way' ref='11' role='outer'/>\n", "")
        second_relation = RING_SECOND.replace(
            "</osm>",
            "<relation id='100'>\n"
            "  <member type='way' ref='11' role='outer'/>\n"
            "  <tag k='type' v='multipolygon'/>\n"
            "  <tag k='natural' v='sand'/>\n"
            "</relation>\n</osm>",
        )
        with tempfile.TemporaryDirectory() as directory:
            first = self._make_pbf_from(directory, "first", first_relation)
            second = self._make_pbf_from(
                directory, "second", second_relation)
            bbox = BBox(-0.5, -0.5, 3.5, 3.5)
            paths, temporary, covering = osmium_prefilter.prefilter_sources(
                [str(first), str(second)], bbox, _config(directory)
            )
            extracts = [
                path for path in paths
                if "extract" in path and "covering" not in path
            ]
            self.assertEqual(len(extracts), 1)
            result = subprocess.run(
                [OSMIUM, "cat", extracts[0], "-f", "opl"],
                capture_output=True, text=True, check=True,
            )
            relation = next(
                line for line in result.stdout.splitlines()
                if line.startswith("r100")
            )
            self.assertIn("w10@outer", relation)
            self.assertIn("w11@outer", relation)

    @unittest.skipUnless(OSMIUM, "osmium недоступен")
    def test_single_source_is_not_merged(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_pbf(directory)
            bbox = BBox(42.9, 41.9, 43.1, 42.1)
            paths, temporary, covering = osmium_prefilter.prefilter_sources(
                [str(source)], bbox, _config(directory)
            )
            extracts = [
                path for path in paths
                if "extract" in path and "covering" not in path
            ]
            self.assertEqual(len(extracts), 1)
            self.assertNotIn("merged", extracts[0])


def _config(directory):
    from qgis_xtopo.core.config import Config

    return Config(qgis_projects_dir=directory, project_name="test")


if __name__ == "__main__":
    unittest.main()
