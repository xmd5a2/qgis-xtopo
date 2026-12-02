#!/usr/bin/env python3
"""Замер рендера проекта QGIS без GUI: кадр, профиль, A/B и сравнение PNG.

Кадр задаётся охватом и масштабом, а не окном QGIS: `--scale 30001`
воспроизводит то, что видно на экране (правила по масштабу срабатывают
по знаменателю масштаба), `--center` ставит кадр в нужное место.

Выражения плагина регистрируются до открытия проекта: без них подписи
рисуются как "?" и data-defined свойства прячут объекты — сравнение
пикселей после этого бессмысленно.

Примеры:

    # профиль кадра в JSON + PNG
    tools/render_bench.py profile --project P.qgz --out /tmp/bench \\
        --scale 30001 --center 3389183.96,4385535.89 --png /tmp/bench.png

    # A/B: тот же кадр с выключенными подписями
    tools/render_bench.py ab --project P.qgz --out /tmp/bench \\
        --variant nolabels --png /tmp/bench_nolab.png

    # насколько отличаются две картинки
    tools/render_bench.py compare /tmp/a.png /tmp/b.png
"""

import argparse
import hashlib
import importlib.util
import json
import os
import resource
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent / "bench"))

import metrics  # noqa: E402


def _register_package(root=None):
    """Корень тестируемого дерева — корень пакета плагина."""
    root = Path(root).resolve() if root else ROOT
    spec = importlib.util.spec_from_file_location(
        "qgis_xtopo", root / "__init__.py",
        submodule_search_locations=[str(root)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["qgis_xtopo"] = module
    spec.loader.exec_module(module)
    return module


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", required=True, help="путь к .qgz")
    common.add_argument("--root",
                        help="корень тестируемого дерева плагина")
    common.add_argument("--pc", default="", help="метка машины, например PC2")
    common.add_argument("--commit", default="", help="хэш тестируемого коммита")
    common.add_argument("--width", type=int, default=1435)
    common.add_argument("--height", type=int, default=950)
    common.add_argument("--dpi", type=int, default=144)
    common.add_argument("--scale", type=int, default=30001,
                        help="знаменатель масштаба кадра")
    common.add_argument("--center", help="cx,cy в CRS проекта")
    common.add_argument("--extent", help="minx,miny,maxx,maxy в CRS проекта")
    common.add_argument("--runs", type=int, default=3)
    common.add_argument("--timeout", type=int, default=900)
    common.add_argument("--png", help="сохранить последний кадр")
    common.add_argument("--mutate", help="python-файл с функцией mutate()")
    common.add_argument("--skip-layer", action="append", default=[])
    common.add_argument("--with-basemap", action="store_true")

    profile = sub.add_parser("profile", parents=[common],
                             help="профиль кадра")
    profile.add_argument("--out", required=True, help="каталог для JSON")
    profile.add_argument("--top", type=int, default=25)

    ab = sub.add_parser("ab", parents=[common], help="замер варианта")
    ab.add_argument("--out", required=True, help="каталог для JSON")
    ab.add_argument("--variant", default="baseline")
    ab.add_argument("--no-labels", action="store_true")
    ab.add_argument("--no-blocking", action="store_true")

    compare = sub.add_parser("compare", help="сравнить два PNG")
    compare.add_argument("first")
    compare.add_argument("second")
    compare.add_argument("--threshold", type=int, default=12)
    compare.add_argument("--diff", help="сохранить карту различий")
    return parser.parse_args(argv)


def _visible_layers(project, skip_basemap, skip_names=()):
    """Видимые слои в порядке отрисовки."""
    root = project.layerTreeRoot()
    layers = []
    for layer in root.layerOrder():
        node = root.findLayer(layer.id())
        if node is None or not node.itemVisibilityChecked():
            continue
        if hasattr(node, "isVisible") and not node.isVisible():
            continue
        layers.append(layer)
    skip = set(skip_names)
    layers = [l for l in layers if l.isValid() and l.name() not in skip]
    if not skip_basemap:
        layers = [
            l for l in layers
            if not (l.providerType() == "wms" and "type=xyz" in (l.source() or ""))
        ]
    return layers


def _expression_context(project, settings):
    from qgis.core import QgsExpressionContext, QgsExpressionContextUtils

    context = QgsExpressionContext()
    context.appendScope(QgsExpressionContextUtils.globalScope())
    context.appendScope(QgsExpressionContextUtils.projectScope(project))
    context.appendScope(QgsExpressionContextUtils.mapSettingsScope(settings))
    return context


def _settings(project, layers, extent, width, height, dpi):
    from qgis.core import QgsMapSettings
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor

    settings = QgsMapSettings()
    settings.setDestinationCrs(project.crs())
    settings.setTransformContext(project.transformContext())
    settings.setExtent(extent)
    settings.setOutputSize(QSize(width, height))
    settings.setOutputDpi(dpi)
    settings.setLayers(layers)
    settings.setBackgroundColor(QColor(255, 255, 255))
    settings.setLabelingEngineSettings(project.labelingEngineSettings())
    for flag in (settings.Flag.Antialiasing,
                 settings.Flag.UseAdvancedEffects,
                 settings.Flag.UseRenderingOptimization):
        try:
            settings.setFlag(flag, True)
        except TypeError:
            pass
    record = getattr(settings.Flag, "RecordProfile", None)
    if record is not None:
        settings.setFlag(record, True)
    settings.setExpressionContext(_expression_context(project, settings))
    return settings


def _wait(job, timeout):
    """Дождаться рендера, не останавливая event loop главного потока."""
    from qgis.PyQt.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    job.finished.connect(loop.quit)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(max(1, timeout) * 1000)
    job.start()
    loop.exec()
    timer.stop()
    if job.isActive():
        job.cancelWithoutBlocking()
        return False
    return True


def _profile_tree():
    from qgis.core import QgsApplication
    from qgis.PyQt.QtCore import QCoreApplication, QModelIndex, Qt

    profiler = QgsApplication.profiler()
    for _ in range(3):
        QCoreApplication.processEvents()
    group_role = int(Qt.UserRole) + 2

    def walk(parent):
        rows = []
        for row in range(profiler.rowCount(parent)):
            index = profiler.index(row, 0, parent)
            if not index.isValid():
                continue
            if profiler.data(index, group_role) != "rendering":
                continue
            elapsed = profiler.data(profiler.index(row, 1, parent), 0)
            rows.append({
                "name": str(profiler.data(index, 0)),
                "seconds": round(float(elapsed or 0.0), 3),
                "children": walk(index),
            })
        return rows

    return walk(QModelIndex())


def _flatten(rows, path=()):
    for row in rows:
        yield path + (row["name"],), row["seconds"]
        yield from _flatten(row["children"], path + (row["name"],))


def _extent(project, args):
    from qgis.core import QgsRectangle

    if args.extent:
        return QgsRectangle(*[float(v) for v in args.extent.split(",")])
    if args.center:
        cx, cy = [float(v) for v in args.center.split(",")]
    else:
        cx, cy = 0.0, 0.0
    width = args.scale * args.width * 0.0254 / args.dpi
    height = width * args.height / args.width
    return QgsRectangle(cx - width / 2, cy - height / 2,
                       cx + width / 2, cy + height / 2)


def _run(args, label):
    from qgis.core import Qgis, QgsApplication, QgsProject, QgsMapRendererParallelJob

    _register_package(args.root)
    loadavg_before = metrics.loadavg()
    app = QgsApplication([], False)
    app.initQgis()
    monitor = metrics.RSSMonitor().start()
    try:
        from qgis_xtopo.core.expressions import load_expressions

        errors = load_expressions()
        if errors:
            print("ошибки выражений:", errors)

        project = QgsProject.instance()
        project.clear()
        load_started = time.perf_counter()
        if not project.read(str(Path(args.project).expanduser())):
            raise SystemExit("не удалось открыть проект")
        project_load_s = round(time.perf_counter() - load_started, 3)
        cgroup_peak, cgroup_baseline, cgroup_path = metrics.cgroup_memory()

        if args.mutate:
            namespace = {"project": project}
            code = Path(args.mutate).read_text(encoding="utf-8")
            exec(compile(code, args.mutate, "exec"), namespace)
            mutate = namespace.get("mutate")
            if mutate is not None:
                mutate(project)

        layers = _visible_layers(project, not args.with_basemap, args.skip_layer)
        if getattr(args, "no_blocking", False):
            layers = [l for l in layers if not l.name().startswith("[blocking]")]
        if not layers:
            raise SystemExit("нет видимых слоёв")

        extent = _extent(project, args)
        settings = _settings(project, layers, extent, args.width, args.height,
                             args.dpi)
        if getattr(args, "no_labels", False):
            settings.setFlag(settings.Flag.DrawLabeling, False)
        scale = extent.width() / args.width * args.dpi / 0.0254
        print(f"{label}: кадр {args.width}x{args.height} dpi {args.dpi} "
              f"масштаб 1:{scale:.0f} слоёв {len(layers)}")

        walls = []
        render_ms = []
        image = None
        trees = []
        for run in range(max(1, args.runs)):
            QgsApplication.profiler().clear("rendering")
            started = time.perf_counter()
            job = QgsMapRendererParallelJob(settings)
            if not _wait(job, args.timeout):
                raise SystemExit("рендер не уложился в отведённое время")
            image = job.renderedImage()
            walls.append(round(time.perf_counter() - started, 3))
            render_ms.append(int(job.renderingTime()))
            trees.append(_profile_tree())
            print(f"  прогон {run + 1}: {walls[-1]:.2f} с")

        png_bytes = None
        png_sha256 = None
        png_path = Path(args.png) if args.png else Path(args.out) / ".render-probe.png"
        png_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(str(png_path))
        raw = png_path.read_bytes()
        png_bytes = len(raw)
        png_sha256 = hashlib.sha256(raw).hexdigest()
        if args.png:
            print("  PNG:", png_path)
        else:
            png_path.unlink(missing_ok=True)

        rss = monitor.stop()
        cgroup_peak, _cgroup_current, _path = metrics.cgroup_memory()

        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        payload = {"label": label, "project": args.project,
                   "root": args.root or str(ROOT),
                   "pc": args.pc, "commit": args.commit,
                   "qgis_version": Qgis.QGIS_VERSION,
                   "extent": extent.toString(1), "scale": round(scale),
                   "width": args.width, "height": args.height,
                   "dpi": args.dpi, "walls": walls, "runs": trees,
                   "render_ms": render_ms,
                   "project_load_s": project_load_s,
                   "visible_layers": len(layers),
                   "peak_rss_mb": rss["peak_rss_mb"],
                   "peak_pss_mb": rss["peak_pss_mb"],
                   "baseline_rss_mb": rss["baseline_rss_mb"],
                   "baseline_pss_mb": rss["baseline_pss_mb"],
                   "main_maxrss_mb": round(
                       resource.getrusage(
                           resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
                   "cgroup_peak_mb": cgroup_peak,
                   "cgroup_baseline_mb": cgroup_baseline,
                   "cgroup": cgroup_path,
                   "png_bytes": png_bytes, "png_sha256": png_sha256,
                   "loadavg_before": loadavg_before,
                   "loadavg_after": metrics.loadavg()}
        (out / f"{label.replace(' ', '_')}.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False))

        top = [(path[0], seconds) for path, seconds in
               _flatten(trees[-1]) if len(path) == 1]
        top.sort(key=lambda item: item[1], reverse=True)
        accounted = sum(seconds for _, seconds in top)
        print(f"=== {label}: {walls[-1]:.2f} с, профилировщик "
              f"{accounted:.2f} с ===")
        for name, seconds in top[:getattr(args, "top", 25)]:
            print(f"{seconds:8.2f} с  {100 * seconds / accounted:5.1f}%  {name}")
        return walls
    finally:
        project.clear()
        app.exitQgis()


def _compare(args):
    import numpy as np
    from PIL import Image

    first = np.asarray(Image.open(args.first).convert("RGB")).astype(int)
    second = np.asarray(Image.open(args.second).convert("RGB")).astype(int)
    if first.shape != second.shape:
        raise SystemExit("разные размеры картинок")
    diff = np.abs(first - second).max(axis=2)
    changed = int((diff > args.threshold).sum())
    percent = 100.0 * changed / diff.size
    print(f"отличается {changed} из {diff.size} = {percent:.4f}% "
          f"(порог {args.threshold}), макс. разница {int(diff.max())}")
    if args.diff:
        out = np.zeros_like(first)
        out[..., 1] = 255
        out[diff > args.threshold] = (255, 0, 0)
        Image.fromarray(out.astype("uint8")).save(args.diff)
        print("карта различий:", args.diff)
    return percent


def main(argv=None):
    args = _parse_args(argv)
    if args.command == "compare":
        _compare(args)
        return 0
    label = getattr(args, "variant", "baseline")
    _run(args, label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
