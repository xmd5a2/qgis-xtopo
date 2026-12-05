import html
import importlib.util
import json
import os
import re
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAS_QGIS = importlib.util.find_spec("qgis") is not None

try:
    from osgeo import ogr, osr
except ImportError:
    ogr = osr = None


@unittest.skipUnless(HAS_QGIS, "QGIS Python bindings are not available")
class PipelineIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests import qgis_app

        cls.app = qgis_app()

    def setUp(self):
        # Настройки экспорта общие для панелей: тест, поменявший формат
        # листа, не должен влиять на следующий.
        self._clear_export_settings()

    def tearDown(self):
        self._clear_export_settings()

    @staticmethod
    def _clear_export_settings():
        from qgis.PyQt.QtCore import QSettings

        from qgis_xtopo.core import i18n

        settings = QSettings(*i18n.SETTINGS_GROUP)
        for key in (
            "export/page_format", "export/orientation", "export/dpi",
            "export/grid",
        ):
            settings.remove(key)

    @classmethod
    def tearDownClass(cls):
        from qgis.core import QgsProject

        # QGIS 3.34 can crash while destroying the default project style
        # during exitQgis() if widgets/models created by the tests are still
        # alive.  Drop the project data and pending deferred deletions first.
        cls.app.processEvents()
        QgsProject.instance().clear()
        cls.app.processEvents()

    @unittest.skipUnless(
        os.environ.get("QGIS_XTOPO_TEST_PBF")
        and Path(os.environ["QGIS_XTOPO_TEST_PBF"]).exists(),
        "Set QGIS_XTOPO_TEST_PBF to a local .pbf file to run this test",
    )
    def test_pbf_extract(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pbf_source import prepare_dataset
        from qgis_xtopo.core.resources import read_query

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="pbf",
                bbox="1.4,42.4,1.8,42.7",
                array_queries=["water", "places_main", "highway_main"],
                source_mode="pbf",
                pbf_path=os.environ["QGIS_XTOPO_TEST_PBF"],
            )
            config.ensure_directories()
            dataset = prepare_dataset(
                config,
                BBox(1.4, 42.4, 1.8, 42.7),
                config.array_queries,
                {name: read_query(name) for name in config.array_queries},
            )
            try:
                self.assertIn("water", dataset.feature_files)
                self.assertIn("places_main", dataset.feature_files)
                self.assertGreater(dataset.feature_files["water"].stat().st_size, 0)
            finally:
                dataset.close()

    @unittest.skipUnless(
        os.environ.get("QGIS_XTOPO_TEST_PBF")
        and Path(os.environ["QGIS_XTOPO_TEST_PBF"]).exists(),
        "Set QGIS_XTOPO_TEST_PBF to a local .pbf file to run this test",
    )
    def test_pbf_probe(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pbf_source import probe_dataset
        from qgis_xtopo.core.resources import read_query

        names = ["water", "places_main", "highway_main"]
        texts = {name: read_query(name) for name in names}
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="probe",
                bbox="1.4,42.4,1.8,42.7",
                array_queries=names,
                source_mode="pbf",
                pbf_path=os.environ["QGIS_XTOPO_TEST_PBF"],
            )
            config.ensure_directories()
            probe = probe_dataset(
                config, BBox(1.4, 42.4, 1.8, 42.7), names, texts
            )
        self.assertGreater(probe.total, 0)
        self.assertGreater(probe.in_bbox, 0)
        self.assertGreater(probe.matched, 0)
        self.assertGreater(probe.elapsed, 0)

    @unittest.skipUnless(
        os.environ.get("QGIS_XTOPO_TEST_PBF")
        and Path(os.environ["QGIS_XTOPO_TEST_PBF"]).exists(),
        "Set QGIS_XTOPO_TEST_PBF to a local .pbf file to run this test",
    )
    def test_pbf_fast_probe(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pbf_fast import probe_fast
        from qgis_xtopo.core.resources import read_query

        names = ["water", "places_main", "highway_main"]
        texts = {name: read_query(name) for name in names}
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="probe",
                bbox="1.4,42.4,1.8,42.7",
                array_queries=names,
                source_mode="pbf",
                pbf_path=os.environ["QGIS_XTOPO_TEST_PBF"],
            )
            probe = probe_fast(
                config, BBox(1.4, 42.4, 1.8, 42.7), names, texts
            )
        self.assertGreater(probe.total, 0)
        self.assertGreater(probe.in_bbox, 0)
        self.assertGreater(probe.matched, 0)
        self.assertGreater(probe.elapsed, 0)
        self.assertLessEqual(probe.sampled_blobs, probe.total_blobs)

    @unittest.skipUnless(
        os.environ.get("QGIS_XTOPO_TEST_PBF")
        and Path(os.environ["QGIS_XTOPO_TEST_PBF"]).exists(),
        "Set QGIS_XTOPO_TEST_PBF to a local .pbf file to run this test",
    )
    def test_multi_source_deduplicates(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pbf_source import prepare_dataset
        from qgis_xtopo.core.resources import read_query

        names = ["water", "places_main", "highway_main"]
        texts = {name: read_query(name) for name in names}
        source = os.environ["QGIS_XTOPO_TEST_PBF"]
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="multi",
                bbox="1.4,42.4,1.8,42.7",
                array_queries=names,
                source_mode="pbf",
                pbf_path=source,
            )
            config.ensure_directories()
            one = prepare_dataset(
                config, BBox(1.4, 42.4, 1.8, 42.7), names, texts,
                sources=[source],
            )
            try:
                single = {
                    name: path.read_text(encoding="utf-8").count("\n")
                    for name, path in one.feature_files.items()
                }
            finally:
                one.close()
            two = prepare_dataset(
                config, BBox(1.4, 42.4, 1.8, 42.7), names, texts,
                sources=[source, source],
            )
            try:
                doubled = {
                    name: path.read_text(encoding="utf-8").count("\n")
                    for name, path in two.feature_files.items()
                }
            finally:
                two.close()
        self.assertTrue(single)
        self.assertEqual(single, doubled)

    def test_file_extract_modes(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        # Каждый хост выгрузок — отдельный режим, отдельного выбора хоста нет.
        modes = [
            dock.source_mode.itemData(index)
            for index in range(dock.source_mode.count())
        ]
        for key in ("geo2day", "osmfr", "movisda"):
            self.assertIn(key, modes)
            dock.source_mode.setCurrentIndex(dock.source_mode.findData(key))
            self.assertTrue(dock.map_index_group.isVisibleTo(dock))
            self.assertFalse(dock.source_value.isVisibleTo(dock))
        self.assertFalse(hasattr(dock, "extract_provider"))
        # Режим выреза по рамке: список карт не нужен.
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("slice"))
        self.assertFalse(dock.map_index_group.isVisibleTo(dock))
        self.assertFalse(dock.source_value.isVisibleTo(dock))

    def test_source_hint_height_follows_wrapping(self):
        """Последняя строка подсказки не обрезается после переноса."""
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("pbf"))
        dock.resize(460, 620)
        dock.show()
        for _ in range(3):
            self.app.processEvents()
        hint = dock.source_hint
        self.assertGreater(hint.width(), 0)
        self.assertGreaterEqual(
            hint.height(), hint.heightForWidth(hint.width())
        )
        dock.close()
        dock.deleteLater()

    def test_dock_is_compact(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        self.assertEqual(dock.tabs.count(), 4)
        self.assertEqual(dock.tabs.tabText(dock.project_tab_index), "Проект")
        self.assertFalse(dock.tabs.isTabEnabled(dock.project_tab_index))
        self.assertEqual(dock.tabs.currentIndex(), 0)
        # Подблок «Атлас» с заголовком добавляет высоту рамки, а авто-режим
        # изолиний — ещё одну строку настроек рельефа.
        self.assertLessEqual(dock.minimumSizeHint().height(), 700)
        self.assertFalse(dock.log_toggle.isChecked())
        self.assertEqual(dock.overpass_server.count(), 4)
        self.assertEqual(
            dock.overpass_server.itemData(1),
            "https://overpass.private.coffee/api/interpreter",
        )
        self.assertEqual(dock.source_mode.count(), 9)
        self.assertEqual(dock.source_mode.itemData(0), "geofabrik")
        self.assertEqual(
            dock.source_mode.itemText(0), "Карты с Geofabrik"
        )
        self.assertEqual(dock.source_mode.itemData(1), "slice")
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("geofabrik"))
        self.assertEqual(dock.source_label.text(), "")
        self.assertFalse(dock.source_label.isVisibleTo(dock))
        self.assertFalse(dock.source_value.isVisibleTo(dock))
        self.assertFalse(dock.source_value.isEnabled())
        self.assertFalse(dock.browse_source.isVisibleTo(dock))
        self.assertFalse(dock.download_pbf_button.isVisibleTo(dock))
        self.assertFalse(hasattr(dock, "download_maps_button"))
        self.assertTrue(dock.map_index_status.isVisibleTo(dock))
        self.assertFalse(dock.close_button.isEnabled())
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("pbf"))
        self.assertTrue(dock.source_value.isVisibleTo(dock))
        self.assertIn(".pbf", dock.source_value.placeholderText())
        self.assertIn("охват", dock.source_hint.text())
        self.assertNotIn("osmium", dock.source_hint.text())
        self.assertEqual(dock.source_label.text(), "Файл PBF:")
        self.assertFalse(dock.source_value.text().startswith("http"))
        self.assertTrue(dock.browse_source.isEnabled())
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("local"))
        self.assertEqual(dock.source_label.text(), "Команда:")
        self.assertIn("osm3s_query", dock.source_value.text())
        self.assertIn("--db-dir", dock.source_value.text())
        self.assertFalse(dock.browse_source.isEnabled())
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("ssh"))
        self.assertEqual(dock.source_label.text(), "SSH-команда:")
        self.assertIn("ssh user@server", dock.source_value.text())
        self.assertFalse(dock.browse_source.isEnabled())
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("overpass"))
        self.assertEqual(dock.source_label.text(), "Сервер:")
        self.assertEqual(
            dock.source_value.text(), dock.overpass_server.currentData()
        )
        self.assertFalse(dock.browse_source.isEnabled())
        self.assertEqual(dock.area_label.text(), "Охват:")
        self.assertEqual(dock.bbox.placeholderText(), "")
        self.assertEqual(
            [dock.tabs.tabText(index) for index in range(dock.tabs.count())],
            ["Данные", "Рельеф", "Слои", "Проект"],
        )
        from qgis.PyQt.QtWidgets import QPushButton

        button_texts = [button.text() for button in dock.findChildren(QPushButton)]
        self.assertNotIn("Текущий вид", button_texts)
        self.assertNotIn("Загрузить карты", button_texts)
        # Строка статуса больше не фиксирована по высоте: длинный
        # прогресс с ETA переносится и не обрезается.
        self.assertGreater(
            dock.status.maximumHeight(), dock.status.minimumHeight()
        )
        self.assertTrue(dock.prepare_button.styleSheet())
        dock.deleteLater()

    def test_dock_terrain_enabled_by_default(self):
        """Без сохранённых настроек рельеф обрабатывается по умолчанию."""
        from qgis.PyQt.QtCore import QSettings

        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        settings = QSettings("qgis-xtopo", "qgis-xtopo")
        saved = settings.value("generate_terrain")
        settings.remove("generate_terrain")
        try:
            dock = XtopoDockWidget(None)
            try:
                self.assertTrue(dock.generate_terrain.isChecked())
            finally:
                dock.deleteLater()
        finally:
            if saved is None:
                settings.remove("generate_terrain")
            else:
                settings.setValue("generate_terrain", saved)

    def test_dock_project_panel(self):
        import tempfile

        from qgis.core import (
            QgsFeature, QgsGeometry, QgsLineSymbol, QgsProject,
            QgsRuleBasedRenderer, QgsVectorLayer,
        )
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        project = QgsProject.instance()
        project.clear()
        with tempfile.TemporaryDirectory() as directory:
            crop = Path(directory) / "crop.geojson"
            crop.write_text(
                '{"type":"FeatureCollection","features":[{"type":"Feature",'
                '"properties":{},"geometry":{"type":"Polygon","coordinates":'
                '[[[0,0],[0,1],[1,1],[1,0],[0,0]]]}}]}',
                encoding="utf-8",
            )
            dock = XtopoDockWidget(None)
            try:
                bbox = QgsVectorLayer(str(crop), "BBOX", "ogr")
                isolines = QgsVectorLayer(
                    "LineString?crs=EPSG:4326&field=ELEV:integer",
                    "[TERRAIN] isolines regular",
                    "memory",
                )
                root_rule = QgsRuleBasedRenderer.Rule(None)
                for value, active in ((50, True), (10, True), (5, False)):
                    rule = QgsRuleBasedRenderer.Rule(QgsLineSymbol())
                    rule.setLabel(str(value))
                    rule.setFilterExpression(f'"ELEV" % {value} = 0')
                    rule.setActive(active)
                    root_rule.appendChild(rule)
                isolines.setRenderer(QgsRuleBasedRenderer(root_rule))
                feature = QgsFeature(isolines.fields())
                feature.setAttribute("ELEV", 25)
                feature.setGeometry(QgsGeometry.fromWkt("LINESTRING (0 0, 1 1)"))
                isolines.dataProvider().addFeature(feature)
                steep = QgsVectorLayer(
                    "Point?crs=EPSG:4326&field=id:integer",
                    "[TERRAIN] slope (steep)",
                    "memory",
                )
                project.addMapLayers([bbox, isolines, steep])
                root = project.layerTreeRoot()
                root.findLayer(isolines.id()).setItemVisibilityChecked(False)
                root.findLayer(steep.id()).setItemVisibilityChecked(False)

                dock.log_toggle.setChecked(True)
                dock._refresh_project_state()
                panel = dock.project_panel
                self.assertTrue(dock.tabs.isTabEnabled(dock.project_tab_index))
                for index in range(3):
                    self.assertFalse(dock.tabs.isTabEnabled(index))
                self.assertIs(dock.tabs.currentWidget(), panel)
                self.assertFalse(dock.log_toggle.isChecked())
                self.assertFalse(dock.prepare_button.isEnabled())
                self.assertFalse(dock.open_button.isEnabled())
                self.assertEqual(dock.prepare_button.styleSheet(), "")
                self.assertFalse(panel.isolines_check.isChecked())
                self.assertEqual(
                    panel.isolines_check.text(), "Контуры высот (изогипсы)"
                )
                self.assertFalse(panel.isolines_check.icon().isNull())
                self.assertEqual(panel.rules_title.text(), "Кратность:")
                self.assertFalse(panel.rules_title.isHidden())
                self.assertEqual(len(panel._rule_checks), 3)
                states = {
                    label: box.isChecked() for box, label in panel._rule_checks
                }
                self.assertTrue(states["50"])
                self.assertTrue(states["10"])
                self.assertFalse(states["5"])

                panel.isolines_check.setChecked(True)
                node = root.findLayer(isolines.id())
                self.assertTrue(node.itemVisibilityChecked())
                box5 = next(
                    box for box, label in panel._rule_checks if label == "5"
                )
                box10 = next(
                    box for box, label in panel._rule_checks if label == "10"
                )
                box50 = next(
                    box for box, label in panel._rule_checks if label == "50"
                )
                self.assertTrue(box5.isEnabled())
                self.assertFalse(box10.isEnabled())
                self.assertFalse(box50.isEnabled())
                box5.setChecked(True)
                renderer = isolines.renderer()
                active = {
                    rule.label(): rule.active()
                    for rule in renderer.rootRule().children()
                }
                self.assertTrue(active["5"])

                node.setItemVisibilityChecked(False)
                self.assertFalse(panel.isolines_check.isChecked())

                panel.steep_check.setChecked(True)
                steep_node = root.findLayer(steep.id())
                self.assertTrue(steep_node.itemVisibilityChecked())

                project.clear()
                dock._refresh_project_state()
                self.assertFalse(dock.tabs.isTabEnabled(dock.project_tab_index))
                for index in range(3):
                    self.assertTrue(dock.tabs.isTabEnabled(index))
                self.assertEqual(dock.tabs.currentIndex(), 0)
                self.assertTrue(dock.prepare_button.isEnabled())
                self.assertTrue(dock.prepare_button.styleSheet())
            finally:
                dock._project_timer.stop()
                project.clear()
                dock.deleteLater()

    def test_glacier_isolines_follow_interval_checkboxes(self):
        """Галочки «Кратность» действуют и на изолинии ледников.

        Изолинии ледников рисуются теми же интервалами, что и обычные,
        поэтому включение и снятие кратности должно менять оба слоя.
        """
        from qgis.core import (
            QgsFeature, QgsGeometry, QgsLineSymbol, QgsProject,
            QgsRuleBasedRenderer, QgsVectorLayer,
        )
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        project = QgsProject.instance()
        project.clear()
        dock = XtopoDockWidget(None)
        try:
            with tempfile.TemporaryDirectory() as directory:
                crop = Path(directory) / "crop.geojson"
                crop.write_text(
                    '{"type":"FeatureCollection","features":[{"type":"Feature",'
                    '"properties":{},"geometry":{"type":"Polygon","coordinates":'
                    '[[[0,0],[0,1],[1,1],[1,0],[0,0]]]}}]}',
                    encoding="utf-8",
                )
                project.addMapLayer(
                    QgsVectorLayer(str(crop), "BBOX", "ogr")
                )
                layers = {}
                for name in (
                    "[TERRAIN] isolines regular",
                    "[TERRAIN] isolines glacier",
                    "[TERRAIN] isolines regular overview",
                    "[TERRAIN] isolines glacier overview",
                ):
                    layer = QgsVectorLayer(
                        "LineString?crs=EPSG:4326&field=ELEV:integer",
                        name,
                        "memory",
                    )
                    root_rule = QgsRuleBasedRenderer.Rule(None)
                    for value in (50, 10, 5):
                        rule = QgsRuleBasedRenderer.Rule(QgsLineSymbol())
                        rule.setLabel(str(value))
                        rule.setFilterExpression(f'"ELEV" % {value} = 0')
                        rule.setActive(value != 5)
                        root_rule.appendChild(rule)
                    layer.setRenderer(QgsRuleBasedRenderer(root_rule))
                    feature = QgsFeature(layer.fields())
                    feature.setAttribute("ELEV", 25)
                    feature.setGeometry(QgsGeometry.fromWkt("LINESTRING (0 0, 1 1)"))
                    layer.dataProvider().addFeature(feature)
                    layers[name] = layer
                project.addMapLayers(list(layers.values()))

                dock._refresh_project_state()
                panel = dock.project_panel
                self.assertEqual(len(panel._rule_checks), 3)

                regular = layers["[TERRAIN] isolines regular"]
                glacier = layers["[TERRAIN] isolines glacier"]

                def active(layer):
                    return {
                        rule.label(): rule.active()
                        for rule in layer.renderer().rootRule().children()
                    }

                self.assertFalse(active(glacier)["5"])
                box5 = next(
                    box for box, label in panel._rule_checks if label == "5"
                )
                box5.setChecked(True)
                self.assertTrue(active(glacier)["5"])
                for name in layers:
                    self.assertEqual(active(layers[name]), active(regular), name)

                box5.setChecked(False)
                self.assertFalse(active(glacier)["5"])
                self.assertEqual(active(glacier), active(regular))
        finally:
            dock._project_timer.stop()
            project.clear()
            dock.deleteLater()

    def test_scale_bar_length_and_label(self):
        """Шкала масштаба подбирает «круглое» расстояние."""
        from qgis_xtopo.gui.extentdialog import scale_bar

        length, text = scale_bar(10.0)
        self.assertAlmostEqual(length, 100.0)
        self.assertEqual(text, "1 км")
        length, text = scale_bar(0.5)
        self.assertEqual(text, "50 м")
        # Невозможные значения не дают полосы.
        self.assertEqual(scale_bar(0)[0], 0.0)

    def test_scale_bar_in_feet(self):
        """В футах шкала подбирает «круглое» число футов."""
        from qgis_xtopo.gui.extentdialog import scale_bar

        length, text = scale_bar(0.3048, units="ft")
        self.assertAlmostEqual(length, 100.0, places=3)
        self.assertEqual(text, "100 ф")
        length, text = scale_bar(10.0, units="ft")
        self.assertAlmostEqual(length, 2000.0 / 32.8084, places=3)
        self.assertEqual(text, "2 000 ф")

    def test_layout_scale_bar_uses_ground_meters_in_mercator(self):
        """Линейка макета в EPSG:3857 переводит метры в земные."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsLayoutItemMap, QgsLayoutPoint,
            QgsLayoutSize, QgsPrintLayout, QgsProject, QgsRectangle,
            QgsUnitTypes,
        )
        from qgis_xtopo.core.measure import mercator_ground_factor
        from qgis_xtopo.gui.layoutscalebar import LayoutScaleBarItem

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("scale")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(100, 100, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        map_item.setExtent(QgsRectangle(0, 8_700_000, 100_000, 8_800_000))
        layout.addLayoutItem(map_item)
        bar = LayoutScaleBarItem(layout, map_item)
        bar.attemptResize(
            QgsLayoutSize(50, 10, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(bar)
        try:
            expected = 1000.0 * mercator_ground_factor(8_750_000)
            self.assertAlmostEqual(
                bar._meters_per_mm(), expected, places=3
            )
            self.assertLess(bar._meters_per_mm(), 1000.0)
        finally:
            project.clear()

    def test_canvas_scale_bar_shows_ground_meters(self):
        """Шкала на холсте считает земные метры и следует за охватом."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.canvasscalebar import MARGIN, CanvasScaleBar

        canvas = QgsMapCanvas()
        canvas.resize(640, 480)
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        canvas.setExtent(QgsRectangle(0, 8_700_000, 100_000, 8_800_000))
        bar = CanvasScaleBar(canvas)
        try:
            self.assertEqual(bar.current_scale()[1], "10 км")
            geometry = bar.geometry()
            self.assertEqual(geometry.left(), MARGIN)
            self.assertEqual(
                geometry.y() + geometry.height() + MARGIN,
                canvas.viewport().height(),
            )
            # Перетаскивание двигает сцену, а шкала остаётся на месте.
            canvas.setSceneRect(
                -50, -30,
                canvas.viewport().width(), canvas.viewport().height(),
            )
            self.assertEqual(bar.geometry(), geometry)
            # Приближение пересчитывает «круглое» расстояние.
            canvas.setSceneRect(
                0, 0,
                canvas.viewport().width(), canvas.viewport().height(),
            )
            canvas.setExtent(
                QgsRectangle(0, 8_700_000, 20_000, 8_720_000)
            )
            self.assertEqual(bar.current_scale()[1], "2 км")
        finally:
            bar.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_canvas_scale_bar_follows_feet_setting(self):
        """Шкала на холсте переходит на футы вместе с данными карты."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsExpressionContextUtils,
            QgsProject, QgsRectangle,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.core import map_units
        from qgis_xtopo.gui.canvasscalebar import CanvasScaleBar

        project = QgsProject.instance()
        QgsExpressionContextUtils.setProjectVariable(
            project, map_units.DATA_VARIABLE, "ft"
        )
        for name in (
            map_units.DATA_VARIABLE, map_units.VARIABLE
        ):
            self.addCleanup(
                QgsExpressionContextUtils.removeProjectVariable,
                project,
                name,
            )
        canvas = QgsMapCanvas()
        canvas.resize(640, 480)
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        canvas.setExtent(QgsRectangle(0, 8_700_000, 100_000, 8_800_000))
        bar = CanvasScaleBar(canvas)
        try:
            self.assertTrue(bar.current_scale()[1].endswith(" ф"))
            # Подписи можно переключить в метры, хотя данные в футах:
            # изолинии остаются в футах, шкала следует единицам подписей.
            QgsExpressionContextUtils.setProjectVariable(
                project, map_units.VARIABLE, "m"
            )
            self.assertTrue(bar.current_scale()[1].endswith(" км"))
        finally:
            bar.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_canvas_scale_bar_belongs_to_plugin_project(self):
        """Шкала появляется только у проекта плагина и снимается с него."""
        from qgis.core import QgsCoordinateReferenceSystem
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            panel._update_tool_actions(True)
            self.assertIsNotNone(panel._canvas_scale_bar)
            self.assertIs(panel._canvas_scale_bar_canvas, canvas)
            panel._update_tool_actions(False)
            self.assertIsNone(panel._canvas_scale_bar)
        finally:
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_coordinate_grid_step_and_labels(self):
        """Шаг сетки круглый, подписи DMS со стороной света впереди."""
        from qgis_xtopo.gui.layoutgrid import (
            GRID_STEPS,
            choose_grid_step,
            format_coordinate,
        )

        # 0,4° по долготе при шаге 5′ дают около 5 столбцов,
        # 0,3° по широте — около 4 строк.
        self.assertAlmostEqual(
            choose_grid_step(0.4, (5, 6)), 5.0 / 60.0, places=9
        )
        self.assertAlmostEqual(
            choose_grid_step(0.3, (3, 4)), 5.0 / 60.0, places=9
        )
        self.assertIn(choose_grid_step(0.4, (5, 6)), GRID_STEPS)
        self.assertEqual(format_coordinate(45.5, True), "E45°30′00″")
        self.assertEqual(format_coordinate(-45.5, True), "W45°30′00″")
        self.assertEqual(format_coordinate(50.75, False), "N50°45′00″")
        self.assertEqual(format_coordinate(-0.25, False), "S00°15′00″")

    def test_project_panel_coordinate_grid_item(self):
        """Галочка добавляет сетку в макет и убирает её после экспорта."""
        from qgis.core import (
            QgsLayoutItemMap, QgsLayoutSize, QgsPrintLayout, QgsProject,
            QgsUnitTypes,
        )
        from qgis_xtopo.gui.layoutgrid import LayoutCoordinateGridItem
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        panel = ProjectPanel(None)
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("grid")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(map_item)
        try:
            self.assertFalse(panel.export_grid.isChecked())
            items = [
                item for item in layout.items()
                if isinstance(item, LayoutCoordinateGridItem)
            ]
            self.assertEqual(items, [])

            panel.export_grid.setChecked(True)
            panel._configure_export_grid(map_item)
            items = [
                item for item in layout.items()
                if isinstance(item, LayoutCoordinateGridItem)
            ]
            self.assertEqual(len(items), 1)
            self.assertGreater(items[0].zValue(), map_item.zValue())

            panel._restore_export_grid()
            items = [
                item for item in layout.items()
                if isinstance(item, LayoutCoordinateGridItem)
            ]
            self.assertEqual(items, [])
        finally:
            panel.deleteLater()
            project.clear()

    def test_mercator_scale_bar_uses_ground_meters(self):
        """Метры EPSG:3857 на широте 62° примерно вдвое длиннее земных."""
        import math

        from qgis_xtopo.core.measure import (
            WEB_MERCATOR_RADIUS,
            mercator_ground_factor,
        )

        latitude = math.radians(61.5)
        y = WEB_MERCATOR_RADIUS * math.log(
            math.tan(math.pi / 4.0 + latitude / 2.0)
        )
        self.assertAlmostEqual(
            mercator_ground_factor(y),
            math.cos(latitude),
            places=6,
        )
        self.assertAlmostEqual(mercator_ground_factor(0.0), 1.0, places=9)

    def test_sheet_scale_label(self):
        """Масштаб листа — ширина местности, делённая на ширину страницы."""
        from qgis_xtopo.core.measure import format_scale

        self.assertEqual(format_scale(10.0, 297.0), "1:33 670")
        self.assertEqual(format_scale(1.0, 100.0), "1:10 000")
        self.assertEqual(format_scale(0, 297.0), "")
        self.assertEqual(format_scale(10.0, 0), "")

    def test_atlas_sheet_shows_its_size(self):
        """Вдоль границ листа атласа показывается его размер и масштаб."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsRectangle,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.atlas import SheetSizeLabels

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        labels = SheetSizeLabels(canvas, page_width_mm=297.0)
        # Прямоугольник примерно 10 x 10 км в метрах EPSG:3857.
        labels.set_rectangle(
            QgsRectangle(0, 0, 10000, 10000),
            QgsCoordinateReferenceSystem("EPSG:3857"),
        )
        self.assertIn("км", labels.width_text)
        self.assertIn("км", labels.height_text)
        # После трёх пробелов — масштаб, который получится при экспорте.
        self.assertIn("   1:", labels.width_text)
        self.assertNotIn("   ", labels.height_text)
        # 10 000 метров в EPSG:3857 — это ровно 10 км на местности.
        value = float(labels.width_text.split()[0].replace(",", "."))
        self.assertGreater(value, 9.5)
        self.assertLess(value, 10.5)

    def test_project_panel_has_qgis_measure_and_identify(self):
        """В панели инструментов есть штатные инструменты QGIS."""
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        panel = ProjectPanel(None)
        try:
            names = [
                action.objectName() or action.text()
                for action in panel.toolbar.actions()
            ]
            self.assertTrue(
                any("мерить" in name.lower() for name in names),
                "в панели нет инструмента измерения",
            )
            self.assertTrue(
                any("определ" in name.lower() for name in names),
                "в панели нет инструмента определения объектов",
            )
            # Меню измерения предлагает все режимы QGIS.
            menu = panel.measure_action.menu()
            self.assertIsNotNone(menu)
            titles = [action.text() for action in menu.actions()]
            self.assertEqual(len(titles), 4)
        finally:
            panel.deleteLater()

    def test_project_panel_tool_order_and_identify_panel(self):
        """«Прокрутка» стоит перед «Вписать», панель определения закрывается."""
        from unittest import mock

        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtWidgets import QDockWidget, QMainWindow

        from qgis_xtopo.gui.projectpanel import ProjectPanel

        panel = ProjectPanel(None)
        window = QMainWindow()
        try:
            self.assertEqual(
                panel.toolbar.actions()[:2],
                [panel.pan_action, panel.fit_action],
            )
            window.show()
            dock = QDockWidget("Результат определения", window)
            dock.setObjectName("IdentifyResultsDock")
            window.addDockWidget(Qt.LeftDockWidgetArea, dock)
            dock.show()
            self.app.processEvents()
            self.assertTrue(dock.isVisible())
            panel.iface = mock.Mock()
            panel.iface.mainWindow.return_value = window
            panel._close_identify_results()
            self.app.processEvents()
            self.assertFalse(dock.isVisible())
        finally:
            panel.deleteLater()
            window.deleteLater()

    def test_short_status_keeps_path_tail(self):
        """Длинный путь в строке статуса обрезается, но читается."""
        from qgis_xtopo.gui.dockwidget import _short_status

        short = _short_status("Готово")
        self.assertEqual(short, "Готово")
        long = _short_status(
            "Готово: /home/user/qgis_projects/automap_test/automap_test.qgz"
        )
        self.assertLessEqual(len(long), 58)
        self.assertIn("…", long)
        self.assertTrue(long.endswith("automap_test.qgz"))

        # Прогресс не сокращается: иначе обрежется ETA в конце строки.
        progress = (
            "Загрузка карт: 18% (117/623 МБ) · 0/1 · 2.2 МБ/с · ~4 мин"
        )
        self.assertEqual(_short_status(progress), progress)

    def test_isolines_availability_respects_step(self):
        from qgis.core import (
            QgsFeature, QgsGeometry, QgsLineSymbol, QgsRuleBasedRenderer,
            QgsVectorLayer,
        )
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        filters = {
            1000: '"ELEV" % 1000 = 0 AND "ELEV" != 0',
            200: '"ELEV" % 1000 != 0 AND "ELEV" % 200 = 0',
            100: '"ELEV" % 1000 != 0 AND "ELEV" % 100 = 0',
            50: (
                '"ELEV" % 1000 != 0 AND "ELEV" % 100 != 0 '
                'AND "ELEV" % 50 = 0'
            ),
            25: (
                '"ELEV" % 1000 != 0 AND "ELEV" % 100 != 0 '
                'AND "ELEV" % 50 != 0 AND "ELEV" % 25 = 0'
            ),
            10: (
                '"ELEV" % 1000 != 0 AND "ELEV" % 100 != 0 '
                'AND "ELEV" % 50 != 0 AND "ELEV" % 10 = 0'
            ),
            5: (
                '"ELEV" % 1000 != 0 AND "ELEV" % 100 != 0 '
                'AND "ELEV" % 50 != 0 AND "ELEV" % 10 != 0 '
                'AND "ELEV" % 5 = 0'
            ),
        }
        layer = QgsVectorLayer(
            "LineString?crs=EPSG:4326&field=ELEV:integer",
            "[TERRAIN] isolines regular",
            "memory",
        )
        root_rule = QgsRuleBasedRenderer.Rule(None)
        for value in sorted(filters, reverse=True):
            rule = QgsRuleBasedRenderer.Rule(QgsLineSymbol())
            rule.setLabel(str(value))
            rule.setFilterExpression(filters[value])
            root_rule.appendChild(rule)
        layer.setRenderer(QgsRuleBasedRenderer(root_rule))
        for elevation in (100, 200, 300, 1000):
            feature = QgsFeature(layer.fields())
            feature.setAttribute("ELEV", elevation)
            feature.setGeometry(QgsGeometry.fromWkt("LINESTRING (0 0, 1 1)"))
            layer.dataProvider().addFeature(feature)

        panel = ProjectPanel(None)
        try:
            rules = [
                (value, str(value), True) for value in sorted(filters)
            ]
            available = panel._available_rule_labels(layer, rules)
            for label in ("5", "10", "25", "50"):
                self.assertFalse(available[label], label)
            for label in ("100", "200", "1000"):
                self.assertTrue(available[label], label)
        finally:
            panel.deleteLater()

    def test_terrain_units_switch_isolines_steps(self):
        """Футы на вкладке «Рельеф» пересобирают кратности в футах."""
        from qgis_xtopo.core import map_units
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        saved = map_units.prep_units()
        self.addCleanup(map_units.set_prep_units, saved, False)
        map_units.set_prep_units("m", save=False)
        dock = XtopoDockWidget(None)
        try:
            dock.generate_terrain.setChecked(True)
            combo = dock.terrain_units_combo
            self.assertEqual(combo.currentData(), "m")
            self.assertIn("м", dock.isolines_steps_label.text())
            self.assertEqual(
                sorted(dock.isolines_steps), [5, 10, 25, 50, 100, 200]
            )
            self.assertEqual(dock._current_isolines_step(), 10)

            combo.setCurrentIndex(combo.findData("ft"))
            self.app.processEvents()
            self.assertEqual(map_units.prep_units(), "ft")
            self.assertEqual(
                sorted(dock.isolines_steps),
                [20, 40, 100, 200, 500, 1000],
            )
            self.assertIn("ф", dock.isolines_steps_label.text())
            self.assertEqual(dock._current_isolines_step(), 40)
            self.assertEqual(
                dock.isolines_steps[20].text(), "20 ф"
            )
            self.assertEqual(dock._current_isolines_units(), "ft")
        finally:
            dock.deleteLater()

    def test_prepare_config_keeps_isolines_units(self):
        """Единицы подготовки попадают в Config."""
        from qgis_xtopo.core import map_units
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        saved = map_units.prep_units()
        self.addCleanup(map_units.set_prep_units, saved, False)
        map_units.set_prep_units("ft", save=False)
        dock = XtopoDockWidget(None)
        try:
            dock.generate_terrain.setChecked(True)
            dock._fill_terrain_units_combo("ft")
            dock._rebuild_isolines_steps("ft", 40)
            config = dock._terrain_estimate_config(
                BBox(0.0, 0.0, 1.0, 1.0)
            )
            self.assertEqual(config.isolines_units, "ft")
            self.assertEqual(config.isolines_step, 40)
        finally:
            dock.deleteLater()

    def test_dock_terrain_options(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            self.assertEqual(
                dock.hillshade_slope.text(), "Затенение рельефа и уклоны"
            )
            self.assertEqual(dock.isolines.text(), "Контуры высот")
            self.assertEqual(dock.smooth_isolines.text(), "Сглаживать контуры")
            # Метод масштабирования рельефа больше не выбирается.
            self.assertFalse(hasattr(dock, "resample_method"))
            dock.generate_terrain.setChecked(True)
            dock.dem_source.setCurrentIndex(
                dock.dem_source.findData("srtm")
            )
            dock.dem_dir.clear()
            # Ручные кратности доступны только при снятом «Авто по рельефу».
            dock.isolines_auto.setChecked(False)
            dock._set_isolines_step(10)
            self.assertEqual(dock._current_isolines_step(), 10)
            self.assertFalse(dock.isolines_steps[5].isChecked())
            self.assertTrue(dock.isolines_steps[10].isChecked())
            self.assertTrue(dock.isolines_steps[50].isChecked())

            # Отметка 5 м включает все кратные (зависимость как раньше).
            dock.isolines_steps[5].click()
            self.assertTrue(
                all(box.isChecked() for box in dock.isolines_steps.values())
            )
            self.assertEqual(dock._current_isolines_step(), 5)

            # Снятие убирает галочки по одной, в любом порядке.
            dock.isolines_steps[10].setChecked(False)
            checked = sorted(
                value for value, box in dock.isolines_steps.items()
                if box.isChecked()
            )
            self.assertEqual(checked, [5, 25, 50, 100, 200])
            dock.isolines_steps[25].setChecked(False)
            checked = sorted(
                value for value, box in dock.isolines_steps.items()
                if box.isChecked()
            )
            self.assertEqual(checked, [5, 50, 100, 200])
            self.assertEqual(dock._current_isolines_step(), 5)

            # Последнюю отметку снять нельзя.
            dock._set_isolines_step(200)
            dock.isolines_steps[200].setChecked(False)
            self.assertTrue(dock.isolines_steps[200].isChecked())

            dock.dem_source.setCurrentIndex(
                dock.dem_source.findData("manual")
            )
            self.assertFalse(dock.dem_dir_row.isHidden())
            dock.dem_dir.setText("/tmp/dem")
            self.assertIn("не найден", dock.dem_info.text())
            with tempfile.TemporaryDirectory() as dem:
                dock.dem_dir.setText(dem)
                self.assertIn("каталог выбран", dock.dem_info.text())
            dock.dem_source.setCurrentIndex(
                dock.dem_source.findData("srtm")
            )
            self.assertTrue(dock.dem_dir_row.isHidden())
            self.assertIn("NASA/USGS", dock.dem_info.text())

            # Число тайлов должно быть в короткой строке доступности,
            # а не теряться при переносе длинного текста.
            from qgis_xtopo.core import dem_sources

            dock._dem_availability = {
                "srtm": dem_sources.Availability(
                    available=True, checked=True,
                    message="весь охват, тайлов: 2",
                ),
            }
            dock._dem_check_message = ""
            dock._update_dem_info()
            self.assertIn("тайлов: 2", dock.dem_info.text())
            with tempfile.TemporaryDirectory() as directory:
                dock.projects_dir.setText(directory)
                dock.project_name.setText("demo")
                dock.bbox.setText("1,2,3,4")
                dock.source_mode.setCurrentIndex(
                    dock.source_mode.findData("geofabrik")
                )
                dock.dem_source.setCurrentIndex(
                    dock.dem_source.findData("manual")
                )
                dock.dem_dir.setText(str(Path(directory) / "missing"))
                with self.assertRaises(ValueError):
                    dock._build_config()
        finally:
            dock.deleteLater()

    def test_sheet_tool_fixed_aspect(self):
        from qgis.core import QgsPointXY
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.atlas import SheetMapTool

        canvas = QgsMapCanvas()
        tool = SheetMapTool(canvas, 297.0 / 210.0)
        tool.start_point = QgsPointXY(0, 0)
        rectangle = tool._rectangle(QgsPointXY(100, 20))
        self.assertAlmostEqual(
            rectangle.width() / rectangle.height(), 297.0 / 210.0, places=3
        )
        tool.deactivate()
        tool.dispose()
        canvas.deleteLater()

    def test_sheet_tool_previews_size_and_scale(self):
        """При протяжке листа сразу видны длина сторон и масштаб."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import QPoint, Qt
        from qgis_xtopo.gui.atlas import SheetMapTool

        class Event:
            def __init__(self, position):
                self._position = position

            def pos(self):
                return self._position

            def button(self):
                return Qt.LeftButton

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        canvas.resize(800, 600)
        canvas.setExtent(QgsRectangle(0, 0, 20000, 15000))
        tool = SheetMapTool(canvas, 297.0 / 210.0, 297.0)
        try:
            tool.canvasPressEvent(Event(QPoint(100, 400)))
            tool.canvasMoveEvent(Event(QPoint(500, 120)))
            labels = tool.size_labels
            self.assertTrue(labels.isVisible())
            self.assertIn("км", labels.width_text)
            self.assertIn("1:", labels.width_text)
            self.assertIn("км", labels.height_text)
            # Подписи обновляются, пока рамку тянут.
            width_text = labels.width_text
            tool.canvasMoveEvent(Event(QPoint(650, 120)))
            self.assertNotEqual(labels.width_text, width_text)
            tool.canvasReleaseEvent(Event(QPoint(650, 120)))
            self.assertFalse(labels.isVisible())
        finally:
            tool.dispose()
            canvas.deleteLater()

    def test_atlas_orientation_does_not_reshape_drawn_sheets(self):
        """Смена ориентации страницы не поворачивает нарисованные листы."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsRectangle,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            panel.page_orientation.setCurrentIndex(
                panel.page_orientation.findData("landscape")
            )
            panel._sheet_drawn(QgsRectangle(0, 0, 1000, 707))
            drawn = QgsRectangle(panel._sheets[0][0])
            self.assertAlmostEqual(
                drawn.width() / drawn.height(), 297.0 / 210.0, places=3
            )
            panel.page_orientation.setCurrentIndex(
                panel.page_orientation.findData("portrait")
            )
            # Уже нарисованная рамка остаётся как была.
            self.assertEqual(panel._sheets[0][0], drawn)
            self.assertAlmostEqual(
                panel._page_aspect(), 210.0 / 297.0, places=3
            )
        finally:
            panel.clear_atlas()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_project_orientation_follows_first_sheet(self):
        """Ориентацию экспорта задаёт первый лист, а не комбобокс."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsRectangle,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            panel.page_format.setCurrentIndex(
                panel.page_format.findData("A4")
            )
            panel.page_orientation.setCurrentIndex(
                panel.page_orientation.findData("portrait")
            )
            panel._sheet_drawn(QgsRectangle(0, 0, 707, 1000))
            # Второй лист рисуем уже в альбомной ориентации.
            panel.page_orientation.setCurrentIndex(
                panel.page_orientation.findData("landscape")
            )
            panel._sheet_drawn(QgsRectangle(0, 1000, 1000, 1707))
            self.assertEqual(panel._project_orientation(), "portrait")
            self.assertEqual(panel._sheet_orientation(1), "landscape")
            self.assertEqual(panel._sheet_rotation(0), 0)
            self.assertEqual(panel._sheet_rotation(1), 90)
            self.assertEqual(panel._project_page_size_mm(), (210.0, 297.0))
            # Ширина для масштабной подписи берётся по листу, а не по
            # текущему комбобоксу.
            self.assertEqual(
                panel._sheet_items[0][2].page_width_mm, 210.0
            )
            self.assertEqual(
                panel._sheet_items[1][2].page_width_mm, 297.0
            )
            # Удалили первый лист — ориентация перешла к следующему.
            panel._set_active_sheet(0)
            panel._remove_last_sheet()
            self.assertEqual(panel._project_orientation(), "landscape")
            self.assertEqual(panel._sheet_rotation(0), 0)
            panel._clear_sheets(notify=False)
            self.assertEqual(panel._project_orientation(), "landscape")
        finally:
            panel.clear_atlas()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_delete_key_removes_selected_sheet(self):
        """Delete убирает выбранный лист, а не объекты слоя."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsPointXY, QgsRectangle,
        )
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import QEvent, QPoint, Qt
        from qgis.PyQt.QtGui import QColor, QKeyEvent
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        class Event:
            def __init__(self, position, button):
                self._position = position
                self._button = button

            def pos(self):
                return self._position

            def button(self):
                return self._button

            def buttons(self):
                return self._button

        canvas = QgsMapCanvas()
        canvas.resize(800, 600)
        crs = QgsCoordinateReferenceSystem("EPSG:3857")
        canvas.setDestinationCrs(crs)
        canvas.setExtent(QgsRectangle(0, 0, 600, 400))
        panel = ProjectPanel(Iface(canvas))
        try:
            for left in (0, 200, 400):
                panel._sheet_drawn(QgsRectangle(left, 0, left + 100, 70))
            panel.edit_sheet_button.setChecked(True)
            tool = panel._edit_sheet_tool
            self.assertIsNotNone(tool)
            center = tool._screen(QgsPointXY(250, 35), crs)
            point = QPoint(round(center.x()), round(center.y()))
            tool.canvasPressEvent(Event(point, Qt.LeftButton))
            tool.canvasReleaseEvent(Event(point, Qt.LeftButton))
            self.assertEqual(panel._active_sheet_index, 1)
            self.assertEqual(tool._active_index, 1)

            event = QKeyEvent(
                QEvent.KeyPress, Qt.Key_Delete, Qt.NoModifier
            )
            tool.keyPressEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertEqual(
                [rectangle.xMaximum() for rectangle, _crs in panel._sheets],
                [100, 500],
            )
            # Выделение перешло на лист, вставший на место удалённого.
            self.assertEqual(panel._active_sheet_index, 1)
            self.assertEqual(tool._active_index, 1)
            self.assertEqual(
                panel._sheet_items[1][0].strokeColor(),
                QColor(220, 140, 20),
            )
            self.assertIn("выбран 2", panel.sheets_label.text())
        finally:
            panel.clear_atlas()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_sheet_edit_tool_move_and_resize(self):
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsPointXY, QgsRectangle,
        )
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import QPoint, Qt
        from qgis_xtopo.gui.atlas import SheetEditMapTool

        class Event:
            def __init__(self, position, button):
                self._position = position
                self._button = button

            def pos(self):
                return self._position

            def button(self):
                return self._button

            def buttons(self):
                return self._button

        canvas = QgsMapCanvas()
        canvas.resize(800, 600)
        crs = QgsCoordinateReferenceSystem("EPSG:3857")
        canvas.setDestinationCrs(crs)
        canvas.setExtent(QgsRectangle(0, 0, 1000, 1000))
        original = QgsRectangle(100, 100, 400, 300)
        tool = SheetEditMapTool(canvas, [(original, crs)], 1.5)
        try:
            # Видимые маркеры только у углов; стороны ловятся по всему
            # периметру, без маркеров посередине.
            self.assertEqual(len(tool.corner_positions()), 4)
            tool._index = 0
            tool._handle = None
            tool._original = QgsRectangle(original)
            tool._press_point = QgsPointXY(150, 150)
            tool._operation = "move"
            moved = tool._current_rectangle(QgsPointXY(200, 180))
            self.assertEqual(moved, QgsRectangle(150, 130, 450, 330))

            # Угол держит стандартные пропорции страницы (1,5).
            corner = tool.corner_positions()[2]
            tool.canvasPressEvent(Event(corner, Qt.LeftButton))
            self.assertAlmostEqual(tool._operation_aspect, 1.5)
            previews = []
            tool.sheetPreview.connect(
                lambda index, rectangle: previews.append(
                    (index, QgsRectangle(rectangle))
                )
            )
            tool.canvasMoveEvent(
                Event(corner + QPoint(70, -50), Qt.LeftButton)
            )
            self.assertTrue(previews)
            resized = previews[-1][1]
            self.assertEqual(resized.xMinimum(), 100)
            self.assertEqual(resized.yMinimum(), 100)
            self.assertAlmostEqual(
                resized.width() / resized.height(), 1.5
            )
            self.assertGreater(resized.width(), original.width())
            edited = []
            tool.sheetEdited.connect(
                lambda index, rectangle: edited.append(
                    QgsRectangle(rectangle)
                )
            )
            tool.canvasReleaseEvent(
                Event(corner + QPoint(70, -50), Qt.LeftButton)
            )
            self.assertTrue(edited)

            # Сторона ловится в любой точке периметра, а не только
            # посередине.  Пропорции листа при этом сохраняются:
            # растёт и перпендикулярная сторона.
            corners = tool.corner_positions()
            top_right = corners[2]
            bottom_right = corners[1]
            side = QPoint(
                top_right.x(),
                top_right.y()
                + (bottom_right.y() - top_right.y()) // 4,
            )
            self.assertEqual(tool._zone_at(side, original, crs), 5)
            top_left = corners[3]
            bottom_left = corners[0]
            left_side = QPoint(
                top_left.x(),
                top_left.y()
                + (bottom_left.y() - top_left.y()) // 4,
            )
            top_side = QPoint(
                top_left.x()
                + (top_right.x() - top_left.x()) // 4,
                top_left.y(),
            )
            bottom_side = QPoint(
                bottom_left.x()
                + (bottom_right.x() - bottom_left.x()) // 4,
                bottom_left.y(),
            )
            self.assertEqual(tool._zone_at(left_side, original, crs), 4)
            self.assertEqual(tool._zone_at(top_side, original, crs), 7)
            self.assertEqual(
                tool._zone_at(bottom_side, original, crs), 6
            )
            tool.canvasPressEvent(Event(side, Qt.LeftButton))
            self.assertEqual(tool._operation, "resize")
            self.assertEqual(tool._handle, 5)
            self.assertAlmostEqual(tool._operation_aspect, 1.5)
            widened = tool._current_rectangle(QgsPointXY(500, 200))
            self.assertEqual(widened.xMinimum(), 100)
            self.assertEqual(widened.xMaximum(), 500)
            self.assertAlmostEqual(
                widened.width() / widened.height(), 1.5
            )
            self.assertAlmostEqual(widened.center().y(), 200)
            tool.canvasReleaseEvent(Event(side, Qt.LeftButton))

            self.assertEqual(tool._cursor_for_hit(0, 0), "SizeBDiagCursor")
            self.assertEqual(tool._cursor_for_hit(0, 2), "SizeBDiagCursor")
            self.assertEqual(tool._cursor_for_hit(0, 1), "SizeFDiagCursor")
            self.assertEqual(tool._cursor_for_hit(0, 3), "SizeFDiagCursor")
            self.assertEqual(tool._cursor_for_hit(0, 4), "SizeHorCursor")
            self.assertEqual(tool._cursor_for_hit(0, 5), "SizeHorCursor")
            self.assertEqual(tool._cursor_for_hit(0, 6), "SizeVerCursor")
            self.assertEqual(tool._cursor_for_hit(0, None), "SizeAllCursor")

            # При перетаскивании подписи размеров должны получать
            # текущий прямоугольник, а не ждать отпускания мыши.
            previews.clear()
            tool._index = 0
            tool._handle = None
            tool._operation = "move"
            tool._original = QgsRectangle(original)
            tool._press_point = QgsPointXY(150, 150)

            class MoveEvent:
                def pos(self):
                    return QPoint(400, 300)

            tool.canvasMoveEvent(MoveEvent())
            self.assertTrue(previews)
            self.assertEqual(previews[0][0], 0)
            self.assertFalse(previews[0][1].isEmpty())
            self.assertNotEqual(previews[0][1], original)
        finally:
            tool.deactivate()
            tool.dispose()
            canvas.deleteLater()
            self.app.processEvents()

    def test_sheet_tools_pan_with_right_button(self):
        """Правая кнопка перетаскивает карту в обоих режимах листов."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import QEvent, QPoint, QPointF, Qt
        from qgis.PyQt.QtGui import QMouseEvent
        from qgis_xtopo.gui.atlas import SheetEditMapTool, SheetMapTool

        def mouse_event(kind, point, button, buttons):
            position = QPointF(point)
            try:
                return QMouseEvent(
                    kind, position, button, buttons, Qt.NoModifier
                )
            except TypeError:
                return QMouseEvent(
                    kind, position, position, button, buttons, Qt.NoModifier
                )

        factories = (
            ("draw", lambda canvas: SheetMapTool(canvas, 1.0)),
            ("edit", lambda canvas: SheetEditMapTool(canvas, [], 1.0)),
        )
        for mode, factory in factories:
            canvas = QgsMapCanvas()
            canvas.resize(400, 300)
            canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
            canvas.setExtent(QgsRectangle(0, 0, 400, 300))
            tool = factory(canvas)
            canvas.setMapTool(tool)
            try:
                center = canvas.center()
                # Холст панорамирует средней кнопкой; инструмент
                # подменяет правую кнопку на неё.
                canvas.mouseMoveEvent(
                    mouse_event(
                        QEvent.MouseMove, QPoint(100, 100),
                        Qt.NoButton, Qt.NoButton,
                    )
                )
                canvas.mousePressEvent(
                    mouse_event(
                        QEvent.MouseButtonPress, QPoint(100, 100),
                        Qt.RightButton, Qt.RightButton,
                    )
                )
                canvas.mouseMoveEvent(
                    mouse_event(
                        QEvent.MouseMove, QPoint(140, 120),
                        Qt.NoButton, Qt.RightButton,
                    )
                )
                canvas.mouseReleaseEvent(
                    mouse_event(
                        QEvent.MouseButtonRelease, QPoint(140, 120),
                        Qt.RightButton, Qt.NoButton,
                    )
                )
                self.assertNotEqual(
                    canvas.center(), center, f"режим {mode} не панорамирует"
                )
            finally:
                tool.deactivate()
                tool.dispose()
                canvas.deleteLater()
                self.app.processEvents()

    def test_atlas_active_sheet_selection_and_delete(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtGui import QColor
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        panel = ProjectPanel(Iface(canvas))
        try:
            for right in (100, 200, 300):
                panel._sheet_drawn(QgsRectangle(0, 0, right, 70))
            panel.edit_sheet_button.setChecked(True)
            panel._sheet_activated(1)
            self.assertEqual(panel._active_sheet_index, 1)
            self.assertIn("выбран 2", panel.sheets_label.text())
            self.assertEqual(panel._sheet_items[1][0].strokeColor(), QColor(220, 140, 20))
            self.assertEqual(panel._sheet_items[0][0].strokeColor(), QColor(0, 120, 215))
            self.assertEqual(panel._sheet_items[1][2].color, QColor(220, 140, 20))
            self.assertEqual(panel._sheet_items[0][2].color, QColor(0, 120, 215))

            moved = QgsRectangle(10, 10, 80, 60)
            panel._sheet_preview(0, moved)
            self.assertEqual(panel._sheet_items[0][2].rectangle, moved)

            panel._remove_last_sheet()
            self.assertEqual(
                [rectangle.xMaximum() for rectangle, _crs in panel._sheets],
                [100, 300],
            )
            self.assertEqual(panel._active_sheet_index, 1)
            self.assertEqual(
                [
                marker.number
                for _band, marker, _labels in panel._sheet_items
            ], [1, 2]
            )
            self.assertEqual(panel._sheet_items[1][0].strokeColor(), QColor(220, 140, 20))

            panel.edit_sheet_button.setChecked(False)
            self.assertIsNone(panel._active_sheet_index)
            self.assertEqual(panel._sheet_items[0][2].color, QColor(0, 120, 215))
            panel._remove_last_sheet()
            self.assertEqual(len(panel._sheets), 1)
            self.assertEqual(panel._sheets[0][0].xMaximum(), 100)
        finally:
            panel.clear_atlas()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_clear_atlas_can_be_silent(self):
        """Тихая очистка не пишет сообщение в журнал подготовки."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        panel = ProjectPanel(Iface(canvas))
        messages = []
        panel.statusMessage.connect(messages.append)
        try:
            panel._sheet_drawn(QgsRectangle(0, 0, 100, 70))
            panel.clear_atlas(notify=False)
            self.assertEqual(panel._sheets, [])
            self.assertFalse(
                [m for m in messages if "Листы атласа очищены" in m]
            )
        finally:
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_prepare_clears_atlas_silently(self):
        """Новая подготовка сбрасывает листы атласа без сообщения."""
        from unittest import mock

        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock.bbox.setText("1,2,3,4")
            with mock.patch.object(
                dock, "_build_config",
                return_value=mock.Mock(bbox="1,2,3,4"),
            ), mock.patch.object(
                dock.project_panel, "clear_atlas"
            ) as clear, mock.patch(
                "qgis_xtopo.gui.dockwidget.PipelineWorker"
            ) as worker_class:
                dock._prepare()
            clear.assert_called_once_with(notify=False)
            worker_class.return_value.start.assert_called_once()
            self.assertIn("Охват: 1,2,3,4", dock.log.toPlainText())
        finally:
            dock.worker = None
            dock._project_timer.stop()
            dock.deleteLater()

    def test_new_project_resets_atlas(self):
        """Новый проект начинается без листов прежнего."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            panel = dock.project_panel
            panel._sheets = [(
                QgsRectangle(0, 0, 100, 70),
                QgsCoordinateReferenceSystem("EPSG:3857"),
            )]
            panel._update_sheet_controls()
            dock._new_project_created()
            self.assertEqual(panel._sheets, [])
            self.assertIsNone(panel._active_sheet_index)
            self.assertIsNone(panel._atlas_layer)
            self.assertIn("Листов: 0", panel.sheets_label.text())
        finally:
            dock._project_timer.stop()
            dock.deleteLater()

    def test_clear_atlas_activates_pan_tool(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        panel = ProjectPanel(Iface(canvas))
        try:
            panel._sheet_drawn(QgsRectangle(0, 0, 100, 70))
            panel.edit_sheet_button.setChecked(True)
            self.assertIs(canvas.mapTool(), panel._edit_sheet_tool)
            panel.clear_sheets_button.click()
            self.assertEqual(len(panel._sheets), 0)
            self.assertFalse(panel.add_sheet_button.isChecked())
            self.assertFalse(panel.edit_sheet_button.isChecked())
            # После очистки карта снова таскается штатной прокруткой.
            self.assertTrue(panel.pan_action.isChecked())
            self.assertIsNotNone(panel._pan_tool)
            self.assertIs(canvas.mapTool(), panel._pan_tool)
        finally:
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_unchecked_sheet_tools_restore_pan(self):
        """Ручное снятие «Добавить»/«Изменить» включает прокрутку карты."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            panel._connect_canvas(canvas)
            panel.add_sheet_button.setChecked(True)
            self.assertIs(canvas.mapTool(), panel._sheet_tool)
            panel.add_sheet_button.setChecked(False)
            self.assertTrue(panel.pan_action.isChecked())
            self.assertIs(canvas.mapTool(), panel._pan_tool)

            panel._sheet_drawn(QgsRectangle(0, 0, 100, 70))
            panel.edit_sheet_button.setChecked(True)
            self.assertIs(canvas.mapTool(), panel._edit_sheet_tool)
            panel.edit_sheet_button.setChecked(False)
            self.assertTrue(panel.pan_action.isChecked())
            self.assertIs(canvas.mapTool(), panel._pan_tool)
        finally:
            panel.clear_atlas()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_escape_cancels_sheet_tools(self):
        """Esc выключает рисование и правку листов и возвращает прокрутку."""
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtTest import QTest
        from qgis_xtopo.gui.projectpanel import ProjectPanel, _enum

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            panel._connect_canvas(canvas)
            escape = _enum(Qt, "Key", "Key_Escape")

            panel.add_sheet_button.setChecked(True)
            QTest.keyClick(canvas, escape)
            self.app.processEvents()
            self.assertFalse(panel.add_sheet_button.isChecked())
            self.assertIs(canvas.mapTool(), panel._pan_tool)

            panel._sheet_drawn(QgsRectangle(0, 0, 100, 70))
            panel.edit_sheet_button.setChecked(True)
            QTest.keyClick(canvas.viewport(), escape)
            self.app.processEvents()
            self.assertFalse(panel.edit_sheet_button.isChecked())
            self.assertIs(canvas.mapTool(), panel._pan_tool)
        finally:
            panel.clear_atlas()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_measure_dialog_prefers_ellipsoid(self):
        """Окно измерения открывается в режиме эллипсоида WGS84."""
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import QEvent
        from qgis.PyQt.QtWidgets import QDialog, QRadioButton
        from qgis_xtopo.gui.projectpanel import ProjectPanel
        from unittest import mock

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        panel = ProjectPanel(Iface(canvas))
        dialog = QDialog()
        radio = QRadioButton(dialog)
        radio.setObjectName("mEllipsoidal")
        radio.setChecked(False)
        from qgis.core import QgsCoordinateReferenceSystem, QgsProject

        project = QgsProject.instance()
        old_crs = project.crs()
        old_ellipsoid = project.ellipsoid()
        old_dirty = project.isDirty()
        project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        project.setEllipsoid("NONE")
        try:
            # Смена эллипсоида не должна помечать проект изменённым:
            # иначе QGIS спрашивает «сохранить проект?» при закрытии.
            project.setDirty(False)
            panel._prefer_ellipsoid_measure(dialog)
            self.assertTrue(radio.isChecked())
            self.assertEqual(project.ellipsoid(), "EPSG:7030")
            self.assertFalse(project.isDirty())

            # Настройка применяется и к окну, открытому штатным
            # инструментом QGIS, по событию Show.
            project.setEllipsoid("NONE")
            project.setDirty(False)
            dialog2 = QDialog()
            radio2 = QRadioButton(dialog2)
            radio2.setObjectName("mEllipsoidal")
            with mock.patch.object(
                ProjectPanel, "_is_measure_dialog", return_value=True
            ):
                panel.eventFilter(dialog2, QEvent(QEvent.Show))
            self.assertTrue(radio2.isChecked())
            self.assertEqual(project.ellipsoid(), "EPSG:7030")
            self.assertFalse(project.isDirty())
            dialog2.deleteLater()
        finally:
            project.setEllipsoid(old_ellipsoid)
            project.setCrs(old_crs)
            project.setDirty(old_dirty)
            panel.deleteLater()
            dialog.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_measure_dialog_close_activates_pan_tool(self):
        from unittest import mock

        from qgis.gui import QgsMapCanvas, QgsMapTool
        from qgis.PyQt.QtWidgets import QDialog
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        class QgsMeasureTool(QgsMapTool):
            # Имя Python-класса попадает в metaObject(): по нему панель
            # отличает измерительный инструмент от остальных.
            pass

        canvas = QgsMapCanvas()
        panel = ProjectPanel(Iface(canvas))
        dialog = QDialog()
        tool = QgsMeasureTool(canvas)
        try:
            canvas.setMapTool(tool)
            dialog.installEventFilter(panel)
            dialog.show()
            self.app.processEvents()
            # Скрытие окна при смене инструмента — не закрытие.
            dialog.hide()
            self.app.processEvents()
            self.assertFalse(panel.pan_action.isChecked())
            self.assertIs(canvas.mapTool(), tool)
            dialog.show()
            self.app.processEvents()
            with mock.patch.object(
                ProjectPanel,
                "_is_measure_dialog",
                staticmethod(lambda widget: widget is dialog),
            ):
                dialog.close()
                self.app.processEvents()
            # После закрытия окна карта снова таскается штатной прокруткой.
            self.assertTrue(panel.pan_action.isChecked())
            self.assertIsNotNone(panel._pan_tool)
            self.assertIs(canvas.mapTool(), panel._pan_tool)
        finally:
            panel.deleteLater()
            dialog.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_measure_dialog_close_keeps_other_tool(self):
        from unittest import mock

        from qgis.gui import QgsMapCanvas, QgsMapTool
        from qgis.PyQt.QtWidgets import QDialog
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        panel = ProjectPanel(Iface(canvas))
        dialog = QDialog()
        tool = QgsMapTool(canvas)
        try:
            canvas.setMapTool(tool)
            dialog.installEventFilter(panel)
            dialog.show()
            self.app.processEvents()
            with mock.patch.object(
                ProjectPanel,
                "_is_measure_dialog",
                staticmethod(lambda widget: widget is dialog),
            ):
                dialog.close()
                self.app.processEvents()
            # Другой инструмент не снимаем: переключаем только измерение.
            self.assertFalse(panel.pan_action.isChecked())
            self.assertIs(canvas.mapTool(), tool)
        finally:
            panel.deleteLater()
            dialog.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_configure_map_layers_keeps_project_visibility(self):
        from qgis.core import (
            QgsFeature, QgsGeometry, QgsLayoutItemMap, QgsPointXY,
            QgsPrintLayout, QgsProject, QgsRectangle, QgsVectorLayer,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        project = QgsProject.instance()
        project.clear()
        canvas = QgsMapCanvas()
        panel = ProjectPanel(Iface(canvas))
        try:
            inside = QgsVectorLayer(
                "Point?crs=EPSG:3857&field=id:integer", "inside", "memory"
            )
            outside = QgsVectorLayer(
                "Point?crs=EPSG:3857&field=id:integer", "outside", "memory"
            )
            feature = QgsFeature()
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
            inside.dataProvider().addFeature(feature)
            inside.updateExtents()
            project.addMapLayer(inside)
            project.addMapLayer(outside)

            layout = QgsPrintLayout(project)
            map_item = QgsLayoutItemMap(layout)
            panel._configure_map_layers(
                map_item, QgsRectangle(-100, -100, 100, 100)
            )
            root = project.layerTreeRoot()
            self.assertTrue(root.findLayer(inside.id()).itemVisibilityChecked())
            self.assertTrue(root.findLayer(outside.id()).itemVisibilityChecked())
            self.assertEqual(map_item.layers(), [inside])

            panel._restore_map_layers()
            self.assertEqual(map_item.layers(), [])
            self.assertTrue(root.findLayer(outside.id()).itemVisibilityChecked())
        finally:
            project.clear()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_layers_for_extent_keeps_legend_order(self):
        from qgis.core import (
            QgsFeature, QgsGeometry, QgsLayoutItemMap, QgsPointXY,
            QgsPrintLayout, QgsProject, QgsRectangle, QgsVectorLayer,
        )
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        panel = ProjectPanel(None)
        try:
            bottom = QgsVectorLayer(
                "Point?crs=EPSG:3857&field=id:integer", "bottom", "memory"
            )
            top = QgsVectorLayer(
                "Point?crs=EPSG:3857&field=id:integer", "top", "memory"
            )
            for layer in (bottom, top):
                feature = QgsFeature()
                feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
                layer.dataProvider().addFeature(feature)
                layer.updateExtents()
            project.addMapLayer(bottom)
            project.addMapLayer(top)

            layout = QgsPrintLayout(project)
            map_item = QgsLayoutItemMap(layout)
            panel._configure_map_layers(
                map_item, QgsRectangle(-100, -100, 100, 100)
            )
            self.assertEqual(
                [layer.name() for layer in map_item.layers()],
                ["top", "bottom"],
            )
            panel._restore_map_layers()
        finally:
            project.clear()
            panel.deleteLater()
            self.app.processEvents()

    def test_atlas_layout_label_placement(self):
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsLayoutItem, QgsLayoutItemLabel,
            QgsLayoutItemMap, QgsLayoutPoint, QgsLayoutSize, QgsPrintLayout,
            QgsProject, QgsUnitTypes,
        )
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import Qt
        from qgis_xtopo.gui.projectpanel import ProjectPanel, _enum

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(map_item)
        number_item = QgsLayoutItemLabel(layout)
        number_item.setText("[% @atlas_featurenumber %]")
        number_item.attemptResize(
            QgsLayoutSize(15.3739, 13.0516, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(number_item)
        copyright_item = QgsLayoutItemLabel(layout)
        copyright_item.setText(
            "Map data OpenStreetMap contributors | "
            "QGIS v[%@qgis_short_version%]"
        )
        layout.addLayoutItem(copyright_item)
        lower_right = _enum(QgsLayoutItem, "ReferencePoint", "LowerRight")
        copyright_item.setReferencePoint(lower_right)
        copyright_item.attemptMove(
            QgsLayoutPoint(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            panel._configure_layout("test")
            # копирайт прижат к правому нижнему углу страницы
            size = copyright_item.sizeWithUnits()
            self.assertAlmostEqual(
                copyright_item.pos().x() + size.width(), 297.0, places=3
            )
            self.assertAlmostEqual(
                copyright_item.pos().y() + size.height(), 210.0, places=3
            )
            # прямоугольник сжат по тексту, а не растянут на всю ширину
            expected = copyright_item.sizeForText()
            self.assertAlmostEqual(size.width(), expected.width(), places=3)
            self.assertAlmostEqual(size.height(), expected.height(), places=3)
            self.assertLess(size.width(), 210.0)
            # номер листа прижат к левому верхнему углу: текст выровнен
            # влево, а рамка сдвинута на величину верхнего зазора
            gap = max(
                0.0,
                (
                    number_item.sizeWithUnits().height()
                    - number_item.sizeForText().height()
                ) / 2.0,
            )
            self.assertEqual(
                number_item.hAlign(),
                _enum(Qt, "AlignmentFlag", "AlignLeft"),
            )
            self.assertGreaterEqual(
                number_item.pos().x(), gap - 1e-6
            )
            self.assertLess(number_item.pos().x(), 10.0)
            self.assertAlmostEqual(number_item.pos().y(), 0.0, places=3)
            # Номер единственного листа не печатается.
            self.assertIn(
                "@atlas_totalfeatures", number_item.text()
            )
            # В старом проекте атрибуция QGIS заменяется на QGIS-xtopo.
            self.assertIn("QGIS-xtopo v", copyright_item.text())
            self.assertNotIn(
                "QGIS v[%@qgis_short_version%]", copyright_item.text()
            )
        finally:
            panel.deleteLater()
            project.clear()

    def test_atlas_export_from_panel(self):
        import tempfile

        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsLayoutItemMap, QgsLayoutPoint,
            QgsLayoutSize, QgsPrintLayout, QgsProject, QgsRectangle,
            QgsUnitTypes,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(map_item)
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        try:
            self.assertEqual(panel.export_group.title(), "Экспорт")
            self.assertEqual(
                panel.sheets_group.title(),
                "Атлас (несколько листов с нумерацией)",
            )
            self.assertTrue(panel.add_sheet_button.font().bold())
            self.assertTrue(panel.preview_button.font().bold())
            panel.add_sheet_button.setChecked(True)
            self.assertIs(canvas.mapTool(), panel._sheet_tool)
            panel.add_sheet_button.setChecked(False)
            panel.page_format.setCurrentIndex(
                panel.page_format.findData("A3")
            )
            self.assertEqual(panel._page_size_mm(), (420.0, 297.0))
            panel._sheet_drawn(QgsRectangle(0, 0, 1000, 707.0))
            panel._sheet_drawn(QgsRectangle(1000, 0, 2000, 707.0))
            self.assertEqual(len(panel._sheets), 2)
            self.assertIn("2", panel.sheets_label.text())
            self.assertTrue(panel.edit_sheet_button.isEnabled())
            self.assertEqual(
                panel.sheets_group.layout().itemAt(0).count(), 4
            )
            panel.edit_sheet_button.setChecked(True)
            self.assertIs(canvas.mapTool(), panel._edit_sheet_tool)
            panel._sheet_edited(0, QgsRectangle(0, 0, 900, 636.3))
            self.assertEqual(panel._sheets[0][0].xMaximum(), 900)
            panel.edit_sheet_button.setChecked(False)
            messages = []
            panel.statusMessage.connect(messages.append)
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "map.png"
                panel._export_to(str(target), "png")
                names = sorted(path.name for path in Path(directory).iterdir())
                self.assertEqual(names, ["map_1.png", "map_2.png"])
                self.assertTrue(
                    any("лист 1 из 2" in message for message in messages),
                    messages,
                )
                self.assertTrue(
                    any("лист 2 из 2" in message for message in messages),
                    messages,
                )
                self.assertFalse(
                    any("лист -" in message for message in messages),
                    messages,
                )
                pdf = Path(directory) / "map.pdf"
                panel._export_to(str(pdf), "pdf")
                self.assertTrue(pdf.exists())
                self.assertGreater(pdf.stat().st_size, 0)
        finally:
            panel.clear_atlas()
            project.clear()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_single_sheet_export_keeps_user_file_name(self):
        """Один лист сохраняется под выбранным именем, без суффикса _1."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsLayoutItemMap, QgsLayoutPoint,
            QgsLayoutSize, QgsPrintLayout, QgsProject, QgsRectangle,
            QgsUnitTypes,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(map_item)
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        panel._sheets = [
            (
                QgsRectangle(0, 0, 1000, 707),
                canvas.mapSettings().destinationCrs(),
            )
        ]
        try:
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "map.png"
                panel._export_to(str(target), "png")
                names = sorted(path.name for path in Path(directory).iterdir())
                self.assertEqual(names, ["map.png"])
                self.assertGreater(target.stat().st_size, 0)
        finally:
            panel.clear_atlas()
            project.clear()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_export_preview_renders_hd_sheets(self):
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsLayoutItem, QgsLayoutItemMap,
            QgsLayoutItemScaleBar, QgsLayoutPoint, QgsLayoutSize,
            QgsPrintLayout, QgsProject, QgsRectangle, QgsUnitTypes, Qgis,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui import projectpanel

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        layout.addLayoutItem(map_item)
        scale_bar = QgsLayoutItemScaleBar(layout)
        scale_bar.setLinkedMap(map_item)
        scale_bar.setStyle("Single Box")
        scale_bar.setUnits(Qgis.DistanceUnit.Meters)
        scale_bar.setNumberOfSegments(5)
        scale_bar.setUnitsPerSegment(500)
        scale_bar.setReferencePoint(
            QgsLayoutItem.ReferencePoint.MiddleLeft
        )
        scale_bar.attemptMove(
            QgsLayoutPoint(5, 204, QgsUnitTypes.LayoutMillimeters)
        )
        scale_bar.attemptResize(
            QgsLayoutSize(56, 12, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(scale_bar)
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = projectpanel.ProjectPanel(Iface(canvas))
        try:
            panel._sheets = [
                (
                    QgsRectangle(0, 0, 707, 1000),
                    canvas.mapSettings().destinationCrs(),
                ),
                (
                    QgsRectangle(1000, 0, 2000, 707),
                    canvas.mapSettings().destinationCrs(),
                ),
            ]
            prepared = []
            map_item.preparedForAtlas.connect(
                lambda: prepared.append(QgsRectangle(map_item.extent()))
            )
            images = panel._render_export_preview()
            self.assertEqual(len(images), 2)
            for image in images:
                self.assertFalse(image.isNull())
                self.assertEqual(
                    max(image.width(), image.height()),
                    projectpanel.PREVIEW_LONG_SIDE,
                )
            # Первый лист портретный, второй альбомный: предпросмотр
            # показывает каждый в его ориентации, севером вверх.
            self.assertGreater(images[0].height(), images[0].width())
            self.assertGreater(images[1].width(), images[1].height())
            # И охват каждого кадра совпадает с размеченным листом.
            self.assertEqual(len(prepared), 2)
            for rectangle, extent in zip(
                (QgsRectangle(0, 0, 707, 1000),
                 QgsRectangle(1000, 0, 2000, 707)),
                prepared,
            ):
                for actual, expected in (
                    (extent.xMinimum(), rectangle.xMinimum()),
                    (extent.yMinimum(), rectangle.yMinimum()),
                    (extent.xMaximum(), rectangle.xMaximum()),
                    (extent.yMaximum(), rectangle.yMaximum()),
                ):
                    self.assertAlmostEqual(actual, expected, places=1)
            # Штатная шкала возвращается после рендера: она не должна
            # исчезать из проекта из-за предпросмотра.
            self.assertIsNotNone(panel._scale_bar_geometry)
            self.assertTrue(
                any(
                    isinstance(item, QgsLayoutItemScaleBar)
                    for item in layout.items()
                )
            )
            self.assertIsNone(panel._layout_scale_bar)
            # Повторный предпросмотр, как после переоткрытия проекта:
            # старой шкалы уже нет, положение берётся из запасного.
            panel._scale_bar_geometry = None
            panel._preview_state_changed()
            self.assertEqual(len(panel._render_export_preview()), 2)
            self.assertIsNotNone(panel._scale_bar_geometry)
            # После рендера макет и атлас остаются в исходном состоянии.
            self.assertIsNone(panel._atlas_layer)
            self.assertFalse(layout.atlas().enabled())
            self.assertIsNone(panel._layout_original_layers)
            page_size = layout.pageCollection().page(0).pageSize()
            self.assertAlmostEqual(page_size.width(), 297.0, places=3)
            self.assertAlmostEqual(page_size.height(), 210.0, places=3)
        finally:
            panel.deleteLater()
            project.clear()
            canvas.deleteLater()
            self.app.processEvents()

    def test_export_pages_rotate_foreign_sheets(self):
        """Экспорт единый, а карта чужого листа повёрнута на 90°."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsGeometry, QgsLayoutExporter,
            QgsLayoutItemMap, QgsLayoutObject, QgsLayoutPoint,
            QgsLayoutSize, QgsPrintLayout, QgsProject, QgsRectangle,
            QgsUnitTypes,
        )
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtCore import QSize
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.setCrs(project.crs())
        layout.addLayoutItem(map_item)
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(project.crs())
        panel = ProjectPanel(Iface(canvas))
        crs = project.crs()
        sheets = [
            QgsRectangle(0, 0, 1000, 707),
            QgsRectangle(2000, 0, 2707, 1000),
        ]
        panel._sheets = [(rectangle, crs) for rectangle in sheets]
        try:
            configured, atlas = panel._configure_layout("export_test")
            exporter = QgsLayoutExporter(configured)
            images = []
            rotations = []
            visible = []
            atlas.beginRender()
            try:
                while atlas.next():
                    images.append(
                        exporter.renderPageToImage(0, QSize(), 96)
                    )
                    rotation = map_item.mapRotation()
                    rotations.append(rotation)
                    extent = QgsRectangle(map_item.extent())
                    geometry = QgsGeometry.fromRect(extent)
                    if rotation:
                        geometry.rotate(rotation, extent.center())
                    visible.append(geometry.boundingBox())
            finally:
                atlas.endRender()
            self.assertEqual(rotations, [0.0, 90.0])
            self.assertEqual(len({(image.width(), image.height())
                                  for image in images}), 1)
            for rectangle, box in zip(sheets, visible):
                for actual, expected in (
                    (box.xMinimum(), rectangle.xMinimum()),
                    (box.yMinimum(), rectangle.yMinimum()),
                    (box.xMaximum(), rectangle.xMaximum()),
                    (box.yMaximum(), rectangle.yMaximum()),
                ):
                    self.assertAlmostEqual(actual, expected, places=3)
        finally:
            panel._remove_atlas_layer()
            panel._restore_map_layers()
            self.assertFalse(
                map_item.dataDefinedProperties().isActive(
                    QgsLayoutObject.DataDefinedProperty.MapRotation
                )
            )
            panel.clear_atlas()
            project.clear()
            panel.deleteLater()
            canvas.deleteLater()
            self.app.processEvents()

    def test_export_preview_uses_cache_until_state_changes(self):
        """Повторный предпросмотр не рендерится, пока ничего не изменилось."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsExpressionContextUtils,
            QgsLayoutItemMap, QgsLayoutPoint, QgsLayoutSize, QgsPrintLayout,
            QgsProject, QgsRectangle, QgsUnitTypes,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.gui import projectpanel

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        layout.addLayoutItem(map_item)
        from qgis.core import QgsLayoutItemLabel

        title = QgsLayoutItemLabel(layout)
        title.setText("Title")
        title.attemptResize(
            QgsLayoutSize(100, 12, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(title)
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = projectpanel.ProjectPanel(Iface(canvas))
        crs = canvas.mapSettings().destinationCrs()
        panel._sheets = [
            (QgsRectangle(0, 0, 1000, 707), crs),
            (QgsRectangle(1000, 0, 2000, 707), crs),
        ]
        calls = []
        original = panel._render_preview_images

        def counted(*args):
            calls.append(1)
            return original(*args)

        panel._render_preview_images = counted
        try:
            self.assertEqual(len(panel._render_export_preview()), 2)
            self.assertEqual(len(calls), 1)
            # Ничего не менялось — кадры берутся из памяти.
            self.assertEqual(len(panel._render_export_preview()), 2)
            self.assertEqual(len(calls), 1)
            # Настройки экспорта входят в отпечаток.
            panel.export_grid.setChecked(True)
            panel._render_export_preview()
            self.assertEqual(len(calls), 2)
            panel.export_grid.setChecked(False)
            # Другая рамка листа — другой отпечаток.
            panel._sheets[0] = (QgsRectangle(0, 0, 900, 636), crs)
            panel._render_export_preview()
            self.assertEqual(len(calls), 3)
            # Изменение проекта сбрасывает кэш сразу, ещё до рендера.
            QgsExpressionContextUtils.setProjectVariable(
                project, "preview_cache_probe", "1"
            )
            self.assertIsNone(panel._preview_key)
            panel._render_export_preview()
            self.assertEqual(len(calls), 4)
            # Правка самого макета тоже меняет отпечаток.
            title.setText("Changed title")
            key = panel._preview_cache_key()
            self.assertNotEqual(key, panel._preview_key)
            # Без листов экспортируется текущий вид карты: смена охвата
            # должна сбрасывать кэш, иначе предпросмотр устареет.
            panel._sheets = []
            panel._preview_images = None
            panel._preview_key = None
            canvas.setExtent(QgsRectangle(0, 0, 500, 500))
            panel._render_export_preview()
            self.assertEqual(len(calls), 5)
            canvas.setExtent(QgsRectangle(500, 500, 1000, 1000))
            panel._render_export_preview()
            self.assertEqual(len(calls), 6)
        finally:
            panel.deleteLater()
            project.clear()
            canvas.deleteLater()
            self.app.processEvents()

    def test_export_png_without_atlas(self):
        from osgeo import gdal
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsLayoutItemMap, QgsLayoutPoint,
            QgsLayoutSize, QgsPrintLayout, QgsProject, QgsUnitTypes,
        )
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtGui import QImage
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName("Detailed")
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(
            QgsLayoutPoint(0, 0, QgsUnitTypes.LayoutMillimeters)
        )
        map_item.attemptResize(
            QgsLayoutSize(297, 210, QgsUnitTypes.LayoutMillimeters)
        )
        layout.addLayoutItem(map_item)
        project.layoutManager().addLayout(layout)

        class Iface:
            def __init__(self, canvas):
                self._canvas = canvas

            def mapCanvas(self):
                return self._canvas

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(
            QgsCoordinateReferenceSystem("EPSG:3857")
        )
        panel = ProjectPanel(Iface(canvas))
        errors = []
        gdal.PushErrorHandler(
            lambda _class, _number, message: errors.append(message)
        )
        try:
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "map.png"
                panel._export_to(str(target), "png")
                self.assertTrue(target.exists())
                self.assertGreater(target.stat().st_size, 0)
                self.assertFalse(QImage(str(target)).isNull())
        finally:
            gdal.PopErrorHandler()
            panel.deleteLater()
            project.clear()
            canvas.deleteLater()
            self.app.processEvents()
        self.assertFalse(
            any("does not support update access" in error for error in errors),
            errors,
        )

    def test_dock_reprobes_pbf_on_bbox_change(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("pbf"))
        dock._pbf_probe_timer.stop()
        dock.bbox.setText("37.5,55.7,37.7,55.8")
        self.assertTrue(dock._pbf_probe_timer.isActive())
        dock._pbf_probe_timer.stop()
        dock.deleteLater()

    def test_dock_does_not_force_3dep_and_warns(self):
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.dem_sources import Availability
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        bbox = BBox(-76.2538, 35.8625, -63.1295, 36.6597)
        required = frozenset({(35, -77), (35, -76), (35, -75),
                              (36, -77), (36, -76), (36, -75)})
        land = frozenset({(35, -77), (35, -76), (36, -77), (36, -76)})
        availability = {
            "3dep": Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
                missing_tiles=required - land,
            ),
            "alos": Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
            ),
            "cop30": Availability(
                available=True, checked=True,
                required_tiles=required, covered_tiles=land,
            ),
            "srtm": Availability(available=True, checked=True),
        }
        dock = XtopoDockWidget(None)
        try:
            dock._dem_check_timer.stop()
            dock._dem_bbox = bbox
            dock._dem_availability_generation = 3
            dock.dem_source.setCurrentIndex(dock.dem_source.findData("srtm"))
            dock._dem_availability_ready(3, availability, set())
            # Автоподбор 3DEP больше не переключает список источников:
            # он входит в режим «Автоматически».
            self.assertEqual(dock.dem_source.currentData(), "srtm")

            # Ручной выбор другого источника даёт предупреждение.
            self.assertFalse(dock.dem_warning.isHidden())
            self.assertIn("3DEP", dock.dem_warning.text())

            # Смена охвата сбрасывает предупреждение до новой проверки.
            dock.bbox.setText("-65.0292,32.1998,-64.567,32.5081")
            dock._dem_check_timer.stop()
            self.assertTrue(dock.dem_warning.isHidden())
        finally:
            dock.deleteLater()

    def test_terrain_block_disabled_without_processing(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock._dem_check_timer.stop()
            dock.generate_terrain.setChecked(False)
            for widget in (
                dock.dem_source, dock.dem_refresh, dock.dem_source_label,
                dock.dem_info, dock.dem_warning, dock.isolines_steps_label,
            ):
                self.assertFalse(widget.isEnabled(), widget)
            # После включения блок снова доступен.
            dock.generate_terrain.setChecked(True)
            for widget in (
                dock.dem_source, dock.dem_refresh, dock.dem_source_label,
                dock.dem_info,
            ):
                self.assertTrue(widget.isEnabled(), widget)
        finally:
            dock.deleteLater()

    def test_terrain_fallback_is_shown_in_warning(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock._dem_check_timer.stop()
            dock.generate_terrain.setChecked(True)
            dock._terrain_fallback = (
                "GLO-30: 1 из 2 тайлов заменены SRTM v3."
            )
            dock._update_dem_warning()
            self.assertIn("SRTM v3", dock.dem_warning.text())
            # Смена источника снимает сообщение прошлой обработки.
            dock._dem_source_changed(0)
            self.assertEqual(dock._terrain_fallback, "")
        finally:
            dock.deleteLater()

    def test_free_disk_space_is_shown(self):
        """В панели видно, сколько места осталось на диске проекта."""
        from unittest import mock

        from qgis_xtopo.core import disk_space
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            with tempfile.TemporaryDirectory() as directory:
                dock.projects_dir.setText(directory)
                with mock.patch.object(
                    disk_space, "free_bytes", return_value=3 * disk_space.GIB
                ):
                    dock._update_disk_info()
                self.assertIn(
                    disk_space.human_size(3 * disk_space.GIB),
                    dock.disk_info.text(),
                )
                # Мало места — строка предупреждает об этом цветом.
                self.assertIn("#b35c00", dock.disk_info.styleSheet())
                with mock.patch.object(
                    disk_space, "free_bytes", return_value=0
                ):
                    dock._update_disk_info()
                self.assertIn("#b00020", dock.disk_info.styleSheet())
        finally:
            dock.deleteLater()

    def test_dem_refresh_button_rechecks(self):
        from unittest import mock

        from qgis_xtopo.gui import dockwidget
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock._dem_check_timer.stop()
            dock.bbox.setText("7.0,45.9,8.0,46.9")
            with mock.patch.object(
                dockwidget.sonny, "catalogue_tiles", return_value={}
            ), mock.patch.object(
                dock, "refresh_sonny_catalogue"
            ) as refresh, mock.patch.object(
                dock, "_start_dem_availability"
            ) as start:
                dock.dem_refresh.click()
            # Пустой список тайлов Sonny — повод обновить его в фоне.
            refresh.assert_called_once_with(force=True)
            # Проверка запускается сразу, минуя таймер ожидания ввода.
            start.assert_called_once_with(force=True)
            self.assertIn("проверка", dock.dem_info.text().lower())
        finally:
            dock.deleteLater()

    def test_dock_project_name(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.project_name.setText("My Project")
        self.assertEqual(dock.project_name.text(), "My Project")
        self.assertTrue(dock.project_name_hint.isVisibleTo(dock))
        self.assertIn("пробел", dock.project_name_hint.text())
        dock.project_name.setText("my-project_1+2")
        self.assertFalse(dock.project_name_hint.isVisibleTo(dock))
        dock.project_name.setText("Карта_Кавказа-01")
        self.assertFalse(dock.project_name_hint.isVisibleTo(dock))
        dock.project_name.setText("карта!№")
        self.assertTrue(dock.project_name_hint.isVisibleTo(dock))
        self.assertIn("«!»", dock.project_name_hint.text())
        dock.deleteLater()

    def test_dock_map_index_timer(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("geofabrik"))
        dock._map_index_timer.stop()
        dock.bbox.setText("37.5,55.7,37.7,55.8")
        self.assertTrue(dock._map_index_timer.isActive())
        self.assertIsNone(dock._map_index_plan)
        dock._map_index_timer.stop()
        dock.deleteLater()

    def test_dock_map_index_plan_format(self):
        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("geofabrik"))
        item = geofabrik.GeofabrikMap(
            "bayern", "Bayern", "germany",
            "https://download.geofabrik.de/europe/germany/bayern-latest.osm.pbf",
        )
        status = geofabrik.MapStatus(item, True, 100 * 1048576)
        state = geofabrik.IndexState(
            geofabrik.GeofabrikIndex(), 0, "Tue, 20 Oct 2026 04:04:13 GMT"
        )
        plan = geofabrik.GeofabrikPlan(state, [item], [status])
        dock._map_index_plan = plan
        dock._apply_map_index_plan(plan)
        self.assertEqual(dock.source_value.text(), "bayern")
        self.assertIn("Bayern", dock.map_index_list.item(0).text())
        self.assertIn("100 МБ", dock.map_index_list.item(0).text())
        self.assertTrue(dock.map_index_list.item(0).checkState())
        self.assertEqual(dock._selected_map_ids(), ["bayern"])
        self.assertIn("20.10.2026", dock.map_index_title.text())
        self.assertNotIn("Индекс Geofabrik", dock.map_index_status.text())
        self.assertIn("100 МБ", dock.map_index_summary.text())
        estimate = dock._map_download_estimate(50 * 1048576, 100 * 1048576)
        self.assertIn("Скачивание", estimate)
        self.assertIn("подготовка", estimate)
        local = dock._map_download_estimate(0, 100 * 1048576)
        self.assertNotIn("Скачивание", local)
        dock.deleteLater()

    def test_map_list_position_is_stable(self):
        """Сообщения и полоса загрузки не сдвигают список карт."""
        from qgis.PyQt.QtCore import QPoint

        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("geofabrik"))
        dock._map_index_timer.stop()
        dock.show()
        # Индекс для проверки не нужен: он грузится в фоне и переписывает
        # статус, из-за чего проверка мигала в зависимости от скорости
        # машины.
        dock._map_index_timer.stop()
        if dock.map_index_worker is not None:
            dock.map_index_worker.cancel()
        self.app.processEvents()

        def list_y():
            return dock.map_index_list.mapTo(dock, QPoint(0, 0)).y()

        start = list_y()
        dock._clear_map_index_view("Обновление индекса…")
        dock._set_map_index_busy(True)
        self.app.processEvents()
        loading = list_y()
        self.assertIn("Обновление индекса", dock.map_index_status.text())
        self.assertGreater(dock.map_index_status.width(), 0)
        dock._set_map_index_busy(False)

        state = geofabrik.IndexState(geofabrik.GeofabrikIndex(), 0, "")
        empty = geofabrik.GeofabrikPlan(state, [], [])
        dock._map_index_plan = empty
        dock._apply_map_index_plan(empty)
        self.app.processEvents()
        empty_y = list_y()
        self.assertIn("не найдены", dock.map_index_status.text())

        item = geofabrik.GeofabrikMap(
            "corse", "Corse", "france",
            "https://download.geofabrik.de/europe/france/corse-latest.osm.pbf",
        )
        status = geofabrik.MapStatus(item, True, 34506434)
        plan = geofabrik.GeofabrikPlan(state, [item], [status])
        dock._map_index_plan = plan
        dock._apply_map_index_plan(plan)
        self.app.processEvents()
        found_y = list_y()
        self.assertEqual(dock.map_index_status.text(), "")

        self.assertEqual(
            {start, loading, empty_y, found_y}, {start}
        )
        dock.close()
        dock.deleteLater()

    def test_dock_empty_plan_names_actual_provider(self):
        """Пустой план выгрузок не должен упоминать Geofabrik для других хостов."""
        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        state = geofabrik.IndexState(geofabrik.GeofabrikIndex(), 0, "")
        plan = geofabrik.GeofabrikPlan(state, [], [])
        dock._map_index_plan = plan
        dock._apply_map_index_plan(plan, "movisda")
        self.assertIn("movisda", dock.map_index_status.text())
        self.assertNotIn("Geofabrik", dock.map_index_status.text())
        dock._apply_map_index_plan(plan)
        self.assertIn("Geofabrik", dock.map_index_status.text())
        dock.deleteLater()

    def test_dock_without_extent_does_not_report_map_error(self):
        """Без охвата список карт не определяется, и ошибки нет."""
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("geofabrik"))
        dock._map_index_timer.stop()
        dock.show()
        self.app.processEvents()
        try:
            dock._start_map_index()
            status = dock.map_index_status.text()
            self.assertNotIn("недоступно", status)
            self.assertNotIn("Bounding box", status)
            # Никакой подписи: заголовок группы остаётся пустым.
            self.assertEqual(status, "")
            self.assertIsNone(dock.map_index_worker)
        finally:
            dock._map_index_timer.stop()
            dock.close()
            dock.deleteLater()

    def test_dock_map_download_estimate_follows_pc_speed(self):
        from unittest import mock

        from qgis_xtopo.gui import dockwidget
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            with mock.patch.object(
                dock, "_terrain_estimate_seconds", return_value=0.0
            ), mock.patch.object(
                dockwidget.performance, "cpu_score", return_value=2.0
            ), mock.patch.object(
                dockwidget.performance, "layer_worker_count", return_value=8
            ):
                fast = dock._map_download_estimate(0, 100 * 1048576)
            with mock.patch.object(
                dock, "_terrain_estimate_seconds", return_value=0.0
            ), mock.patch.object(
                dockwidget.performance, "cpu_score", return_value=0.5
            ), mock.patch.object(
                dockwidget.performance, "layer_worker_count", return_value=3
            ):
                slow = dock._map_download_estimate(0, 100 * 1048576)
            self.assertIn("27 с", fast)
            self.assertIn("2 мин", slow)
        finally:
            dock.deleteLater()

    def test_dock_map_download_estimate_includes_terrain(self):
        from unittest import mock

        from qgis_xtopo.gui import dockwidget
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            with mock.patch.object(
                dockwidget.performance, "cpu_score", return_value=2.0
            ), mock.patch.object(
                dockwidget.performance, "layer_worker_count", return_value=8
            ):
                with mock.patch.object(
                    dock, "_terrain_estimate_seconds", return_value=0.0
                ):
                    without = dock._map_download_estimate(0, 100 * 1048576)
                with mock.patch.object(
                    dock, "_terrain_estimate_seconds", return_value=120.0
                ):
                    with_terrain = dock._map_download_estimate(
                        0, 100 * 1048576
                    )
            self.assertIn("27 с", without)
            self.assertIn("2 мин", with_terrain)
        finally:
            dock.deleteLater()

    def test_dock_estimate_includes_terrain(self):
        from unittest import mock

        from qgis_xtopo.gui import dockwidget
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock.bbox.setText("37.5,55.7,37.7,55.8")
            arguments = (1_000_000, 10_000, 0.5, 1, 30 * 1024 * 1024)
            with mock.patch.object(
                dockwidget.performance, "cpu_score", return_value=1.0
            ), mock.patch.object(
                dock, "_terrain_estimate_seconds", return_value=12.0
            ), mock.patch.object(
                dockwidget.performance,
                "estimate_preparation_seconds",
                return_value=1.0,
            ) as estimate:
                dock._estimate_seconds(*arguments)
            self.assertEqual(
                estimate.call_args.kwargs["terrain_seconds"], 12.0
            )
        finally:
            dock.deleteLater()

    def test_dock_terrain_estimate_uses_land_area(self):
        """Океан в рамке не должен раздувать оценку рельефа."""
        from unittest import mock

        from qgis_xtopo.core import measure
        from qgis_xtopo.core.bbox import parse_bbox
        from qgis_xtopo.gui import dockwidget
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            text = "-152.6578,-18.2298,-147.8138,-13.8628"
            dock.bbox.setText(text)
            dock.generate_terrain.setChecked(True)
            dock.isolines.setChecked(True)
            land_area = 17_000.0
            with mock.patch.object(
                dockwidget.dem_sources,
                "land_area_km2",
                return_value=land_area,
            ), mock.patch.object(
                dockwidget.terrain_cache, "dem_cached", return_value=False,
            ), mock.patch.object(
                dockwidget.performance,
                "estimate_terrain_seconds",
                return_value=1.0,
            ) as estimate:
                dock._terrain_estimate_seconds(cpu=1.0)
            bbox = parse_bbox(text)
            args, kwargs = estimate.call_args
            self.assertAlmostEqual(args[0], land_area, places=3)
            self.assertLess(args[0], measure.frame_area_km2(bbox) / 10)
            self.assertTrue(kwargs["isolines"])
            self.assertAlmostEqual(
                kwargs["frame_area_km2"],
                measure.frame_area_km2(bbox),
                places=3,
            )
        finally:
            dock.deleteLater()

    def test_pbf_probe_reports_read_throughput(self):
        from types import SimpleNamespace
        from unittest import mock

        from qgis_xtopo.core.config import Config
        from qgis_xtopo.gui import dockwidget
        from qgis_xtopo.gui.dockwidget import PbfProbeWorker

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.osm.pbf"
            path.write_bytes(b"x" * 1000)
            config = Config(
                qgis_projects_dir=directory,
                project_name="demo",
                bbox="1,2,3,4",
                array_queries=[],
                source_mode="pbf",
                pbf_path=str(path),
            )
            worker = PbfProbeWorker(config, None, [], {}, paths=[path])
            results = []
            worker.result.connect(lambda *args: results.append(args))
            probe = SimpleNamespace(
                total=100, in_bbox=50, matched=10, elapsed=0.5,
                approximate=False, sampled_blobs=1, total_blobs=2,
                extended_ratio=0.25,
            )
            with mock.patch.object(
                dockwidget, "probe_fast", return_value=probe
            ):
                worker.run()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], 100)
        self.assertEqual(results[0][8], 0.25)
        self.assertAlmostEqual(results[0][9], 2000.0)

    def test_estimate_warning_thresholds(self):
        from qgis_xtopo.gui.dockwidget import (
            ESTIMATE_CAUTION_SECONDS,
            ESTIMATE_CRITICAL_SECONDS,
            _estimate_duration,
        )

        plain = _estimate_duration(ESTIMATE_CAUTION_SECONDS)
        self.assertEqual(plain, "10 мин")
        self.assertNotIn("span", plain)

        caution = _estimate_duration(ESTIMATE_CAUTION_SECONDS + 60)
        self.assertIn("color:#e67e22", caution)
        self.assertNotIn("bold", caution)

        # Ровно 20 минут — ещё оранжевый, дальше — красный и жирный.
        self.assertIn(
            "color:#e67e22",
            _estimate_duration(ESTIMATE_CRITICAL_SECONDS),
        )
        critical = _estimate_duration(ESTIMATE_CRITICAL_SECONDS + 1)
        self.assertIn("color:#e74c3c", critical)
        self.assertIn("font-weight:bold", critical)

    def test_pbf_info_colors_long_preparation(self):
        from qgis.PyQt.QtCore import Qt
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock._pbf_info_state = ("pbf", 1000, 500, 1.2, 1300, 50.0, 1, "")
            dock._render_pbf_info()
            self.assertIn("color:#e74c3c", dock.pbf_info.text())
            self.assertIn("font-weight:bold", dock.pbf_info.text())
            # Без rich text теги span видны в подписи буквально.
            self.assertEqual(
                dock.pbf_info.textFormat(), Qt.TextFormat.RichText
            )
        finally:
            dock.deleteLater()

    def test_dock_extent_moved_to_project_group(self):
        from qgis.PyQt.QtWidgets import QGroupBox
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        groups = dock.findChildren(QGroupBox)
        titles = [group.title() for group in groups]
        self.assertNotIn("Область", titles)
        project_group = next(
            group for group in groups if group.title() == "Проект"
        )
        self.assertEqual(dock.area_label.text(), "Охват:")
        # Строка охвата находится внутри группы «Проект»
        self.assertIs(dock.area_label.parentWidget(), project_group)
        dock.deleteLater()

    def test_log_window_and_noise_filter(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            dock._append_log("Первый этап")
            dock._append_log("Результаты: {'OUTPUT': 'layer.gpkg'}")
            dock._append_log("Results: {'OUTPUT': 'layer.gpkg'}")
            dock._append_log("Второй этап")
            self.assertNotIn("Результаты", dock.log.toPlainText())
            self.assertNotIn("Results", dock.log.toPlainText())
            dock._open_log_window()
            self.assertTrue(dock.log_window.isVisible())
            self.assertEqual(
                dock.log_window_text.toPlainText(), dock.log.toPlainText()
            )
            dock._append_log("Третий этап")
            self.assertEqual(
                dock.log_window_text.toPlainText(), dock.log.toPlainText()
            )
        finally:
            if dock.log_window is not None:
                dock.log_window.close()
            dock.deleteLater()

    def test_extent_button_is_plain_and_disabled_while_running(self):
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        try:
            self.assertTrue(dock.choose_extent.isEnabled())
            self.assertTrue(dock.choose_extent.styleSheet())
            dock._set_running(True)
            self.assertFalse(dock.choose_extent.isEnabled())
            self.assertEqual(dock.choose_extent.styleSheet(), "")
            dock._set_running(False)
            self.assertTrue(dock.choose_extent.isEnabled())
            self.assertTrue(dock.choose_extent.styleSheet())
        finally:
            dock.deleteLater()

    def test_close_project_button(self):
        from qgis.core import QgsProject, QgsVectorLayer
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        project = QgsProject.instance()
        project.clear()
        layer = QgsVectorLayer("Point?crs=EPSG:4326", "BBOX", "memory")
        project.addMapLayer(layer)
        dock = XtopoDockWidget(None)
        with tempfile.TemporaryDirectory() as directory:
            # Свой каталог с готовым файлом проекта: проверка существования
            # идёт по таймеру, и результат не должен зависеть от чужих
            # файлов на диске.
            dock.projects_dir.setText(directory)
            dock.project_name.setText("demo")
            path = Path(directory) / "demo" / "demo.qgz"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
            dock._refresh_project_exists()
            dock._own_marker = True
            dock._refresh_project_state()
            try:
                self.assertTrue(dock._own_project_open)
                self.assertTrue(dock.close_button.isEnabled())
                self.assertFalse(dock.open_button.isEnabled())
                dock._close_project()
                self.assertEqual(len(project.mapLayers()), 0)
                dock._refresh_project_state()
                self.assertFalse(dock.close_button.isEnabled())
                self.assertTrue(dock.open_button.isEnabled())
            finally:
                project.clear()
                dock.deleteLater()

    def test_close_project_stops_canvas_rendering(self):
        """Очистка проекта идёт только после остановки рендера карты."""
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        calls = []

        class Canvas:
            def stopRendering(self):
                calls.append("stop")

            def waitWhileRendering(self):
                calls.append("wait")

        class Iface:
            def mapCanvas(self):
                return Canvas()

            def newProject(self, locator):
                calls.append(("newProject", locator))

        dock = XtopoDockWidget(None)
        dock.iface = Iface()
        dock._own_project_open = True
        try:
            dock._close_project()
        finally:
            dock.deleteLater()
        self.assertEqual(calls, ["stop", "wait", ("newProject", True)])

    def test_prepare_without_extent_asks_for_it(self):
        from unittest import mock

        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.bbox.setText("")
        calls = []

        def fake_picker():
            calls.append(True)
            return False

        dock._bbox_from_picker = fake_picker
        try:
            dock._prepare()
            # Охват пуст: сначала открывается окно выбора, подготовка не идёт.
            self.assertEqual(calls, [True])
            self.assertIsNone(dock.worker)
            self.assertIn("Охват не выбран", dock.status.text())
        finally:
            dock.deleteLater()

    def test_prepare_with_extent_does_not_ask(self):
        from unittest import mock

        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.bbox.setText("13.4,50.6,13.5,50.7")
        calls = []
        dock._bbox_from_picker = lambda: calls.append(True)

        def broken_config():
            raise ValueError("остановка теста")

        dock._build_config = broken_config
        try:
            with mock.patch("qgis_xtopo.gui.dockwidget.QMessageBox.warning"):
                dock._prepare()
            # Охват задан: окно выбора не открывается.
            self.assertEqual(calls, [])
            self.assertIsNone(dock.worker)
        finally:
            dock.deleteLater()

    def test_project_panel_isolines_toggle_glacier(self):
        from qgis.core import QgsProject, QgsVectorLayer
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        names = (
            "[TERRAIN] isolines regular",
            "[TERRAIN] isolines glacier",
            "[TERRAIN] isolines regular overview",
            "[TERRAIN] isolines glacier overview",
        )
        for name in names:
            project.addMapLayer(QgsVectorLayer(
                "LineString?crs=EPSG:4326", name, "memory"
            ))
        panel = ProjectPanel(None)
        try:
            panel.isolines_check.setChecked(True)
            for name in names:
                self.assertTrue(panel._layer_visible(name), name)
            panel.isolines_check.setChecked(False)
            for name in names:
                self.assertFalse(panel._layer_visible(name), name)
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_nature_reserve_and_labels(self):
        from qgis.core import (
            QgsPalLayerSettings, QgsProject, QgsVectorLayer,
            QgsVectorLayerSimpleLabeling,
        )
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layer = QgsVectorLayer(
            "Polygon?crs=EPSG:4326&field=name:string", "nature_reserve", "memory"
        )
        layer.setLabeling(QgsVectorLayerSimpleLabeling(QgsPalLayerSettings()))
        layer.setLabelsEnabled(False)
        project.addMapLayer(layer)
        project.layerTreeRoot().findLayer(layer.id()).setItemVisibilityChecked(False)
        panel = ProjectPanel(None)
        try:
            panel._sync_from_project()
            self.assertFalse(panel.nature_reserve_check.isChecked())
            self.assertFalse(panel.nature_reserve_labels_check.isChecked())
            self.assertFalse(panel.nature_reserve_labels_check.isEnabled())

            panel.nature_reserve_check.setChecked(True)
            self.assertTrue(panel._layer_visible("nature_reserve"))
            self.assertTrue(panel.nature_reserve_labels_check.isEnabled())
            self.assertFalse(layer.labelsEnabled())

            panel.nature_reserve_labels_check.setChecked(True)
            self.assertTrue(layer.labelsEnabled())
            panel.nature_reserve_check.setChecked(False)
            self.assertFalse(panel.nature_reserve_labels_check.isEnabled())
            self.assertFalse(panel._layer_visible("nature_reserve"))
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_single_hillshade(self):
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layer = QgsRasterLayer(
            "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmax=19&zmin=0",
            "[TERRAIN] hillshade",
            "wms",
        )
        project.addMapLayer(layer)
        panel = ProjectPanel(None)
        try:
            # Старый шаблон: единственный слой без вариантов
            self.assertFalse(hasattr(panel, "hillshade_1_check"))
            self.assertFalse(hasattr(panel, "hillshade_2_check"))
            self.assertFalse(hasattr(panel, "hillshade_container"))
            panel._sync_from_project()
            self.assertEqual(len(panel.hillshade_variant_menu.actions()), 1)
            self.assertEqual(
                panel._active_hillshade_layer(), "[TERRAIN] hillshade"
            )
            self.assertTrue(panel.hillshade_check.isEnabled())
            panel.hillshade_check.setChecked(True)
            self.assertTrue(panel._layer_visible("[TERRAIN] hillshade"))
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_hillshade_variants(self):
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis_xtopo.gui.projectpanel import (
            HILLSHADE_VARIANTS, ProjectPanel,
        )

        project = QgsProject.instance()
        project.clear()
        layers = {}
        for name, _label in HILLSHADE_VARIANTS:
            layer = QgsRasterLayer(
                "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png"
                "&zmax=19&zmin=0",
                name,
                "wms",
            )
            project.addMapLayer(layer)
            layers[name] = layer
        panel = ProjectPanel(None)
        try:
            panel._sync_from_project()
            labels = [
                action.text()
                for action in panel.hillshade_variant_menu.actions()
            ]
            self.assertEqual(
                labels, ["Вариант 1 (равнины)", "Вариант 2 (горы)"]
            )
            # По умолчанию выбран светлый вариант для равнин
            self.assertEqual(
                panel._active_hillshade_layer(), HILLSHADE_VARIANTS[0][0]
            )
            self.assertEqual(panel.hillshade_variant_button.text(), "(1) ▼")
            self.assertTrue(panel.hillshade_check.isChecked())
            self.assertTrue(panel._layer_visible(HILLSHADE_VARIANTS[0][0]))
            self.assertFalse(panel._layer_visible(HILLSHADE_VARIANTS[1][0]))
            # Смена варианта переносит видимость
            panel.hillshade_variant_menu.actions()[1].trigger()
            self.assertTrue(panel._layer_visible(HILLSHADE_VARIANTS[1][0]))
            self.assertFalse(panel._layer_visible(HILLSHADE_VARIANTS[0][0]))
            self.assertEqual(panel.hillshade_variant_button.text(), "(2) ▼")
            # Снятие галочки прячет все варианты, включение возвращает выбранный
            panel.hillshade_check.setChecked(False)
            for name, _label in HILLSHADE_VARIANTS:
                self.assertFalse(panel._layer_visible(name))
            panel.hillshade_check.setChecked(True)
            self.assertTrue(panel._layer_visible(HILLSHADE_VARIANTS[1][0]))
            self.assertFalse(panel._layer_visible(HILLSHADE_VARIANTS[0][0]))
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_opacity_sliders(self):
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis_xtopo.gui.projectpanel import (
            HILLSHADE_LAYER, SLIGHT_LAYER, STEEP_LAYER, ProjectPanel,
        )

        project = QgsProject.instance()
        project.clear()
        layers = {}
        for name in (STEEP_LAYER, SLIGHT_LAYER, HILLSHADE_LAYER):
            layer = QgsRasterLayer(
                "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmax=19&zmin=0",
                name,
                "wms",
            )
            layer.setOpacity(0.4)
            project.addMapLayer(layer)
            layers[name] = layer
        panel = ProjectPanel(None)
        try:
            panel._sync_from_project()
            # У склонов шкала задаёт прозрачность слоя
            for name in (STEEP_LAYER, SLIGHT_LAYER):
                widget = panel._opacity_widgets[name]
                slider = widget.property("slider")
                self.assertEqual(slider.value(), 40, name)
                self.assertTrue(slider.isEnabled(), name)
            widget = panel._opacity_widgets[STEEP_LAYER]
            widget.property("slider").setValue(75)
            self.assertAlmostEqual(layers[STEEP_LAYER].opacity(), 0.75, places=6)
            self.assertEqual(widget.property("value_label").text(), "75%")
            # Кнопка сброса возвращает исходное значение из шаблона
            reset = widget.property("reset_button")
            self.assertIsNotNone(reset)
            self.assertTrue(reset.isEnabled())
            reset.click()
            self.assertAlmostEqual(layers[STEEP_LAYER].opacity(), 0.4, places=6)
            self.assertEqual(widget.property("value_label").text(), "40%")
            # У затенения рельефа шкала задаёт прозрачность теней: 50% —
            # исходный вид, меньше — темнее
            widget = panel._opacity_widgets[HILLSHADE_LAYER]
            self.assertEqual(widget.property("slider").value(), 50)
            self.assertTrue(widget.property("slider").isEnabled())
            # У выключенного слоя шкала недоступна
            panel.hillshade_check.setChecked(False)
            self.assertFalse(widget.property("slider").isEnabled())
            panel.hillshade_check.setChecked(True)
            self.assertTrue(widget.property("slider").isEnabled())
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_slope_variants(self):
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis_xtopo.gui.projectpanel import (
            STEEP_LAYER, STEEP_VARIANTS, ProjectPanel,
        )

        project = QgsProject.instance()
        project.clear()
        layers = {}
        for name, _label in STEEP_VARIANTS:
            layer = QgsRasterLayer(
                "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png"
                "&zmax=19&zmin=0",
                name,
                "wms",
            )
            layer.setOpacity(0.4)
            project.addMapLayer(layer)
            layers[name] = layer
        panel = ProjectPanel(None)
        try:
            panel._sync_from_project()
            menu = panel.steep_variant_menu
            labels = [action.text() for action in menu.actions()]
            self.assertEqual(
                labels, ["Горы", "Предгорья", "Равнины", "Лавины"]
            )
            # По умолчанию выбран первый вариант
            self.assertEqual(panel._active_steep_layer(), STEEP_VARIANTS[0][0])
            self.assertEqual(panel.steep_variant_button.text(), "(Г) \u25bc")
            self.assertTrue(panel.steep_check.isEnabled())
            # Пока опция выключена, выбор варианта заблокирован
            panel.steep_check.setChecked(False)
            self.assertFalse(panel.steep_variant_button.isEnabled())
            # Галочка показывает только выбранный вариант
            panel.steep_check.setChecked(True)
            self.assertTrue(panel.steep_variant_button.isEnabled())
            self.assertTrue(panel._layer_visible(STEEP_VARIANTS[0][0]))
            self.assertFalse(panel._layer_visible(STEEP_VARIANTS[1][0]))
            self.assertFalse(panel._layer_visible(STEEP_VARIANTS[2][0]))
            # Смена варианта переносит видимость и прозрачность
            menu.actions()[1].trigger()
            self.assertTrue(panel._layer_visible(STEEP_VARIANTS[1][0]))
            self.assertFalse(panel._layer_visible(STEEP_VARIANTS[0][0]))
            self.assertEqual(panel.steep_variant_button.text(), "(П) \u25bc")
            slider = panel._opacity_widgets[STEEP_LAYER].property("slider")
            self.assertEqual(slider.value(), 40)
            slider.setValue(75)
            self.assertAlmostEqual(
                layers[STEEP_VARIANTS[1][0]].opacity(), 0.75, places=6
            )
            menu.actions()[2].trigger()
            self.assertTrue(panel._layer_visible(STEEP_VARIANTS[2][0]))
            self.assertFalse(panel._layer_visible(STEEP_VARIANTS[1][0]))
            self.assertAlmostEqual(
                layers[STEEP_VARIANTS[2][0]].opacity(), 0.75, places=6
            )
            # «Лавины» выбираются вручную и так же эксклюзивны
            menu.actions()[3].trigger()
            self.assertTrue(panel._layer_visible(STEEP_VARIANTS[3][0]))
            self.assertFalse(panel._layer_visible(STEEP_VARIANTS[2][0]))
            self.assertEqual(panel.steep_variant_button.text(), "(Л) \u25bc")
            # Снятие галочки прячет все варианты
            panel.steep_check.setChecked(False)
            for name, _label in STEEP_VARIANTS:
                self.assertFalse(panel._layer_visible(name))
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_slope_variant_fallback(self):
        """Старый шаблон: единственный слой «slope (steep)» без вариантов."""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis_xtopo.gui.projectpanel import STEEP_LAYER, ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layer = QgsRasterLayer(
            "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png"
            "&zmax=19&zmin=0",
            STEEP_LAYER,
            "wms",
        )
        project.addMapLayer(layer)
        panel = ProjectPanel(None)
        try:
            panel._sync_from_project()
            self.assertEqual(len(panel.steep_variant_menu.actions()), 1)
            self.assertEqual(panel._active_steep_layer(), STEEP_LAYER)
            panel.steep_check.setChecked(True)
            self.assertTrue(panel._layer_visible(STEEP_LAYER))
        finally:
            panel.deleteLater()
            project.clear()

    def test_project_panel_slope_variant_by_exact_name(self):
        """Вариант уклона определяется полным именем слоя, а не суффиксом."""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        # Похожие имена не должны попадать в список вариантов.
        names = (
            "[TERRAIN] slope (steep) var1",
            "slope (steep) var2",
            "[TERRAIN] slope (slight)",
        )
        for name in names:
            layer = QgsRasterLayer(
                "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png"
                "&zmax=19&zmin=0",
                name,
                "wms",
            )
            project.addMapLayer(layer)
        panel = ProjectPanel(None)
        try:
            panel._sync_from_project()
            actions = panel.steep_variant_menu.actions()
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0].text(), "Горы")
            self.assertEqual(
                panel._active_steep_layer(), "[TERRAIN] slope (steep) var1"
            )
            panel.steep_check.setChecked(True)
            self.assertTrue(panel._layer_visible("[TERRAIN] slope (steep) var1"))
        finally:
            panel.deleteLater()
            project.clear()

    def test_ramp_items_scale(self):
        from qgis.core import QgsColorRampShader
        from qgis.PyQt.QtGui import QColor
        from qgis_xtopo.gui.projectpanel import _ramp_items

        items = [
            QgsColorRampShader.ColorRampItem(0, QColor(0, 0, 0, 115), "0"),
            QgsColorRampShader.ColorRampItem(255, QColor(255, 255, 255, 0), "255"),
        ]
        baseline = [item.color.alpha() for item in items]
        # 50% — исходный вид
        self.assertEqual(
            [item.color.alpha() for item in _ramp_items(items, baseline, 50)],
            [115, 0],
        )
        # меньше — темнее
        self.assertEqual(
            [item.color.alpha() for item in _ramp_items(items, baseline, 0)],
            [230, 0],
        )
        # больше — светлее, предельно светлый вариант без теней
        self.assertEqual(
            [item.color.alpha() for item in _ramp_items(items, baseline, 100)],
            [0, 0],
        )

    def test_hillshade_shadows_can_be_darker(self):
        """Шкала затенения рельефа меняет плотность теней в проекте.

        Сценарий идёт в отдельном процессе: провайдер растров QGIS при
        выгрузке слоя сбрасывает менеджер драйверов GDAL, и следующие
        тесты в этом же процессе не смогли бы открыть векторные слои.
        """
        import subprocess
        import sys
        import textwrap

        root = Path(__file__).resolve().parent.parent
        script = textwrap.dedent(f"""
            import os, sys, tempfile
            from pathlib import Path
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            sys.path.insert(0, {str(root)!r})
            import tests
            from qgis.core import QgsApplication
            app = QgsApplication([], False)
            app.initQgis()
            from qgis.core import (QgsColorRampShader, QgsProject,
                QgsRasterLayer, QgsRasterShader, QgsSingleBandPseudoColorRenderer)
            from qgis.PyQt.QtGui import QColor
            from qgis_xtopo.gui.projectpanel import HILLSHADE_LAYER, ProjectPanel
            project = QgsProject.instance()
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "hillshade.tif"
                from osgeo import gdal
                gdal.UseExceptions()
                dataset = gdal.GetDriverByName("GTiff").Create(
                    str(path), 4, 4, 1, gdal.GDT_Byte)
                dataset.SetGeoTransform((0, 1, 0, 10, 0, -1))
                dataset.GetRasterBand(1).WriteRaster(0, 0, 4, 4, bytes(16))
                dataset = None
                layer = QgsRasterLayer(str(path), HILLSHADE_LAYER)
                assert layer.isValid()
                shader = QgsRasterShader()
                function = QgsColorRampShader()
                function.setColorRampType(QgsColorRampShader.Interpolated)
                function.setColorRampItemList([
                    QgsColorRampShader.ColorRampItem(
                        0, QColor(0, 0, 0, 115), "0"),
                    QgsColorRampShader.ColorRampItem(
                        255, QColor(255, 255, 255, 0), "255"),
                ])
                shader.setRasterShaderFunction(function)
                layer.setRenderer(QgsSingleBandPseudoColorRenderer(
                    layer.dataProvider(), 1, shader))
                project.addMapLayer(layer)
                panel = ProjectPanel(None)
                panel._sync_from_project()
                widget = panel._opacity_widgets[HILLSHADE_LAYER]
                slider = widget.property("slider")
                assert slider.value() == 50, slider.value()
                # Меньше прозрачности — темнее тени
                slider.setValue(0)
                items = layer.renderer().shader().rasterShaderFunction(
                    ).colorRampItemList()
                assert items[0].color.alpha() == 230, items[0].color.alpha()
                assert items[1].color.alpha() == 0
                # Сброс возвращает исходный вид
                widget.property("reset_button").click()
                items = layer.renderer().shader().rasterShaderFunction(
                    ).colorRampItemList()
                assert items[0].color.alpha() == 115
                assert slider.value() == 50
            print("OK")
            sys.stdout.flush()
            os._exit(0)
        """)
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK", result.stdout)

    def test_set_canvas_magnification(self):
        from qgis_xtopo.core import project as project_module

        class FakeCanvas:
            def __init__(self):
                self.factor = None

            def setMagnificationFactor(self, value):
                self.factor = value

        class FakeIface:
            def __init__(self):
                self.canvas = FakeCanvas()

            def mapCanvas(self):
                return self.canvas

        iface = FakeIface()
        self.assertTrue(project_module.set_canvas_magnification(iface))
        self.assertAlmostEqual(iface.canvas.factor, 1.5, places=6)

        class OldCanvas:
            def setExtent(self, extent):
                pass

        class OldIface:
            def mapCanvas(self):
                return OldCanvas()

        self.assertFalse(project_module.set_canvas_magnification(OldIface()))

    def test_canvas_magnification_survives_show(self):
        """Показ холста не должен отменять увеличение.

        QgsMapCanvas::showEvent заново выставляет DPI экрана и не
        учитывает текущий множитель: значки и подписи возвращаются
        к 100 %, хотя строка состояния показывает 150 %.
        """
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.core import project as project_module

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.resize(800, 600)
        iface = Iface(canvas)
        try:
            canvas.show()
            self.app.processEvents()
            base_dpi = canvas.mapSettings().outputDpi()
            self.assertTrue(project_module.set_canvas_magnification(iface))
            magnified_dpi = base_dpi * project_module.MAGNIFICATION_FACTOR
            self.assertAlmostEqual(
                canvas.mapSettings().outputDpi(), magnified_dpi, places=3
            )

            canvas.hide()
            self.app.processEvents()
            canvas.show()
            self.app.processEvents()
            # Восстановление множителя отложено до конца обработки показа.
            self.app.processEvents()
            self.assertAlmostEqual(
                canvas.magnificationFactor(),
                project_module.MAGNIFICATION_FACTOR,
                places=6,
            )
            self.assertAlmostEqual(
                canvas.mapSettings().outputDpi(), magnified_dpi, places=3
            )
        finally:
            canvas.deleteLater()
            self.app.processEvents()

    def test_fit_project_extent_default_zoom(self):
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsFeature, QgsGeometry,
            QgsProject, QgsVectorLayer,
        )
        from qgis_xtopo.core import project as project_module

        self.assertEqual(project_module.DEFAULT_ZOOM, 1.0)
        self.assertEqual(project_module.MAGNIFICATION_FACTOR, 1.5)

        project = QgsProject.instance()
        project.clear()
        layer = QgsVectorLayer("Polygon?crs=EPSG:4326", "BBOX", "memory")
        feature = QgsFeature(layer.fields())
        feature.setGeometry(
            QgsGeometry.fromWkt("POLYGON ((0 0, 0 10, 10 10, 10 0, 0 0))")
        )
        layer.dataProvider().addFeature(feature)
        project.addMapLayer(layer)

        class FakeSettings:
            def destinationCrs(self):
                return QgsCoordinateReferenceSystem("EPSG:4326")

        class FakeCanvas:
            def __init__(self):
                self.extent = None

            def mapSettings(self):
                return FakeSettings()

            def setExtent(self, extent):
                self.extent = extent

            def refresh(self):
                pass

        class FakeIface:
            def __init__(self):
                self.canvas = FakeCanvas()

            def mapCanvas(self):
                return self.canvas

        iface = FakeIface()
        self.assertTrue(project_module.fit_project_extent(iface))
        # Запас 5% по краям
        self.assertAlmostEqual(
            iface.canvas.extent.width(), 10 * 1.05, places=6
        )
        project.clear()

    def test_fit_project_extent_preserves_extent_at_150_percent(self):
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsFeature, QgsGeometry,
            QgsProject, QgsVectorLayer,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.core import project as project_module

        project = QgsProject.instance()
        project.clear()
        layer = QgsVectorLayer("Polygon?crs=EPSG:4326", "BBOX", "memory")
        feature = QgsFeature(layer.fields())
        feature.setGeometry(
            QgsGeometry.fromWkt("POLYGON ((0 0, 0 10, 10 10, 10 0, 0 0))")
        )
        layer.dataProvider().addFeature(feature)
        project.addMapLayer(layer)

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.resize(800, 600)
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        iface = Iface(canvas)
        try:
            canvas.setMagnificationFactor(1.0)
            self.assertTrue(project_module.fit_project_extent(iface))
            extent_100 = canvas.extent()
            canvas.setMagnificationFactor(1.5)
            self.assertTrue(project_module.fit_project_extent(iface))
            extent_150 = canvas.extent()
            self.assertAlmostEqual(extent_150.width(), extent_100.width(), places=6)
            self.assertAlmostEqual(extent_150.height(), extent_100.height(), places=6)
            self.assertAlmostEqual(
                extent_150.center().x(), extent_100.center().x(), places=6
            )
            self.assertAlmostEqual(
                extent_150.center().y(), extent_100.center().y(), places=6
            )
        finally:
            project.clear()
            canvas.deleteLater()
            self.app.processEvents()

    def test_fit_project_extent_after_canvas_show(self):
        """Вписывание после показа холста видит окончательный множитель."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsFeature, QgsGeometry,
            QgsProject, QgsVectorLayer,
        )
        from qgis.gui import QgsMapCanvas
        from qgis_xtopo.core import project as project_module

        project = QgsProject.instance()
        project.clear()
        layer = QgsVectorLayer("Polygon?crs=EPSG:4326", "BBOX", "memory")
        feature = QgsFeature(layer.fields())
        feature.setGeometry(
            QgsGeometry.fromWkt("POLYGON ((0 0, 0 10, 10 10, 10 0, 0 0))")
        )
        layer.dataProvider().addFeature(feature)
        project.addMapLayer(layer)

        class Iface:
            def __init__(self, canvas):
                self.canvas = canvas

            def mapCanvas(self):
                return self.canvas

        canvas = QgsMapCanvas()
        canvas.resize(800, 600)
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        iface = Iface(canvas)
        try:
            canvas.show()
            self.app.processEvents()
            self.assertTrue(project_module.set_canvas_magnification(iface))
            self.assertTrue(project_module.fit_project_extent(iface))
            expected = canvas.extent()

            canvas.hide()
            self.app.processEvents()
            canvas.show()
            # Сторож ещё не вернул множитель: вписывание должно сделать
            # это само, иначе видимый охват потом уменьшится в 1,5 раза.
            self.assertTrue(project_module.fit_project_extent(iface))
            self.app.processEvents()
            self.assertAlmostEqual(
                canvas.extent().width(), expected.width(), places=6
            )
            self.assertAlmostEqual(
                canvas.extent().height(), expected.height(), places=6
            )
        finally:
            project.clear()
            canvas.deleteLater()
            self.app.processEvents()

    def test_project_panel_rule_target_is_independent(self):
        """Галочки кратностей независимы: включение не трогает соседей."""
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        panel = ProjectPanel(None)
        current = {10, 50, 100, 1000}
        self.assertEqual(
            panel._rule_target(True, 5, current),
            {5, 10, 50, 100, 1000},
        )
        self.assertEqual(
            panel._rule_target(True, 200, current),
            {10, 50, 100, 200, 1000},
        )
        self.assertEqual(
            panel._rule_target(False, 50, current),
            {10, 100, 1000},
        )
        self.assertEqual(
            panel._rule_target(False, 10, current),
            {50, 100, 1000},
        )
        self.assertEqual(
            panel._rule_target(False, 1000, current),
            {10, 50, 100},
        )
        panel.deleteLater()

    def test_project_panel_export_dpi_default(self):
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        panel = ProjectPanel(None)
        self.assertEqual(panel.export_dpi.currentData(), 300)

    def test_project_panel_rule_toggle_levels(self):
        from qgis.core import (
            QgsFeature, QgsGeometry, QgsLineSymbol, QgsProject,
            QgsRuleBasedRenderer, QgsVectorLayer,
        )
        from qgis_xtopo.gui.projectpanel import ProjectPanel

        project = QgsProject.instance()
        project.clear()
        layer = QgsVectorLayer(
            "LineString?crs=EPSG:4326&field=ELEV:integer",
            "[TERRAIN] isolines regular",
            "memory",
        )
        # Каждый уровень исключает более крупные, поэтому линии не
        # пересекаются: 100 не рисует 200-е, 50 не рисует 100-е и т.д.
        filters = {
            1000: '("ELEV" % 1000) = 0 AND "ELEV" != 0',
            200: '("ELEV" % 1000) != 0 AND ("ELEV" % 200) = 0',
            100: (
                '("ELEV" % 1000) != 0 AND ("ELEV" % 200) != 0 '
                'AND ("ELEV" % 100) = 0'
            ),
            50: (
                '("ELEV" % 1000) != 0 AND ("ELEV" % 200) != 0 '
                'AND ("ELEV" % 100) != 0 AND ("ELEV" % 50) = 0'
            ),
            25: (
                '("ELEV" % 1000) != 0 AND ("ELEV" % 200) != 0 '
                'AND ("ELEV" % 100) != 0 AND ("ELEV" % 50) != 0 '
                'AND ("ELEV" % 25) = 0'
            ),
            10: (
                '("ELEV" % 1000) != 0 AND ("ELEV" % 200) != 0 '
                'AND ("ELEV" % 100) != 0 AND ("ELEV" % 50) != 0 '
                'AND ("ELEV" % 25) != 0 AND ("ELEV" % 10) = 0'
            ),
            5: (
                '("ELEV" % 1000) != 0 AND ("ELEV" % 200) != 0 '
                'AND ("ELEV" % 100) != 0 AND ("ELEV" % 50) != 0 '
                'AND ("ELEV" % 25) != 0 AND ("ELEV" % 10) != 0 '
                'AND ("ELEV" % 5) = 0'
            ),
        }
        root_rule = QgsRuleBasedRenderer.Rule(None)
        for value in (1000, 200, 100, 50, 25, 10, 5):
            rule = QgsRuleBasedRenderer.Rule(QgsLineSymbol())
            rule.setLabel(str(value))
            rule.setFilterExpression(filters[value])
            rule.setActive(value in (10, 50, 100, 1000))
            root_rule.appendChild(rule)
        layer.setRenderer(QgsRuleBasedRenderer(root_rule))
        for elevation in (5, 10, 25, 50, 100, 200, 1000):
            item = QgsFeature(layer.fields())
            item.setAttribute("ELEV", elevation)
            item.setGeometry(QgsGeometry.fromWkt("LINESTRING (0 0, 1 1)"))
            layer.dataProvider().addFeature(item)
        project.addMapLayer(layer)
        panel = ProjectPanel(None)
        try:
            panel._rebuild_rules()
            self.assertEqual(
                sorted(box.text() for box, _label in panel._rule_checks),
                ["10 м", "100 м", "1000 м", "200 м", "25 м", "5 м", "50 м"],
            )

            def toggle(label, checked):
                for box, name in panel._rule_checks:
                    if name == label:
                        box.setChecked(checked)
                        return
                raise AssertionError(label)

            def active():
                return {
                    label for label, state in panel._rule_states().items() if state
                }

            def rule(value):
                return next(
                    item for item in layer.renderer().rootRule().children()
                    if item.label() == str(value)
                )

            self.assertEqual(active(), {"10", "50", "100", "1000"})
            # Уровни независимы: снятие 50 не трогает 10 и 100.
            toggle("50", False)
            self.assertEqual(active(), {"10", "100", "1000"})
            toggle("10", False)
            self.assertEqual(active(), {"100", "1000"})
            toggle("200", True)
            self.assertEqual(active(), {"100", "200", "1000"})
            self.assertEqual(rule(200).maximumScale(), 0.0)
            # Снятая галочка 200 оставляет правило активным до 1:600 000,
            # чтобы на мелком масштабе 200-е линии были принудительно.
            toggle("200", False)
            self.assertEqual(active(), {"100", "1000"})
            self.assertTrue(rule(200).active())
            self.assertEqual(rule(200).maximumScale(), 600000.0)
            toggle("5", True)
            self.assertEqual(active(), {"5", "100", "1000"})
        finally:
            panel.deleteLater()
            project.clear()

    def test_dock_geofabrik_map_selection(self):
        from qgis.PyQt.QtCore import Qt

        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("geofabrik"))
        chosen = geofabrik.GeofabrikMap(
            "corse", "Corse", "france",
            "https://download.geofabrik.de/europe/france/corse-latest.osm.pbf",
        )
        extra = geofabrik.GeofabrikMap(
            "france", "France", "europe",
            "https://download.geofabrik.de/europe/france-latest.osm.pbf",
        )
        state = geofabrik.IndexState(
            geofabrik.GeofabrikIndex(), 0, "Tue, 20 Oct 2026 04:04:13 GMT"
        )
        plan = geofabrik.GeofabrikPlan(
            state,
            [chosen],
            [geofabrik.MapStatus(chosen, True, 34506434)],
            extra=[extra],
            extra_statuses=[geofabrik.MapStatus(extra, True, 5103585179)],
            parent_names={"corse": "France", "france": "Europe"},
        )
        dock._map_index_plan = plan
        dock._apply_map_index_plan(plan)
        self.assertEqual(dock.map_index_list.count(), 3)
        self.assertTrue(dock.map_index_list.item(0).checkState())
        self.assertFalse(dock.map_index_list.item(2).checkState())
        self.assertEqual(dock._selected_map_ids(), ["corse"])
        self.assertIn("32.9 МБ", dock.map_index_list.item(0).text())
        self.assertIn("France", dock.map_index_list.item(0).text())
        self.assertNotIn("corse", dock.map_index_list.item(0).text())
        self.assertNotIn("доступна", dock.map_index_list.item(0).text())
        self.assertIn("Выбрано карт: 1", dock.map_index_summary.text())
        dock.map_index_list.item(0).setCheckState(Qt.Unchecked)
        self.assertEqual(dock._selected_map_ids(), [])
        with self.assertRaises(ValueError):
            dock._build_config()
        dock.deleteLater()

    def test_dock_geofabrik_downloaded_highlight(self):
        from qgis.PyQt.QtCore import Qt

        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        chosen = geofabrik.GeofabrikMap(
            "corse", "Corse", "france",
            "https://download.geofabrik.de/europe/france/corse-latest.osm.pbf",
        )
        state = geofabrik.IndexState(
            geofabrik.GeofabrikIndex(), 0, "Tue, 20 Oct 2026 04:04:13 GMT"
        )
        plan = geofabrik.GeofabrikPlan(
            state,
            [chosen],
            [geofabrik.MapStatus(chosen, True, 34506434, local=True)],
        )
        dock._map_index_plan = plan
        dock._apply_map_index_plan(plan)
        entry = dock.map_index_list.item(0)
        self.assertIn("скачана", entry.text())
        self.assertNotEqual(entry.background().style(), Qt.NoBrush)
        self.assertGreater(entry.background().color().green(),
                           entry.background().color().red())
        dock.deleteLater()

    def test_dock_geofabrik_list_fits_width(self):
        """Длинные названия не дают горизонтальную прокрутку списка."""
        from qgis.PyQt.QtWidgets import QListView, QStyleOptionViewItem

        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        self.assertEqual(
            dock.map_index_list.resizeMode(), QListView.Adjust
        )
        chosen = geofabrik.GeofabrikMap(
            "russia", "Russian Federation", "europe",
            "https://download.geofabrik.de/russia-latest.osm.pbf",
        )
        state = geofabrik.IndexState(
            geofabrik.GeofabrikIndex(), 0, "Tue, 20 Oct 2026 04:04:13 GMT"
        )
        plan = geofabrik.GeofabrikPlan(
            state,
            [chosen],
            [geofabrik.MapStatus(chosen, True, 5103585179)],
        )
        dock._map_index_plan = plan
        dock._apply_map_index_plan(plan)
        dock.map_index_list.resize(260, 150)
        dock.map_index_list.show()
        self.app.processEvents()
        # Ширина элемента по мнению делегата не превышает ширину окна —
        # прокрутка не нужна, а текст обрезается многоточием посередине.
        delegate = dock.map_index_list.itemDelegate()
        index = dock.map_index_list.model().index(0, 0)
        hint = delegate.sizeHint(QStyleOptionViewItem(), index)
        self.assertLessEqual(
            hint.width(), dock.map_index_list.viewport().width()
        )
        self.assertFalse(
            dock.map_index_list.horizontalScrollBar().isVisible()
        )
        dock.deleteLater()

    def test_dock_build_config_geofabrik(self):
        import tempfile

        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        with tempfile.TemporaryDirectory() as directory:
            dock = XtopoDockWidget(None)
            dock.projects_dir.setText(directory)
            dock.project_name.setText("demo")
            dock.bbox.setText("1,2,3,4")
            dock.source_mode.setCurrentIndex(
                dock.source_mode.findData("geofabrik")
            )
            config = dock._build_config()
            self.assertEqual(config.source_mode, "geofabrik")
            self.assertEqual(config.pbf_path, "")
            dock.deleteLater()

    def test_coastline_line_geometries(self):
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _line_geometries

        polygon = ogr.CreateGeometryFromWkt(
            "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0))"
        )
        lines = _line_geometries(polygon)
        self.assertTrue(lines)
        for geometry in lines:
            self.assertIn(geometry.GetGeometryName(), ("LINESTRING", "LINEARRING"))
        self.assertEqual(_line_geometries(None), [])

    def test_coastline_selected_lines_split_rings(self):
        """Замкнутые кольца и незамкнутые линии пишутся отдельно."""
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _write_selected_lines

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lines.geojson"
            dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                str(source)
            )
            layer = dataset.CreateLayer("lines", None, ogr.wkbLineString)
            for wkt in (
                "LINESTRING (0 0, 1 1)",
                "LINESTRING (2 2, 2 3, 3 3, 2 2)",
            ):
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                layer.CreateFeature(feature)
            dataset = None

            open_path = _write_selected_lines(
                source, root / "open.geojson", closed=False
            )
            ring_path = _write_selected_lines(
                source, root / "rings.geojson", closed=True
            )
            self.assertIsNotNone(open_path)
            self.assertIsNotNone(ring_path)
            self.assertEqual(self._feature_count(open_path), 1)
            self.assertEqual(self._feature_count(ring_path), 1)
            self.assertIsNone(_write_selected_lines(
                ring_path, root / "open_empty.geojson", closed=False
            ))

    @staticmethod
    def _feature_count(path):
        from osgeo import ogr

        dataset = ogr.Open(str(path))
        layer = dataset.GetLayer(0)
        count = sum(1 for _feature in layer)
        dataset = None
        return count

    def test_coastline_layer_validity_check(self):
        """Повторная починка островов нужна только при невалидных объектах."""
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _layer_is_valid

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, wkt in (
                ("valid.geojson", "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0))"),
                ("invalid.geojson", "POLYGON ((0 0, 1 1, 1 0, 0 1, 0 0))"),
            ):
                path = root / name
                dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                    str(path)
                )
                layer = dataset.CreateLayer("island", None, ogr.wkbPolygon)
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                layer.CreateFeature(feature)
                dataset = None
                self.assertEqual(_layer_is_valid(path), name == "valid.geojson")

    @staticmethod
    def _id_layer(path, features):
        from osgeo import ogr

        dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(str(path))
        layer = dataset.CreateLayer("data", None, ogr.wkbUnknown)
        layer.CreateField(ogr.FieldDefn("@id", ogr.OFTString))
        for identifier, wkt in features:
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("@id", identifier)
            feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
            layer.CreateFeature(feature)
        dataset = None
        return path

    def test_island_overlay_skips_coastline_ways(self):
        """Острова-однофамильцы уже вычтены кольцами берега."""
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _write_island_overlay

        square = "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0))"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            coastline = self._id_layer(root / "coastline.geojson", [
                ("way/1", square),
                ("way/2", "LINESTRING (0 0, 1 1)"),
            ])
            island = self._id_layer(root / "island.geojson", [
                ("way/1", square),
                ("way/3", "POLYGON ((2 2, 2 3, 3 3, 3 2, 2 2))"),
            ])
            result = _write_island_overlay(
                island, coastline, root / "extra.geojson"
            )
            self.assertIsNotNone(result)
            dataset = ogr.Open(str(result))
            layer = dataset.GetLayer(0)
            self.assertEqual(sum(1 for _feature in layer), 1)
            dataset = None

            self.assertIsNone(_write_island_overlay(
                island,
                self._id_layer(root / "only_coast.geojson", [
                    ("way/1", square),
                    ("way/3", "POLYGON ((2 2, 2 3, 3 3, 3 2, 2 2))"),
                ]),
                root / "empty.geojson",
            ))

    def test_island_overlay_keeps_tiny_rings(self):
        """Кольцо, которое схлопнет упрощение, остаётся в накладке."""
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _write_island_overlay

        tiny = "POLYGON ((0 0, 0 0.00005, 0.00005 0.00005, 0.00005 0, 0 0))"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = _write_island_overlay(
                self._id_layer(root / "island.geojson", [("way/1", tiny)]),
                self._id_layer(root / "coastline.geojson", [("way/1", tiny)]),
                root / "extra.geojson",
            )
            self.assertIsNotNone(result)
            dataset = ogr.Open(str(result))
            layer = dataset.GetLayer(0)
            self.assertEqual(sum(1 for _feature in layer), 1)
            dataset = None

    def test_island_overlay_without_ids_uses_full_layer(self):
        """Без @id фильтровать нечем, слой возвращается целиком."""
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _write_island_overlay

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("coastline.geojson", "island.geojson"):
                dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                    str(root / name)
                )
                layer = dataset.CreateLayer("data", None, ogr.wkbPolygon)
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkt(
                    "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0))"
                ))
                layer.CreateFeature(feature)
                dataset = None
            self.assertEqual(
                _write_island_overlay(
                    root / "island.geojson",
                    root / "coastline.geojson",
                    root / "extra.geojson",
                ),
                root / "island.geojson",
            )

    def test_coastline_largest_polygon_fallback(self):
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _largest_polygon

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "split.geojson"
            dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                str(source)
            )
            layer = dataset.CreateLayer("split", None, ogr.wkbPolygon)
            for wkt in (
                "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0))",
                "POLYGON ((0 0, 0 2, 2 2, 2 0, 0 0))",
            ):
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                layer.CreateFeature(feature)
            dataset = None

            result = _largest_polygon(source, root / "ocean.geojson")
            dataset = ogr.Open(str(result))
            layer = dataset.GetLayer(0)
            feature = layer.GetNextFeature()
            self.assertEqual(feature.GetGeometryRef().GetArea(), 4.0)
            self.assertIsNone(layer.GetNextFeature())
            dataset = None

    def test_coastline_write_polygons_drops_lines_and_points(self):
        from osgeo import ogr
        from qgis_xtopo.core.coastline import _write_polygons

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "mixed.geojson"
            dataset = ogr.GetDriverByName("GeoJSON").CreateDataSource(
                str(source)
            )
            layer = dataset.CreateLayer("mixed", None, ogr.wkbUnknown)
            for wkt in (
                "POLYGON ((0 0, 0 1, 1 1, 1 0, 0 0))",
                "LINESTRING (2 2, 3 3)",
                "POINT (4 4)",
            ):
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                layer.CreateFeature(feature)
            dataset = None

            result = _write_polygons(source, root / "water.geojson")
            dataset = ogr.Open(str(result))
            layer = dataset.GetLayer(0)
            features = list(layer)
            self.assertEqual(len(features), 1)
            self.assertEqual(
                features[0].GetGeometryRef().GetGeometryName(),
                "MULTIPOLYGON",
            )
            dataset = None

    def test_extent_dialog(self):
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        dialog = ExtentDialog("37.5,55.7,37.7,55.8")
        from qgis.PyQt.QtWidgets import QApplication

        available = QApplication.primaryScreen().availableGeometry()
        self.assertGreaterEqual(dialog.width(), int(available.width() * 0.9))
        self.assertGreaterEqual(dialog.height(), int(available.height() * 0.9))
        self.assertLessEqual(dialog.width(), available.width())
        self.assertLessEqual(dialog.height(), available.height())
        self.assertTrue(dialog.layer.isValid())
        self.assertFalse(hasattr(dialog, "pan_button"))
        self.assertFalse(hasattr(dialog, "zoom_in_button"))
        self.assertFalse(hasattr(dialog, "zoom_out_button"))
        self.assertFalse(dialog.draw_button.icon().isNull())
        self.assertEqual(dialog.draw_button.text(), "")
        self.assertIn("охват", dialog.draw_button.toolTip())
        self.assertNotIn("bbox", dialog.draw_button.toolTip())
        # Запомненный охват рисуется при открытии окна
        self.assertIsNotNone(dialog._drawn_extent)
        self.assertTrue(dialog.reset_button.isEnabled())
        bbox = dialog._extent_as_bbox()
        self.assertAlmostEqual(bbox.lon_min, 37.5, places=3)
        self.assertAlmostEqual(bbox.lon_max, 37.7, places=3)
        self.assertAlmostEqual(bbox.lat_min, 55.7, places=3)
        self.assertAlmostEqual(bbox.lat_max, 55.8, places=3)
        canvas_extent = dialog.canvas.extent()
        dialog._rectangle_drawn(canvas_extent)
        self.assertIsNotNone(dialog._drawn_extent)
        self.assertTrue(dialog.reset_button.isEnabled())
        self.assertAlmostEqual(
            dialog._drawn_extent.xMinimum(), canvas_extent.xMinimum(), places=1
        )
        dialog._reset_drawn()
        self.assertIsNone(dialog._drawn_extent)
        self.assertFalse(dialog.reset_button.isEnabled())
        dialog.done(0)

    def test_extent_panel_keeps_view_across_project_events(self):
        """Открытие проекта не двигает карту панели выбора охвата."""
        from qgis.core import (
            QgsCoordinateReferenceSystem, QgsProject, QgsRectangle,
            QgsReferencedRectangle,
        )
        from qgis.PyQt.QtXml import QDomDocument

        from qgis_xtopo.gui.extentdialog import ExtentDialog

        dialog = ExtentDialog("37.5,55.7,37.7,55.8")
        try:
            before = QgsRectangle(dialog.canvas.extent())
            crs_before = dialog.canvas.mapSettings().destinationCrs()
            project = QgsProject.instance()
            previous = project.viewSettings().defaultViewExtent()
            project.viewSettings().setDefaultViewExtent(
                QgsReferencedRectangle(
                    QgsRectangle(-100000, -200000, -90000, -190000),
                    QgsCoordinateReferenceSystem("EPSG:3857"),
                )
            )
            try:
                # У подготовленного проекта нет узла mapcanvas: QGIS
                # применяет DefaultViewExtent из шаблона.
                project.readProject.emit(QDomDocument())
            finally:
                project.viewSettings().setDefaultViewExtent(previous)
            after = dialog.canvas.extent()
            self.assertAlmostEqual(
                after.xMinimum(), before.xMinimum(), places=3
            )
            self.assertAlmostEqual(
                after.yMinimum(), before.yMinimum(), places=3
            )
            self.assertAlmostEqual(
                after.xMaximum(), before.xMaximum(), places=3
            )
            self.assertAlmostEqual(
                after.yMaximum(), before.yMaximum(), places=3
            )
            self.assertEqual(
                dialog.canvas.mapSettings().destinationCrs(), crs_before
            )

            # Свой узел mapcanvas панель в проект не пишет.
            doc = QDomDocument()
            doc.appendChild(doc.createElement("qgis"))
            project.writeProject.emit(doc)
            nodes = doc.elementsByTagName("mapcanvas")
            names = [
                nodes.item(index).toElement().attribute("name")
                for index in range(nodes.count())
            ]
            self.assertNotIn(dialog.canvas.objectName(), names)
        finally:
            dialog.done(0)
            self.app.processEvents()

    def test_extent_dialog_right_button_pans_while_drawing(self):
        from qgis.PyQt.QtCore import QPoint
        from qgis_xtopo.gui.extentdialog import (
            ExtentDialog, _left_button, _right_button,
        )

        class Event:
            def __init__(self, button, position, buttons=0):
                self._button = button
                self._position = position
                self._buttons = buttons

            def button(self):
                return self._button

            def pos(self):
                return self._position

            def buttons(self):
                return self._buttons

        dialog = ExtentDialog("37.5,55.7,37.7,55.8")
        try:
            tool = dialog._draw_tool
            before = dialog.canvas.extent()
            start = QPoint(100, 100)
            move = QPoint(80, 120)
            tool.canvasPressEvent(
                Event(_right_button(), start, _right_button())
            )
            tool.canvasMoveEvent(
                Event(_right_button(), move, _right_button())
            )
            after = dialog.canvas.extent()
            # Тянем влево и вниз — карта следует за курсором.
            self.assertGreater(after.center().x(), before.center().x())
            self.assertGreater(after.center().y(), before.center().y())
            tool.canvasReleaseEvent(Event(_right_button(), move))
            self.assertIsNone(tool.pan_point)
            # Левая кнопка по-прежнему рисует прямоугольник.
            drawn = []
            tool.rectangleDrawn.connect(drawn.append)
            tool.canvasPressEvent(
                Event(_left_button(), QPoint(50, 50), _left_button())
            )
            tool.canvasMoveEvent(
                Event(_left_button(), QPoint(150, 150), _left_button())
            )
            tool.canvasReleaseEvent(
                Event(_left_button(), QPoint(150, 150))
            )
            self.assertEqual(len(drawn), 1)
        finally:
            dialog.done(0)

    def test_extent_dialog_escape_and_scale_bar(self):
        """Esc отменяет выбор, шкала масштаба рисуется на холсте."""
        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtGui import QKeySequence
        from qgis.PyQt.QtWidgets import QShortcut
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        dialog = ExtentDialog("37.5,55.7,37.7,55.8")
        sequences = [
            shortcut.key().toString()
            for shortcut in dialog.findChildren(QShortcut)
        ]
        self.assertIn(
            QKeySequence(Qt.Key_Escape).toString(), sequences,
            "Esc должен закрывать окно выбора охвата",
        )
        # Подписи размеров сторон идут за рамкой во время рисования.
        dialog._rectangle_changed(dialog.canvas.extent())
        self.assertTrue(dialog._frame_labels[0])
        self.assertTrue(dialog._frame_labels[1])
        # Подписи берутся из поставщика: они следуют за рамкой при любой
        # перерисовке, даже если карта перемещается.
        rectangle, width_label, height_label = dialog.canvas._current_frame()
        self.assertIsNotNone(rectangle)
        self.assertEqual(width_label, dialog._frame_labels[0])
        self.assertEqual(height_label, dialog._frame_labels[1])
        # Шкала масштаба: длина полоски и подпись вычисляются без ошибок.
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        painter_check = dialog.canvas._draw_scale_bar
        self.assertTrue(callable(painter_check))
        dialog.canvas._draw_scale_bar()
        dialog.canvas._draw_attribution()
        viewport = dialog.canvas.viewport()
        scale_rect = dialog.canvas._scale_bar_rect
        attribution_rect = dialog.canvas._attribution_rect
        self.assertIsNotNone(scale_rect)
        self.assertIsNotNone(attribution_rect)
        # Шкала — слева внизу, атрибуция — справа внизу, обе поверх карты.
        self.assertLess(scale_rect.center().x(), viewport.width() / 2)
        self.assertGreater(attribution_rect.center().x(), viewport.width() / 2)
        self.assertGreater(scale_rect.bottom(), viewport.height() * 0.9)
        self.assertGreater(attribution_rect.bottom(), viewport.height() * 0.9)
        dialog.done(0)

    def test_extent_dialog_hides_frame_labels_without_frame(self):
        """Без нарисованной рамки размеры видимого охвата не подписываются."""
        from qgis.core import QgsRectangle
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        dialog = ExtentDialog("")
        try:
            self.assertIsNone(dialog._drawn_extent)
            self.assertEqual(dialog._frame_labels, ("", ""))
            self.assertEqual(dialog.canvas._current_frame(), (None, "", ""))

            # Перетаскивание карты меняет видимый охват, но не рамку.
            extent = QgsRectangle(dialog.canvas.extent())
            extent.grow(extent.width() * 0.1)
            dialog.canvas.setExtent(extent)
            dialog._update_measurement()
            self.assertEqual(dialog._frame_labels, ("", ""))
            self.assertEqual(dialog.canvas._current_frame(), (None, "", ""))

            # Нарисованная рамка снова получает подписи.
            dialog._rectangle_changed(extent)
            self.assertTrue(dialog._frame_labels[0])
            self.assertTrue(dialog._frame_labels[1])
            rectangle, width_label, height_label = dialog.canvas._current_frame()
            self.assertEqual(rectangle, extent)
            self.assertEqual(width_label, dialog._frame_labels[0])
            self.assertEqual(height_label, dialog._frame_labels[1])

            # После сброса подписи исчезают.
            dialog._reset_drawn()
            self.assertEqual(dialog._frame_labels, ("", ""))
            self.assertEqual(dialog.canvas._current_frame(), (None, "", ""))
        finally:
            dialog.done(0)

    def test_extent_dialog_requires_drawn_extent(self):
        """Без рамки «Использовать охват» не закрывает окно."""
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        dialog = ExtentDialog("")
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        accepted = []
        dialog.accepted.connect(lambda: accepted.append(True))
        try:
            dialog.accept()
            self.app.processEvents()
            self.assertEqual(accepted, [])
            self.assertTrue(dialog.notice.full_text())
            self.assertIn("охват", dialog.notice.full_text())
            self.assertIn("охват", dialog.notice.text())
            self.assertTrue(dialog.draw_button.isChecked())
            self.assertIs(dialog.canvas.mapTool(), dialog._draw_tool)
        finally:
            dialog.done(0)

    def test_extent_dialog_right_button_pans_without_draw_tool(self):
        """Без инструмента выбора охвата карта тянется и правой кнопкой."""
        from qgis.core import QgsRectangle
        from qgis.PyQt.QtCore import QPoint
        from qgis_xtopo.gui.extentdialog import ExtentDialog, _right_button

        class Event:
            def __init__(self, button, position, buttons=0):
                self._button = button
                self._position = position
                self._buttons = buttons

            def button(self):
                return self._button

            def pos(self):
                return self._position

            def buttons(self):
                return self._buttons

        dialog = ExtentDialog("")
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        try:
            tool = dialog._pan_tool
            self.assertIs(dialog.canvas.mapTool(), tool)
            before = QgsRectangle(dialog.canvas.extent())
            start = QPoint(300, 300)
            move = QPoint(340, 330)
            tool.canvasPressEvent(
                Event(_right_button(), start, _right_button())
            )
            tool.canvasMoveEvent(
                Event(_right_button(), move, _right_button())
            )
            after = QgsRectangle(dialog.canvas.extent())
            self.assertNotAlmostEqual(
                after.center().x(), before.center().x(), places=2
            )
            self.assertNotAlmostEqual(
                after.center().y(), before.center().y(), places=2
            )
            tool.canvasReleaseEvent(Event(_right_button(), move))
            self.assertIsNone(tool._pan_point)
        finally:
            dialog.done(0)

    def test_extent_dialog_blocks_oversized_extent(self):
        """Охват с превышением предела или временем больше часа не выбрать."""
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        def provider(_bbox, callback):
            callback("Оценка больше 1 часа!", True)

        dialog = ExtentDialog(
            "37.5,55.7,37.7,55.8", estimate_provider=provider
        )
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        accepted = []
        dialog.accepted.connect(lambda: accepted.append(True))
        try:
            dialog._rectangle_changed(dialog.canvas.extent())
            dialog._request_estimate()
            self.app.processEvents()
            self.assertFalse(dialog.use_button.isEnabled())
            dialog.accept()
            self.app.processEvents()
            self.assertEqual(accepted, [])
            self.assertIn("велик", dialog.notice.full_text())
        finally:
            dialog.done(0)

    def test_extent_dialog_waits_for_estimate_before_accepting(self):
        """Пока оценка не готова, охват не применяется."""
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        ready = []

        def provider(_bbox, callback):
            ready.append(callback)

        dialog = ExtentDialog(
            "37.5,55.7,37.7,55.8", estimate_provider=provider
        )
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        accepted = []
        dialog.accepted.connect(lambda: accepted.append(True))
        try:
            dialog._rectangle_changed(dialog.canvas.extent())
            dialog._request_estimate()
            self.app.processEvents()
            self.assertTrue(ready)
            self.assertFalse(dialog.use_button.isEnabled())
            dialog.accept()
            self.app.processEvents()
            self.assertEqual(accepted, [])
            self.assertIn("оценки", dialog.notice.full_text())

            ready[0]("Объём ≈ 10 МБ · всего ≈ 1 мин", False)
            self.app.processEvents()
            self.assertTrue(dialog.use_button.isEnabled())
            dialog.accept()
            self.app.processEvents()
            self.assertEqual(accepted, [True])
        finally:
            dialog.done(0)

    def test_extent_dialog_estimate_stays_one_line(self):
        """Оценка не переносится и не расширяет нижнюю строку."""
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        calls = []

        def provider(bbox, callback):
            calls.append(bbox)
            callback("Объём ≈ 1 ГБ · " * 30, False)

        dialog = ExtentDialog("", estimate_provider=provider)
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        try:
            dialog._rectangle_changed(dialog.canvas.extent())
            dialog._request_estimate()
            self.app.processEvents()
            self.assertTrue(calls)
            self.assertFalse(dialog.estimate.wordWrap())
            self.assertIn("Объём", dialog.estimate.full_text())
            self.assertIn("Объём", dialog.estimate.toolTip())
            self.assertLess(
                dialog.estimate.height(),
                dialog.estimate.fontMetrics().height() * 2,
            )
        finally:
            dialog.done(0)

    def test_extent_dialog_moves_drawn_frame(self):
        """Рамку можно тащить прямо за неё, подписи едут за сценой."""
        from qgis.core import QgsRectangle
        from qgis.PyQt.QtCore import QPoint, Qt
        from qgis_xtopo.gui.extentdialog import (
            FRAME_COLOR, ExtentDialog, _left_button,
        )

        class Event:
            def __init__(self, button, position, buttons=0):
                self._button = button
                self._position = position
                self._buttons = buttons

            def button(self):
                return self._button

            def pos(self):
                return self._position

            def buttons(self):
                return self._buttons

        dialog = ExtentDialog("37.5,55.7,37.7,55.8")
        dialog.resize(900, 700)
        dialog.show()
        self.app.processEvents()
        try:
            self.assertIs(dialog.canvas.mapTool(), dialog._pan_tool)
            self.assertEqual(
                dialog._draw_tool.band.strokeColor(), FRAME_COLOR
            )
            self.assertTrue(dialog._pan_tool.handles.isVisible())
            # Видимые маркеры только у углов; стороны ловятся по всему
            # периметру, без отдельных маркеров посередине.
            corners = dialog._pan_tool.corner_positions()
            self.assertEqual(len(corners), 4)
            self.assertEqual(
                dialog._pan_tool._resize_cursor(4), Qt.SizeHorCursor
            )
            self.assertEqual(
                dialog._pan_tool._resize_cursor(6), Qt.SizeVerCursor
            )

            # Угловой маркер меняет размер рамки, противоположный угол стоит.
            before_resize = QgsRectangle(dialog._drawn_extent)
            corner = corners[2]
            tool = dialog._pan_tool
            self.assertEqual(tool._zone_at(corner), 2)
            tool.canvasPressEvent(
                Event(_left_button(), corner, _left_button())
            )
            tool.canvasMoveEvent(
                Event(
                    _left_button(), corner + QPoint(40, 30), _left_button()
                )
            )
            resized = QgsRectangle(dialog._drawn_extent)
            self.assertNotAlmostEqual(
                resized.width(), before_resize.width(), places=2
            )
            self.assertAlmostEqual(
                resized.xMinimum(), before_resize.xMinimum(), places=2
            )
            self.assertAlmostEqual(
                resized.yMinimum(), before_resize.yMinimum(), places=2
            )
            tool.canvasReleaseEvent(
                Event(_left_button(), corner + QPoint(40, 30))
            )

            # Сторона двигается в любой точке периметра, не только
            # посередине: ширина растёт, высота и противоположный край
            # остаются на месте.
            before_side = QgsRectangle(dialog._drawn_extent)
            corners = tool.corner_positions()
            right_top = corners[2]
            right_bottom = corners[1]
            side = QPoint(
                right_top.x(),
                right_top.y()
                + (right_bottom.y() - right_top.y()) // 4,
            )
            self.assertEqual(tool._zone_at(side), 5)
            tool.canvasPressEvent(
                Event(_left_button(), side, _left_button())
            )
            tool.canvasMoveEvent(
                Event(_left_button(), side + QPoint(25, 15), _left_button())
            )
            widened = QgsRectangle(dialog._drawn_extent)
            self.assertGreater(widened.width(), before_side.width())
            self.assertAlmostEqual(
                widened.xMinimum(), before_side.xMinimum(), places=2
            )
            self.assertAlmostEqual(
                widened.yMinimum(), before_side.yMinimum(), places=2
            )
            self.assertAlmostEqual(
                widened.yMaximum(), before_side.yMaximum(), places=2
            )
            tool.canvasReleaseEvent(
                Event(_left_button(), side + QPoint(25, 15))
            )

            before = QgsRectangle(dialog._drawn_extent)
            center = dialog.canvas.viewport().rect().center()
            tool.canvasPressEvent(
                Event(_left_button(), center, _left_button())
            )
            tool.canvasMoveEvent(
                Event(
                    _left_button(), center + QPoint(30, 20), _left_button()
                )
            )
            moved = dialog._drawn_extent
            self.assertNotAlmostEqual(
                moved.center().x(), before.center().x(), places=2
            )
            self.assertNotAlmostEqual(
                moved.center().y(), before.center().y(), places=2
            )
            tool.canvasReleaseEvent(
                Event(_left_button(), center + QPoint(30, 20))
            )
            self.assertIs(dialog.canvas.mapTool(), dialog._pan_tool)

            # За пределами рамки тот же инструмент по-прежнему панорамирует.
            from qgis.gui import QgsMapMouseEvent
            from qgis.PyQt.QtCore import QEvent

            event_type = getattr(QEvent, "Type", QEvent)
            canvas_before = QgsRectangle(dialog.canvas.extent())
            outside = QPoint(10, 10)
            left = _left_button()
            tool.canvasPressEvent(QgsMapMouseEvent(
                dialog.canvas, event_type.MouseButtonPress,
                outside, left, left,
            ))
            tool.canvasMoveEvent(QgsMapMouseEvent(
                dialog.canvas, event_type.MouseMove,
                outside + QPoint(30, 20), left, left,
            ))
            tool.canvasReleaseEvent(QgsMapMouseEvent(
                dialog.canvas, event_type.MouseButtonRelease,
                outside + QPoint(30, 20), left, left,
            ))
            self.assertNotAlmostEqual(
                dialog.canvas.extent().center().x(),
                canvas_before.center().x(),
                places=2,
            )

            # Подписи сдвигаются вместе со сценой во время перетаскивания.
            scene = dialog.canvas.sceneRect()
            dialog.canvas.setSceneRect(-40, -30, scene.width(), scene.height())
            self.assertEqual(dialog.canvas._scene_shift(), (40.0, 30.0))

            dialog._reset_drawn()
            self.assertIsNone(dialog._drawn_extent)
            self.assertFalse(dialog._pan_tool.handles.isVisible())
        finally:
            dialog.done(0)

    def test_extent_dialog_basemaps(self):
        """Подложки переключаются, подпись под ними меняется."""
        from qgis_xtopo.gui.extentdialog import BASEMAPS, ExtentDialog

        dialog = ExtentDialog("")
        try:
            self.assertEqual(dialog.basemap_combo.count(), len(BASEMAPS))
            names = [
                dialog.basemap_combo.itemText(index)
                for index in range(dialog.basemap_combo.count())
            ]
            for expected in (
                "OpenStreetMap", "OpenTopoMap", "ArcGIS Satellite",
                "Google Satellite", "Google Hybrid",
            ):
                self.assertIn(expected, names)
            self.assertTrue(dialog.layer.isValid())
            attribution = dialog.canvas.attribution_text()
            self.assertIn("OpenStreetMap contributors", attribution)
            self.assertNotIn("<a", attribution)
            self.assertNotIn("href", attribution)
            index = dialog.basemap_combo.findData("opentopo")
            dialog.basemap_combo.setCurrentIndex(index)
            self.assertIn("OpenTopoMap", dialog.canvas.attribution_text())
            self.assertIn("opentopomap.org", dialog.layer.source())
            self.assertTrue(dialog.layer.isValid())
            index = dialog.basemap_combo.findData("arcgis")
            dialog.basemap_combo.setCurrentIndex(index)
            self.assertIn("World_Imagery", dialog.layer.source())
            self.assertTrue(dialog.layer.isValid())
            index = dialog.basemap_combo.findData("google_satellite")
            dialog.basemap_combo.setCurrentIndex(index)
            self.assertIn("mt1.google.com", dialog.layer.source())
            self.assertTrue(dialog.layer.isValid())
        finally:
            dialog.done(0)

    def test_extent_dialog_search_moves_map(self):
        """Найденное место: карта переходит к нему, рамка сбрасывается."""
        import time
        from unittest import mock

        from qgis_xtopo.core import nominatim
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        place = nominatim.Place(
            name="Кисловодск, Россия",
            lat=43.9055311,
            lon=42.7157283,
            south=43.8472332,
            north=43.9599627,
            west=42.6598370,
            east=42.7922094,
        )
        dialog = ExtentDialog("")
        try:
            with mock.patch.object(
                nominatim, "search", return_value=[place]
            ) as search:
                dialog.search_input.setText("Кисловодск")
                dialog._start_search()
                deadline = time.time() + 20
                while (
                    dialog._search_worker is not None
                    and time.time() < deadline
                ):
                    self.app.processEvents()
                    time.sleep(0.02)
                self.app.processEvents()
            search.assert_called()
            self.assertEqual(
                [
                    dialog._search_model.item(row).text()
                    for row in range(dialog._search_model.rowCount())
                ],
                [place.name],
            )
            dialog._place_activated(place.name)
            self.app.processEvents()
            bbox = dialog._extent_as_bbox()
            middle_lon = (bbox.lon_min + bbox.lon_max) / 2
            middle_lat = (bbox.lat_min + bbox.lat_max) / 2
            self.assertAlmostEqual(middle_lon, 42.7157283, delta=0.2)
            self.assertAlmostEqual(middle_lat, 43.9055311, delta=0.2)
            # Нарисованная рамка больше не задаёт охват.
            self.assertIsNone(dialog._drawn_extent)
            self.assertFalse(dialog.reset_button.isEnabled())
        finally:
            dialog.done(0)

    def test_extent_dialog_searches_while_typing(self):
        """Пока идёт ввод, поиск запускается сам после паузы."""
        import time
        from unittest import mock

        from qgis_xtopo.core import nominatim
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        place = nominatim.Place(name="Кисловодск, Россия", lat=43.9, lon=42.7)
        dialog = ExtentDialog("")
        try:
            with mock.patch.object(
                nominatim, "search", return_value=[place]
            ) as search:
                dialog.show()
                self.app.processEvents()
                dialog.search_input.setFocus()
                dialog.search_input.setText("Кис")
                deadline = time.time() + 20
                while (
                    dialog._search_model.rowCount() == 0
                    and time.time() < deadline
                ):
                    self.app.processEvents()
                    time.sleep(0.02)
            self.app.processEvents()
            search.assert_called()
            self.assertEqual(
                [
                    dialog._search_model.item(row).text()
                    for row in range(dialog._search_model.rowCount())
                ],
                [place.name],
            )
        finally:
            dialog.done(0)

    def test_extent_dialog_unfiltered_results_and_empty_message(self):
        """Список показывает ответ сервера целиком и сообщает о пустом."""
        import time
        from unittest import mock

        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtTest import QTest

        from qgis_xtopo.core import i18n, nominatim
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        place = nominatim.Place(
            name="Paris, Île-de-France, France", lat=48.85, lon=2.35
        )
        dialog = ExtentDialog("")
        try:
            dialog.show()
            self.app.processEvents()
            dialog.search_input.setFocus()
            self.app.processEvents()

            def wait_search():
                deadline = time.time() + 20
                while (
                    dialog._search_worker is not None
                    and time.time() < deadline
                ):
                    self.app.processEvents()
                    time.sleep(0.02)
                self.app.processEvents()

            def texts():
                return [
                    dialog._search_model.item(row).text()
                    for row in range(dialog._search_model.rowCount())
                ]

            with mock.patch.object(
                nominatim, "search", return_value=[place]
            ) as search:
                # Название не содержит запрос: фильтрация по введённому
                # тексту скрыла бы этот результат.
                dialog.search_input.setText("Париж")
                dialog._start_search()
                wait_search()
                self.assertEqual(texts(), [place.name])
                self.assertTrue(dialog._completer.popup().isVisible())
                # Выбор мышью переходит к месту и не повторяет запрос:
                # QCompleter подставляет название в строку, и поиск по
                # полному названию запускаться не должен.
                calls = search.call_count
                popup = dialog._completer.popup()
                rect = popup.visualRect(popup.model().index(0, 0))
                QTest.mouseClick(
                    popup.viewport(), Qt.LeftButton, Qt.NoModifier,
                    rect.center(),
                )
                self.app.processEvents()
                self.assertEqual(dialog.search_input.text(), place.name)
                bbox = dialog._extent_as_bbox()
                self.assertAlmostEqual(
                    (bbox.lon_min + bbox.lon_max) / 2, place.lon, delta=0.2
                )
                self.assertAlmostEqual(
                    (bbox.lat_min + bbox.lat_max) / 2, place.lat, delta=0.2
                )
                self.app.processEvents()
                time.sleep(0.6)
                self.app.processEvents()
                self.assertEqual(search.call_count, calls)

            with mock.patch.object(nominatim, "search", return_value=[]):
                dialog.search_input.setText("Нет такого места")
                dialog._start_search()
                wait_search()
            self.assertEqual(texts(), [i18n.tr("Ничего не найдено")])
            self.assertTrue(dialog._completer.popup().isVisible())
        finally:
            dialog.done(0)

    def test_extent_dialog_enter_selects_result(self):
        """Enter при выбранном результате переходит к месту без запроса."""
        import time
        from unittest import mock

        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtTest import QTest

        from qgis_xtopo.core import nominatim
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        place = nominatim.Place(
            name="Paris, Île-de-France, France", lat=48.85, lon=2.35
        )
        dialog = ExtentDialog("")
        try:
            dialog.show()
            self.app.processEvents()
            dialog.search_input.setFocus()
            self.app.processEvents()
            with mock.patch.object(
                nominatim, "search", return_value=[place]
            ) as search:
                dialog.search_input.setText("Париж")
                dialog._search_timer.stop()
                dialog._start_search()
                deadline = time.time() + 20
                while (
                    dialog._search_worker is not None
                    and time.time() < deadline
                ):
                    self.app.processEvents()
                    time.sleep(0.02)
                self.app.processEvents()
                calls = search.call_count
                QTest.keyClick(dialog.search_input, Qt.Key_Down)
                QTest.keyClick(dialog.search_input, Qt.Key_Return)
                self.app.processEvents()
                self.assertEqual(dialog.search_input.text(), place.name)
                bbox = dialog._extent_as_bbox()
                self.assertAlmostEqual(
                    (bbox.lon_min + bbox.lon_max) / 2, place.lon, delta=0.2
                )
                self.assertAlmostEqual(
                    (bbox.lat_min + bbox.lat_max) / 2, place.lat, delta=0.2
                )
                self.app.processEvents()
                time.sleep(0.6)
                self.app.processEvents()
                self.assertEqual(search.call_count, calls)
        finally:
            dialog.done(0)
            self.app.processEvents()

    def test_extent_dialog_enter_in_search_does_not_close(self):
        """Enter в строке поиска запускает поиск, а не закрывает окно."""
        from unittest import mock

        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtTest import QTest
        from qgis_xtopo.core import nominatim
        from qgis_xtopo.gui.extentdialog import ExtentDialog

        dialog = ExtentDialog("")
        accepted = []
        dialog.accepted.connect(lambda: accepted.append(True))
        try:
            with mock.patch.object(nominatim, "search", return_value=[]):
                dialog.show()
                self.app.processEvents()
                dialog.search_input.setFocus()
                self.app.processEvents()
                dialog.search_input.setText("Кисловодск")
                QTest.keyClick(dialog.search_input, Qt.Key_Return)
                self.app.processEvents()
            self.assertEqual(accepted, [])
        finally:
            dialog.done(0)
            self.app.processEvents()

    def test_map_index_refresh_button(self):
        """Кнопка обновления индекса помечает кэш индекса устаревшим."""
        from unittest import mock

        from qgis_xtopo.core import geofabrik
        from qgis_xtopo.core.config import Config

        with tempfile.TemporaryDirectory() as directory:
            config = Config(qgis_projects_dir=directory, project_name="refresh")
            config.ensure_directories()
            geofabrik_dir = config.geofabrik_dir
            geofabrik_dir.mkdir(parents=True, exist_ok=True)
            (geofabrik_dir / "index-meta.json").write_text(
                '{"fetched_at": 9999999999, "etag": "x"}', encoding="utf-8"
            )
            with mock.patch.object(
                geofabrik, "invalidate_index"
            ) as invalidate:
                invalidate(config)
            invalidate.assert_called_once()

    def test_refresh_clears_maps_and_shows_progress(self):
        """Обновление очищает список и показывает индикацию для любого хоста."""
        from unittest import mock

        from qgis_xtopo.core import extracts, net
        from qgis_xtopo.gui.dockwidget import XtopoDockWidget

        dock = XtopoDockWidget(None)
        dock.source_mode.setCurrentIndex(dock.source_mode.findData("movisda"))
        dock.bbox.setText("6.80,45.80,7.00,46.00")
        dock._map_index_timer.stop()
        dock.map_index_list.addItem("старая карта")
        dock.map_index_summary.setText("Выбрано карт: 1")
        with mock.patch.object(extracts, "invalidate_cache") as invalidate, \
                mock.patch.object(net, "reset") as reset, \
                mock.patch.object(dock, "_start_map_index") as start:
            dock._refresh_map_index()
        self.assertEqual(dock.map_index_list.count(), 0)
        self.assertEqual(dock.map_index_summary.text(), "")
        self.assertIn("Обновление индекса", dock.map_index_status.text())
        self.assertTrue(dock.map_index_status.isVisibleTo(dock))
        reset.assert_called_once_with()
        invalidate.assert_called_once()
        start.assert_called_once_with(refreshing=True)
        self.assertEqual(
            dock.map_index_refresh.toolTip(), "Обновить индекс выгрузок"
        )
        dock.deleteLater()

    def test_synthetic_osm(self):
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pipeline import run_project

        osm = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
 <node id="1" lat="42.90" lon="44.98"><tag k="place" v="city"/></node>
 <node id="2" lat="42.86" lon="44.96"><tag k="natural" v="peak"/></node>
 <node id="3" lat="42.86" lon="44.96"/>
 <node id="4" lat="42.86" lon="44.98"/>
 <node id="5" lat="42.88" lon="44.98"/>
 <node id="6" lat="42.88" lon="44.96"/>
 <node id="7" lat="42.92" lon="45.00"><tag k="place" v="village"/></node>
 <way id="10"><nd ref="3"/><nd ref="4"/><nd ref="5"/><nd ref="6"/><nd ref="3"/>
   <tag k="natural" v="water"/></way>
 <way id="11"><nd ref="4"/><nd ref="5"/><tag k="waterway" v="river"/></way>
</osm>
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sample.osm"
            source.write_text(osm, encoding="utf-8")
            config = Config(
                qgis_projects_dir=str(root / "projects"),
                project_name="test",
                bbox="44.95,42.85,45.05,42.95",
                array_queries=[
                    "peak", "water", "river", "places_main",
                    "places_main_major",
                ],
                source_mode="pbf",
                pbf_path=str(source),
            )
            # Прежние слои проекта должны быть удалены до подготовки.
            config.ensure_directories()
            stale_vector = config.vector_dir / "stale.sqlite"
            stale_raster = config.raster_dir / "stale.tif"
            stale_vector.write_text("old", encoding="utf-8")
            stale_raster.write_text("old", encoding="utf-8")

            project_path = run_project(config)
            self.assertTrue(project_path.exists())
            self.assertFalse(stale_vector.exists())
            self.assertFalse(stale_raster.exists())
            for name in (
                "peak", "water", "water_dissolved", "river",
                "places_main", "places_main_major",
            ):
                self.assertTrue((config.vector_dir / f"{name}.sqlite").exists(), name)

            # Фильтры рендерера используют area_m2: после полной сборки
            # поле должно быть заполнено у всех объектов.
            import sqlite3

            with sqlite3.connect(
                config.vector_dir / "water_dissolved.sqlite"
            ) as database:
                columns = {
                    row[1] for row in database.execute(
                        "PRAGMA table_info(water_dissolved)")
                }
                total, filled = database.execute(
                    'SELECT COUNT(*), COUNT("area_m2") FROM water_dissolved'
                ).fetchone()
            self.assertIn("area_m2", columns)
            self.assertGreater(total, 0)
            self.assertEqual(filled, total)

            with zipfile.ZipFile(project_path) as archive:
                name = next(
                    item for item in archive.namelist() if item.endswith(".qgs")
                )
                text = archive.read(name).decode("utf-8")
            datasources = re.findall(r"<datasource>(.*?)</datasource>", text, re.S)
            self.assertTrue(datasources)
            for datasource in datasources:
                value = html.unescape(datasource).split("|", 1)[0]
                if "=" in value:
                    continue
                self.assertTrue(
                    (project_path.parent / value).exists(),
                    f"unavailable layer source: {value}",
                )

    def test_poi_icons_service_layer_is_built(self):
        """Служебный слой значков собирается при подготовке проекта."""
        from qgis_xtopo.core import poi_icons
        from qgis_xtopo.core.config import Config
        from qgis_xtopo.core.pipeline import run_project

        osm = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
 <node id="1" lat="42.90" lon="44.98"><tag k="place" v="city"/></node>
 <node id="2" lat="42.86" lon="44.96"><tag k="natural" v="peak"/></node>
 <node id="3" lat="42.86" lon="44.96"/>
 <node id="4" lat="42.86" lon="44.98"/>
 <node id="5" lat="42.90" lon="45.02"><tag k="place" v="hamlet"/></node>
 <node id="6" lat="42.90" lon="45.02002"><tag k="place" v="hamlet"/></node>
</osm>
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sample.osm"
            source.write_text(osm, encoding="utf-8")
            config = Config(
                qgis_projects_dir=str(root / "projects"),
                project_name="poi",
                bbox="44.95,42.85,45.05,42.95",
                array_queries=[
                    "peak", "places_main", "places_main_major",
                ],
                source_mode="pbf",
                pbf_path=str(source),
            )
            project_path = run_project(config)
            aux = config.vector_dir / poi_icons.AUX_FILE_NAME
            self.assertTrue(aux.exists(), "нет служебного слоя значков")

            from osgeo import ogr

            dataset = ogr.Open(str(aux))
            try:
                self.assertGreater(dataset.GetLayerCount(), 0)
                total = 0
                names = set()
                for index in range(dataset.GetLayerCount()):
                    layer = dataset.GetLayer(index)
                    total += layer.GetFeatureCount()
                    definition = layer.GetLayerDefn()
                    names.update(
                        definition.GetFieldDefn(position).GetName()
                        for position in range(definition.GetFieldCount())
                    )

                # LOD хутора: 2 на 0-100k, 3 на 100-200k, 6 на 200-500k,
                # на 500k+ правила нет.
                layers = poi_icons.read_template_poi()
                bands = poi_icons.canonical_bands(layers)
                for index, (lower, upper) in enumerate(bands):
                    if lower >= 500000:
                        expected = None
                    elif upper and upper <= 100000:
                        expected = 2
                    elif upper and upper <= 200000:
                        expected = 3
                    else:
                        expected = 6
                    layer = dataset.GetLayerByName(
                        poi_icons.aux_table_name(index)
                    )
                    if layer is None:
                        self.assertIsNone(expected, (index, lower, upper))
                        continue
                    found = []
                    for feature in layer:
                        geometry = feature.GetGeometryRef()
                        if geometry is None:
                            continue
                        if (
                            abs(geometry.GetX() - 45.02) < 1e-6
                            and abs(geometry.GetY() - 42.90) < 1e-6
                        ):
                            found.append(feature.GetField("lod"))
                    if expected is None:
                        self.assertEqual(found, [], (index, lower, upper))
                    else:
                        self.assertTrue(found, (index, lower, upper))
                        self.assertEqual(
                            set(found), {expected}, (index, lower, upper)
                        )
            finally:
                dataset = None
            self.assertGreater(total, 0)
            for field in ("rank", "lod"):
                self.assertIn(field, names)

            with zipfile.ZipFile(project_path) as archive:
                name = next(
                    item for item in archive.namelist() if item.endswith(".qgs")
                )
                text = archive.read(name).decode("utf-8")
            # Служебные слои есть в проекте, но не показываются в дереве.
            self.assertIn("<layername>poi icons ", text)
            tree = re.findall(r'<layer-tree-layer[^>]*name="([^"]+)"', text)
            self.assertFalse([item for item in tree if item.startswith("poi icons")])
            # Правила значков берут порог подавления из данных слоя.
            self.assertIn(
                f'"{poi_icons.hide_field_name()}"', html.unescape(text)
            )

            # Слой доступен по имени.
            from qgis.core import QgsProject

            project = QgsProject.instance()
            project.clear()
            project.read(str(project_path))
            service = [
                layer for layer in project.mapLayers().values()
                if layer.name().startswith('poi icons ')
            ]
            self.assertTrue(service, "нет служебных слоёв в проекте")
            self.assertTrue(all(layer.isValid() for layer in service))

    def test_project_is_regenerated_from_template(self):
        from qgis_xtopo.core import project as project_module
        from qgis_xtopo.core.config import Config

        sentinel = "glacier_glacier_cf870278"

        def read_project(path):
            with zipfile.ZipFile(path) as archive:
                name = next(
                    item for item in archive.namelist() if item.endswith(".qgs")
                )
                return archive.read(name).decode("utf-8")

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                qgis_projects_dir=directory,
                project_name="regen",
                bbox="44.95,42.85,45.05,42.95",
                array_queries=["peak"],
                source_mode="pbf",
                pbf_path="/nonexistent.osm",
            )
            path = project_module.prepare_project(config)
            self.assertIn(sentinel, read_project(path))

            # Simulate a stale project: with no vector data every local layer
            # is dropped from the file.
            self.assertTrue(project_module.clean_project_layers(path))
            self.assertNotIn(sentinel, read_project(path))

            # The next preparation must start from the template again and
            # bring back layers that were pruned on an earlier run.
            project_module.prepare_project(config)
            self.assertIn(sentinel, read_project(path))


@unittest.skipUnless(HAS_QGIS, "QGIS Python bindings are not available")
class CoastlineGeometryTest(unittest.TestCase):
    """Сборка океана на маленьких, сильно упрощённых геометриях.

    Каждый случай повторяет ситуацию, найденную на мировых охватах:
    оборванный берег внутри рамки, шум на конце way, редкие точки на
    крупной суше и островное кольцо без открытого берега.
    """

    @classmethod
    def setUpClass(cls):
        from tests import qgis_app

        cls.app = qgis_app()

    @staticmethod
    def _write_layer(path, name, geometry_type, wkts, driver="SQLite"):
        from osgeo import ogr, osr

        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        dataset = ogr.GetDriverByName(driver).CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(name, srs, geometry_type)
        for wkt in wkts:
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
            layer.CreateFeature(feature)
        dataset = None

    @staticmethod
    def _config(directory, bbox):
        from qgis_xtopo.core.config import Config

        config = Config(
            qgis_projects_dir=directory,
            project_name="coastline",
            bbox=bbox.as_csv(),
        )
        config.ensure_directories()
        with open(config.crop_path, "w", encoding="utf-8") as handle:
            json.dump(bbox.polygon_geojson(), handle)
        return config

    @staticmethod
    def _water_geometries(path):
        from osgeo import ogr

        dataset = ogr.Open(str(path))
        geometries = []
        for feature in dataset.GetLayer(0):
            geometry = feature.GetGeometryRef()
            if geometry is not None:
                geometries.append(geometry.Clone())
        dataset = None
        return geometries

    @staticmethod
    def _contains(geometries, x, y):
        from osgeo import ogr

        point = ogr.CreateGeometryFromWkt(f"POINT ({x} {y})")
        return any(geometry.Contains(point) for geometry in geometries)

    def test_adjacent_water_is_dissolved(self):
        """Соприкасающиеся водоёмы теряют общую границу, раздельные — нет."""
        from osgeo import ogr
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import dissolve_water

        bbox = BBox(0, 0, 5, 5)
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, bbox)
            water = config.vector_dir / "water_dissolved.sqlite"
            self._write_layer(
                water, "water_dissolved", ogr.wkbPolygon, [
                    "POLYGON ((0 0,2 0,2 2,0 2,0 0))",
                    "POLYGON ((1 1,3 1,3 3,1 3,1 1))",
                    "POLYGON ((4 4,4.5 4,4.5 4.5,4 4.5,4 4))",
                ],
            )
            self.assertTrue(dissolve_water(config, cancel=threading.Event()))
            geometries = self._water_geometries(water)
            self.assertEqual(len(geometries), 2)
            self.assertTrue(self._contains(geometries, 1.5, 1.5))
            self.assertTrue(self._contains(geometries, 4.25, 4.25))
            self.assertAlmostEqual(
                sum(geometry.Area() for geometry in geometries), 7.25, places=3,
            )

    def test_open_coastline_inside_crop_is_extended(self):
        """Берег, оборванный внутри охвата, делит его на море и сушу."""
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import prepare_coastline

        bbox = BBox(0, 0, 4, 4)
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, bbox)
            self._write_layer(
                config.vector_dir / "coastline.sqlite", "coastline",
                ogr.wkbLineString, [
                    # Направление на север: вода справа, то есть восточнее.
                    # На концах — дрожание вдоль искусственной границы.
                    "LINESTRING (2.0 1.0, 2.005 1.0, 2.0 1.02, 2.0 1.5, "
                    "2.0 2.5, 2.0 2.98, 2.0 3.0, 2.005 3.0)",
                ],
            )
            self.assertTrue(prepare_coastline(config, bbox))
            water = self._water_geometries(
                config.vector_dir / "water_dissolved.sqlite"
            )
            self.assertTrue(self._contains(water, 3, 2))
            self.assertFalse(self._contains(water, 1, 2))

    def test_tail_noise_does_not_cut_off_sea(self):
        """Продление по последнему сегменту уводило берег в море."""
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import prepare_coastline

        bbox = BBox(0, 0, 4, 4)
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, bbox)
            self._write_layer(
                config.vector_dir / "coastline.sqlite", "coastline",
                ogr.wkbLineString, [
                    # Последние две вершины уходят на северо-восток, хотя
                    # берег идёт на север.  Продление по ним отрезало бы
                    # северо-западный угол моря.
                    "LINESTRING (2.0 0.0, 2.0 1.0, 2.0 2.0, 2.0 2.4, "
                    "2.0 2.495, 2.005 2.5)",
                ],
            )
            self.assertTrue(prepare_coastline(config, bbox))
            water = self._water_geometries(
                config.vector_dir / "water_dissolved.sqlite"
            )
            self.assertTrue(self._contains(water, 2.5, 3.5))
            self.assertTrue(self._contains(water, 3, 1))
            self.assertFalse(self._contains(water, 1, 2))

    def test_sparse_land_votes_are_rejected(self):
        """Крупная суша с редкими точками не становится океаном."""
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import _side_ocean
        from qgis_xtopo.core.pipeline import ProcessingRunner

        bbox = BBox(0, 0, 10, 10)
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, bbox)
            split = Path(directory) / "split.gpkg"
            self._write_layer(
                split, "split", ogr.wkbPolygon, [
                    "POLYGON ((0 0, 5 0, 5 10, 0 10, 0 0))",
                    "POLYGON ((5 0, 10 0, 10 10, 5 10, 5 0))",
                ], driver="GPKG",
            )
            lines = Path(directory) / "lines.gpkg"
            self._write_layer(
                lines, "lines", ogr.wkbLineString, [
                    # Берег: вода справа, восточная часть.
                    "LINESTRING (5 0, 5 10)",
                    # Короткая обратная way на суше: её точки попадают в
                    # западную часть, но их плотность в разы ниже.
                    "LINESTRING (2 4.2, 2 4)",
                ], driver="GPKG",
            )
            runner = ProcessingRunner()
            try:
                ocean = _side_ocean(runner, config, str(split), str(lines), 1)
            finally:
                runner.release()
            self.assertIsNotNone(ocean)
            water = self._water_geometries(ocean)
            self.assertTrue(self._contains(water, 7.5, 5))
            self.assertFalse(self._contains(water, 2.5, 5))

    def test_small_bay_below_global_vote_share_is_water(self):
        """Бухта у края охвата не теряется из-за доли от всех голосов."""
        from osgeo import ogr
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import prepare_coastline

        bbox = BBox(0, 0, 10, 10)
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, bbox)
            self._write_layer(
                config.vector_dir / "coastline.sqlite", "coastline",
                ogr.wkbLineString, [
                    # Длинный берег даёт тысячи голосов; вода справа,
                    # то есть восточнее.
                    "LINESTRING (5 0, 5 10)",
                    # Бухта у западного края: её голосов меньше 1 % от
                    # всех, но плотность в сотни раз выше средней.
                    "LINESTRING (0 3.00, 0.01 2.99, 0 2.98)",
                ],
            )
            self.assertTrue(prepare_coastline(config, bbox))
            water = self._water_geometries(
                config.vector_dir / "water_dissolved.sqlite"
            )
            self.assertTrue(self._contains(water, 7.5, 5))
            self.assertTrue(self._contains(water, 0.002, 2.99))
            self.assertFalse(self._contains(water, 2.5, 5))

    def test_closed_ring_is_cut_out_of_ocean(self):
        """Замкнутое кольцо острова вычитается, а не заливается водой."""
        from qgis_xtopo.core.bbox import BBox
        from qgis_xtopo.core.coastline import prepare_coastline

        bbox = BBox(0, 0, 4, 4)
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, bbox)
            self._write_layer(
                config.vector_dir / "coastline.sqlite", "coastline",
                ogr.wkbLineString, [
                    "LINESTRING (1.5 1.5, 2.5 1.5, 2.5 2.5, 1.5 2.5, "
                    "1.5 1.5)",
                ],
            )
            self.assertTrue(prepare_coastline(config, bbox))
            water = self._water_geometries(
                config.vector_dir / "water_dissolved.sqlite"
            )
            self.assertTrue(self._contains(water, 0.5, 0.5))
            self.assertFalse(self._contains(water, 2, 2))


if __name__ == "__main__":
    unittest.main()
