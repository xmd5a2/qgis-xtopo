import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import (
    admin_relations, area_field, bridge_icons, cemetery_icons, coastline,
    dem_sources, disk_space, field_subset, gdal_log, highway_integrity,
    i18n, icon_angles, label_cache, lifecycle, mud_volcano, oneway, osm_convert,
    osmium_tool, peak_filter, peak_hills, poi_icons, poi_names,
    polygon_overlaps, project,
    render_fields, riverbank_names, road_packing, sources,
    spatialite, station_icons, stream_drying, terrain, underwater,
)
from .bbox import parse_bbox
from .cpu import cpu_workers
from .memory import layer_worker_limit
from .query_recipes import recipe_for


class PipelineError(RuntimeError):
    pass


class _AnyCancel:
    """Событие отмены, срабатывающее по любому из нескольких флагов."""

    def __init__(self, *events):
        self.events = [event for event in events if event is not None]

    def is_set(self):
        return any(event.is_set() for event in self.events)


# Этап, в котором считается сумма времени операций по слоям.
_LAYER_STAGE = "обработка слоёв"

# Этапы, которые идут одновременно с обработкой слоёв: их времена не
# складываются в общее время подготовки.
_PARALLEL_STAGES = ("источник OSM", "рельеф")

# Полуширина полигона вдоль открытой границы, градусы. Сам полигон нужен
# только как площадная геометрия слоя названий: подпись ставится вдоль
# отдельной линии, поэтому полоса должна прилегать к границе, а не висеть
# в стороне на километры.
OPEN_BORDER_BUFFER_DEGREES = 0.0005
# Смещение такой полосы в сторону страны, градусы. Оно равно полуширине:
# полоса начинается у самой границы и целиком лежит на стороне страны.
OPEN_BORDER_SIDE_DEGREES = 0.0005

# QGIS сообщает о невалидной геометрии по-разному: собственные строки
# локализованы, а GEOS добавляет английские TopologyException и
# Self-intersection.  По этим признакам шаг повторяется после fix().
_INVALID_GEOMETRY_MARKERS = (
    "invalid geometr",
    "self-intersection",
    "topologyexception",
    "invalid coordinate",
    "too few points",
)


def _is_invalid_geometry_error(error):
    text = str(error).lower()
    if "invalid geometr" in text:
        return True
    if "некорректн" in text and "геометри" in text:
        return True
    return any(marker in text for marker in _INVALID_GEOMETRY_MARKERS)


class Timings:
    """Хронометраж подготовки: время этапов и самых долгих шагов.

    Данные нужны, чтобы понимать, на что уходит время: выводятся в журнал
    в конце подготовки.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.stages = {}
        self.steps = []
        self.workers = 0

    def add_stage(self, name, seconds):
        with self._lock:
            self.stages[name] = self.stages.get(name, 0.0) + seconds

    def add_step(self, name, operation, seconds):
        with self._lock:
            self.steps.append((seconds, name, operation))

    def set_workers(self, count):
        """Сколько слоёв обрабатывалось одновременно."""
        with self._lock:
            self.workers = max(int(count or 0), 0)

    def top_steps(self, limit=15):
        with self._lock:
            steps = sorted(self.steps, reverse=True)[:limit]
        return steps

    def summary(self):
        with self._lock:
            stages = dict(self.stages)
            steps = list(self.steps)
            workers = self.workers
        lines = []
        if stages:
            parts = ", ".join(
                i18n.trf(
                    "{} — {} с",
                    i18n.tr(name),
                    f"{seconds:.1f}",
                )
                for name, seconds in sorted(stages.items(), key=lambda i: -i[1])
            )
            lines.append(i18n.trf("Хронометраж: по этапам — {}", parts))
            parallel = [name for name in _PARALLEL_STAGES if name in stages]
            if parallel:
                lines.append(
                    i18n.trf(
                        "Хронометраж: {} идут параллельно со слоями, "
                        "поэтому сумма этапов больше общего времени",
                        ", ".join(i18n.tr(name) for name in parallel),
                    )
                )
        if steps:
            lines.append(self._layers_line(steps, workers, stages))
        return lines

    def _layers_line(self, steps, workers, stages):
        """Сумма времени операций по слоям и её отношение к этапу.

        Слои готовятся параллельно, поэтому сумма времён отдельных
        операций больше времени этапа: это объём работы, а не длительность
        сборки.  Без пояснения число выглядит противоречивым.
        """
        total = sum(item[0] for item in steps)
        stage = stages.get(_LAYER_STAGE)
        if stage is None:
            return i18n.trf(
                "Хронометраж: слои — сумма операций {} с",
                f"{total:.1f}",
            )
        if workers > 1:
            return i18n.trf(
                "Хронометраж: слои — сумма операций {} с при {} потоках, "
                "этап «{}» занял {} с",
                f"{total:.1f}",
                f"{workers}",
                i18n.tr(_LAYER_STAGE),
                f"{stage:.1f}",
            )
        return i18n.trf(
            "Хронометраж: слои — сумма операций {} с, этап «{}» занял {} с",
            f"{total:.1f}",
            i18n.tr(_LAYER_STAGE),
            f"{stage:.1f}",
        )


_TERRAIN_STEPS = (
    ("Preparing terrain", 0.05),
    ("Загрузка рельефа", 0.15),
    ("Merging ", 0.35),
    ("Generating slope", 0.65),
    ("Writing slope", 0.72),
    ("Generating hillshade", 0.85),
    ("Generating contour lines", 0.95),
)

# Формат промежуточных данных при обработке слоёв. GeoPackage с
# пространственным индексом заметно быстрее geojson: JSON не разбирается
# заново на каждом шаге, а наложения ищутся по индексу.
INTERMEDIATE_EXTENSION = os.environ.get(
    "QGIS_XTOPO_INTERMEDIATE", "gpkg"
).lower()

# Разность со слоем-наложением считается только для пересекающихся
# объектов: native:difference тратит время на каждый объект слоя, даже
# если он далеко от overlay.  Деление окупается на больших слоях; для
# мелких дешевле вызвать алгоритм целиком.
DIFFERENCE_SPLIT_MIN_FEATURES = 1000
# Overlay целиком держится в памяти для пространственного индекса.
# Больше этого предела индексация дороже самой разности.
DIFFERENCE_SPLIT_MAX_OVERLAY = 20000


def _prepared_geometry(geometry):
    """Подготовленная GEOS-геометрия для повторных проверок пересечений.

    ``QgsGeometry.intersects`` строит индекс рёбер сложного полигона
    заново на каждый вызов: десяток тысяч проверок ручья у воды занимает
    секунды.  OGR с ``CreatePreparedGeometry`` делает ту же работу за
    доли секунды.  Если GDAL собран без GEOS, вернётся ``None``, и
    вызывающий проверит пересечение обычным путём.
    """
    create = getattr(geometry, "CreatePreparedGeometry", None)
    if create is None:
        return None
    try:
        return create()
    except Exception:  # noqa: BLE001 - проверка пойдёт обычным путём
        return None


def progress_stages(config):
    """Stage weights for the preparation progress bar."""
    stages = [("Проверка параметров", 1), ("Создание проекта QGIS", 4)]
    if config.array_queries:
        stages.append(("Подготовка источника OSM", 30))
    stages.append(("Обработка слоёв", 45))
    if riverbank_names.enabled(config):
        stages.append(("Имена речных полигонов", 1))
    if poi_names.enabled(config):
        stages.append(("Очистка названий POI", 1))
    # Порядок стадий совпадает с ходом run_project: сначала догоняется
    # рельеф, потом береговая линия, пики и очистка.
    if config.generate_terrain:
        stages.append(("Обработка рельефа", 14))
    if "coastline" in config.array_queries:
        stages.append(("Обработка береговой линии", 4))
    if underwater.enabled(config):
        stages.append(("Удаление подводных объектов", 1))
    if "peak" in config.array_queries:
        stages.append(("Проверка пиков", 3))
    if config.resolve_polygon_overlaps:
        stages.append(("Пересечения полигонов", 3))
    stages.append(("Размещение значков POI", 2))
    stages.append(("Углы поворота значков", 1))
    stages.append(("Упаковка площадей, зданий и линий", 15))
    stages.append(("Удаление пустых слоёв", 2))
    return stages


def _report_terrain_stage(thread, report):
    """Объявляет стадию рельефа до ожидания потока.

    Рельеф качается параллельно слоям, и к моменту их окончания загрузка
    может быть ещё далека от завершения. Без этой строки в журнале остаётся
    последнее сообщение про слои, и непонятно, что работа ещё идёт.
    """
    report("Обработка рельефа")
    if thread.is_alive():
        report("Рельеф: продолжается загрузка тайлов и сборка DEM")


def _source_timings(elapsed, download):
    """Делит время подготовки источника на скачивание и остальную работу.

    Скачивание карт и ответов Overpass учитывается отдельно, чтобы в
    хронометраже было видно, сколько времени ушло на сеть.
    """
    elapsed = max(float(elapsed or 0.0), 0.0)
    download = min(max(float(download or 0.0), 0.0), elapsed)
    return download, elapsed - download


class _ProgressTracker:
    """Maps pipeline log messages to a monotone 0..100 progress value.

    The scale is split into weighted stages, so it moves steadily through the
    whole preparation instead of sitting in indefinite mode.  Sub-stage
    feedback comes from layer and PBF messages that the pipeline already emits.
    """

    _layer = re.compile(r"^\[(\d+)/(\d+)\]")
    _file = re.compile(r"(\d+)/(\d+)")

    def __init__(self, stages, percent=None, queries=0, status=None):
        self.percent = percent
        self.status = status
        self.queries = queries
        self.queries_done = 0
        self.source_download = False
        self.name = ""
        self.value = 0
        self.last = -1
        self._lock = threading.Lock()
        total = float(sum(weight for _, weight in stages)) or 1.0
        self.bounds = {}
        cursor = 0.0
        for name, weight in stages:
            span = weight / total * 100.0
            self.bounds[name] = (cursor, cursor + span)
            cursor += span

    def wrap(self, notify):
        def report(message):
            self.observe(message)
            notify(message)
        return report

    def observe(self, message):
        if message in self.bounds:
            with self._lock:
                self.name = message
                self._emit(self.bounds[message][0])
            return
        if self.name == "Обработка слоёв":
            match = self._layer.match(message)
            if match:
                self.fraction((int(match.group(1)) - 1) / max(1, int(match.group(2))))
        elif self.name == "Подготовка источника OSM":
            match = re.search(r"\((\d+)%\)", message)
            if match:
                value = min(1.0, int(match.group(1)) / 100.0)
                if self.source_download:
                    value = 0.7 + 0.3 * value
                self.fraction(value)
            elif message.endswith(": downloaded") or message.endswith(": cached"):
                self.queries_done += 1
                if self.queries:
                    self.fraction(self.queries_done / self.queries)
            elif message.startswith("Opening "):
                match = self._file.search(message)
                if match:
                    self.fraction(
                        (int(match.group(1)) - 1) / max(1, int(match.group(2)))
                    )
            elif message.startswith("PBF: file "):
                match = self._file.search(message)
                if match:
                    self.fraction(
                        int(match.group(1)) / max(1, int(match.group(2)))
                    )
        elif self.name == "Обработка рельефа":
            for prefix, value in _TERRAIN_STEPS:
                if message.startswith(prefix):
                    self.fraction(value)
                    break

    def fraction(self, fraction):
        if not self.name:
            return
        with self._lock:
            low, high = self.bounds[self.name]
            value = low + (high - low) * max(0.0, min(1.0, fraction))
            self._emit(value)

    def download_percent(self, value, message=None):
        """Map Geofabrik download progress to the source stage."""
        if message and self.status:
            # Строка состояния показывает ход загрузки вместе со скоростью.
            self.status(message)
        if value is None or value < 0:
            return
        self.source_download = True
        self.fraction(0.7 * min(100, value) / 100.0)

    def finish(self):
        with self._lock:
            self.name = ""
            self.value = 100
            self.last = 100
            if self.percent:
                self.percent(100)

    def _emit(self, value):
        value = max(self.value, min(99, int(value)))
        if value == self.last:
            return
        self.last = value
        self.value = value
        if self.percent:
            self.percent(value)


def _qgis():
    from qgis.core import QgsApplication, QgsProcessingFeedback

    return QgsApplication, QgsProcessingFeedback


class Feedback:
    def __init__(self, progress=None, cancel=None, fraction=None):
        _, base = _qgis()

        class _Feedback(base):
            def __init__(self):
                super().__init__()
                self.errors = []

            def isCanceled(self):
                return cancel is not None and cancel.is_set()

            def setProgressText(self, text):
                if progress:
                    progress(text)

            def reportError(self, error, fatalError=False):
                self.errors.append(error)
                if progress:
                    progress(f"ERROR: {error}")

            def pushInfo(self, info):
                if progress:
                    progress(info)

            def pushWarning(self, warning):
                if progress:
                    progress(f"WARNING: {warning}")

        self.instance = _Feedback()
        if fraction:
            self.instance.progressChanged.connect(
                lambda value: fraction(max(0.0, min(1.0, value / 100.0)))
            )

    def __getattr__(self, item):
        return getattr(self.instance, item)


def _load_processing():
    """Импортирует QGIS Processing, не полагаясь на текущий каталог.

    QGIS при запуске из корня репозитория создаёт пустой каталог
    ``processing/`` (models, outputs, scripts). Python принимает его за
    namespace-пакет: ``import processing`` проходит, а
    ``processing.core`` — нет. Поэтому путь QGIS ставится в начало
    sys.path, а уже импортированный пустой пакет убирается из
    sys.modules.
    """
    import sys

    from qgis.core import QgsApplication

    prefix = QgsApplication.prefixPath()
    paths = ["/usr/share/qgis/python/plugins"]
    if prefix:
        paths.insert(0, os.path.join(prefix, "python", "plugins"))
    for path in reversed(paths):
        if path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)
    try:
        import processing
        from processing.core.Processing import Processing
        return processing, Processing
    except ImportError:
        for name in list(sys.modules):
            if name == "processing" or name.startswith("processing."):
                del sys.modules[name]
        import processing
        from processing.core.Processing import Processing
        return processing, Processing


def _warm_up_style():
    """Открывает базу стилей в главном потоке.

    ``QgsStyle.defaultStyle()`` создаётся лениво и без блокировки: если
    это случится сразу в нескольких рабочих потоках, база стилей
    откроется дважды.  Прогрев в главном потоке снимает гонку.
    """
    try:
        from qgis.core import QgsStyle

        QgsStyle.defaultStyle(True)
    except Exception:  # noqa: BLE001 - стиль не обязателен
        pass


def _source_size(source, name):
    """Размер исходных данных слоя — грубая оценка трудоёмкости.

    По размеру выгрузки видно, какой слой дольше всего считать:
    тяжёлые слои стоит запускать первыми, иначе они затягивают конец
    подготовки.
    """
    dataset = getattr(source, "dataset", None)
    files = getattr(dataset, "feature_files", None)
    if not files:
        return 0
    path = files.get(name)
    if path is None:
        return 0
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


class ProcessingRunner:
    def __init__(self, progress=None, cancel=None, fraction=None):
        processing, Processing = _load_processing()
        Processing.initialize()
        self.processing = processing
        self.progress = progress
        self.cancel = cancel
        self.fraction = fraction
        self.feedback = Feedback(
            progress=progress, cancel=cancel,
            fraction=lambda value: self.fraction and self.fraction(value),
        ).instance
        self.context = None
        self.context_project = None
        _warm_up_style()

    def clone(self):
        other = object.__new__(ProcessingRunner)
        other.processing = self.processing
        other.progress = self.progress
        other.cancel = self.cancel
        other.fraction = self.fraction
        other.feedback = Feedback(
            progress=self.progress, cancel=self.cancel,
            fraction=lambda value: other.fraction and other.fraction(value),
        ).instance
        other.context = None
        other.context_project = None
        return other

    def release(self):
        """Освобождает проект потока до его завершения.

        ``QgsProject`` — QObject.  Если Python отпускает его в другом
        потоке, PyQt откладывает удаление до завершения потока-владельца,
        а там ``thread_local`` регулярное выражение в
        ``QgsProject::writeEntry`` уже разрушено — QGIS падает.  Поэтому
        проект, созданный в рабочем потоке, надо отпускать в нём же.
        """
        self.context = None
        self.context_project = None

    def _processing_context(self):
        """Свой контекст и проект на поток.

        ``processing.run`` без контекста берёт общий ``QgsProject.instance()``
        и строит на нём контекст выражений.  Несколько слоёв в разных
        потоках одновременно обращаются к одному проекту — QGIS падает с
        segfault.  Свой проект и контекст на каждый поток убирают гонку.
        """
        if self.context is not None:
            return self.context
        from qgis.core import (
            QgsExpressionContext, QgsExpressionContextUtils,
            QgsFeatureRequest, QgsProcessingContext, QgsProcessingUtils,
            QgsProject, QgsSettings,
        )

        project = QgsProject()
        context = QgsProcessingContext()
        context.setProject(project)
        context.setFeedback(self.feedback)
        expression = QgsExpressionContext()
        expression.appendScope(QgsExpressionContextUtils.globalScope())
        expression.appendScope(QgsExpressionContextUtils.projectScope(project))
        context.setExpressionContext(expression)
        try:
            from processing.core.ProcessingConfig import ProcessingConfig

            invalid = ProcessingConfig.getSetting(
                ProcessingConfig.FILTER_INVALID_GEOMETRIES
            )
            if invalid is not None:
                context.setInvalidGeometryCheck(
                    QgsFeatureRequest.InvalidGeometryCheck(int(invalid))
                )
            settings = QgsSettings()
            context.setDefaultEncoding(
                QgsProcessingUtils.resolveDefaultEncoding(
                    settings.value("/Processing/encoding")
                )
            )
        except Exception:  # noqa: BLE001 - настройки не обязательны
            pass
        self.context_project = project
        self.context = context
        return context

    def has_algorithm(self, algorithm):
        QgsApplication, _ = _qgis()
        return QgsApplication.processingRegistry().algorithmById(algorithm) is not None

    def run(self, algorithm, parameters):
        if not self.has_algorithm(algorithm):
            raise PipelineError(f"QGIS algorithm is not available: {algorithm}")
        try:
            return self.processing.run(
                algorithm, _stringify(parameters), feedback=self.feedback,
                context=self._processing_context(),
            )
        except Exception as exc:
            if self.feedback.isCanceled():
                # Отмена — это не сбой алгоритма: её нельзя выдавать за
                # ошибку слоя, иначе сборка выглядит успешной.
                raise InterruptedError("Preparation cancelled") from exc
            raise PipelineError(f"{algorithm} failed: {exc}") from exc


def _stringify(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {key: _stringify(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stringify(item) for item in value]
    return value


def _layer_has_features(path):
    try:
        from osgeo import ogr
    except ImportError:
        return True
    try:
        dataset = ogr.Open(str(path))
    except Exception:
        dataset = None
    if dataset is None:
        if str(path).lower().endswith((".geojson", ".json")):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    return bool(json.load(handle).get("features"))
            except Exception:
                return True
        return True
    try:
        layer = dataset.GetLayer(0)
        return layer is not None and layer.GetNextFeature() is not None
    except Exception:
        return True


ADMIN_LINE_SOURCES = {
    "2": ("admin_level_2_lines", "admin_level_2_dissolved"),
    "4": ("admin_level_4_lines", "admin_level_4_proc"),
}


def _admin_line_source_has_features(directory, level):
    """Есть ли линии, из которых fallback строит названия уровня."""
    for name in ADMIN_LINE_SOURCES.get(level, ()):
        path = Path(directory) / f"{name}.sqlite"
        if path.exists() and _layer_has_features(path):
            return True
    return False


def _admin_relation_layer_ids(path):
    """Число объектов слоя названий и id представленных отношений."""
    try:
        from osgeo import ogr
    except ImportError:
        return 0, set()
    try:
        dataset = ogr.Open(str(path))
    except Exception:
        dataset = None
    if dataset is None:
        return 0, set()
    count = 0
    ids = set()
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return 0, ids
        index = layer.GetLayerDefn().GetFieldIndex("@id")
        for feature in layer:
            count += 1
            if index < 0:
                continue
            value = str(feature.GetField(index) or "")
            kind, _, identifier = value.partition("/")
            if kind == "relation" and identifier.isdigit():
                ids.add(int(identifier))
    finally:
        dataset = None
    return count, ids


def _layer_geometry_families(path):
    """Какие семейства геометрий есть в слое: (полигоны, линии).

    ``native:polygonstolines`` рассчитан на полигоны; линии он
    превращает в пустые геометрии.  Слой из одних линий шаг нужно
    пропустить, а смешанный — обработать отдельно, иначе следующие
    операции теряют линейные объекты.
    """
    try:
        from osgeo import ogr
    except ImportError:
        return True, False
    try:
        dataset = ogr.Open(str(path))
    except Exception:
        dataset = None
    if dataset is None:
        return True, False
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return True, False
        flatten = getattr(ogr, "wkbFlatten", None) or ogr.GT_Flatten
        polygon_types = (ogr.wkbPolygon, ogr.wkbMultiPolygon)
        line_types = (ogr.wkbLineString, ogr.wkbMultiLineString)
        polygons = lines = False
        # Заголовок слоя бывает неточным: после fixgeometries слой с
        # одной площадью и линиями объявляется линейным.  Поэтому
        # смотрим сами объекты, а не только GetGeomType().
        for feature in layer:
            has_polygons, has_lines = _geometry_family_flags(
                feature.GetGeometryRef(), flatten,
                polygon_types, line_types,
            )
            polygons = polygons or has_polygons
            lines = lines or has_lines
            if polygons and lines:
                break
        return polygons, lines
    except Exception:
        return True, False
    finally:
        dataset = None


def _geometry_family_flags(geometry, flatten, polygon_types, line_types):
    """Полигоны и линии внутри геометрии, включая коллекции."""
    if geometry is None or geometry.IsEmpty():
        return False, False
    kind = flatten(geometry.GetGeometryType())
    if kind in polygon_types:
        return True, False
    if kind in line_types:
        return False, True
    polygons = lines = False
    for index in range(geometry.GetGeometryCount()):
        has_polygons, has_lines = _geometry_family_flags(
            geometry.GetGeometryRef(index), flatten,
            polygon_types, line_types,
        )
        polygons = polygons or has_polygons
        lines = lines or has_lines
        if polygons and lines:
            break
    return polygons, lines


def _geometry_kinds(geometry, flatten):
    """Семейства геометрии внутри объекта: точки, линии, площади."""
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return set()
    kind = flatten(geometry.GetGeometryType())
    if kind in (ogr.wkbPoint, ogr.wkbMultiPoint):
        return {"point"}
    if kind in (
        ogr.wkbLineString, ogr.wkbMultiLineString,
        ogr.wkbCircularString, ogr.wkbCompoundCurve,
    ):
        return {"line"}
    if kind in (
        ogr.wkbPolygon, ogr.wkbMultiPolygon, ogr.wkbCurvePolygon,
    ):
        return {"polygon"}
    kinds = set()
    for index in range(geometry.GetGeometryCount()):
        kinds |= _geometry_kinds(geometry.GetGeometryRef(index), flatten)
    return kinds


def _layer_has_mixed_geometry(path):
    """Есть ли в слое объекты разных семейств (точки, линии, площади).

    QGIS создаёт промежуточный GeoPackage с типом по первому объекту и
    предупреждает о каждом объекте другого семейства. Для смешанного
    слоя промежуточный файл пишется в GeoJSON: объявленного типа слоя
    у него нет, и предупреждение не возникает.
    """
    from osgeo import ogr

    try:
        dataset = ogr.Open(str(path))
    except Exception:
        dataset = None
    if dataset is None:
        return False
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return False
        flatten = getattr(ogr, "wkbFlatten", None) or ogr.GT_Flatten
        kinds = set()
        for feature in layer:
            kinds |= _geometry_kinds(feature.GetGeometryRef(), flatten)
            if len(kinds) > 1:
                return True
        return False
    except Exception:
        return False
    finally:
        dataset = None


def _recipe_outputs(name):
    """Файлы, которые производит рецепт слоя.

    Это имена файлов, а не имена слоёв внутри них: ``save`` с
    ``layer_name`` меняет имя слоя в файле, но файл называется по
    имени слоя и суффиксу.  Зависимости ищутся по именам файлов.
    """
    outputs = {name}
    for operation, parameters in recipe_for(name).steps:
        if operation == "save":
            suffix = parameters.get("suffix") or ""
            outputs.add(f"{name}{suffix}")
        elif operation == "split_layer":
            outputs.update({name, f"{name}_layer_1", f"{name}_layer_-1"})
    return outputs


def _recipe_dependencies(name, producers):
    dependencies = set()
    for operation, parameters in recipe_for(name).steps:
        if operation in ("load", "difference", "intersection"):
            references = [parameters.get("name") or parameters.get("overlay")]
        elif operation == "merge":
            references = parameters.get("layers") or []
        else:
            references = []
        for reference in references:
            producer = producers.get(reference) if reference else None
            if producer and producer != name:
                dependencies.add(producer)
    return dependencies


def _label_name(feature):
    """Название объекта для поиска дубликатов подписи."""
    for field in ("name", "name:ru", "name:en"):
        index = feature.GetFieldIndex(field)
        if index >= 0:
            value = feature.GetField(index)
            if value:
                return value
    return None


def _name_field_indexes(definition):
    """Индексы полей, где может лежать название объекта.

    Название берётся из ``name`` или ``name:<язык>`` — какое именно поле
    показывать, решает язык карты.
    """
    indexes = []
    for index in range(definition.GetFieldCount()):
        name = definition.GetFieldDefn(index).GetName()
        if name == "name" or name.startswith("name:"):
            indexes.append(index)
    return indexes


def _has_name(feature, indexes):
    """Есть ли у объекта название: без него подпись не показывают."""
    for index in indexes:
        try:
            if feature.GetField(index):
                return True
        except Exception:  # noqa: BLE001 - битое поле не считаем названием
            continue
    return False


def _same_outline(first, second, tolerance=1e-5, area_share=0.95):
    """Похожи ли контуры: дубликаты OSM расходятся на доли метра."""
    first_envelope, first_area = first
    second_envelope, second_area = second
    if any(abs(a - b) > tolerance
           for a, b in zip(first_envelope, second_envelope)):
        return False
    return (min(first_area, second_area)
            / max(first_area, second_area, 1e-12) >= area_share)


class _GpkgWriter:
    """Потоковая запись в GeoPackage одной транзакцией."""

    def __init__(self, path, layer_name, definition, spatial_ref=None,
                 geometry_type=None, cancel=None, extra_fields=()):
        from osgeo import ogr

        self.path = Path(path)
        self.count = 0
        self.cancel = cancel
        self.driver = ogr.GetDriverByName("GPKG")
        try:
            self.dataset = self.driver.CreateDataSource(str(self.path))
        except Exception as exc:  # noqa: BLE001 - сообщаем как сбой записи
            raise PipelineError(f"Cannot create {self.path}: {exc}") from exc
        if self.dataset is None:
            raise PipelineError(f"Cannot create {self.path}")
        try:
            self.layer = self.dataset.CreateLayer(
                layer_name, spatial_ref,
                ogr.wkbUnknown if geometry_type is None else geometry_type,
            )
        except Exception as exc:  # noqa: BLE001 - сообщаем как сбой записи
            raise PipelineError(
                f"Cannot create layer {layer_name} in {self.path}: {exc}"
            ) from exc
        if self.layer is None:
            raise PipelineError(f"Cannot create layer {layer_name} in {self.path}")
        for index in range(definition.GetFieldCount()):
            field = definition.GetFieldDefn(index)
            self.layer.CreateField(ogr.FieldDefn(field.GetName(), field.GetType()))
        # Имена, которые SQLite записывает на диск: дефис и решётка
        # заменяются на подчёркивание, регистр понижается.
        self.field_names = {
            osm_convert.sqlite_field_name(
                self.layer.GetLayerDefn().GetFieldDefn(index).GetName()
            ): self.layer.GetLayerDefn().GetFieldDefn(index).GetName()
            for index in range(self.layer.GetLayerDefn().GetFieldCount())
        }
        for name in extra_fields:
            key = osm_convert.sqlite_field_name(name)
            if key not in self.field_names:
                self.layer.CreateField(ogr.FieldDefn(key, ogr.OFTString))
                self.field_names[key] = key
        # Транзакция начинается с первым объектом: пустой GPKG-слой
        # закрывается без неё. Иначе GPKG фиксирует каждый объект отдельной
        # транзакцией.
        self.started = False

    def add(self, feature, geometry=None, values=None):
        from osgeo import ogr

        if self.cancel is not None and self.count % 64 == 0 and self.cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        definition = self.layer.GetLayerDefn()
        if geometry is None:
            geometry = feature.GetGeometryRef()
        output = ogr.Feature(definition)
        # Копирование полей в C++ в разы дешевле цикла по сотням
        # колонок: на смешанных слоях этот цикл держал GIL.
        output.SetFrom(feature)
        for name, value in (values or {}).items():
            field = self.field_names.get(
                osm_convert.sqlite_field_name(name), name
            )
            if value and definition.GetFieldIndex(field) >= 0:
                output.SetField(field, value)
        if geometry is not None:
            output.SetGeometry(geometry)
        if not self.started:
            self.layer.StartTransaction()
            self.started = True
        self.layer.CreateFeature(output)
        self.count += 1

    def close(self, commit=True):
        """Закрывает слой, фиксируя записанные объекты.

        ``commit=False`` означает, что результат не нужен: вызывающий код
        удалит файл. Откат здесь не годится — GPKG удаляет вместе с ним
        таблицу слоя, и GDAL затем ругается на пропавшую таблицу.
        """
        if self.layer is None:
            return
        if self.started:
            # Откат транзакции в GPKG удаляет и саму таблицу слоя: драйвер
            # выравнивает её с началом транзакции. После этого rtree-триггеры
            # ссылаются на несуществующую таблицу и GDAL ругается при
            # уничтожении DataSource. Временный файл всё равно удаляет
            # вызывающий код, поэтому прерванную запись фиксируем и закрываем.
            self.layer.CommitTransaction()
        self.layer = None
        self.dataset = None


class Pipeline:
    def __init__(self, config, bbox, runner, progress=None, cancel=None,
                 fraction=None, timings=None, empty_outputs=None,
                 packed_layers=None, pack_lock=None, pack_state=None):
        self.config = config
        self.bbox = bbox
        self.runner = runner
        self.progress = progress or (lambda message: None)
        self.cancel = cancel
        self.fraction = fraction or (lambda value: None)
        self.warnings = []
        self.counter = 0
        self._admin_land_loaded = False
        self._admin_land_cache = None
        # Территории стран из полных отношений OSM: по ним определяется
        # сторона общей границы.
        self._admin_areas = {}
        self._admin_area_failures = set()
        self.timings = timings or Timings()
        # Выходы слоёв, у которых не оказалось исходных объектов.  Общий
        # набор для последовательной и параллельной обработки: если
        # зависимость пуста, предупреждать о её отсутствии не нужно.
        self.empty_outputs = (
            empty_outputs if empty_outputs is not None else set()
        )
        # Слои, упакованные сразу после слоя: их не надо упаковывать
        # повторно на общем этапе.  Набор общий для потоков.
        self.packed_layers = (
            packed_layers if packed_layers is not None else set()
        )
        self.pack_lock = pack_lock or threading.Lock()
        # Ранняя упаковка идёт в своём потоке: её результат нужен только
        # на общем этапе упаковки, а не потоку слоя.
        self.pack_state = (
            pack_state if pack_state is not None
            else {"thread": None, "errors": [], "seconds": [0.0]}
        )

    def run(self, source, query_names):
        if not query_names:
            return self.warnings
        workers = self._worker_count(len(query_names))
        # Число потоков нужно хронометражу: сумма времени операций по
        # слоям объясняется параллельной обработкой.
        self.timings.set_workers(workers)
        if workers <= 1 or len(query_names) == 1:
            self._run_serial(source, query_names)
        else:
            self._run_parallel(source, query_names, workers)
        return self.warnings

    def run_admin(self, source, query_names):
        """Дополняет подписи admin_level после сборки слоёв.

        Скачивание полных отношений стран идёт через сеть и не зависит
        от пересечений полигонов, поэтому этап запускается отдельным
        потоком и перекрывается следующим этапом подготовки.
        """
        if {"admin_level_2", "admin_level_4"} & set(query_names):
            names = self._cached_admin_relation_names(source)
            if not names and self._admin_fallback_needed():
                names = self._admin_relation_names(source)
            # Слой названий может быть непустым, но без регионов, которые
            # драйвер GDAL выбросил вместе с неполной геометрией.
            missing = self._admin_missing_relations(names)
            if missing:
                self._admin_border_members(source, names, missing=missing)
                self._admin_name_fallback(
                    source, names=names, missing=missing
                )
        return self.warnings

    def _cached_admin_relation_names(self, source):
        """Названия отношений, уже разобранные при чтении PBF."""
        cached = getattr(
            getattr(source, "dataset", None), "admin_relations", None
        )
        if not cached:
            return {}
        return _admin_entries_from_relations(cached)

    def _admin_missing_relations(self, names):
        """Уровни, для которых в слое названий нет части отношений.

        Значение ``None`` — слой пуст, названия собираются из линий
        целиком.  Множество id — в слое есть другие регионы, не хватает
        только этих: их полосы и добавляются, остальные объекты остаются
        как были.
        """
        missing = {}
        for level in ("2", "4"):
            target = self.config.vector_dir / (
                f"admin_level_{level}_relation.sqlite"
            )
            count, existing = _admin_relation_layer_ids(target)
            lines_path = self.config.vector_dir / (
                f"admin_level_{level}_lines.sqlite"
            )
            line_ways = _line_way_ids(lines_path)
            if count == 0:
                # Пустой слой собирается из линий целиком, но только
                # если линии в вырезе действительно есть.  Иначе
                # fallback тянул бы границы всей выгрузки ради полос,
                # которым неоткуда взяться.  Без `_lines` берутся
                # `_dissolved`/`_proc`, как и в самом fallback.
                entry = (names or {}).get(level) or {}
                # У национальных наборов участки границы часто не имеют
                # собственного `admin_level`: они входят в отношение как
                # way-члены.  Тогда `_lines` пуст, но члены отношений в
                # PBF есть — их нужно дописать, иначе уровень пропадёт.
                has_members = bool(
                    entry.get("relations") and entry.get("ways")
                )
                if (
                    line_ways
                    or _admin_line_source_has_features(
                        self.config.vector_dir, level
                    )
                    or has_members
                ):
                    missing[level] = None
                continue
            entry = (names or {}).get(level) or {}
            source_ids = set(entry.get("relations", {}))
            present = _admin_relation_ids_for_ways(entry, line_ways)
            if present:
                # Отношения за пределами выреза не должны считаться
                # недостающими: их члены всё равно не попадут в слой.
                source_ids &= present
            absent = source_ids - existing
            if absent:
                missing[level] = absent
        return missing

    def _admin_fallback_needed(self):
        """Есть ли уровень, для которого нужно собирать названия из линий."""
        for level in ("2", "4"):
            target = self.config.vector_dir / (
                f"admin_level_{level}_relation.sqlite"
            )
            if target.exists() and _layer_has_features(target):
                continue
            if _admin_line_source_has_features(
                self.config.vector_dir, level
            ):
                return True
        return False

    def _admin_name_fallback(self, source=None, names=None, missing=None):
        """Собирает слой названий из линий границы.

        В вырезе PBF может не быть отношения страны: его члены
        разбросаны по миру, и в вырез попадают только пограничные линии.
        Тогда ``admin_level_*_relation`` пуст, шаблон удаляет слой
        названий, и подписи стран не рисуются. Замкнутые линии границы
        дают те же площадные контуры, по которым ставится подпись.

        Открытую границу нельзя замкнуть в кольцо. Если теги отношения
        сохранились в исходном PBF, название берётся оттуда, а линия
        превращается в тонкую полосу с признаком ``open_border``. У общей
        границы две страны, поэтому по ``left:country``/``right:country``
        (или ``left:province``/``right:province``) строятся две полосы,
        прилегающие к границе со стороны каждой страны. Рядом с полосой
        сохраняется ориентированная линия ``label_line``: она направлена
        так, чтобы страна была слева, и шаблон ставит подпись вдоль неё с
        нужной стороны.

        ``missing`` (см. ``_admin_missing_relations``) позволяет дополнить
        непустой слой названий только отсутствующими регионами: готовые
        объекты копируются без изменений, полосы для них не дублируются.
        """
        pending = []
        for level, source_names in (
            ("admin_level_2", ("admin_level_2_lines",
                               "admin_level_2_dissolved")),
            ("admin_level_4", ("admin_level_4_lines",
                               "admin_level_4_proc")),
        ):
            level_number = level.rsplit("_", 1)[-1]
            target = self.config.vector_dir / f"{level}_relation.sqlite"
            if missing is not None:
                if level_number not in missing:
                    continue
                empty = missing.get(level_number) is None
            else:
                if target.exists() and _layer_has_features(target):
                    continue
                empty = True
            source_path = None
            for source_name in source_names:
                candidate = self.config.vector_dir / f"{source_name}.sqlite"
                if candidate.exists() and _layer_has_features(candidate):
                    source_path = candidate
                    break
            if source_path is None:
                continue
            pending.append((
                level, target, source_path, level_number, empty,
            ))
        if not pending:
            return
        if names is None:
            names = self._admin_relation_names(source)
        prepared = []
        for level, target, source_path, level_number, empty in pending:
            existing = None
            if not empty:
                source_ids = set(
                    ((names or {}).get(level_number) or {}).get(
                        "relations", {}
                    )
                )
                absent = (missing or {}).get(level_number) or set()
                existing = source_ids - absent
            prepared.append(
                (level, target, source_path, level_number, existing)
            )
        # Полные отношения стран качаются с API OSM и весят десятки
        # мегабайт.  Их список известен до сборки полос, поэтому загрузка
        # и разбор идут параллельно: последовательно они занимали до
        # минуты и больше на архипелагах с десятком стран.
        needed = set()
        for _level, _target, source_path, level_number, existing in prepared:
            needed.update(self._needed_relation_ids(
                source_path, names, level_number, existing,
            ))
        self._prefetch_relation_areas(needed)
        for level, target, source_path, level_number, existing in prepared:
            created = self._name_polygons_from_lines(
                source_path, target, f"{level}_relation",
                names=names, level=level_number,
                existing_relations=existing,
            )
            if created:
                self.progress(
                    f"{level}: подписи собраны из линий границы, "
                    f"объектов {created}"
                )

    def _admin_relation_names(self, source):
        """Названия отношений admin_level из исходных PBF.

        Драйвер GDAL выбрасывает отношение целиком, если в вырез попала
        только часть его членов, поэтому теги читает osmium. Без osmium
        остаются только имена самих линий и замкнутые кольца.
        """
        cached = self._cached_admin_relation_names(source)
        if cached:
            return cached
        paths = list(
            getattr(getattr(source, "dataset", None), "source_paths", ())
            or ()
        )
        if not paths:
            return {}
        executable = osmium_tool.find_osmium(self.config.temp_dir)
        if not executable:
            return {}
        names = {}
        for path in paths:
            try:
                text = osmium_tool.run(
                    executable,
                    [
                        "tags-filter", "-R", "--no-progress", "-f", "opl",
                        path,
                        "r/admin_level=2", "r/admin_level=4",
                    ],
                    cancel=self.cancel,
                )
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - подписи не критичны
                self.warnings.append(
                    f"admin_level: названия из {Path(path).name} "
                    f"не прочитаны: {exc}"
                )
                continue
            _merge_admin_relation_tags(
                names, _parse_admin_relation_tags(text)
            )
        return names

    def _admin_land_geometry(self):
        """Берег и острова проекта для определения стороны морской границы."""
        if self._admin_land_loaded:
            return self._admin_land_cache
        from osgeo import ogr
        from qgis.core import QgsGeometry

        parts = []
        for name in ("coastline", "island"):
            path = self.config.vector_dir / f"{name}.sqlite"
            if not path.exists():
                continue
            dataset = ogr.Open(str(path))
            if dataset is None:
                continue
            layer = dataset.GetLayer(0)
            try:
                for feature in layer:
                    geometry = feature.GetGeometryRef()
                    if geometry is None or geometry.IsEmpty():
                        continue
                    if geometry.GetGeometryName() in (
                        "POLYGON", "MULTIPOLYGON",
                    ):
                        geometry = geometry.Boundary()
                        if geometry is None or geometry.IsEmpty():
                            continue
                    parts.append(
                        QgsGeometry.fromWkt(geometry.ExportToWkt())
                    )
            finally:
                layer = None
                dataset = None
        self._admin_land_loaded = True
        self._admin_land_cache = (
            QgsGeometry.collectGeometry(parts) if parts else None
        )
        return self._admin_land_cache

    def _closed_relation_polygons(self, layer, entry):
        """Замкнутые контуры отношений: ``(id, QgsGeometry)``.

        Ближайший берег может принадлежать чужой стране: морская граница
        Кореи у Цусимы проходит ближе к японскому острову, чем к Корее.
        Замкнутые контуры стран позволяют проверить, чей это берег, и
        выбрать противоположную сторону.
        """
        from qgis.core import QgsGeometry

        layer.ResetReading()
        polygons = []
        for position, feature in enumerate(layer):
            if (
                self.cancel is not None
                and position % 64 == 0
                and self.cancel.is_set()
            ):
                raise InterruptedError("Preparation cancelled")
            multiple = _closed_ring_multipolygon(feature.GetGeometryRef())
            if multiple is None:
                continue
            shape = QgsGeometry.fromWkt(multiple.ExportToWkt())
            for relation_id, _tags in _admin_feature_relations(
                feature, entry
            ):
                if relation_id is not None:
                    polygons.append((relation_id, shape))
        layer.ResetReading()
        return polygons

    def _relation_area(self, relation_id):
        """Территория страны из полного отношения OSM.

        Отношение скачивается целиком: в локальном вырезе лежит только
        часть границы, и по ней сторону не определить.  Результат
        кэшируется, скачанный файл — в каталоге кэша.
        """
        if relation_id in self._admin_areas:
            return self._admin_areas[relation_id]
        if relation_id in self._admin_area_failures:
            return None
        try:
            area = admin_relations.country_area(
                relation_id, self.config.relations_dir, cancel=self.cancel,
                on_stale=lambda exc: self.warnings.append(
                    f"admin_level: отношение {relation_id} не обновилось, "
                    f"взято из кэша: {exc}"
                ),
            )
        except InterruptedError:
            raise
        except Exception as exc:  # noqa: BLE001 - подписи не критичны
            self.warnings.append(
                f"admin_level: отношение {relation_id} не прочитано: {exc}"
            )
            self._admin_area_failures.add(relation_id)
            return None
        if area is None:
            self.warnings.append(
                f"admin_level: кольцо отношения {relation_id} не замкнулось"
            )
            self._admin_area_failures.add(relation_id)
            return None
        self._admin_areas[relation_id] = area
        self.progress(
            f"admin_level: отношение {relation_id} прочитано, "
            f"территория страны"
        )
        return area

    def _needed_relation_ids(self, source_path, names, level, existing):
        """Отношения, для которых понадобится полная территория страны.

        Сторону морской границы и линии без ``left:/right:`` определяет
        территория страны: её отношение скачивается целиком.  Список
        собирается заранее, чтобы загрузки шли параллельно, а не по одной
        в порядке попадания линий в слой.
        """
        from osgeo import ogr

        dataset = ogr.Open(str(source_path))
        if dataset is None:
            return set()
        layer = dataset.GetLayer(0)
        if layer is None:
            dataset = None
            return set()
        entry = (names or {}).get(level or "", {})
        needed = set()
        closed = set()
        try:
            for feature in layer:
                geometry = feature.GetGeometryRef()
                if geometry is None or geometry.IsEmpty():
                    continue
                if _closed_ring_multipolygon(geometry) is not None:
                    # Замкнутый контур страны уже в вырезе: полное
                    # отношение для неё не нужно.
                    closed.update(_feature_relation_ids(feature, entry))
                    continue
                relations = _admin_feature_relations(feature, entry)
                if not relations:
                    continue
                maritime = _feature_is_maritime(feature)
                if maritime:
                    # У морской границы одного отношения сторону задаёт
                    # территория страны: ближайший берег может быть чужим.
                    if len(relations) != 1:
                        continue
                elif len(relations) < 2:
                    # У линии одного отношения сторону задаёт берег или
                    # её вообще не определить.
                    continue
                for relation_id, tags in relations:
                    if relation_id is None or relation_id in needed:
                        continue
                    if relation_id in closed:
                        continue
                    if not _admin_name_values(tags):
                        continue
                    if existing is not None and relation_id in existing:
                        continue
                    if _admin_border_side(feature, tags):
                        continue
                    needed.add(relation_id)
        finally:
            layer = None
            dataset = None
        return needed

    def _prefetch_relation_areas(self, relation_ids):
        """Загружает и разбирает территории стран параллельно.

        Результат кладётся в тот же кэш, что использует
        :meth:`_relation_area`, поэтому основной проход читает готовые
        полигоны.  Ошибки повторяют сообщения последовательного пути;
        отношение, которое не скачалось, больше не запрашивается.
        """
        pending = [
            relation_id for relation_id in relation_ids
            if relation_id not in self._admin_areas
            and relation_id not in self._admin_area_failures
        ]
        if not pending:
            return
        workers = min(cpu_workers(limit=4), len(pending))

        def load(relation_id):
            try:
                return relation_id, admin_relations.country_area(
                    relation_id, self.config.relations_dir,
                    cancel=self.cancel,
                ), None
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - подписи не критичны
                return relation_id, None, exc

        if workers <= 1:
            results = [load(relation_id) for relation_id in pending]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(load, pending))
        for relation_id, area, error in results:
            if error is not None:
                self.warnings.append(
                    f"admin_level: отношение {relation_id} "
                    f"не прочитано: {error}"
                )
                self._admin_area_failures.add(relation_id)
            elif area is None:
                self.warnings.append(
                    f"admin_level: кольцо отношения {relation_id} "
                    f"не замкнулось"
                )
                self._admin_area_failures.add(relation_id)
            else:
                self._admin_areas[relation_id] = area
                self.progress(
                    f"admin_level: отношение {relation_id} прочитано, "
                    f"территория страны"
                )

    def _relation_sides(self, geometry, relations):
        """Стороны общей границы по территориям стран.

        У линий общей границы нет тегов ``left:``/``right:`` — их
        импортировали из национальных наборов.  Территория страны
        известна из полного отношения: кольцо границы даёт полигон, и
        проба точек по обе стороны линии говорит, где страна.  Стране,
        чьё отношение не прочиталось, достаётся противоположная сторона.
        """
        if len(relations) < 2:
            return {}
        sides = {}
        for relation_id, _tags in relations:
            if relation_id is None or relation_id in sides:
                continue
            area = self._relation_area(relation_id)
            if area is None:
                continue
            side = admin_relations.border_side(area, geometry)
            if side:
                sides[relation_id] = side
        if not sides:
            return {}
        known = next(iter(sides.values()))
        for relation_id, _tags in relations:
            if relation_id is not None and relation_id not in sides:
                sides[relation_id] = -known
        return sides

    def _closed_country_area(self, relation_id, country_polygons):
        """Территория страны из замкнутых контуров выреза.

        Полное отношение не нужно, если страна целиком попала в вырез:
        ``_closed_relation_polygons`` уже собрал её контуры.  Несколько
        контуров (у страны с островами) объединяются в одну геометрию.
        """
        from qgis.core import QgsGeometry

        if relation_id is None or not country_polygons:
            return None
        shapes = [
            shape for other_id, shape in country_polygons
            if other_id == relation_id
        ]
        if not shapes:
            return None
        geometry = (
            shapes[0] if len(shapes) == 1
            else QgsGeometry.collectGeometry(shapes)
        )
        if geometry is None or geometry.isEmpty():
            return None
        return admin_relations.CountryArea(geometry)

    def _maritime_land_side(self, geometry, relation_id, country_polygons):
        """Сторона морской границы: территория страны, затем берег.

        У морской границы одного отношения сторону задаёт территория
        страны из полного отношения OSM: ближайший берег может быть
        чужим.  В Малаккском проливе ближайшая суша у границы Малайзии —
        индонезийский остров, а собственный берег лежит дальше, поэтому
        одна лишь эвристика «ближайшего берега» ставит подпись на чужую
        сторону.  Берег остаётся запасным вариантом, когда отношение
        недоступно или ни одно кольцо не замкнулось.
        """
        land = self._admin_land_geometry()
        side = 0
        if land is not None:
            side = _relation_land_side(
                geometry, land,
                relation_id=relation_id,
                country_polygons=country_polygons,
            )
        if relation_id is None:
            return side
        area = self._closed_country_area(relation_id, country_polygons)
        if area is None:
            area = self._relation_area(relation_id)
        if area is None:
            return side
        return admin_relations.border_side(area, geometry) or side

    def _admin_border_members(self, source, names, missing=None):
        """Дописывает в линии границы членов отношений без admin_level.

        GDAL выбрасывает неполное отношение целиком, поэтому участки, у
        которых нет собственных тегов ``admin_level`` (например, река по
        границе), не попадают в ``admin_level_*_lines``.  osmium достаёт
        такие члены по id отношения; сторону (``left:country`` и т.п.)
        берём у соседнего размеченного участка.

        ``missing`` ограничивает работу уровнями и отношениями, для которых
        fallback действительно строит подписи.  ``None`` у уровня — слой
        названий пуст, нужны все члены; множество id — только члены этих
        отношений.
        """
        from osgeo import ogr

        paths = list(
            getattr(getattr(source, "dataset", None), "source_paths", ())
            or ()
        )
        if not paths or not names:
            return
        executable = osmium_tool.find_osmium(self.config.temp_dir)
        if not executable:
            return
        bbox_geometry = _bbox_geometry(self.bbox)
        for level, (lines_name, display_name) in (
            ("2", ("admin_level_2_lines", "admin_level_2_dissolved")),
            ("4", ("admin_level_4_lines", "admin_level_4_proc")),
        ):
            if missing is not None and level not in missing:
                continue
            lines_path = self.config.vector_dir / f"{lines_name}.sqlite"
            display_path = self.config.vector_dir / f"{display_name}.sqlite"
            entry = names.get(level) or {}
            wanted = None if missing is None else missing.get(level)
            if wanted is None:
                member_ids = set(entry.get("ways", ()))
            else:
                member_ids = {
                    way_id
                    for way_id, relations in entry.get(
                        "way_relations", {}
                    ).items()
                    if any(
                        relation_id in wanted
                        for relation_id, _tags in relations
                    )
                }
            if not member_ids:
                continue
            existing = _line_feature_ids(lines_path)
            existing_ways = {
                way_id for way_id in (
                    _way_id_from_value(value) for value in existing
                ) if way_id is not None
            }
            wanted_ways = sorted(member_ids - existing_ways)
            if not wanted_ways:
                continue
            # Член отношения может совпадать с уже записанной линией не по
            # ``@id``, а геометрически: контур отношения в ``_lines`` — это
            # те же самые way, и участок государственной границы входит в
            # отношение региона.  Поэтому дописываем только те части, которых
            # в слое ещё нет.  Для регионов вычитается и граница страны.
            mask_paths = [lines_path]
            if level == "4":
                country_path = (
                    self.config.vector_dir / "admin_level_2_dissolved.sqlite"
                )
                if country_path.exists():
                    mask_paths.append(country_path)
            mask = _line_geometry_union(mask_paths)
            geometries = self._member_way_geometries(
                executable, paths, wanted_ways
            )
            if not geometries:
                continue
            entries = _line_endpoint_entries(lines_path)
            display_ids = (
                _line_feature_ids(display_path)
                if display_path.exists() else set()
            )
            display_missing = not display_path.exists()
            created = []
            appended = 0
            for way_id, geometry in geometries.items():
                if geometry is None or geometry.IsEmpty():
                    continue
                if not geometry.Intersects(bbox_geometry):
                    continue
                geometry, values = _member_border_values(
                    geometry, way_id, level, entry, entries
                )
                if geometry is None:
                    continue
                if mask is not None:
                    try:
                        trimmed = geometry.Difference(mask)
                    except Exception:  # noqa: BLE001 - границы не критичны
                        trimmed = None
                    if trimmed is not None:
                        if trimmed.IsEmpty():
                            continue
                        geometry = trimmed
                values["@id"] = f"way/{way_id}"
                values["@type"] = "way"
                values["admin_level"] = level
                values["boundary"] = "administrative"
                if lines_path.exists():
                    _append_border_feature(
                        lines_path, geometry, values, multiline=True
                    )
                else:
                    # Слой линий не создан: в вырезе не было ни одного
                    # way с собственным admin_level.  Соберём члены
                    # отношений и запишем слой целиком ниже.
                    created.append((geometry.Clone(), dict(values)))
                identifier = f"way/{way_id}"
                if display_path.exists() and identifier not in display_ids:
                    _append_border_feature(
                        display_path, geometry, values, multiline=False
                    )
                    display_ids.add(identifier)
                appended += 1
            if created:
                self._write_admin_border_members(
                    lines_path, display_path, level, created
                )
            elif display_missing and appended and lines_path.exists():
                # Линии уже были, а слоя отрисовки нет: восстановим его
                # из готовых линий, не теряя старые участки.
                save_vector(
                    lines_path, display_path,
                    f"admin_level_{level}_dissolved",
                )
            if appended:
                self.progress(
                    f"admin_level_{level}: добавлены участки границы "
                    f"без тегов admin_level, объектов {appended}"
                )

    def _write_admin_border_members(self, lines_path, display_path,
                                    level, features):
        """Создаёт слои границы из членов отношений, если линий не было.

        В вырезе может не оказаться ни одного way с собственным
        ``admin_level``: вся граница задана way-членами отношения.
        Тогда ``admin_level_*_lines`` не создаётся, и дописывать членов
        некуда.  Здесь из уже отобранных членов собираются оба слоя —
        линейный и слой отрисовки.
        """
        from osgeo import ogr

        temporary = self.config.temp_dir / (
            f"admin_level_{level}_members.geojson"
        )
        collection = {"type": "FeatureCollection", "features": []}
        for geometry, values in features:
            if geometry.GetGeometryName() == "LINESTRING":
                multi = ogr.Geometry(ogr.wkbMultiLineString)
                multi.AddGeometry(geometry.Clone())
                geometry = multi
            collection["features"].append({
                "type": "Feature",
                "properties": values,
                "geometry": json.loads(geometry.ExportToJson()),
            })
        temporary.write_text(
            json.dumps(collection, ensure_ascii=False), encoding="utf-8"
        )
        try:
            save_vector(
                temporary, lines_path, f"admin_level_{level}_lines"
            )
            save_vector(
                temporary, display_path,
                f"admin_level_{level}_dissolved",
            )
        finally:
            temporary.unlink(missing_ok=True)

    def _member_way_geometries(self, executable, paths, way_ids):
        """Геометрии членов отношений из PBF через ``osmium getid -r``."""
        result = {}
        for path in paths:
            for start in range(0, len(way_ids), 200):
                chunk = way_ids[start:start + 200]
                command = [
                    str(executable), "getid", "-r", "--no-progress",
                    "-f", "opl", str(path),
                ] + [f"w{way_id}" for way_id in chunk]
                try:
                    code, stdout, stderr = osmium_tool.run_process(
                        command, cancel=self.cancel
                    )
                except InterruptedError:
                    raise
                except Exception as exc:  # noqa: BLE001 - границы не критичны
                    self.warnings.append(
                        f"admin_level: члены отношений не прочитаны: {exc}"
                    )
                    continue
                # Код 1 — не все ссылки нашлись в вырезе; геометрия
                # найденных участков при этом корректна.
                if code not in (0, 1) or not stdout:
                    message = stderr.decode("utf-8", "replace").strip()
                    if message:
                        self.warnings.append(
                            f"admin_level: osmium getid: {message}"
                        )
                    continue
                result.update(
                    _opl_line_geometries(stdout.decode("utf-8", "replace"))
                )
        return result

    def _name_polygons_from_lines(self, source, target, layer_name,
                                  names=None, level=None,
                                  existing_relations=None):
        """Пишет MultiPolygon из замкнутых колец и открытых границ.

        ``existing_relations`` включает режим дополнения: готовые объекты
        слоя копируются без изменений, а полосы для них не строятся.
        В обычном режиме (``None``) слой заменяется целиком.
        """
        from osgeo import ogr

        dataset = ogr.Open(str(source))
        if dataset is None:
            return 0
        layer = dataset.GetLayer(0)
        if layer is None:
            dataset = None
            return 0
        entry = (names or {}).get(level or "", {})
        # Поля, которые уже есть в исходном слое: по ним не нужно
        # добавлять колонки при копировании готовых объектов.
        source_fields = {
            osm_convert.sqlite_field_name(
                layer.GetLayerDefn().GetFieldDefn(index).GetName()
            )
            for index in range(layer.GetLayerDefn().GetFieldCount())
        }
        extra_fields = set(entry.get("fields", ()))
        # Признак тонкой полосы вдоль открытой границы. Подпись такого
        # объекта ставится не по контуру полосы, а вдоль отдельной линии
        # ``label_line``: на общей границе соседние страны получают текст
        # со своей стороны.
        extra_fields.update(("open_border", "label_line"))
        merge = existing_relations is not None
        existing_dataset = None
        existing_layer = None
        existing_ids = set(existing_relations or ())
        existing_keys = set()
        existing_features = []
        if merge and target.exists():
            existing_dataset = ogr.Open(str(target))
            if existing_dataset is not None:
                existing_layer = existing_dataset.GetLayer(0)
        if existing_layer is not None:
            definition = existing_layer.GetLayerDefn()
            for index in range(definition.GetFieldCount()):
                name = definition.GetFieldDefn(index).GetName()
                if osm_convert.sqlite_field_name(name) not in source_fields:
                    extra_fields.add(name)
            rebuild_ids = (
                set(entry.get("relations", ())) - set(existing_relations or ())
                if merge else set()
            )
            for feature in existing_layer:
                relation_ids = _feature_relation_ids(feature, entry)
                if _feature_is_relation(feature):
                    existing_ids.update(relation_ids)
                elif (
                    _feature_is_open_border(feature)
                    and relation_ids & rebuild_ids
                ):
                    # Полоса вдоль way — это не всё отношение: один общий
                    # участок границы входит сразу в несколько отношений.
                    # Если отношение строится заново, старую полосу не
                    # копируем, иначе копия останется рядом с новой.
                    continue
                key = _feature_name_key(feature)
                if key is not None:
                    existing_keys.add(key)
                existing_features.append(feature)
            existing_layer.ResetReading()
        temporary = self._temp_path(layer_name, "names", "gpkg")
        temporary.unlink(missing_ok=True)
        writer = _GpkgWriter(
            temporary, layer_name, layer.GetLayerDefn(),
            layer.GetSpatialRef(), geometry_type=ogr.wkbMultiPolygon,
            cancel=self.cancel, extra_fields=sorted(extra_fields),
        )
        # Замкнутые контуры других отношений нужны, чтобы отличить
        # ближайший берег своей страны от чужого острова.
        country_polygons = self._closed_relation_polygons(layer, entry)
        # Полосы одной страны или региона сливаются в один объект: иначе
        # подпись повторяется на каждом куске границы.
        groups = {}
        written = 0
        try:
            for feature in existing_features:
                geometry = feature.GetGeometryRef()
                if geometry is None or geometry.IsEmpty():
                    continue
                writer.add(feature, geometry=geometry.Clone())
            for position, feature in enumerate(layer):
                if (
                    self.cancel is not None
                    and position % 64 == 0
                    and self.cancel.is_set()
                ):
                    raise InterruptedError("Preparation cancelled")
                geometry = feature.GetGeometryRef()
                polygons = _closed_ring_multipolygon(geometry)
                if polygons is not None:
                    values = _admin_feature_tags(feature, entry)
                    relation_ids = (
                        _feature_relation_ids(feature, entry)
                        if merge else set()
                    )
                    if merge and relation_ids & existing_ids:
                        continue
                    if (
                        merge and not relation_ids and values
                        and _values_key(values) in existing_keys
                    ):
                        continue
                    label = _label_name(feature) or f"feature:{position}"
                    key = ("closed", label, _values_key(values))
                    group = groups.setdefault(
                        key, {
                            "feature": feature, "polygons": [],
                            "lines": [], "values": values,
                        }
                    )
                    group["polygons"].append(polygons)
                    continue
                relations = _admin_feature_relations(feature, entry)
                if not relations:
                    continue
                sides = None
                # У морской границы сторону задаёт территория страны;
                # ближайший берег — запасной вариант, когда отношение
                # недоступно.
                maritime = _feature_is_maritime(feature)
                for relation_id, tags in relations:
                    values = _admin_name_values(tags)
                    if not values:
                        continue
                    if merge and (
                        relation_id in existing_ids
                        or (
                            relation_id is None
                            and _values_key(values) in existing_keys
                        )
                    ):
                        continue
                    side = _admin_border_side(feature, tags)
                    if not side and not maritime:
                        # Сторона из тегов неизвестна: у общей границы её
                        # даёт территория страны.
                        if sides is None:
                            sides = self._relation_sides(geometry, relations)
                        side = sides.get(relation_id, 0)
                    inside_side = 0
                    if (
                        not side
                        and len(relations) == 1
                        and _feature_is_maritime(feature)
                    ):
                        inside_side = self._maritime_land_side(
                            geometry, relation_id, country_polygons
                        )
                    if side:
                        polygons = _offset_line_multipolygon(
                            geometry, side
                        )
                        # Направление линии выбирается так, чтобы страна
                        # всегда оставалась слева: тогда одно правило
                        # ``AboveLine`` ставит подпись с её стороны.
                        label_line = _oriented_line_geometry(
                            geometry, side
                        )
                    elif inside_side:
                        # У морской границы без left/right сторону задаёт
                        # территория страны, а при её недоступности —
                        # ближайший берег: страна обращена к своему берегу.
                        polygons = _open_line_multipolygon(geometry)
                        label_line = _oriented_line_geometry(
                            geometry, inside_side
                        )
                    elif len(relations) == 1:
                        polygons = _open_line_multipolygon(geometry)
                        label_line = _oriented_line_geometry(geometry, 1)
                    else:
                        # Общая граница без left/right: сторона неизвестна,
                        # подпись не должна доставаться одной стране.
                        polygons = None
                        label_line = None
                    if polygons is None:
                        continue
                    values = dict(values)
                    values["open_border"] = "yes"
                    key = (
                        "open", relation_id, _values_key(values)
                    )
                    group = groups.setdefault(
                        key, {
                            "feature": feature, "polygons": [],
                            "lines": [], "values": values,
                        }
                    )
                    group["polygons"].append(polygons)
                    if label_line is not None:
                        group["lines"].append(label_line)
            for group in groups.values():
                polygons = _merge_polygons(group["polygons"])
                if polygons is None:
                    continue
                values = dict(group["values"] or {})
                if group.get("lines"):
                    lines = _merge_lines(group["lines"])
                    if lines is not None:
                        values["label_line"] = lines.ExportToWkt()
                writer.add(
                    group["feature"], polygons, values=values
                )
                written += 1
            if written:
                writer.close()
            else:
                writer.close(commit=False)
        except Exception:
            writer.close(commit=False)
            temporary.unlink(missing_ok=True)
            raise
        finally:
            layer = None
            dataset = None
            existing_layer = None
            existing_dataset = None
        try:
            if written:
                save_vector(temporary, target, layer_name)
        finally:
            temporary.unlink(missing_ok=True)
        return written

    def _dependency_graph(self, query_names):
        """Кто что производит и от кого зависит каждый слой.

        Слой может читать другой (вычитание воды, объединение потоков),
        и порядок запросов пользователя этому не соответствует.  Граф
        зависимостей строится одинаково для последовательного и
        параллельного пути.
        """
        producers = {}
        for name in query_names:
            for output in _recipe_outputs(name):
                producers.setdefault(output, name)
        return {
            name: _recipe_dependencies(name, producers) for name in query_names
        }

    def _run_serial(self, source, query_names):
        """Последовательная обработка слоёв с соблюдением зависимостей."""
        dependencies = self._dependency_graph(query_names)
        total = len(query_names)
        done = set()
        failed = set()
        pending = list(query_names)
        processed = 0
        while pending:
            for name in [n for n in pending if dependencies[n] & failed]:
                pending.remove(name)
                failed.add(name)
                self.warnings.append(f"{name}: skipped, source layer failed")
                self.progress(f"{name}: skipped (source layer failed)")
            ready = [name for name in pending if dependencies[name].issubset(done)]
            if not ready:
                # Зависимости не разрешаются (цикл или слой вне набора):
                # дальше идти нельзя, остальные слои пропускаем.
                for name in pending:
                    self.warnings.append(f"{name}: skipped, unresolved dependency")
                    self.progress(f"{name}: skipped (unresolved dependency)")
                failed.update(pending)
                pending.clear()
                break
            name = ready[0]
            pending.remove(name)
            processed += 1
            if self._run_layer(name, source, processed, total):
                done.add(name)
            else:
                failed.add(name)
            self.fraction(processed / total)

    def _worker_count(self, total):
        """Сколько слоёв обрабатывать одновременно.

        Потолок по ядрам не должен приводить к OOM: на машине с 8 ГБ
        одновременно помещается заметно меньше слоёв, чем на 32 ГБ.
        Явно заданное ``parallel_workers`` тоже ограничивается памятью.
        Параллельно слоям идёт поток рельефа, поэтому его память
        вычитается из бюджета.
        """
        configured = int(getattr(self.config, "parallel_workers", 0) or 0)
        # 3/4 ядер, но не больше 8: на 16 ядрах 12 слоёв оказались
        # медленнее восьми из-за конкуренции за диск и память.
        requested = configured if configured > 0 else cpu_workers(limit=8)
        requested = max(1, min(requested, total))
        terrain = bool(getattr(self.config, "generate_terrain", False))
        return max(
            1,
            min(requested, layer_worker_limit(requested, terrain=terrain)),
        )

    def _run_layer(self, name, source, index, total):
        """Готовит один слой. True — слой собран, False — пропущен."""
        if self.cancel is not None and self.cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        if total:
            self.runner.fraction = (
                lambda value, index=index, total=total:
                self.fraction((index - 1 + value) / total)
            )
        self.progress(f"[{index}/{total}] {name}")
        # GDAL различает обработчики ошибок по потокам, а слои готовятся в
        # отдельных потоках: перехватчик ставим здесь, иначе предупреждения
        # уйдут в консоль QGIS мимо журнала.
        gdal_log.LOG.install()
        try:
            geojson = self._source_geojson(name, source)
            if geojson is None:
                self.empty_outputs.update(_recipe_outputs(name))
                self.progress(f"{name}: no objects, skipped")
                return True
            current = geojson
            try:
                for operation, parameters in recipe_for(name).steps:
                    started = time.monotonic()
                    current = self._step_with_repair(
                        name, current, operation, parameters
                    )
                    self.timings.add_step(
                        name, operation, time.monotonic() - started
                    )
                    if current is None:
                        # Шаг решил, что дальше обрабатывать нечего
                        # (у пролива не оказалось площадей). Уже
                        # сохранённые файлы остаются в проекте.
                        self.progress(
                            f"{name}: остальные шаги пропущены, "
                            "обрабатывать нечего"
                        )
                        break
            except PipelineError as exc:
                self.warnings.append(f"{name}: {exc}; layer skipped")
                self.progress(f"{name}: skipped ({exc})")
                return False
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - слой не валит сборку
                self.warnings.append(f"{name}: {exc}; layer skipped")
                self.progress(f"{name}: skipped ({exc})")
                return False
            if name == "building":
                # Здание — самый крупный слой упаковки.  Пакуем его сразу
                # после сохранения в отдельном потоке, пока основной
                # поток занят береговой линией и рельефом: общий этап
                # упаковки перестаёт ждать один этот файл.
                self._start_building_pack(name)
            return True
        finally:
            gdal_log.LOG.restore()

    def _start_building_pack(self, name):
        """Запускает упаковку здания после сохранения, не блокируя слой.

        Порядок операций тот же, что на общем этапе: сначала ``area_m2``
        (по ней считается класс площади), затем упаковка.  Слой не
        участвует ни в пересечениях полигонов, ни в подсыхании ручьёв,
        поэтому результат совпадает с поздней упаковкой.
        """
        path = self.config.vector_dir / f"{name}.sqlite"
        if not path.exists():
            return
        state = self.pack_state
        with self.pack_lock:
            if state["thread"] is not None:
                return
            thread = threading.Thread(
                target=self._building_pack_worker, args=(name,),
                name="xtopo-building-pack", daemon=True,
            )
            state["thread"] = thread
        thread.start()

    def _building_pack_worker(self, name):
        started = time.monotonic()
        path = self.config.vector_dir / f"{name}.sqlite"
        try:
            gdal_log.LOG.install()
            try:
                area_field.add_area_field(path, cancel=self.cancel)
                count = road_packing.pack(
                    self.config.vector_dir, name, cancel=self.cancel,
                )
            finally:
                gdal_log.LOG.restore()
            if not count:
                return
            with self.pack_lock:
                self.packed_layers.add(name)
            self.progress(f"{name}: упаковано {count} объектов")
        except InterruptedError:
            pass  # отмену проверяет основной поток перед общим этапом
        except Exception as exc:  # noqa: BLE001 - повторим на общем этапе
            self.pack_state["errors"].append(exc)
        finally:
            self.pack_state["seconds"][0] = time.monotonic() - started

    @staticmethod
    def _run_parallel_layer(task, name, source, started, total):
        """Слой в отдельном потоке; проект потока отпускается здесь же."""
        try:
            return task._run_layer(name, source, started, total)
        finally:
            task.runner.release()

    def _run_parallel(self, source, query_names, workers):
        dependencies = self._dependency_graph(query_names)
        lock = threading.Lock()

        def report(message):
            with lock:
                self.progress(message)

        total = len(query_names)
        started = 0
        completed = set()
        failed = set()
        # Тяжёлые слои идут первыми: по размеру исходных данных видно,
        # сколько работы ждёт слой.  Иначе лес и ледники (самые долгие)
        # стартуют последними и затягивают конец подготовки.
        pending = sorted(query_names, key=lambda name: -_source_size(source, name))
        running = {}
        warnings = []

        with ThreadPoolExecutor(max_workers=workers) as pool:
            while pending or running:
                if self.cancel is not None and self.cancel.is_set():
                    for future in running:
                        future.cancel()
                    raise InterruptedError("Preparation cancelled")

                for name in list(pending):
                    if len(running) >= workers:
                        break
                    if dependencies[name] & failed:
                        # Слой, на который опирается этот, не удался:
                        # ждать его бессмысленно.
                        pending.remove(name)
                        failed.add(name)
                        report(f"{name}: skipped (source layer failed)")
                        warnings.append(f"{name}: skipped, source layer failed")
                        continue
                    if not dependencies[name].issubset(completed):
                        continue
                    pending.remove(name)
                    started += 1
                    task = Pipeline(
                        self.config, self.bbox, self.runner.clone(),
                        progress=report, cancel=self.cancel,
                        fraction=self.fraction, timings=self.timings,
                        empty_outputs=self.empty_outputs,
                        packed_layers=self.packed_layers,
                        pack_lock=self.pack_lock,
                        pack_state=self.pack_state,
                    )
                    future = pool.submit(
                        self._run_parallel_layer, task, name, source,
                        started, total,
                    )
                    running[future] = (name, task)

                if running:
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in done:
                        name, task = running.pop(future)
                        try:
                            future.result()
                        except InterruptedError:
                            for pending_future in running:
                                pending_future.cancel()
                            raise
                        except Exception as exc:
                            # Упавший слой не считается выполненным:
                            # зависящие от него слои пропускаются.
                            report(f"{name}: skipped ({exc})")
                            warnings.append(f"{name}: skipped ({exc})")
                            failed.add(name)
                        else:
                            warnings.extend(task.warnings)
                            completed.add(name)
                        self.fraction(
                            (len(completed) + len(failed)) / total
                        )
                elif pending:
                    name = pending.pop(0)
                    started += 1
                    if self._run_layer(name, source, started, total):
                        completed.add(name)
                    else:
                        failed.add(name)
                    warnings.extend(self.warnings)
                    self.warnings = []
                    self.fraction(
                        (len(completed) + len(failed)) / total
                    )

        self.warnings.extend(warnings)
        return self.warnings

    def _source_geojson(self, name, source):
        destination = self.config.temp_dir / f"{name}_source.geojson"
        if source.dataset is not None:
            path = source.dataset.feature_files.get(name)
            if path is None:
                return None
            count = self._ndjson_to_geojson(path, destination)
            return destination if count else None
        osm_path = source.files.get(name)
        if osm_path is None:
            return None
        count = osm_convert.convert_osm_xml(
            osm_path, destination, progress=self.progress, cancel=self.cancel
        )
        if count == 0:
            return None
        return destination

    def _ndjson_to_geojson(self, source, destination):
        source = Path(source)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        with source.open("r", encoding="utf-8") as reader, destination.open(
            "w", encoding="utf-8"
        ) as writer:
            writer.write('{"type":"FeatureCollection","features":[')
            for line in reader:
                if self.cancel is not None and count % 2000 == 0 and self.cancel.is_set():
                    raise InterruptedError("Preparation cancelled")
                line = line.strip()
                if not line:
                    continue
                if count:
                    writer.write(",")
                writer.write(line)
                count += 1
            writer.write("]}")
        return count

    def _temp_path(self, name, suffix, extension=None):
        self.counter += 1
        return self.config.temp_dir / (
            f"{name}_{suffix}_{self.counter}."
            f"{extension or INTERMEDIATE_EXTENSION}"
        )

    def _dissolve_fields(self, source, fields):
        """Поля растворения, пригодные для данного слоя.

        В слое может не оказаться поля, по которому рецепт хочет
        растворить объекты (например, ``name`` у слоя без названий).
        ``native:dissolve`` в таком случае считает все объекты одним
        значением и сливает слой в единственный объект — вместо десятков
        точек остаётся одна. Если поле отсутствует или пустое у всех
        объектов, растворяем по ``@id`` (идентификатору объекта):
        объекты остаются раздельными.
        """
        if not fields:
            return fields
        available = {name.lower() for name in _source_fields(source)}
        usable = {
            name.lower()
            for name in fields
            if name.lower() in available and _has_values(source, name)
        }
        if not usable:
            if "@id" in available:
                return ["@id"]
            return []
        return [name for name in fields if name.lower() in usable]

    def _step_with_repair(self, name, current, operation, parameters):
        """Шаг с однократным повтором после исправления геометрии.

        QGIS может прервать алгоритм на первом же невалидном объекте
        (настройка «Фильтрация ошибочных объектов»).  Вместо того чтобы
        терять весь слой, чиним вход и повторяем шаг.
        """
        try:
            return self._step(name, current, operation, parameters)
        except PipelineError as exc:
            if operation == "fix" or not _is_invalid_geometry_error(exc):
                raise
            self.progress(
                f"{name}: исправление геометрии перед повтором «{operation}»"
            )
            fixed = self._step(name, current, "fix", {})
            return self._step(name, fixed, operation, parameters)

    def _step(self, name, current, operation, parameters):
        if operation == "save":
            return self._save(
                name,
                current,
                parameters.get("suffix", ""),
                parameters.get("layer_name"),
                parameters.get("target_crs"),
                parameters.get("fields"),
            )
        if operation == "orient_rings":
            return self._orient_rings(name, current)
        if operation == "load":
            path = self.config.vector_dir / f"{parameters['name']}.sqlite"
            if path.exists():
                return path
            self._missing_layer(name, parameters["name"])
            return current
        if operation == "fix":
            extension = parameters.get("extension")
            if extension is None and _layer_has_mixed_geometry(current):
                # GeoPackage объявил бы слой по первому объекту и
                # предупредил о каждом объекте другого семейства.
                extension = "geojson"
            return self._algorithm("native:fixgeometries", {
                "INPUT": current,
                "OUTPUT": self._temp_path(name, "fixed", extension),
            })
        if operation == "dissolve":
            field = parameters.get("field")
            if isinstance(field, str):
                field = [field] if field else []
            elif field is None:
                field = []
            requested = bool(field)
            field = self._dissolve_fields(current, list(field))
            if requested and not field:
                # Растворять не по чему: пустой FIELD слил бы весь слой
                # в один объект.  Оставляем объекты раздельными.
                return current
            return self._algorithm("native:dissolve", {
                "INPUT": current,
                "FIELD": list(field),
                "SEPARATE_DISJOINT": False,
                "OUTPUT": self._temp_path(name, "dissolved"),
            })
        if operation == "singleparts":
            try:
                return self._algorithm("native:multiparttosingleparts", {
                    "INPUT": current,
                    "OUTPUT": self._temp_path(name, "parts"),
                })
            except PipelineError as exc:
                # У admin-границ разбиение иногда возвращает пустой слой.
                # Мультитип пригоден для шаблона, а без этого вся
                # граница пропадала бы из проекта.
                if "produced an empty or unreadable layer" not in str(exc):
                    raise
                if not name.startswith("admin_level_"):
                    raise
                if not _layer_has_features(current):
                    raise
                message = (
                    f"{name}: native:multiparttosingleparts не дал "
                    "объектов, слой сохранён мультитипом"
                )
                self.progress(message)
                self.warnings.append(message)
                return current
        if operation == "simplify":
            return self._algorithm("native:simplifygeometries", {
                "INPUT": current,
                "METHOD": 0,
                "TOLERANCE": parameters["tolerance"],
                "OUTPUT": self._temp_path(name, "simpl"),
            })
        if operation == "smooth":
            return self._algorithm("native:smoothgeometry", {
                "INPUT": current,
                "ITERATIONS": parameters.get("iterations", 5),
                "OFFSET": parameters.get("offset", 0.25),
                "MAX_ANGLE": parameters.get("max_angle", 180),
                "OUTPUT": self._temp_path(name, "smoothed"),
            })
        if operation == "buffer":
            return self._algorithm("native:buffer", {
                "INPUT": current,
                "DISTANCE": parameters["distance"],
                "SEGMENTS": 5,
                "END_CAP_STYLE": 0,
                "JOIN_STYLE": 0,
                "MITER_LIMIT": 2,
                "DISSOLVE": parameters.get("dissolve", False),
                "OUTPUT": self._temp_path(name, "buffered"),
            })
        if operation == "centroid":
            return self._centroids(name, current)
        if operation == "polygonstolines":
            polygons, lines = _layer_geometry_families(current)
            if not polygons:
                # В вырезе PBF у границ остаются только пограничные
                # линии, без полигонов.  Превращать в линии нечего:
                # алгоритм вернул бы пустые геометрии, и слой пропал бы
                # на следующем шаге.
                return current
            if lines:
                # В смешанном слое линии уже есть (пограничная линия
                # way и полигоны relation).  native:polygonstolines
                # превращает их в пустые геометрии, поэтому контуры и
                # линии собираются вместе вручную.
                return self._polygonstolines_mixed(name, current)
            return self._algorithm("native:polygonstolines", {
                "INPUT": current,
                "OUTPUT": self._temp_path(name, "lines"),
            })
        if operation == "linestopolygons":
            return self._lines_to_polygons(
                name, current,
                drop_others=parameters.get("drop_others", False),
                optional=parameters.get("optional", False),
            )
        if operation == "explode":
            return self._algorithm("native:explodelines", {
                "INPUT": current,
                "OUTPUT": self._temp_path(name, "exploded"),
            })
        if operation == "reproject":
            from qgis.core import QgsCoordinateReferenceSystem

            return self._algorithm("native:reprojectlayer", {
                "INPUT": current,
                "TARGET_CRS": QgsCoordinateReferenceSystem(parameters.get("target_crs", "EPSG:3857")),
                "OUTPUT": self._temp_path(name, "reproj"),
            })
        if operation in ("difference", "intersection"):
            overlay = self._overlay_path(parameters["overlay"])
            if overlay is None:
                # Слой-источник не выбран или не собрался: шаг
                # пропускается, но это видно в журнале и в списке
                # предупреждений — иначе вода молча остаётся в реках.
                self._missing_layer(name, parameters["overlay"])
                return current
            algorithm = "native:difference" if operation == "difference" else "native:intersection"
            if operation == "difference":
                points = self._difference_points(name, current, overlay)
                if points is not None:
                    return points
                filtered = self._difference_filtered(
                    name, current, overlay
                )
                if filtered is not None:
                    return filtered
            return self._algorithm(algorithm, {
                "INPUT": current,
                "OVERLAY": overlay,
                "OUTPUT": self._temp_path(name, operation),
            })
        if operation == "merge":
            layers = []
            for layer_name in parameters["layers"]:
                path = self._overlay_path(layer_name)
                if path is not None:
                    layers.append(path)
                else:
                    self._missing_layer(name, layer_name)
            if not layers:
                return current
            layers.insert(0, current)
            return self._algorithm("native:mergevectorlayers", {
                "LAYERS": layers,
                "OUTPUT": self._temp_path(name, "merged"),
            })
        if operation == "label_axis":
            return self._label_axis(
                name, current,
                bool(parameters.get("main_flow", False)),
                bool(parameters.get("named_only", False)),
            )
        if operation == "split_layer":
            return self._split_layer(
                name, current, parameters.get("fields")
            )
        if operation == "highway_integrity":
            rows, error = highway_integrity.store(self.config.vector_dir, name)
            if not rows:
                # Без столбца фильтры дорог по интегритету не сработают.
                self.warnings.append(
                    f"{name}: highway_integrity не записан в данные"
                    + (f" ({error})" if error else "")
                )
            return current
        if operation == "oneway":
            rows, error = oneway.store(self.config.vector_dir, name)
            if not rows:
                self.warnings.append(
                    f"{name}: oneway не нормализован в данных"
                    + (f" ({error})" if error else "")
                )
            return current
        if operation == "lifecycle":
            keys = parameters.get("keys") or ()
            changed = lifecycle.normalize(self.config.vector_dir, name, keys)
            if changed:
                self.progress(
                    f"{name}: lifecycle-теги перенесены, объектов {changed}"
                )
            return current
        if operation == "pack_roads":
            packed = road_packing.pack(
                self.config.vector_dir, name, cancel=self.cancel
            )
            if packed:
                self.progress(f"{name}: упаковано {packed} объектов")
            else:
                self.warnings.append(f"{name}: дороги не упакованы")
            return current
        raise PipelineError(f"Unknown pipeline operation: {operation}")

    def _algorithm(self, algorithm, parameters, allow_empty=False):
        if not self.runner.has_algorithm(algorithm):
            # Шаг без алгоритма пропускать нельзя: слой сохранился бы
            # необработанным под именем обработанного, и пользователь
            # не увидел бы разницы.
            raise PipelineError(f"{algorithm} is unavailable")
        result = self.runner.run(algorithm, parameters)
        output = None
        for key, value in result.items():
            if str(key).lower() == "output":
                output = value
                break
        if output is None:
            output = (
                parameters.get("OUTPUT")
                or parameters.get("output")
                or parameters.get("INPUT")
                or parameters.get("input")
            )
        if (
            not allow_empty
            and isinstance(output, str)
            and not output.startswith(
                ("memory:", "ogr:", "postgres:", "pointcloud:", "mesh:")
            )
        ):
            path = Path(output)
            if not path.exists() or not _layer_has_features(path):
                raise PipelineError(f"{algorithm} produced an empty or unreadable layer")
        return output

    def _save(self, name, current, suffix="", layer_name=None, target_crs=None,
              fields=None):
        destination = self.config.vector_dir / f"{name}{suffix}.sqlite"
        save_vector(
            current,
            destination,
            layer_name or f"{name}{suffix}",
            target_crs=target_crs,
            fields=fields,
        )
        if name in ELEVATION_LAYERS:
            cleared = clear_zero_elevation(destination)
            if cleared:
                self.progress(
                    f"{name}: высота 0 убрана у {cleared} объектов"
                )
        self.progress(f"{name}: saved {destination.name}")
        return current

    def _orient_rings(self, name, current):
        """Приводит кольца сохранённого слоя к виду «внутренность слева».

        Шаблон ставит подпись региона вдоль ``boundary($geometry)`` слева
        от линии, поэтому направление колец в OSM должно быть
        нормализовано: внешние — против часовой стрелки, дырки — по
        часовой. Иначе название региона попадает на внешнюю сторону.
        """
        from osgeo import ogr

        path = self.config.vector_dir / f"{name}.sqlite"
        if not path.exists():
            return current
        dataset = ogr.Open(str(path), 1)
        if dataset is None:
            return current
        layer = dataset.GetLayer(0)
        changed = 0
        try:
            for position, feature in enumerate(layer):
                if (
                    self.cancel is not None
                    and position % 256 == 0
                    and self.cancel.is_set()
                ):
                    raise InterruptedError("Preparation cancelled")
                geometry = _oriented_ogr_geometry(feature.GetGeometryRef())
                if geometry is None:
                    continue
                feature.SetGeometry(geometry)
                layer.SetFeature(feature)
                changed += 1
        finally:
            layer = None
            dataset = None
        if changed:
            self.progress(
                f"{name}: кольца ориентированы, объектов {changed}"
            )
        return current

    def _missing_layer(self, name, reference):
        """Предупреждение о ненайденном слое-источнике шага.

        Шаг без источника не отменяет слой, но и молчать о нём нельзя:
        невычтенная вода или необъединённые потоки выглядят как обычные
        данные.  Если источник пуст законно — в нём не было объектов, —
        вычитать нечего, и предупреждения нет.
        """
        if reference in self.empty_outputs:
            return
        message = (
            f"{name}: слой {reference} не найден, шаг пропущен — "
            "данные могут быть неполными"
        )
        self.warnings.append(message)
        self.progress(f"WARNING: {message}")

    def _overlay_path(self, name):
        if name in self.empty_outputs:
            # Не подхватывать файл от прошлой сборки: источник пуст, и
            # вычитать старые данные нельзя.
            return None
        candidates = [
            self.config.vector_dir / f"{name}.sqlite",
            self.config.vector_dir / f"{name}.geojson",
            self.config.temp_dir / f"{name}.geojson",
            self.config.temp_dir / f"{name}.sqlite",
            self.config.temp_dir / f"{name}.gpkg",
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return None

    def _difference_points(self, name, current, overlay):
        """Обнуляет геометрию точек, попавших в overlay, без алгоритма QGIS.

        ``native:difference`` для точечного слоя перебирает все полигоны
        overlay на каждую точку: девять узлов островов на Карибах
        обрабатывались 19 с.  Для точек достаточно проверить пересечение
        с подготовленными полигонами по пространственному индексу.
        Объект при попадании не удаляется: QGIS оставляет его с пустой
        геометрией, и сохранение записывает её как ``POINT (0 0)``.

        ``None`` — слой не точечный или что-то не подошло: вызывающий
        считает разность обычным путём.
        """
        from osgeo import ogr
        from qgis.core import QgsFeature, QgsGeometry, QgsSpatialIndex

        flatten = getattr(ogr, "wkbFlatten", None) or ogr.GT_Flatten
        # Только одиночные точки: у MultiPoint разность может сохранить
        # непересекающиеся части, и повторять это вручную незачем.
        point_types = (ogr.wkbPoint,)
        source = ogr.Open(str(current))
        if source is None:
            return None
        layer = source.GetLayer(0)
        if layer is None:
            return None
        declared = layer.GetGeomType()
        if (declared != ogr.wkbUnknown
                and flatten(declared) not in point_types):
            return None
        overlay_source = ogr.Open(str(overlay))
        if overlay_source is None:
            return None
        overlay_layer = overlay_source.GetLayer(0)
        if overlay_layer is None:
            return None

        index = QgsSpatialIndex()
        geometries = []
        prepared = []
        insert = getattr(index, "addFeature", None) or index.insertFeature
        for position, feature in enumerate(overlay_layer):
            if (self.cancel is not None and position % 500 == 0
                    and self.cancel.is_set()):
                raise InterruptedError("Preparation cancelled")
            geometry = feature.GetGeometryRef()
            if geometry is None or geometry.IsEmpty():
                continue
            qgis_geometry = QgsGeometry()
            qgis_geometry.fromWkb(geometry.ExportToIsoWkb())
            if qgis_geometry.isNull():
                continue
            item = QgsFeature(len(geometries))
            item.setGeometry(qgis_geometry)
            insert(item)
            geometries.append(qgis_geometry)
            prepared.append(_prepared_geometry(geometry.Clone()))
        overlay_layer = None
        overlay_source = None
        if not geometries:
            return None

        output_path = self._temp_path(name, "difference")
        output_path.unlink(missing_ok=True)
        writer = _GpkgWriter(
            output_path, name, layer.GetLayerDefn(), layer.GetSpatialRef(),
            cancel=self.cancel,
        )
        try:
            for position, feature in enumerate(layer):
                if (self.cancel is not None and position % 500 == 0
                        and self.cancel.is_set()):
                    raise InterruptedError("Preparation cancelled")
                geometry = feature.GetGeometryRef()
                if geometry is None or geometry.IsEmpty():
                    writer.add(feature)
                    continue
                if flatten(geometry.GetGeometryType()) not in point_types:
                    # Смешанный слой: обычный путь обработает его целиком.
                    writer.close(commit=False)
                    output_path.unlink(missing_ok=True)
                    return None
                qgis_geometry = QgsGeometry()
                qgis_geometry.fromWkb(geometry.ExportToIsoWkb())
                if qgis_geometry.isNull():
                    writer.close(commit=False)
                    output_path.unlink(missing_ok=True)
                    return None
                found = False
                for candidate in index.intersects(qgis_geometry.boundingBox()):
                    check = prepared[candidate]
                    if check is not None:
                        if check.Intersects(geometry):
                            found = True
                            break
                    elif geometries[candidate].intersects(qgis_geometry):
                        found = True
                        break
                if found:
                    # native:difference оставляет объект в слое, но с
                    # пустой геометрией; QGIS записывает её как POINT (0 0).
                    empty = ogr.Geometry(ogr.wkbPoint)
                    empty.AddPoint_2D(0.0, 0.0)
                    writer.add(feature, geometry=empty)
                else:
                    writer.add(feature)
        except Exception:
            writer.close(commit=False)
            output_path.unlink(missing_ok=True)
            raise
        writer.close()
        return output_path

    def _difference_filtered(self, name, current, overlay):
        """``native:difference`` только для объектов у overlay.

        Алгоритм обрабатывает каждый объект входного слоя, даже если он
        не пересекает overlay: на 15 тыс. ручьёв это около 70 с, хотя
        вода касается только 1,6 тыс.  Здесь объекты делятся по
        пространственному индексу, разность считается для пересекающихся,
        остальные переносятся как есть с тем же мульти-типом, что выдал
        бы алгоритм.  Сама разность кандидатов повторяет
        ``native:difference`` напрямую в OGR (unary union и Difference),
        а processing остаётся запасным путём на случай ошибки GEOS.

        Возвращает путь к готовому слою или ``None``, если деление
        невыгодно — тогда вызывающий считает разность целиком.
        """
        from osgeo import ogr
        from qgis.core import QgsFeature, QgsGeometry, QgsSpatialIndex

        source = ogr.Open(str(current))
        if source is None:
            return None
        layer = source.GetLayer(0)
        if layer is None:
            return None
        definition = layer.GetLayerDefn()
        id_index = definition.GetFieldIndex("@id")
        if id_index < 0:
            return None
        # Деление проверено на линейных слоях.  У точек native:difference
        # ведёт себя иначе: полный слой оставляет точки внутри полигонов,
        # а разность по подмножеству их убирает, поэтому для точечных
        # слоёв считается как раньше.
        polygons, lines = _layer_geometry_families(current)
        if polygons or not lines:
            return None
        known_count = layer.GetFeatureCount()
        if 0 <= known_count < DIFFERENCE_SPLIT_MIN_FEATURES:
            return None
        overlay_source = ogr.Open(str(overlay))
        if overlay_source is None:
            return None
        overlay_layer = overlay_source.GetLayer(0)
        if overlay_layer is None:
            return None
        overlay_count = overlay_layer.GetFeatureCount()
        if (
            overlay_count <= 0
            or overlay_count > DIFFERENCE_SPLIT_MAX_OVERLAY
        ):
            return None

        index = QgsSpatialIndex()
        geometries = []
        sources = []
        prepared = []
        insert = getattr(index, "addFeature", None) or index.insertFeature
        for position, feature in enumerate(overlay_layer):
            if self.cancel is not None and position % 500 == 0 and self.cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            geometry = feature.GetGeometryRef()
            if geometry is None or geometry.IsEmpty():
                continue
            qgis_geometry = QgsGeometry()
            qgis_geometry.fromWkb(geometry.ExportToIsoWkb())
            if qgis_geometry.isNull():
                continue
            item = QgsFeature(len(geometries))
            item.setGeometry(qgis_geometry)
            insert(item)
            geometries.append(qgis_geometry)
            # Подготовленная геометрия ссылается на исходную, поэтому
            # нужна копия: объекты слоя живут только до следующего чтения.
            clone = geometry.Clone()
            sources.append(clone)
            prepared.append(_prepared_geometry(clone))
        overlay_layer = None
        overlay_source = None
        if not geometries:
            return None

        candidates_path = self._temp_path(
            name, "difference_candidates", "gpkg"
        )
        candidates_path.unlink(missing_ok=True)
        writer = _GpkgWriter(
            candidates_path, name, definition, layer.GetSpatialRef(),
            cancel=self.cancel,
        )
        candidate_ids = set()
        direct_geometries = {}
        direct_ok = True
        seen_ids = set()
        total = 0
        abort = False
        try:
            for feature in layer:
                if (
                    self.cancel is not None
                    and total % 500 == 0
                    and self.cancel.is_set()
                ):
                    raise InterruptedError("Preparation cancelled")
                total += 1
                geometry = feature.GetGeometryRef()
                if geometry is None or geometry.IsEmpty():
                    abort = True
                    break
                identifier = feature.GetField(id_index)
                if identifier in seen_ids:
                    # Повторяющийся @id склеил бы два объекта в один.
                    abort = True
                    break
                seen_ids.add(identifier)
                qgis_geometry = QgsGeometry()
                qgis_geometry.fromWkb(geometry.ExportToIsoWkb())
                if qgis_geometry.isNull():
                    abort = True
                    break
                found = False
                matches = []
                for position in sorted(index.intersects(
                    qgis_geometry.boundingBox()
                )):
                    check = prepared[position]
                    if check is not None:
                        hit = check.Intersects(geometry)
                    else:
                        hit = geometries[position].intersects(qgis_geometry)
                    if hit:
                        found = True
                        matches.append(sources[position])
                if found:
                    writer.add(feature)
                    candidate_ids.add(identifier)
                    if direct_ok:
                        try:
                            cut = _difference_lines(geometry, matches)
                        except Exception:  # noqa: BLE001 - ниже обычный путь
                            # Неподходящая геометрия overlay или сбой GEOS:
                            # слой считается алгоритмом целиком, как раньше.
                            direct_ok = False
                            direct_geometries.clear()
                        else:
                            if cut is not None:
                                direct_geometries[identifier] = cut
            if abort:
                writer.close(commit=False)
                candidates_path.unlink(missing_ok=True)
                return None
            writer.close()
        except Exception:
            writer.close(commit=False)
            candidates_path.unlink(missing_ok=True)
            raise
        finally:
            layer = None
            source = None
            prepared = None
            sources = None

        if (
            total < DIFFERENCE_SPLIT_MIN_FEATURES
            or not candidate_ids
            or len(candidate_ids) == total
        ):
            candidates_path.unlink(missing_ok=True)
            return None
        self.progress(
            f"{name}: разность только для {len(candidate_ids)} "
            f"из {total} объектов"
        )

        difference_geometries = {}
        target_type = None
        if direct_ok:
            # Разность уже посчитана по ходу отбора кандидатов: промежуточный
            # слой и вызов processing не нужны.
            candidates_path.unlink(missing_ok=True)
            difference_geometries = direct_geometries
            target_type = ogr.wkbMultiLineString
        else:
            difference_path = self._algorithm(
                "native:difference",
                {
                    "INPUT": str(candidates_path),
                    "OVERLAY": str(overlay),
                    "OUTPUT": str(self._temp_path(name, "difference_candidates")),
                },
                allow_empty=True,
            )
            if difference_path and Path(difference_path).exists():
                difference_source = ogr.Open(str(difference_path))
                if difference_source is not None:
                    difference_layer = difference_source.GetLayer(0)
                    if difference_layer is not None:
                        target_type = difference_layer.GetGeomType()
                        difference_index = (
                            difference_layer.GetLayerDefn().GetFieldIndex("@id")
                        )
                        if difference_index < 0:
                            difference_layer = None
                            difference_source = None
                            candidates_path.unlink(missing_ok=True)
                            return None
                        for feature in difference_layer:
                            geometry = feature.GetGeometryRef()
                            if geometry is not None and not geometry.IsEmpty():
                                difference_geometries[
                                    feature.GetField(difference_index)
                                ] = geometry.Clone()
                    difference_layer = None
                    difference_source = None
        if target_type in (None, ogr.wkbUnknown):
            target_type = _multi_type_for_layer(current)

        source = ogr.Open(str(current))
        if source is None:
            return None
        layer = source.GetLayer(0)
        definition = layer.GetLayerDefn()
        merged_path = self._temp_path(name, "difference")
        merged_path.unlink(missing_ok=True)
        writer = _GpkgWriter(
            merged_path, name, definition, layer.GetSpatialRef(),
            geometry_type=target_type, cancel=self.cancel,
        )
        written = 0
        processed = 0
        try:
            for feature in layer:
                processed += 1
                if (
                    self.cancel is not None
                    and processed % 500 == 0
                    and self.cancel.is_set()
                ):
                    raise InterruptedError("Preparation cancelled")
                identifier = feature.GetField(id_index)
                if identifier in candidate_ids:
                    geometry = difference_geometries.get(identifier)
                    if geometry is None:
                        # Объект полностью ушёл в воду.
                        continue
                    writer.add(feature, geometry)
                else:
                    writer.add(
                        feature,
                        _promote_geometry(
                            feature.GetGeometryRef(), target_type
                        ),
                    )
                written += 1
            writer.close()
        except Exception:
            writer.close(commit=False)
            merged_path.unlink(missing_ok=True)
            raise
        finally:
            layer = None
            source = None
        if not written:
            merged_path.unlink(missing_ok=True)
            raise PipelineError(
                f"{name}: difference removed every object"
            )
        return merged_path

    def _polygonstolines_mixed(self, name, current):
        """Контуры полигонов и уже существующие линии в одном слое.

        ``native:polygonstolines`` возвращает для линий пустые
        геометрии, поэтому в смешанном слое пограничная линия way
        пропадала рядом с полигонами relation.  Здесь контур полигона и
        исходная линия пишутся в общий линейный слой.
        """
        from osgeo import ogr

        source = ogr.Open(str(current))
        if source is None:
            raise PipelineError(f"Cannot open {current}")
        layer = source.GetLayer(0)
        definition = layer.GetLayerDefn()
        spatial_ref = layer.GetSpatialRef()
        path = self._temp_path(name, "lines")
        path.unlink(missing_ok=True)
        writer = _GpkgWriter(
            path, name, definition, spatial_ref,
            geometry_type=ogr.wkbMultiLineString, cancel=self.cancel,
        )
        converted = 0
        kept = 0
        try:
            for feature in layer:
                geometry = feature.GetGeometryRef()
                parts = _line_parts(geometry)
                if not parts:
                    continue
                multi = ogr.Geometry(ogr.wkbMultiLineString)
                for part in parts:
                    multi.AddGeometry(part)
                writer.add(feature, multi)
                if _is_polygonal(geometry):
                    converted += 1
                else:
                    kept += 1
            writer.close()
        except Exception:
            writer.close(commit=False)
            raise
        finally:
            source = None
        if not writer.count:
            raise PipelineError(
                "no objects left after converting polygons to lines"
            )
        self.progress(
            f"{name}: полигонов преобразовано в линии: {converted}, "
            f"линий сохранено: {kept}"
        )
        return writer.path

    def _lines_to_polygons(self, name, current, drop_others=False,
                           optional=False):
        """Замкнутые линии превращает в полигоны.

        Площадные дороги и площади OSM заданы замкнутым контуром, но
        драйвер отдаёт их линиями: слой с заливкой такой контур не рисует.
        Остальные геометрии переносятся без изменений, а с drop_others=True
        отбрасываются: площадный слой (ледники) должен состоять только из
        полигонов — разомкнутый контур ледника это ошибка данных, на карте
        он всё равно не рисуется, а в слое портит тип геометрии.

        ``optional`` — площадей может не быть законно (natural=strait
        обычно задан линией): шаг возвращает None, и рецепт
        заканчивается на уже сохранённых файлах без предупреждения.
        """
        from osgeo import ogr

        source = ogr.Open(str(current))
        if source is None:
            raise PipelineError(f"Cannot open {current}")
        layer = source.GetLayer(0)
        definition = layer.GetLayerDefn()
        spatial_ref = layer.GetSpatialRef()
        path = self._temp_path(name, "polygons")
        path.unlink(missing_ok=True)
        writer = _GpkgWriter(path, name, definition, spatial_ref,
                              cancel=self.cancel)
        converted = 0
        dropped = 0
        try:
            for feature in layer:
                if self.cancel is not None and converted % 500 == 0 and self.cancel.is_set():
                    raise InterruptedError("Preparation cancelled")
                geometry = feature.GetGeometryRef()
                polygon = _polygon_from_geometry(geometry)
                if polygon is not None:
                    converted += 1
                    writer.add(feature, polygon)
                    continue
                if drop_others and not _is_polygonal(geometry):
                    dropped += 1
                    continue
                writer.add(feature, None)
            writer.close()
        except Exception:
            writer.close(commit=False)
            raise
        finally:
            source = None
        if not writer.count:
            if optional:
                return None
            raise PipelineError("no objects left after converting lines to polygons")
        self.progress(f"{name}: converted {converted} closed lines to polygons")
        if dropped:
            self.progress(
                f"{name}: отброшено {dropped} объектов без полигональной геометрии"
            )
        return writer.path

    def _label_axis(self, name, current, main_flow=False, named_only=False):
        """Линия подписи вдоль полигона: свой алгоритм вместо скелета GRASS.

        named_only — считать линии только для объектов с именем: слой с
        линиями нужен лишь для подписей, а безымянному объекту подпись не
        показывают.
        """
        from osgeo import ogr

        from .label_line import label_line_geometry

        path = self.config.temp_dir / f"{name}_axis.gpkg"
        path.unlink(missing_ok=True)
        # Линия подписи — чистая функция геометрии слоя, поэтому при
        # повторной подготовке она берётся из кэша.
        key = label_cache.cache_key(self.config, name, current, main_flow)
        if label_cache.restore(self.config, key, path):
            self.progress(f"{name}: label lines restored from cache")
            return path
        source = ogr.Open(str(current))
        if source is None:
            raise PipelineError(f"Cannot open {current}")
        layer = source.GetLayer(0)
        definition = layer.GetLayerDefn()
        spatial_ref = layer.GetSpatialRef()
        writer = _GpkgWriter(
            path, name, definition, spatial_ref,
            geometry_type=ogr.wkbMultiLineString,
            cancel=self.cancel,
        )
        built = 0
        skipped = 0
        # Поля с названием объекта: без них подпись показать нечем, и линии
        # считать не нужно.
        name_fields = (
            _name_field_indexes(definition) if named_only else []
        )
        # Одинаковые названия у разных relation — дубликаты OSM. Второй
        # контур с тем же именем и почти той же геометрией пропускаем,
        # иначе на карте появляются две подписи друг над другом.
        seen = {}
        try:
            for feature in layer:
                if self.cancel is not None and built % 200 == 0 and self.cancel.is_set():
                    raise InterruptedError("Preparation cancelled")
                # Имя проверяется до чтения геометрии: у источника GeoJSON
                # она разбирается лениво, и у безымянного леса это самые
                # дорогие секунды шага.
                if named_only and not _has_name(feature, name_fields):
                    skipped += 1
                    continue
                geometry = feature.GetGeometryRef()
                if geometry is None or geometry.IsEmpty():
                    continue
                label_name = _label_name(feature)
                outline = None
                if label_name and _is_polygonal(geometry):
                    try:
                        outline = (geometry.GetEnvelope(), geometry.GetArea())
                    except Exception:  # noqa: BLE001 - битая геометрия не дубликат
                        outline = None
                    if outline is not None and any(
                            _same_outline(outline, other)
                            for other in seen.get(label_name, ())):
                        continue
                line = label_line_geometry(geometry, main_flow=main_flow)
                if line is None:
                    continue
                if outline is not None:
                    seen.setdefault(label_name, []).append(outline)
                # Шаблон проекта ждёт мультилинию, как у прежнего скелета.
                multi = ogr.Geometry(ogr.wkbMultiLineString)
                multi.AddGeometry(line)
                writer.add(feature, multi)
                built += 1
        except Exception:
            writer.close(commit=False)
            raise
        finally:
            source = None
        writer.close()
        if named_only and skipped:
            self.progress(
                f"{name}: безымянных объектов пропущено: {skipped}"
            )
        if not writer.count:
            if not named_only:
                raise PipelineError(f"{name}: no label lines built")
            # Имён нет — подписывать нечего.  Пустой слой всё равно нужен
            # шаблону, поэтому файл остаётся, но пустым.
            return writer.path
        label_cache.store(self.config, key, path)
        self.progress(f"{name}: label lines for {built} objects")
        return writer.path

    def _centroids(self, name, current):
        """Одна точка на объект; пустые геометрии пропускаются.

        native:centroids оставляет пустую линию в точечном слое: после
        fixgeometries коллекция точек превращается в MULTILINESTRING
        EMPTY, и GeoPackage предупреждает о несовпадении типа. Центроид
        здесь считается тем же OGR, но пустой результат не пишется.
        """
        from osgeo import ogr

        source = ogr.Open(str(current))
        if source is None:
            raise PipelineError(f"Cannot open {current}")
        layer = source.GetLayer(0)
        definition = layer.GetLayerDefn()
        spatial_ref = layer.GetSpatialRef()
        vector_dir = getattr(self.config, "vector_dir", None)
        base_path = (
            Path(vector_dir) / f"{name}.sqlite" if vector_dir else None
        )
        use_base = (
            base_path is not None
            and base_path.exists()
            and Path(current).resolve() != base_path.resolve()
        )
        base_geometries = None
        id_index = definition.GetFieldIndex("@id")
        path = self._temp_path(name, "centroids")
        path.unlink(missing_ok=True)
        writer = _GpkgWriter(
            path, name, definition, spatial_ref,
            geometry_type=ogr.wkbPoint, cancel=self.cancel,
        )
        try:
            for feature in layer:
                if (
                    self.cancel is not None
                    and writer.count % 500 == 0
                    and self.cancel.is_set()
                ):
                    raise InterruptedError("Preparation cancelled")
                geometry = feature.GetGeometryRef()
                point = _centroid_geometry(geometry)
                if point is None and use_base and id_index >= 0:
                    # fixgeometries обнуляет коллекции relation, хотя
                    # их центроид определён.  Берём исходную геометрию
                    # из базового слоя, сохранённого до fix().
                    key = feature.GetField(id_index)
                    if key:
                        if base_geometries is None:
                            base_geometries = _geometry_by_id(base_path)
                        point = _centroid_geometry(
                            base_geometries.get(str(key))
                        )
                if point is None:
                    continue
                writer.add(feature, point)
            writer.close()
        except Exception:
            writer.close(commit=False)
            path.unlink(missing_ok=True)
            raise
        finally:
            source = None
        if not writer.count:
            raise PipelineError("no centroids built")
        return path

    def _split_layer(self, name, current, fields=None):
        """Делит слой на три группы по значению тега layer.

        Фильтр по слою уходит в GDAL, и каждая группа сразу пишется в
        SQLite.  Промежуточный GeoPackage со всей копией слоя стоил
        дороже самого деления: его приходилось читать трижды.
        """
        from osgeo import ogr

        source = ogr.Open(str(current))
        if source is None:
            raise PipelineError(f"Cannot open {current}")
        layer = source.GetLayer(0)
        has_layer = layer.GetLayerDefn().GetFieldIndex("layer") >= 0
        source = None
        groups = (
            ("", '(CAST("layer" AS INTEGER) = 0 OR "layer" IS NULL)'),
            ("layer_1", 'CAST("layer" AS INTEGER) > 0'),
            ("layer_-1", 'CAST("layer" AS INTEGER) < 0'),
        )
        if not has_layer:
            groups = (("", None),)
        base_path = None
        for suffix, where in groups:
            layer_name = name if not suffix else f"{name}_{suffix}"
            destination = (
                self.config.vector_dir / f"{layer_name}.sqlite"
            )
            save_vector(
                current, destination, layer_name,
                fields=fields, where=where,
            )
            if not _layer_has_features(destination):
                destination.unlink(missing_ok=True)
                continue
            if not suffix:
                base_path = destination
            self.progress(f"{name}: saved {suffix or 'base'} layer")
        if base_path is None:
            raise PipelineError("no features left after splitting by layer")
        return base_path


def _ring_points(line):
    """Кольцо замкнутой линии; None, если линия не замкнута."""
    from osgeo import ogr

    count = line.GetPointCount()
    if count < 4:
        return None
    first = line.GetPoint(0)
    last = line.GetPoint(count - 1)
    if abs(first[0] - last[0]) > 1e-9 or abs(first[1] - last[1]) > 1e-9:
        return None
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for index in range(count):
        x, y = line.GetPoint(index)[:2]
        ring.AddPoint_2D(x, y)
    return ring


def _ring_is_clockwise(ring):
    """Направление линейного кольца OGR по знаку площади.

    ``IsClockwise`` считает тот же знак в C++: на кольце страны из 73 тыс.
    точек проверка через ``GetPoint`` занимала секунды и держала GIL,
    пока другие слои ждали.  Для вырожденных колец остаётся прежний
    расчёт: у пустого кольца ``IsClockwise`` отвечает ``True``.
    """
    count = ring.GetPointCount()
    if count >= 4:
        return bool(ring.IsClockwise())
    area = 0.0
    for index in range(count - 1):
        x1, y1 = ring.GetPoint(index)[:2]
        x2, y2 = ring.GetPoint(index + 1)[:2]
        area += x1 * y2 - x2 * y1
    if count > 1:
        x1, y1 = ring.GetPoint(count - 1)[:2]
        x2, y2 = ring.GetPoint(0)[:2]
        area += x1 * y2 - x2 * y1
    return area < 0


def _oriented_ring(ring, clockwise):
    """Копия кольца OGR в нужном направлении."""
    from osgeo import ogr

    if _ring_is_clockwise(ring) == clockwise:
        return ring.Clone()
    count = ring.GetPointCount()
    if count < 4:
        # Вырожденное кольцо: точек мало, прежний обход короче.
        result = ogr.Geometry(ogr.wkbLinearRing)
        for index in range(count - 1, -1, -1):
            x, y = ring.GetPoint(index)[:2]
            result.AddPoint_2D(x, y)
        return result
    # Разворот через WKB: GetPoints — один вызов вместо GetPoint на
    # каждую точку.  На кольце страны из 73 тыс. точек цикл вызовов
    # занимал секунды, пока другие слои держали GIL.  Координаты
    # остаются двумерными, как у AddPoint_2D.
    import struct
    from array import array

    points = ring.GetPoints()
    flat = array("d")
    for x, y, *_rest in reversed(points):
        flat.append(x)
        flat.append(y)
    wkb = (
        b"\x01"
        + struct.pack("<II", ogr.wkbLineString, len(points))
        + flat.tobytes()
    )
    line = ogr.CreateGeometryFromWkb(wkb)
    if line is not None:
        try:
            polygon = ogr.ForceToPolygon(line)
        except Exception:  # noqa: BLE001 - ниже прежний путь
            polygon = None
        if polygon is not None and polygon.GetGeometryCount() == 1:
            return polygon.GetGeometryRef(0).Clone()
    result = ogr.Geometry(ogr.wkbLinearRing)
    for index in range(count - 1, -1, -1):
        x, y = ring.GetPoint(index)[:2]
        result.AddPoint_2D(x, y)
    return result


def _oriented_ogr_geometry(geometry):
    """Полигон с нормализованными кольцами; None — менять нечего."""
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    name = geometry.GetGeometryName()
    if name not in ("POLYGON", "MULTIPOLYGON"):
        return None
    if name == "POLYGON":
        polygons = [geometry]
    else:
        polygons = [
            geometry.GetGeometryRef(index)
            for index in range(geometry.GetGeometryCount())
        ]
    # Обычный случай — кольца уже ориентированы: только проверяем их.
    # Раньше здесь для каждого полигона собиралась новая геометрия,
    # даже если она тут же выбрасывалась.
    changed = False
    for polygon in polygons:
        for index in range(polygon.GetGeometryCount()):
            ring = polygon.GetGeometryRef(index)
            if _ring_is_clockwise(ring) != (index > 0):
                changed = True
                break
        if changed:
            break
    if not changed:
        return None
    result = []
    for polygon in polygons:
        rings = []
        for index in range(polygon.GetGeometryCount()):
            ring = polygon.GetGeometryRef(index)
            clockwise = index > 0
            if _ring_is_clockwise(ring) != clockwise:
                ring = _oriented_ring(ring, clockwise)
            rings.append(ring)
        oriented = ogr.Geometry(ogr.wkbPolygon)
        for ring in rings:
            oriented.AddGeometry(ring)
        result.append(oriented)
    if name == "POLYGON":
        return result[0]
    multiple = ogr.Geometry(ogr.wkbMultiPolygon)
    for polygon in result:
        multiple.AddGeometry(polygon)
    return multiple


def _closed_ring_multipolygon(geometry):
    """MultiPolygon только из замкнутых колец линейной геометрии.

    Разомкнутые части пропускаются: площадь из них не собрать, а для
    подписи достаточно любого замкнутого контура. Кольца ориентируются
    против часовой стрелки: шаблон ставит подпись слева от границы, то
    есть внутри полигона.
    """
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    multiple = ogr.Geometry(ogr.wkbMultiPolygon)

    def add(line):
        ring = _ring_points(line)
        if ring is None:
            return False
        polygon = ogr.Geometry(ogr.wkbPolygon)
        polygon.AddGeometry(_oriented_ring(ring, clockwise=False))
        multiple.AddGeometry(polygon)
        return True

    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        return multiple if add(geometry) else None
    if name == "MULTILINESTRING":
        found = False
        for index in range(geometry.GetGeometryCount()):
            found = add(geometry.GetGeometryRef(index)) or found
        return multiple if found else None
    return None


def _open_line_multipolygon(geometry):
    """Тонкий полигон вдоль открытой линии для подписи по периметру."""
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    try:
        buffered = geometry.Buffer(OPEN_BORDER_BUFFER_DEGREES)
    except Exception:
        return None
    if buffered is None or buffered.IsEmpty():
        return None
    if buffered.GetGeometryName() == "POLYGON":
        buffered = ogr.ForceToMultiPolygon(buffered)
    if buffered is None or buffered.GetGeometryName() != "MULTIPOLYGON":
        return None
    return buffered


def _admin_feature_tags(feature, entry):
    """Имя отношения для линии границы по её ``@id``."""
    index = feature.GetFieldIndex("@id")
    if index < 0:
        return None
    value = str(feature.GetField(index) or "")
    kind, _, identifier = value.partition("/")
    if not identifier.isdigit():
        return None
    key = "ways" if kind == "way" else "relations" if kind == "relation" else ""
    tags = entry.get(key, {}).get(int(identifier)) if key else None
    return _admin_name_values(tags)


def _admin_name_values(tags):
    """Поля name* из тегов отношения в именах колонок SQLite."""
    names = {
        osm_convert.sqlite_field_name(name): value
        for name, value in (tags or {}).items()
        if name == "name" or name.startswith("name:")
    }
    return names or None


def _values_key(values):
    """Ключ группировки по одинаковым значениям name*."""
    return tuple(sorted((values or {}).items()))


def _admin_feature_relations(feature, entry):
    """Все отношения admin_level, в которые входит линия.

    У общей границы две страны: ``@id`` одной линии принадлежит обоим
    отношениям, поэтому одного первого имени недостаточно.
    """
    index = feature.GetFieldIndex("@id")
    if index < 0:
        return []
    value = str(feature.GetField(index) or "")
    kind, _, identifier = value.partition("/")
    if not identifier.isdigit():
        return []
    identifier = int(identifier)
    if kind == "way":
        relations = entry.get("way_relations", {}).get(identifier)
        if relations:
            seen = set()
            unique = []
            for relation_id, tags in relations:
                key = (relation_id, _values_key(
                    {
                        name: value for name, value in tags.items()
                        if name == "name" or name.startswith("name:")
                    }
                ))
                if key in seen:
                    continue
                seen.add(key)
                unique.append((relation_id, tags))
            return unique
        tags = entry.get("ways", {}).get(identifier)
        return [(None, tags)] if tags else []
    if kind == "relation":
        tags = entry.get("relations", {}).get(identifier)
        return [(identifier, tags)] if tags else []
    return []


def _feature_relation_ids(feature, entry):
    """id отношений, в которые входит объект слоя границы."""
    return {
        relation_id
        for relation_id, _tags in _admin_feature_relations(feature, entry)
        if relation_id is not None
    }


def _feature_is_relation(feature):
    """Объект слоя названий представляет само отношение, а не его way."""
    index = feature.GetFieldIndex("@id")
    if index < 0:
        return False
    return str(feature.GetField(index) or "").startswith("relation/")


def _feature_is_open_border(feature):
    """Полоса, построенная вдоль открытого участка границы."""
    index = feature.GetFieldIndex("open_border")
    return index >= 0 and str(feature.GetField(index) or "") == "yes"


def _feature_name_key(feature):
    """Ключ по полям name* готового объекта слоя названий."""
    definition = feature.GetDefnRef()
    values = {}
    for index in range(definition.GetFieldCount()):
        name = definition.GetFieldDefn(index).GetName()
        if name == "name" or name.startswith("name:"):
            value = feature.GetField(index)
            if value not in (None, ""):
                values[name] = value
    return _values_key(values) if values else None


def _normalized_name(value):
    """Нормализованное имя для сравнения сторон границы."""
    return re.sub(r"[^0-9a-z]+", " ", str(value).casefold()).strip()


def _admin_name_matches(value, tags):
    """Совпадает ли значение left/right с названием отношения."""
    side = _normalized_name(value)
    if not side:
        return False
    for key in (
        "name:en", "int_name", "name", "name:ru", "name:tk", "name:kk",
    ):
        candidate = tags.get(key)
        if not candidate:
            continue
        candidate = _normalized_name(candidate)
        if not candidate:
            continue
        if side == candidate:
            return True
        if (
            candidate.startswith(side + " ")
            or side.startswith(candidate + " ")
        ):
            return True
    return False


def _admin_border_side(feature, tags):
    """Сторона линии, принадлежащая отношению: 1 — левая, -1 — правая."""
    for field, sign in (
        ("left:country", 1), ("right:country", -1),
        ("left:province", 1), ("right:province", -1),
    ):
        index = feature.GetFieldIndex(field)
        if index < 0:
            continue
        value = feature.GetField(index)
        if value and _admin_name_matches(value, tags):
            return sign
    return 0


def _feature_is_maritime(feature):
    """Признак ``maritime=yes`` у линии границы."""
    index = feature.GetFieldIndex("maritime")
    return index >= 0 and str(feature.GetField(index) or "") == "yes"


def _land_point_is_foreign(point, relation_id, country_polygons):
    """Лежит ли точка берега внутри замкнутого контура другого отношения."""
    from qgis.core import QgsGeometry

    if relation_id is None or not country_polygons:
        return False
    geometry = QgsGeometry.fromPointXY(point)
    for other_id, polygon in country_polygons:
        if other_id == relation_id:
            continue
        try:
            if not polygon.boundingBox().contains(point):
                continue
            if polygon.contains(geometry):
                return True
        except Exception:  # noqa: BLE001 - сторона не критична
            continue
    return False


def _relation_land_side(geometry, land, relation_id=None,
                        country_polygons=()):
    """Сторона морской границы, на которой лежит ближайшая суша.

    У морской границы страна всегда обращена к своему берегу. Направление
    way в OSM произвольно, поэтому сторона определяется по береговой линии
    и островам: для каждого отрезка берётся ближайшая к его середине точка
    суши. Длинные отрезки весят больше — на них обычно и ставится подпись.

    Если ближайший берег принадлежит другому отношению (например, граница
    Кореи проходит ближе к японской Цусиме), сторона меняется на
    противоположную: страна находится не на стороне чужого берега.
    """
    from qgis.core import QgsGeometry, QgsPointXY

    left = 0.0
    right = 0.0
    for part in _line_parts(geometry):
        count = part.GetPointCount()
        for index in range(1, count):
            x1, y1 = part.GetPoint(index - 1)[:2]
            x2, y2 = part.GetPoint(index)[:2]
            dx = x2 - x1
            dy = y2 - y1
            length = (dx * dx + dy * dy) ** 0.5
            if length <= 0:
                continue
            midpoint = QgsGeometry.fromPointXY(
                QgsPointXY((x1 + x2) / 2, (y1 + y2) / 2)
            )
            try:
                nearest = land.nearestPoint(midpoint)
            except Exception:  # noqa: BLE001 - сторона не критична
                continue
            if nearest is None or nearest.isEmpty():
                continue
            point = nearest.asPoint()
            cross = dx * (point.y() - y1) - dy * (point.x() - x1)
            if _land_point_is_foreign(
                point, relation_id, country_polygons
            ):
                cross = -cross
            if cross > 0:
                left += length
            elif cross < 0:
                right += length
    if abs(left - right) < 1e-12:
        return 0
    return 1 if left > right else -1


def _offset_line_multipolygon(geometry, side):
    """Тонкая полоса вдоль линии, сдвинутая в сторону страны."""
    from osgeo import ogr
    from qgis.core import QgsGeometry

    if geometry is None or geometry.IsEmpty():
        return None
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        parts = [geometry]
    elif name == "MULTILINESTRING":
        parts = [
            geometry.GetGeometryRef(index)
            for index in range(geometry.GetGeometryCount())
        ]
    else:
        return None
    result = ogr.Geometry(ogr.wkbMultiPolygon)
    for part in parts:
        line = QgsGeometry.fromWkt(part.ExportToWkt())
        if line.isEmpty():
            continue
        try:
            offset = line.offsetCurve(
                side * OPEN_BORDER_SIDE_DEGREES, 8,
                QgsGeometry.JoinStyleRound, QgsGeometry.EndCapStyle.Flat,
            )
        except Exception:  # noqa: BLE001 - полоса не критична
            continue
        if offset is None or offset.isEmpty():
            continue
        buffered = offset.buffer(OPEN_BORDER_BUFFER_DEGREES, 8)
        if buffered is None or buffered.isEmpty():
            continue
        polygon = ogr.CreateGeometryFromWkb(bytes(buffered.asWkb()))
        if polygon is None:
            continue
        if polygon.GetGeometryName() == "POLYGON":
            result.AddGeometry(polygon)
        elif polygon.GetGeometryName() == "MULTIPOLYGON":
            for index in range(polygon.GetGeometryCount()):
                result.AddGeometry(
                    polygon.GetGeometryRef(index).Clone()
                )
    return result if result.GetGeometryCount() else None


def _oriented_line_geometry(geometry, side):
    """Линия границы, направленная так, чтобы страна была слева.

    ``side`` — результат :func:`_admin_border_side`: 1 — страна слева от
    исходного направления, -1 — справа.  Для -1 части разворачиваются:
    правило шаблона с ``AboveLine`` ставит подпись слева от линии, то есть
    на стороне страны.
    """
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        parts = [geometry]
    elif name == "MULTILINESTRING":
        parts = [
            geometry.GetGeometryRef(index)
            for index in range(geometry.GetGeometryCount())
        ]
    else:
        return None
    result = ogr.Geometry(ogr.wkbMultiLineString)
    for part in parts:
        count = part.GetPointCount()
        if count < 2:
            continue
        line = ogr.Geometry(ogr.wkbLineString)
        indexes = range(count - 1, -1, -1) if side < 0 else range(count)
        for index in indexes:
            x, y = part.GetPoint(index)[:2]
            line.AddPoint_2D(x, y)
        result.AddGeometry(line)
    return result if result.GetGeometryCount() else None


def _merge_lines(lines):
    """Собирает части в один MultiLineString без GEOS-объединения.

    ``unaryUnion`` здесь нельзя: он может развернуть части, и тогда
    страна окажется уже не слева от линии.
    """
    from osgeo import ogr

    merged = ogr.Geometry(ogr.wkbMultiLineString)
    for line in lines:
        if line is None:
            continue
        name = line.GetGeometryName()
        if name == "LINESTRING":
            merged.AddGeometry(line.Clone())
        elif name == "MULTILINESTRING":
            for index in range(line.GetGeometryCount()):
                merged.AddGeometry(
                    line.GetGeometryRef(index).Clone()
                )
    return merged if merged.GetGeometryCount() else None


def _merge_polygons(polygons):
    """Собирает части в один MultiPolygon без GEOS-объединения."""
    from osgeo import ogr

    merged = ogr.Geometry(ogr.wkbMultiPolygon)
    for polygon in polygons:
        if polygon is None:
            continue
        name = polygon.GetGeometryName()
        if name == "POLYGON":
            merged.AddGeometry(polygon.Clone())
        elif name == "MULTIPOLYGON":
            for index in range(polygon.GetGeometryCount()):
                merged.AddGeometry(
                    polygon.GetGeometryRef(index).Clone()
                )
    return merged if merged.GetGeometryCount() else None


_OPL_ESCAPE = re.compile(r"%([0-9a-fA-F]+)%")


def _unescape_opl(value):
    """Декодирует значение OPL.

    osmium кодирует спецсимволы и любые не-ASCII символы как
    ``%<hex>%``: пробел — ``%20%``, «日» — ``%65e5%``. Код символа
    шестнадцатеричный и может занимать больше двух цифр, поэтому
    двухзначный шаблон портил не-ASCII имена.
    """
    def decode(match):
        try:
            return chr(int(match.group(1), 16))
        except (ValueError, OverflowError):
            return match.group(0)

    return _OPL_ESCAPE.sub(decode, value)


def _bbox_geometry(bbox):
    """Геометрия охвата для проверки членов отношений."""
    from osgeo import ogr

    return ogr.CreateGeometryFromWkt(
        "POLYGON (("
        f"{bbox.lon_min} {bbox.lat_min},"
        f"{bbox.lon_max} {bbox.lat_min},"
        f"{bbox.lon_max} {bbox.lat_max},"
        f"{bbox.lon_min} {bbox.lat_max},"
        f"{bbox.lon_min} {bbox.lat_min}"
        "))"
    )


def _line_parts(geometry):
    """Части линии или мультилинии."""
    if geometry is None or geometry.IsEmpty():
        return []
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        return [geometry]
    if name == "MULTILINESTRING":
        return [
            geometry.GetGeometryRef(index)
            for index in range(geometry.GetGeometryCount())
        ]
    return []


def _endpoint_key(point):
    return (round(point[0], 7), round(point[1], 7))


def _way_id_from_value(value):
    kind, _, identifier = str(value or "").partition("/")
    if kind == "way" and identifier.isdigit():
        return int(identifier)
    return None


def _line_feature_ids(path):
    """Идентификаторы ``@id`` уже записанных линий."""
    from osgeo import ogr

    try:
        dataset = ogr.Open(str(path))
    except Exception:  # noqa: BLE001 - gdal.UseExceptions() бросает сюда
        return set()
    if dataset is None:
        return set()
    layer = dataset.GetLayer(0)
    index = layer.GetLayerDefn().GetFieldIndex("@id")
    if index < 0:
        dataset = None
        return set()
    result = set()
    for feature in layer:
        value = feature.GetField(index)
        if value:
            result.add(str(value))
    dataset = None
    return result


def _line_way_ids(path):
    """id way из ``@id`` уже записанных линий."""
    return {
        way_id for way_id in (
            _way_id_from_value(value) for value in _line_feature_ids(path)
        ) if way_id is not None
    }


def _admin_relation_ids_for_ways(entry, way_ids):
    """id отношений, в которые входят заданные way.

    По размеченным линиям выреза видно, какие отношения здесь вообще
    представлены.  Границы остальных лежат за пределами охвата, и
    тянуть их члены через ``osmium getid`` не нужно.
    """
    result = set()
    way_relations = (entry or {}).get("way_relations", {})
    for way_id in way_ids:
        for relation_id, _tags in way_relations.get(way_id, ()):
            if relation_id is not None:
                result.add(relation_id)
    return result


def _line_geometry_union(paths):
    """Объединение линий нескольких слоёв без повторяющихся участков."""
    from osgeo import ogr
    from qgis.core import QgsGeometry

    geometries = []
    for path in paths:
        if not Path(path).exists():
            continue
        dataset = ogr.Open(str(path))
        if dataset is None:
            continue
        layer = dataset.GetLayer(0)
        for feature in layer:
            for part in _line_parts(feature.GetGeometryRef()):
                geometries.append(QgsGeometry.fromWkt(part.ExportToWkt()))
        dataset = None
    if not geometries:
        return None
    merged = (
        geometries[0] if len(geometries) == 1
        else QgsGeometry.unaryUnion(geometries)
    )
    if merged is None or merged.isEmpty():
        return None
    return ogr.CreateGeometryFromWkb(bytes(merged.asWkb()))


def _line_endpoint_entries(path):
    """Начала и концы размеченных линий вместе с их полями."""
    from osgeo import ogr

    if not Path(path).exists():
        return []
    dataset = ogr.Open(str(path))
    if dataset is None:
        return []
    layer = dataset.GetLayer(0)
    definition = layer.GetLayerDefn()
    field_names = [
        definition.GetFieldDefn(index).GetName()
        for index in range(definition.GetFieldCount())
    ]
    entries = []
    for feature in layer:
        values = {
            name: feature.GetField(name) for name in field_names
        }
        for part in _line_parts(feature.GetGeometryRef()):
            count = part.GetPointCount()
            if count < 2:
                continue
            entries.append({
                "start": _endpoint_key(part.GetPoint(0)),
                "end": _endpoint_key(part.GetPoint(count - 1)),
                "values": values,
                "way_id": _way_id_from_value(values.get("@id")),
            })
    dataset = None
    return entries


def _opl_line_geometries(text):
    """Линии из вывода ``osmium getid -r -f opl``."""
    from osgeo import ogr

    nodes = {}
    ways = {}
    for line in (text or "").splitlines():
        if line.startswith("n"):
            match = re.match(r"n(\d+)", line)
            point = re.search(r" x([-0-9.]+) y([-0-9.]+)", line)
            if match and point:
                nodes[int(match.group(1))] = (
                    float(point.group(1)), float(point.group(2))
                )
        elif line.startswith("w"):
            match = re.match(r"w(\d+)", line)
            refs = re.search(r" N([^ ]+)", line)
            if match and refs:
                ways[int(match.group(1))] = [
                    int(item[1:]) for item in refs.group(1).split(",")
                    if item.startswith("n") and item[1:].isdigit()
                ]
    result = {}
    for way_id, refs in ways.items():
        points = [nodes[ref] for ref in refs if ref in nodes]
        if len(points) < 2:
            continue
        geometry = ogr.Geometry(ogr.wkbLineString)
        for x, y in points:
            geometry.AddPoint_2D(x, y)
        result[way_id] = geometry
    return result


def _reverse_line(geometry):
    """Разворачивает линию или все части мультилинии."""
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        points = [
            geometry.GetPoint(index)[:2]
            for index in range(geometry.GetPointCount() - 1, -1, -1)
        ]
        result = ogr.Geometry(ogr.wkbLineString)
        for x, y in points:
            result.AddPoint_2D(x, y)
        return result
    if name == "MULTILINESTRING":
        result = ogr.Geometry(ogr.wkbMultiLineString)
        for part in _line_parts(geometry):
            reversed_part = _reverse_line(part)
            if reversed_part is not None:
                result.AddGeometry(reversed_part)
        return result
    return None


def _way_relation_ids(entry, way_id):
    return {
        relation_id
        for relation_id, _ in entry.get("way_relations", {}).get(way_id, ())
        if relation_id is not None
    }


def _member_border_values(geometry, way_id, level, entry, entries):
    """Ориентирует участок по соседу и копирует его стороны."""
    if geometry is None or geometry.IsEmpty():
        return None, {}
    parts = _line_parts(geometry)
    if not parts:
        return None, {}
    start = _endpoint_key(parts[0].GetPoint(0))
    end = _endpoint_key(parts[-1].GetPoint(
        parts[-1].GetPointCount() - 1
    ))
    relation_ids = _way_relation_ids(entry, way_id)
    best = None
    best_score = -1
    best_reverse = False
    for neighbour in entries:
        if neighbour.get("way_id") == way_id:
            continue
        n_start = neighbour["start"]
        n_end = neighbour["end"]
        if start == n_end or end == n_start:
            reverse = False
        elif start == n_start or end == n_end:
            reverse = True
        else:
            continue
        values = neighbour["values"]
        score = 0
        if values.get("left:country") or values.get("right:country"):
            score += 4
        if (
            values.get("left:province")
            or values.get("right:province")
        ):
            score += 2
        if relation_ids & _way_relation_ids(entry, neighbour.get("way_id")):
            score += 3
        if score > best_score:
            best = neighbour
            best_score = score
            best_reverse = reverse
    if best is None:
        tags = entry.get("ways", {}).get(way_id) or {}
        values = {}
        if tags.get("name"):
            values["name"] = tags["name"]
        return geometry, values
    if best_reverse:
        geometry = _reverse_line(geometry)
    return geometry, dict(best["values"])


def _append_border_feature(path, geometry, values, multiline):
    """Дописывает линию в слой границы, не меняя его схему."""
    from osgeo import ogr

    dataset = ogr.Open(str(path), 1)
    if dataset is None:
        return
    layer = dataset.GetLayer(0)
    definition = layer.GetLayerDefn()
    field_indexes = {
        definition.GetFieldDefn(index).GetName(): index
        for index in range(definition.GetFieldCount())
    }
    target_type = layer.GetGeomType()
    single_target = target_type in (
        ogr.wkbLineString, ogr.wkbLineString25D,
    )
    multi_target = target_type in (
        ogr.wkbMultiLineString, ogr.wkbMultiLineString25D,
    )
    if multiline and not single_target:
        if geometry.GetGeometryName() == "LINESTRING":
            multi = ogr.Geometry(ogr.wkbMultiLineString)
            multi.AddGeometry(geometry.Clone())
            geometries = [multi]
        else:
            geometries = [geometry]
    elif geometry.GetGeometryName() == "MULTILINESTRING":
        geometries = [
            part.Clone() for part in _line_parts(geometry)
        ]
    else:
        geometries = [geometry]
    if multi_target and not multiline:
        wrapped = []
        for item in geometries:
            if item.GetGeometryName() == "LINESTRING":
                multi = ogr.Geometry(ogr.wkbMultiLineString)
                multi.AddGeometry(item.Clone())
                wrapped.append(multi)
            else:
                wrapped.append(item)
        geometries = wrapped
    layer.StartTransaction()
    try:
        for item in geometries:
            feature = ogr.Feature(definition)
            for name, value in values.items():
                index = field_indexes.get(name)
                if index is None or value in (None, ""):
                    continue
                feature.SetField(index, value)
            feature.SetGeometry(item)
            layer.CreateFeature(feature)
        layer.CommitTransaction()
    except Exception:
        try:
            layer.RollbackTransaction()
        except Exception:  # noqa: BLE001 - транзакция уже закрыта
            pass
        raise
    dataset = None


def _admin_relation_entry(names, level, relation_id, way_ids, tags):
    """Добавляет отношение admin_level в карту названий границ."""
    if level not in ("2", "4"):
        return
    # Исторические и спорные границы не показываются на карте. Без
    # этой проверки их участки снова попадали бы в линии через
    # _admin_border_members, даже если запрос их уже исключил.
    if tags.get("boundary") in ("historic", "disputed"):
        return
    if tags.get("disputed") == "yes":
        return
    entry = names.setdefault(level, {
        "ways": {}, "relations": {}, "way_relations": {}, "fields": set(),
    })
    entry["relations"][relation_id] = tags
    for way_id in way_ids:
        entry["ways"].setdefault(way_id, tags)
        entry["way_relations"].setdefault(way_id, []).append(
            (relation_id, tags)
        )
    for key in tags:
        if key == "name" or key.startswith("name:"):
            entry["fields"].add(osm_convert.sqlite_field_name(key))


def _admin_entries_from_relations(relations):
    """Карта названий из отношений, уже разобранных при чтении PBF.

    ``relations`` — ``уровень -> {id: (члены, теги)}``; члены в формате
    ``(вид, id, роль)``.  Теги читаются тем же разбором, что и OPL, но
    второй проход osmium по выгрузке не нужен.
    """
    names = {}
    for level, items in (relations or {}).items():
        for relation_id, (members, tags) in items.items():
            way_ids = [
                ref for kind, ref, _role in members if kind == "w"
            ]
            _admin_relation_entry(
                names, level, relation_id, way_ids, tags
            )
    return names


def _parse_admin_relation_tags(text):
    """Теги и члены отношений admin_level из вывода osmium в OPL."""
    parsed = []
    for line in (text or "").splitlines():
        if not line.startswith("r"):
            continue
        tags = {}
        members = []
        for token in line.split(" ")[1:]:
            if token.startswith("T"):
                for item in token[1:].split(","):
                    key, separator, value = item.partition("=")
                    if separator and key:
                        tags[_unescape_opl(key)] = _unescape_opl(value)
            elif token.startswith("M"):
                members.extend(
                    int(value) for value in re.findall(r"w(\d+)@", token)
                )
        level = tags.get("admin_level", "")
        if level not in ("2", "4"):
            continue
        parsed.append((level, _osm_id(line), members, tags))
    names = {}
    for level, relation_id, members, tags in parsed:
        _admin_relation_entry(names, level, relation_id, members, tags)
    return names


def _osm_id(line):
    """Числовой id из первого поля строки OPL (``r60189``)."""
    match = re.match(r"[rnw](\d+)", line or "")
    return int(match.group(1)) if match else None


def _merge_admin_relation_tags(target, source):
    """Дополняет теги отношений при чтении нескольких PBF."""
    for level, entry in (source or {}).items():
        current = target.setdefault(
            level, {
                "ways": {}, "relations": {}, "way_relations": {},
                "fields": set(),
            }
        )
        for key in ("ways", "relations"):
            for identifier, tags in entry.get(key, {}).items():
                current[key].setdefault(identifier, tags)
        for identifier, relations in entry.get("way_relations", {}).items():
            current["way_relations"].setdefault(identifier, []).extend(
                relations
            )
        current["fields"].update(entry.get("fields", ()))


def _is_polygonal(geometry):
    """Полигон или мультиполигон (непустой)."""
    return (
        geometry is not None
        and not geometry.IsEmpty()
        and geometry.GetGeometryName() in ("POLYGON", "MULTIPOLYGON")
    )


def _centroid_geometry(geometry):
    """Точка-центроид геометрии; None, если центроид пустой."""
    if geometry is None or geometry.IsEmpty():
        return None
    try:
        point = geometry.Centroid()
    except Exception:
        point = None
    if point is None or point.IsEmpty():
        return None
    return point


def _geometry_by_id(path):
    """Геометрии слоя по ``@id`` для восстановления после fix()."""
    from osgeo import ogr

    result = {}
    try:
        dataset = ogr.Open(str(path))
    except Exception:  # noqa: BLE001 - gdal.UseExceptions() бросает сюда
        return result
    if dataset is None:
        return result
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return result
        index = layer.GetLayerDefn().GetFieldIndex("@id")
        if index < 0:
            return result
        for feature in layer:
            key = feature.GetField(index)
            geometry = feature.GetGeometryRef()
            if key and geometry is not None and not geometry.IsEmpty():
                result[str(key)] = geometry.Clone()
    finally:
        dataset = None
    return result


def _difference_lines(geometry, overlay_geometries):
    """Разность линии с объединением пересекающихся полигонов.

    Повторяет шаги ``native:difference``: полигоны overlay объединяются
    GEOS-функцией unary union, затем из линии вычитается результат.
    Прямой вызов OGR дешевле алгоритма QGIS: overlay не перечитывается
    на каждый объект и не создаётся промежуточный слой.
    """
    from osgeo import ogr

    polygons = ogr.Geometry(ogr.wkbMultiPolygon)
    for other in overlay_geometries:
        name = other.GetGeometryName()
        if name == "POLYGON":
            polygons.AddGeometry(other)
        elif name == "MULTIPOLYGON":
            for index in range(other.GetGeometryCount()):
                polygons.AddGeometry(other.GetGeometryRef(index))
        else:
            raise TypeError(f"unexpected overlay geometry: {name}")
    merged = polygons.UnionCascaded()
    return _difference_result(geometry.Difference(merged))


def _difference_result(geometry):
    """Линейный результат разности в MultiLineString, как у QGIS."""
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        result = ogr.Geometry(ogr.wkbMultiLineString)
        result.AddGeometry(geometry.Clone())
        return result
    if name == "MULTILINESTRING":
        return geometry.Clone()
    if name != "GEOMETRYCOLLECTION":
        # QGIS оставляет из коллекции только линейные части.
        return None
    result = ogr.Geometry(ogr.wkbMultiLineString)
    _add_line_parts(geometry, result)
    if result.GetGeometryCount() == 0:
        return None
    return result


def _add_line_parts(geometry, result):
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        result.AddGeometry(geometry.Clone())
    elif name in ("MULTILINESTRING", "GEOMETRYCOLLECTION"):
        for index in range(geometry.GetGeometryCount()):
            _add_line_parts(geometry.GetGeometryRef(index), result)


def _promote_geometry(geometry, target_type):
    """Геометрия в мульти-тип, который выдаёт ``native:difference``.

    QGIS возвращает результат разности линий как MultiLineString,
    площадей — как MultiPolygon, даже если объект не пересекался с
    overlay.  При склейке результата с нетронутыми объектами тип надо
    привести к тому же виду, иначе итоговый слой станет смешанным.
    """
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    if target_type in (ogr.wkbUnknown, ogr.wkbGeometryCollection):
        return geometry.Clone()
    name = geometry.GetGeometryName()
    expected = {
        ogr.wkbMultiLineString: "MULTILINESTRING",
        ogr.wkbMultiPolygon: "MULTIPOLYGON",
        ogr.wkbMultiPoint: "MULTIPOINT",
        ogr.wkbLineString: "LINESTRING",
        ogr.wkbPolygon: "POLYGON",
        ogr.wkbPoint: "POINT",
    }.get(target_type)
    if expected is None or name == expected:
        return geometry.Clone()
    multi = {
        "LINESTRING": (ogr.wkbMultiLineString, ogr.wkbLineString),
        "POLYGON": (ogr.wkbMultiPolygon, ogr.wkbPolygon),
        "POINT": (ogr.wkbMultiPoint, ogr.wkbPoint),
    }.get(name)
    if multi is None:
        return geometry.Clone()
    multi_type, single_type = multi
    if geometry.GetGeometryType() != single_type:
        return geometry.Clone()
    result = ogr.Geometry(multi_type)
    result.AddGeometry(geometry.Clone())
    return result


def _multi_type_for_layer(path):
    """Мульти-тип, соответствующий семейству геометрий слоя."""
    from osgeo import ogr

    polygons, lines = _layer_geometry_families(path)
    if polygons and not lines:
        return ogr.wkbMultiPolygon
    if lines and not polygons:
        return ogr.wkbMultiLineString
    return ogr.wkbUnknown


def _line_parts(geometry):
    """Линейные части геометрии; у полигонов — их границы."""
    if geometry is None or geometry.IsEmpty():
        return []
    name = geometry.GetGeometryName()
    if name in ("POLYGON", "MULTIPOLYGON"):
        return _line_parts(geometry.Boundary())
    if name == "LINESTRING":
        return [geometry.Clone()]
    if name == "MULTILINESTRING":
        return [
            geometry.GetGeometryRef(index).Clone()
            for index in range(geometry.GetGeometryCount())
        ]
    if name == "GEOMETRYCOLLECTION":
        parts = []
        for index in range(geometry.GetGeometryCount()):
            parts.extend(_line_parts(geometry.GetGeometryRef(index)))
        return parts
    return []


def _polygon_from_geometry(geometry):
    """Полигон из замкнутой линии.

    None, если геометрия не является замкнутой линией: полигоны и точки
    остаются без изменений.
    """
    from osgeo import ogr

    if geometry is None or geometry.IsEmpty():
        return None
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        ring = _ring_points(geometry)
        if ring is None:
            return None
        polygon = ogr.Geometry(ogr.wkbPolygon)
        polygon.AddGeometry(ring)
        return polygon
    if name == "MULTILINESTRING":
        rings = []
        for index in range(geometry.GetGeometryCount()):
            ring = _ring_points(geometry.GetGeometryRef(index))
            if ring is None:
                return None
            rings.append(ring)
        if not rings:
            return None
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        for ring in rings:
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(ring)
            multi.AddGeometry(polygon)
        return multi
    return None


# Маркеры типа геометрии в GeoJSON.  Разбор всех объектов через OGR
# стоит около секунды на сотню тысяч объектов, а нужно знать только,
# какие типы встречаются в файле.
_GEOJSON_TYPE_MARKERS = {
    "POINT": ("Point", "MultiPoint"),
    "LINESTRING": ("LineString", "MultiLineString"),
    "POLYGON": ("Polygon", "MultiPolygon"),
}

# Результат определения типа геометрии по файлу: один и тот же файл
# сохраняется несколько раз (save() и save("_smoothed")), а определение
# типа обходом всех объектов стоит секунды.
_GEOMETRY_TYPE_CACHE = {}
_GEOMETRY_TYPE_CACHE_LIMIT = 256


def _geojson_families(path):
    """Семейства геометрий в GeoJSON-файле (поиском по содержимому).

    None — файл не GeoJSON или прочитать его не удалось: тогда семейства
    определяются обычным обходом объектов.
    """
    needles = {}
    for family, names in _GEOJSON_TYPE_MARKERS.items():
        marks = []
        for name in names:
            marks.append(f'"type": "{name}"'.encode("utf-8"))
            marks.append(f'"type":"{name}"'.encode("utf-8"))
        needles[family] = marks
    families = set()
    try:
        with open(path, "rb") as handle:
            tail = b""
            while True:
                chunk = handle.read(4 * 1024 * 1024)
                if not chunk:
                    break
                data = tail + chunk
                for family, marks in needles.items():
                    if family in families:
                        continue
                    if any(mark in data for mark in marks):
                        families.add(family)
                tail = data[-64:]
    except OSError:
        return None
    return families or None


def _geometry_families(layer):
    """Семейства геометрий, реально присутствующие в объектах слоя.

    Заголовок слоя GeoJSON со смешанными геометриями отражает тип лишь
    части объектов (например, только way-линий рядом с relation-полигонами):
    если по нему выбрать -nlt для VectorTranslate, полигоны сплющатся
    в линии и перестанут рисоваться. Поэтому тип проверяем по объектам.
    """
    from osgeo import ogr

    families = set()
    for feature in layer:
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        code = geometry.GetGeometryType() & 0x7FFFFFFF
        if code in (ogr.wkbPolygon, ogr.wkbMultiPolygon):
            families.add("POLYGON")
        elif code in (ogr.wkbLineString, ogr.wkbMultiLineString):
            families.add("LINESTRING")
        elif code in (ogr.wkbPoint, ogr.wkbMultiPoint):
            families.add("POINT")
        else:
            families.add("GEOMETRY")
        if len(families) > 1:
            break
    return families


def _geometry_type(source):
    """Тип геометрии слоя для -nlt.

    Определение обходом всех объектов повторялось при каждом сохранении
    одного и того же файла, поэтому результат запоминается по файлу.
    """
    path = Path(source)
    key = None
    try:
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
    except OSError:
        key = None
    if key is not None:
        cached = _GEOMETRY_TYPE_CACHE.get(key)
        if cached is not None:
            return cached
    result = _compute_geometry_type(source)
    if key is not None:
        if len(_GEOMETRY_TYPE_CACHE) >= _GEOMETRY_TYPE_CACHE_LIMIT:
            _GEOMETRY_TYPE_CACHE.clear()
        _GEOMETRY_TYPE_CACHE[key] = result
    return result


def _compute_geometry_type(source):
    from osgeo import ogr

    try:
        dataset = ogr.Open(str(source))
        if dataset is None:
            return "GEOMETRY"
        layer = dataset.GetLayer(0)
        name = ogr.GeometryTypeToName(layer.GetGeomType())
        result = {
            "Point": "POINT",
            "Multi Point": "MULTIPOINT",
            "Line String": "LINESTRING",
            "Multi Line String": "MULTILINESTRING",
            "Polygon": "POLYGON",
            "Multi Polygon": "MULTIPOLYGON",
        }.get(name, "GEOMETRY")
        if result != "GEOMETRY":
            header_family = {
                "POINT": "POINT", "MULTIPOINT": "POINT",
                "LINESTRING": "LINESTRING", "MULTILINESTRING": "LINESTRING",
                "POLYGON": "POLYGON", "MULTIPOLYGON": "POLYGON",
            }[result]
            families = None
            if str(source).lower().endswith((".geojson", ".json")):
                families = _geojson_families(source)
            if families is None:
                families = _geometry_families(layer)
            # Заголовок противоречит реальному содержимому (смешанный
            # файл): единый -nlt искажал бы часть объектов, пишем слой
            # без фиксации типа — QGIS отфильтрует нужный по URI слоя.
            if families - {header_family}:
                result = "GEOMETRY"
        dataset = None
    except Exception:
        return "GEOMETRY"
    return result


def _has_values(source, field):
    """Есть ли у объектов слоя непустое значение поля."""
    from osgeo import ogr

    try:
        dataset = ogr.Open(str(source))
        if dataset is None:
            return False
        layer = dataset.GetLayer(0)
        if layer is None:
            return False
        definition = layer.GetLayerDefn()
        index = -1
        for position in range(definition.GetFieldCount()):
            if definition.GetFieldDefn(position).GetName() == field:
                index = position
                break
        if index < 0:
            return False
        for feature in layer:
            value = feature.GetField(index)
            if value not in (None, ""):
                return True
        return False
    except Exception:
        return False


def _source_fields(source):
    from osgeo import ogr

    try:
        dataset = ogr.Open(str(source))
        if dataset is None:
            return []
        layer = dataset.GetLayer(0)
        if layer is None:
            return []
        definition = layer.GetLayerDefn()
        return [
            definition.GetFieldDefn(index).GetName()
            for index in range(definition.GetFieldCount())
        ]
    except Exception:
        return []
    finally:
        dataset = None


# Слои, где высота OSM участвует в подписи.  Нулевая высота там —
# ошибка ввода, а не уровень моря: подпись должна взять высоту рельефа
# (виртуальное поле ele_calc).
ELEVATION_LAYERS = frozenset({
    "peak", "hill", "volcano", "volcano_dirt", "mountain_pass",
})


def clear_zero_elevation(path):
    """Заменяет ele=0 на NULL, возвращает число исправленных объектов.

    OSM иногда содержит ``ele=0.0`` у вершины (ошибка ввода).  Подписи
    берут ``ele``, только если оно не NULL, иначе — ``ele_calc``; NULL
    заставляет их показать высоту рельефа вместо «0 м».
    """
    from osgeo import ogr

    ogr.UseExceptions()
    dataset = ogr.Open(str(path), 1)
    if dataset is None:
        return 0
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            return 0
        index = layer.GetLayerDefn().GetFieldIndex("ele")
        if index < 0:
            return 0
        fids = []
        for feature in layer:
            value = feature.GetField(index)
            if value in (None, ""):
                continue
            try:
                number = float(str(value).replace(",", "."))
            except (TypeError, ValueError):
                continue
            if number == 0:
                fids.append(feature.GetFID())
        for fid in fids:
            feature = layer.GetFeature(fid)
            if feature is None:
                continue
            feature.SetFieldNull(index)
            layer.SetFeature(feature)
        layer.SyncToDisk()
        return len(fids)
    finally:
        dataset = None


def save_vector(source, destination, layer_name, target_crs=None,
                fields=None, where=None):
    """Переводит источник в SQLite, при необходимости с фильтром и полями."""
    from osgeo import gdal, ogr

    gdal.UseExceptions()
    ogr.UseExceptions()
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Пишем во временный файл и подменяем готовый: упавшая запись не
    # должна стирать прежний слой.
    temporary = destination.with_name(
        f"{destination.stem}.part{destination.suffix}"
    )
    temporary.unlink(missing_ok=True)
    options = [
        "-nln", layer_name,
        "-nlt", _geometry_type(source),
        "-unsetFid",
    ]
    names = _source_fields(source)
    template_keep = field_subset.select_for_path(
        destination, names, include_common=not fields
    )
    if fields:
        keep = field_subset.select(fields, names)
        if template_keep is not None:
            keep = field_subset.merge_selection(
                keep, template_keep, names
            )
    elif template_keep is not None:
        keep = template_keep
    else:
        keep = [
            name for name in names
            if name.lower() not in ("ogc_fid", "fid", "objectid")
        ]
    if keep and len(keep) != len(names):
        # Список полей передаётся через запятую, поэтому имя с пробелом
        # или запятой разорвало бы команду.  Такие имена не должны
        # появляться (поля создаются с безопасными именами), но старый
        # слой мог остаться от прежней версии.
        selectable = [
            name for name in keep
            if not any(character in name for character in ' ,;"\'')
        ]
        if selectable and len(selectable) != len(names):
            options.extend(["-select", ",".join(selectable)])
    creation_options = gdal.GetDriverByName("SQLite").GetMetadataItem("DMD_CREATIONOPTIONLIST") or ""
    if "SPATIALITE" in creation_options:
        # COMPRESS_GEOM=YES вместе с SPATIALITE=YES меняет топологию:
        # в воде появляются самопересечения, и difference пропускает
        # объект. Экономия от сжатия около 3%, поэтому не сжимаем.
        options.extend(spatialite.gdal_options())
    if target_crs:
        options.extend(["-t_srs", target_crs])
    if where:
        options.extend(["-where", where])
    try:
        result = gdal.VectorTranslate(str(temporary), str(source), options=options)
    except Exception:
        result = None
    if result is None:
        # -skipfailures отключает пакетную запись в SQLite: каждая
        # геометрия сохраняется отдельной транзакцией, а перенос замедляется
        # в пять раз. Поэтому основной путь идёт без него, а запасной — с ним.
        temporary.unlink(missing_ok=True)
        try:
            result = gdal.VectorTranslate(
                str(temporary), str(source), options=options + ["-skipfailures"]
            )
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            raise PipelineError(f"Failed to write {destination}: {exc}") from exc
    if result is None:
        temporary.unlink(missing_ok=True)
        raise PipelineError(f"Failed to write {destination}")
    result = None
    try:
        os.replace(temporary, destination)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise PipelineError(f"Failed to write {destination}: {exc}") from exc


def _clean_temp(config):
    for path in config.temp_dir.rglob("*"):
        if path.is_file():
            path.unlink(missing_ok=True)


def _join_thread(thread, timeout=None):
    """Ждёт поток, но не бесконечно.

    Поток подготовки сам проверяет отмену и выходит быстро, поэтому
    ждать его можно ограниченное время: зависший поток не должен
    держать закрытие панели.
    """
    if thread is None:
        return
    thread.join(timeout)


def _use_project_temp(config):
    """Держать временные файлы подготовки в каталоге проекта.

    GDAL иначе пишет крупные промежуточные файлы в системный каталог
    временных файлов: он может быть мал или очищаться при перезагрузке.
    """
    directory = config.temp_dir
    directory.mkdir(parents=True, exist_ok=True)
    try:
        from osgeo import gdal
    except ImportError:
        return
    gdal.SetConfigOption("CPL_TMPDIR", str(directory))


def _warm_template_data():
    """Разбирает шаблон проекта заранее, в фоновом потоке.

    Разбор 74-МБ проекта занимает секунды и держит GIL.  Если он идёт
    одновременно со слоями, то не удлиняет подготовку: слои в это время
    заняты чтением PBF и записью файлов, а ссылки на поля нужны только
    на шаге сохранения.  Без прогрева первый же поток слоёв разбирал бы
    шаблон сам, а служебные слои значков — ещё раз в конце.
    """
    try:
        field_subset.template_references()
        poi_icons.read_template_poi()
        poi_icons.template_variables()
    except Exception:  # noqa: BLE001 - прогрев не обязателен
        pass


def run_project(config, progress=None, cancel=None, percent=None, status=None):
    notify = progress or (lambda message: None)
    tracker = _ProgressTracker(
        progress_stages(config),
        percent,
        queries=len(config.array_queries),
        status=status,
    )
    report = tracker.wrap(notify)
    timings = Timings()
    report("Проверка параметров")
    config.validate()
    # Каталоги нужны и подготовке источника, которая теперь стартует
    # раньше создания проекта.
    config.ensure_directories()
    # Места на диске может не хватить под карты, растры и слои: об этом
    # лучше узнать в начале, а не после часа работы.
    free = disk_space.free_bytes(config.project_dir)
    if free is not None:
        report(f"Свободно на диске: {disk_space.human_size(free)}")
        if free < disk_space.GIB:
            report(
                "WARNING: На диске почти нет места: свободно "
                f"{disk_space.human_size(free)}. Подготовка может прерваться."
            )
    _use_project_temp(config)
    gdal_log.LOG.reset()
    bbox = parse_bbox(config.bbox)
    # Слои новой сборки готовятся в отдельном каталоге: прежний проект
    # остаётся целым, пока сборка не завершится успешно.  Ошибка или
    # отмена больше не оставляют проект без данных.
    project.begin_staging(config)
    committed = False
    # Временный каталог чистим до параллельного запуска: подготовка
    # источника OSM пишет туда вырезки PBF, и поздняя уборка удалила бы
    # их прямо во время работы.
    _clean_temp(config)
    prepared = None
    pipeline = None
    source_thread = None
    source_error = []
    source_result = {}
    source_seconds = [0.0]
    terrain_prefetch_thread = None
    terrain_prefetch_error = []
    terrain_prefetch_cancel = threading.Event()
    terrain_thread = None
    terrain_error = []
    terrain_keys = {}
    terrain_used = []
    terrain_seconds = [0.0]
    isolines_thread = None
    isolines_error = []
    isolines_seconds = [0.0]
    peak_thread = None
    pack_thread = None
    project_prepare_seconds = 0.0
    # Слои пишутся во временном каталоге, а готовый проект заменяется
    # только после успешной сборки.  Ждать fsync на каждой транзакции
    # не нужно: восемь потоков упираются в диск, а содержимое файлов
    # от этого режима не меняется.
    from osgeo import gdal as _gdal
    sqlite_synchronous = _gdal.GetConfigOption("OGR_SQLITE_SYNCHRONOUS")
    _gdal.SetConfigOption("OGR_SQLITE_SYNCHRONOUS", "OFF")
    try:
        # Рельеф качается в общий кэш целых COG-файлов заранее: сеть не
        # зависит от источника OSM, а к моменту сборки DEM файлы уже
        # локальные.  Набор тайлов предварительный (суша по Natural
        # Earth); окончательный считается после источника и уточняет его.
        if config.generate_terrain and config.download_terrain_tiles:
            def _terrain_prefetch_worker():
                try:
                    gdal_log.LOG.install()
                    try:
                        terrain.prefetch_terrain_files(
                            config, bbox, progress=report,
                            cancel=_AnyCancel(
                                cancel, terrain_prefetch_cancel,
                            ),
                        )
                    finally:
                        gdal_log.LOG.restore()
                except InterruptedError:
                    pass  # отмену проверяет основной поток
                except Exception as exc:  # noqa: BLE001 - стадия необязательна
                    terrain_prefetch_error.append(exc)

            terrain_prefetch_thread = threading.Thread(
                target=_terrain_prefetch_worker,
                name="xtopo-terrain-prefetch", daemon=True,
            )
            terrain_prefetch_thread.start()
        report("Создание проекта QGIS")
        # Создание проекта и подготовка источника OSM друг от друга не
        # зависят: первая пишет qgz и служебные файлы, вторая читает
        # карты.  Параллельный запуск убирает из холодной подготовки
        # лишнюю очередь из двух долгих стадий.  Сообщение о стадии
        # источника идёт последним: пока потоки работают, трекер должен
        # показывать именно её.
        if config.array_queries:
            report("Подготовка источника OSM")

            def _source_worker():
                started_source = time.monotonic()
                try:
                    gdal_log.LOG.install()
                    try:
                        source_result["prepared"] = sources.prepare_sources(
                            config, bbox, config.array_queries, cancel=cancel,
                            progress=report, percent=tracker.download_percent,
                        )
                    finally:
                        gdal_log.LOG.restore()
                except InterruptedError:
                    pass  # отмену проверяет основной поток после join
                except Exception as exc:  # noqa: BLE001 - всплывёт после join
                    source_error.append(exc)
                finally:
                    source_seconds[0] = time.monotonic() - started_source

            source_thread = threading.Thread(
                target=_source_worker, name="xtopo-sources", daemon=True,
            )
            source_thread.start()
        started = time.monotonic()
        project_path = project.prepare_project(config, write_archive=False)
        project_prepare_seconds = time.monotonic() - started
        if source_thread is not None:
            source_thread.join()
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if source_error:
                raise source_error[0]
            prepared = source_result["prepared"]
            # Скачивание карт и ответов Overpass считаем отдельно:
            # в «источник OSM» остаётся только подготовка данных.
            download, prepared_time = _source_timings(
                source_seconds[0], getattr(prepared, "download_seconds", 0.0)
            )
            if download >= 0.05:
                timings.add_stage("скачивание данных", download)
            timings.add_stage("источник OSM", prepared_time)
        else:
            prepared = sources.SourceResult()
        for note in prepared.notes:
            report(note)
        for warning in prepared.warnings:
            report(f"WARNING: {warning}")
        if terrain_prefetch_error:
            report(i18n.trf(
                "WARNING: предзагрузка рельефа: {}; "
                "тайлы докачиваются на месте",
                terrain_prefetch_error[0],
            ))
        # Рельеф качается параллельно слоям, но набор тайлов уже можно
        # сузить по суше: Natural Earth и берег/острова из OSM.  Воду
        # для маски DEM эта стадия не ждёт — её строит pipeline.run.
        if config.generate_terrain:
            required_tiles = None
            land = dem_sources.land_tiles(bbox)
            if land is not None:
                required_tiles = set(land) | terrain.osm_land_tiles(
                    prepared, bbox
                )

            def _terrain_worker():
                started_terrain = time.monotonic()
                try:
                    gdal_log.LOG.install()
                    try:
                        terrain_keys["dem"] = terrain.prepare_terrain_raster(
                            config, bbox, progress=report, cancel=cancel,
                            status=tracker.status, used_out=terrain_used,
                            required_tiles=required_tiles,
                        )
                    finally:
                        gdal_log.LOG.restore()
                except InterruptedError:
                    pass  # отмену проверяет основной поток после join
                except Exception as exc:  # noqa: BLE001 - всплывёт после join
                    terrain_error.append(exc)
                finally:
                    # Время самого рельефа: ожидание слоёв в счёт не
                    # идёт, рельеф считается параллельно им.
                    terrain_seconds[0] = time.monotonic() - started_terrain
            terrain_thread = threading.Thread(
                target=_terrain_worker, name="xtopo-terrain", daemon=True,
            )
            terrain_thread.start()
        report("Обработка слоёв")
        runner = ProcessingRunner(
            progress=report, cancel=cancel, fraction=tracker.fraction
        )
        pipeline = Pipeline(
            config, bbox, runner, progress=report, cancel=cancel,
            fraction=tracker.fraction, timings=timings,
        )
        # Разбор шаблона запускается после создания обработчика: его
        # инициализация (импорт Processing, прогрев стиля) сама держит
        # GIL, и фоновый поток только отнял бы у неё время.  Слоям
        # ссылки на поля нужны уже при первом сохранении, значкам — в
        # конце подготовки.
        template_thread = threading.Thread(
            target=_warm_template_data, name="xtopo-template", daemon=True,
        )
        template_thread.start()
        started = time.monotonic()
        warnings = pipeline.run(prepared, config.array_queries)
        timings.add_stage(_LAYER_STAGE, time.monotonic() - started)
        # Предупреждения конвейера не должны теряться: по ним видно,
        # какие слои собраны не полностью.
        reported_warnings = len(warnings or ())
        for warning in warnings or ():
            report(f"WARNING: {warning}")
        report("Пики ниже 10 м")
        started = time.monotonic()
        gdal_log.LOG.install()
        try:
            peak_hills.convert_low_peaks(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:  # noqa: BLE001 - карта не должна страдать
            report(i18n.trf(
                "WARNING: пики ниже 10 м: {}; шаг пропущен", exc,
            ))
        finally:
            gdal_log.LOG.restore()
        timings.add_stage("пики → холмы", time.monotonic() - started)
        if mud_volcano.enabled(config):
            report("Грязевые вулканы")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                stats = mud_volcano.reclassify(config, cancel=cancel)
                if stats.get("moved") or stats.get("normalized"):
                    report(i18n.trf(
                        "Грязевые вулканы: перенесено {}, тип исправлен у {}",
                        stats.get("moved", 0), stats.get("normalized", 0),
                    ))
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - карта не должна страдать
                report(i18n.trf(
                    "WARNING: грязевые вулканы: {}; шаг пропущен", exc,
                ))
            finally:
                gdal_log.LOG.restore()
            timings.add_stage(
                "грязевые вулканы", time.monotonic() - started,
            )
        # Сторона общих границ требует полных отношений стран из API OSM:
        # это сеть, и она не зависит от пересечений полигонов.  Этап идёт
        # в своём потоке и перекрывается береговой линией и пересечениями;
        # результаты нужны только к расчёту полей площади.
        admin_thread = None
        admin_errors = []
        if {"admin_level_2", "admin_level_4"} & set(config.array_queries):
            def _admin_worker():
                gdal_log.LOG.install()
                try:
                    pipeline.run_admin(prepared, config.array_queries)
                except InterruptedError:
                    pass  # отмену проверяет основной поток после join
                except Exception as exc:  # noqa: BLE001 - всплывёт после join
                    admin_errors.append(exc)
                finally:
                    gdal_log.LOG.restore()

            admin_thread = threading.Thread(
                target=_admin_worker, name="xtopo-admin", daemon=True,
            )
            admin_thread.start()
        if riverbank_names.enabled(config):
            report("Имена речных полигонов")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                stats = riverbank_names.apply(
                    config.vector_dir, cancel=cancel,
                )
                if stats.get("cleared"):
                    report(i18n.trf(
                        "Имена речных полигонов: убрано {}",
                        stats["cleared"],
                    ))
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - карта не должна страдать
                report(i18n.trf(
                    "WARNING: имена речных полигонов: {}; шаг пропущен",
                    exc,
                ))
            finally:
                gdal_log.LOG.restore()
            timings.add_stage(
                "имена речных полигонов", time.monotonic() - started,
            )
        if poi_names.enabled(config):
            report("Очистка названий POI")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                stats = poi_names.apply(config.vector_dir, cancel=cancel)
                if stats.get("changed") or stats.get("water_absent"):
                    report(i18n.trf(
                        "Очистка названий: изменено {}, убрано целиком {},"
                        " источников без воды удалено {}",
                        stats.get("changed", 0), stats.get("cleared", 0),
                        stats.get("water_absent", 0),
                    ))
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - карта не должна страдать
                report(i18n.trf(
                    "WARNING: очистка названий: {}; шаг пропущен",
                    exc,
                ))
            finally:
                gdal_log.LOG.restore()
            timings.add_stage(
                "очистка названий POI", time.monotonic() - started,
            )
        if "coastline" in config.array_queries:
            report("Обработка береговой линии")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                coastline.prepare_coastline(
                    config, bbox, progress=report, cancel=cancel
                )
            finally:
                gdal_log.LOG.restore()
            timings.add_stage("береговая линия", time.monotonic() - started)
        if underwater.enabled(config):
            report("Удаление подводных объектов")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                underwater.remove_underwater(
                    config, progress=report, cancel=cancel
                )
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - карта не должна страдать
                report(
                    i18n.trf(
                        "WARNING: подводные объекты: {}; шаг пропущен",
                        exc,
                    )
                )
            finally:
                gdal_log.LOG.restore()
            timings.add_stage(
                "подводные объекты", time.monotonic() - started
            )
        # Проверка пиков читает только слой пиков и маскированный DEM.
        # Маска воды появляется в середине подготовки рельефа, поэтому
        # проверку можно вести параллельно уклону, отмывке и пересечениям
        # полигонов, а не ждать их по очереди.
        peak_error = []
        peak_seconds = [0.0]
        peak_started = [False]

        def _peaks_worker():
            started_peaks = time.monotonic()
            try:
                gdal_log.LOG.install()
                try:
                    peak_filter.filter_peak_layer(
                        config, bbox, progress=report, cancel=cancel,
                        fraction=tracker.fraction,
                        dem_key=terrain_keys.get("dem"),
                    )
                finally:
                    gdal_log.LOG.restore()
            except InterruptedError:
                pass  # отмену проверяет основной поток после join
            except Exception as exc:  # noqa: BLE001 - проверка необязательна
                peak_error.append(exc)
            finally:
                peak_seconds[0] = time.monotonic() - started_peaks

        def _start_peaks():
            nonlocal peak_thread
            if peak_started[0] or "peak" not in config.array_queries:
                return
            peak_started[0] = True
            report("Проверка пиков")
            peak_thread = threading.Thread(
                target=_peaks_worker, name="xtopo-peaks", daemon=True,
            )
            peak_thread.start()

        if terrain_thread is not None:
            _report_terrain_stage(terrain_thread, report)
            terrain_thread.join()
            # Сырой DEM собран: предзагрузка больше не нужна.  Её
            # остановка не отменяет основную подготовку.
            terrain_prefetch_cancel.set()
            if (terrain_prefetch_thread is not None
                    and terrain_prefetch_thread.is_alive()):
                _join_thread(terrain_prefetch_thread, 300)
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if terrain_error:
                raise terrain_error[0]
            timings.add_stage("рельеф", terrain_seconds[0])
            # Вода уже построена, поэтому отсюда можно маскировать
            # морское дно и считать уклон с отмывкой.
            report("Маска воды и отмывка рельефа")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                terrain.prepare_terrain_relief(
                    config, bbox, terrain_keys.get("dem"),
                    progress=report, cancel=cancel,
                    after_mask=_start_peaks,
                )
            finally:
                gdal_log.LOG.restore()
            timings.add_stage(
                "маска воды и отмывка", time.monotonic() - started,
            )
            report("Изолинии рельефа")

            def _isolines_worker():
                started_isolines = time.monotonic()
                try:
                    gdal_log.LOG.install()
                    try:
                        terrain.prepare_terrain_isolines(
                            config, bbox, terrain_keys.get("dem"),
                            progress=report, cancel=cancel,
                        )
                    finally:
                        gdal_log.LOG.restore()
                except InterruptedError:
                    pass  # отмену проверяет основной поток
                except Exception as exc:  # noqa: BLE001 - всплывёт после join
                    isolines_error.append(exc)
                finally:
                    isolines_seconds[0] = (
                        time.monotonic() - started_isolines
                    )

            # Снимок берётся здесь, до шага пересечений: иначе поток
            # мог бы прочитать воду уже после замены файла.  Дальше
            # пересечения полигонов переписывают настоящие слои
            # параллельно, а оба набора контуров видят одно состояние.
            terrain.snapshot_isolines_layers(config)
            isolines_thread = threading.Thread(
                target=_isolines_worker, name="xtopo-isolines", daemon=True,
            )
            isolines_thread.start()
        # Если рельеф отключён или маскированный DEM не появился, проверка
        # всё равно запускается: она сама сообщит об отсутствии рельефа.
        _start_peaks()
        if config.resolve_polygon_overlaps:
            report("Пересечения полигонов")
            started = time.monotonic()
            gdal_log.LOG.install()
            try:
                polygon_overlaps.resolve_polygon_overlaps(
                    config, progress=report, cancel=cancel,
                )
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 - карта не должна страдать
                report(
                    i18n.trf(
                        "WARNING: пересечения полигонов: {}; шаг пропущен",
                        exc,
                    )
                )
            finally:
                gdal_log.LOG.restore()
            timings.add_stage("пересечения полигонов", time.monotonic() - started)
        if peak_thread is not None:
            peak_thread.join()
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            timings.add_stage("проверка пиков", peak_seconds[0])
            if peak_error:
                error = peak_error[0]
                if isinstance(error, InterruptedError):
                    raise error
                report(f"WARNING: Пики: {error}; проверка пропущена")
        if admin_thread is not None:
            admin_thread.join()
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if admin_errors:
                raise admin_errors[0]
            for warning in pipeline.warnings[reported_warnings:]:
                report(f"WARNING: {warning}")
        report("Растворение воды")
        started = time.monotonic()
        gdal_log.LOG.install()
        try:
            coastline.dissolve_water(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:  # noqa: BLE001 - карта не должна страдать
            report(i18n.trf(
                "WARNING: растворение воды: {}; шаг пропущен", exc,
            ))
        finally:
            gdal_log.LOG.restore()
        timings.add_stage("растворение воды", time.monotonic() - started)
        # Данные шаблона нужны служебным слоям значков; к этому моменту
        # фоновый разбор давно готов.
        template_thread.join()
        # Фильтры рендерера по площади должны уходить в SQL, а не
        # считаться для каждого объекта в кадре.  Поле добавляется после
        # шагов, которые переписывают геометрию (пересечения полигонов и
        # растворение воды), и до значков: правило значка кладбища
        # сравнивает area_m2 с размером на экране.
        report("Поле площади")
        started = time.monotonic()
        area_field.ensure_area_fields(config.vector_dir, cancel=cancel)
        timings.add_stage("поле площади", time.monotonic() - started)
        report("Значки мостов")
        started = time.monotonic()
        try:
            bridge_icons.build_bridge_icons(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:
            # Без готовых точек значки мостов не рисуются: линии и
            # остальная карта собираются.
            report(i18n.trf(
                "WARNING: значки мостов: {}; слой не обновлён", exc,
            ))
        timings.add_stage("значки мостов", time.monotonic() - started)
        report("Значки кладбищ")
        started = time.monotonic()
        try:
            cemetery_icons.build_cemetery_icons(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:
            # Без готовых точек значок кладбища не рисуется: площадка и
            # штриховка остаются, карта собирается.
            report(i18n.trf(
                "WARNING: значки кладбищ: {}; слой не обновлён", exc,
            ))
        timings.add_stage("значки кладбищ", time.monotonic() - started)
        report("Значки станций")
        started = time.monotonic()
        try:
            station_icons.build_station_icons(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:
            # Без готовых точек значок станции не рисуется: карта
            # собирается, значки появятся при следующей сборке.
            report(i18n.trf(
                "WARNING: значки станций: {}; слой не обновлён", exc,
            ))
        timings.add_stage("значки станций", time.monotonic() - started)
        report("Подсыхание ручьёв")
        started = time.monotonic()
        try:
            stats = stream_drying.apply(
                config.vector_dir, cancel=cancel, progress=report,
            )
            if stats.get("warning"):
                report(i18n.trf(
                    "WARNING: источник ручья: {}; защита пропущена",
                    stats["warning"],
                ))
        except InterruptedError:
            raise
        except Exception as exc:  # noqa: BLE001 - карта не должна страдать
            report(i18n.trf(
                "WARNING: подсыхание ручьёв: {}; шаг пропущен", exc,
            ))
            try:
                stream_drying.ensure_visible(config.vector_dir)
            except Exception as fallback_exc:  # noqa: BLE001
                report(i18n.trf(
                    "WARNING: ручьи не удалось оставить видимыми: {}",
                    fallback_exc,
                ))
        timings.add_stage("подсыхание ручьёв", time.monotonic() - started)
        # Ранняя упаковка здания началась сразу после его сохранения;
        # к общему этапу она давно готова.  Если она не удалась, слой
        # остаётся непакованным и попадёт в общий список ниже.
        early_pack = pipeline.pack_state
        if early_pack["thread"] is not None:
            early_pack["thread"].join()
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if early_pack["errors"]:
                error = early_pack["errors"][0]
                if isinstance(error, InterruptedError):
                    raise error
                report(
                    "WARNING: building: упаковка сразу после сохранения "
                    f"не удалась ({error}); повтор на общем этапе"
                )
            timings.add_step(
                "building", "pack_early", early_pack["seconds"][0],
            )
        # Упаковка работает только с OGR и SQLite, поэтому её можно вести
        # в отдельном потоке, пока основной считает значки POI (им нужен
        # QGIS, и они остаются в главном потоке).  Общий у них один файл —
        # ``tree``: его пакуем после POI.
        pack_error = []
        pack_seconds = [0.0]

        def _pack_worker():
            started_pack = time.monotonic()
            try:
                gdal_log.LOG.install()
                try:
                    road_packing.pack_all(
                        config.vector_dir, cancel=cancel, progress=report,
                        skip=set(pipeline.packed_layers) | {"tree"},
                    )
                finally:
                    gdal_log.LOG.restore()
            except InterruptedError:
                pass  # отмену проверяет основной поток после join
            except Exception as exc:  # noqa: BLE001 - всплывёт после join
                pack_error.append(exc)
            finally:
                pack_seconds[0] = time.monotonic() - started_pack

        report("Упаковка площадей, зданий и линий")
        pack_thread = threading.Thread(
            target=_pack_worker, name="xtopo-packing", daemon=True,
        )
        pack_thread.start()
        report("Размещение значков POI")
        started = time.monotonic()
        try:
            poi_icons.build_poi_icons(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:
            # Без служебного слоя try(...) в правилах оставляет все
            # значки видимыми, поэтому ошибка не отменяет сборку карты.
            report(f"WARNING: POI: {exc}; подавление наложений пропущено")
        timings.add_stage("значки POI", time.monotonic() - started)
        try:
            pack_thread.join()
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if pack_error:
                raise pack_error[0]
            count = road_packing.pack(
                config.vector_dir, "tree", cancel=cancel,
            )
            if count:
                report(f"tree: упаковано {count} объектов")
        finally:
            if pack_thread.is_alive():
                _join_thread(pack_thread, 300)
        timings.add_stage(
            "упаковка площадей, зданий и линий", pack_seconds[0]
        )
        report("Углы поворота значков")
        started = time.monotonic()
        try:
            icon_angles.compute_icon_angles(
                config, progress=report, cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception as exc:
            # Без готового угла значок останется неповёрнутым: карта
            # собирается, поворот пересчитается при следующей сборке.
            report(f"WARNING: углы значков: {exc}; поворот пропущен")
        timings.add_stage("углы значков", time.monotonic() - started)
        # Изолинии пишут свои файлы и не мешают POI и упаковке, поэтому
        # ждём их только перед очисткой проекта.
        if isolines_thread is not None:
            isolines_thread.join()
            timings.add_stage("изолинии", isolines_seconds[0])
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Preparation cancelled")
            if isolines_error:
                raise isolines_error[0]
        # Шаблон читает готовые поля вместо того, чтобы считать длины,
        # флаги и высоты в каждом кадре.
        report("Поля для рендера")
        started = time.monotonic()
        gdal_log.LOG.install()
        try:
            render_fields.ensure_render_fields(config, cancel=cancel)
        except InterruptedError:
            raise
        except Exception as exc:  # noqa: BLE001 - карта не должна страдать
            report(i18n.trf(
                "WARNING: поля для рендера: {}; шаг пропущен", exc,
            ))
        finally:
            gdal_log.LOG.restore()
        timings.add_stage("поля для рендера", time.monotonic() - started)
        report("Удаление пустых слоёв")
        started = time.monotonic()
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        # Атрибуция наборов DEM пишется здесь же: отдельная перезапись
        # архива проекта стоила бы ещё полминуты.
        attribution = ""
        if terrain_used:
            attribution = dem_sources.attribution_for_keys(terrain_used)
        if not attribution and config.generate_terrain:
            # Архив пишется один раз в конце, поэтому общая атрибуция
            # режима нужна здесь же, а не в prepare_project.
            attribution = dem_sources.attribution_for(
                config.resolved_terrain_source()
            )
        project_path = project.finish_project(
            config, dem_attribution=attribution
        )
        # Подготовка каталога и запись архива — одна стадия: архив теперь
        # собирается в конце, уже без пустых слоёв.
        timings.add_stage(
            "создание проекта",
            project_prepare_seconds + time.monotonic() - started,
        )
        for line in timings.summary():
            report(line)
        steps = timings.top_steps()
        if steps:
            report(i18n.tr("Хронометраж: самые долгие операции:"))
            for seconds, name, operation in steps:
                report(
                    i18n.trf(
                        "{} [{}] — {} с",
                        name, operation, f"{seconds:.1f}",
                    )
                )
        for line in gdal_log.LOG.summary():
            report(line)
        # Готово: прежние слои заменяются собранными.  Отмена до этой
        # точки не должна подменять проект частичными данными.
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Preparation cancelled")
        project_path = project.commit_staging(config)
        committed = True
        tracker.finish()
    finally:
        if source_thread is not None and source_thread.is_alive():
            # Ошибка или отмена до join: поток источника дорабатывает.
            # Без ожидания уборка временного каталога оборвала бы его
            # файлы на полуслове.
            _join_thread(source_thread, 300)
        if (terrain_prefetch_thread is not None
                and terrain_prefetch_thread.is_alive()):
            # Предзагрузка пишет только в общий кэш; ждём её, чтобы
            # уборка не оборвала недокачанный файл.
            terrain_prefetch_cancel.set()
            _join_thread(terrain_prefetch_thread, 300)
        if terrain_thread is not None and terrain_thread.is_alive():
            # Отмена или ошибка до join: поток рельефа дорабатывает
            # (функции рельефа сами реагируют на cancel).
            _join_thread(terrain_thread, 300)
        if isolines_thread is not None and isolines_thread.is_alive():
            _join_thread(isolines_thread, 300)
        if peak_thread is not None and peak_thread.is_alive():
            _join_thread(peak_thread, 300)
        if pack_thread is not None and pack_thread.is_alive():
            _join_thread(pack_thread, 300)
        if pipeline is not None:
            early_pack = pipeline.pack_state.get("thread")
            if early_pack is not None and early_pack.is_alive():
                _join_thread(early_pack, 300)
        if prepared is not None and prepared.dataset is not None:
            prepared.dataset.close()
        _clean_temp(config)
        if not committed:
            # Сборка не удалась: прежние слои остаются на месте, а
            # недоделанная сборка убирается.
            project.discard_staging(config)
        _gdal.SetConfigOption(
            "OGR_SQLITE_SYNCHRONOUS", sqlite_synchronous,
        )
    return project_path
