"""Метрики стенда: пик RSS дерева процессов, cgroup и загрузка машины.

`memory.peak` cgroup включает страничный кэш прочитанных файлов (PBF,
SQLite, растр), поэтому как «пик RSS» он не годится: на этом стенде он
доходил до 9 ГБ при 1.3 ГБ памяти процессов. Основная метрика —
суммарный RSS всех процессов дерева, который сэмплируется в фоновом
потоке. Cgroup-пик сохраняется отдельно для справки.
"""

import os
import threading
import time
from pathlib import Path


def _status_rss_kb(pid):
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def _pss_kb(pid):
    """PSS процесса: общие страницы делятся между всеми, кто их отобразил."""
    try:
        for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _children_map():
    children = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            # Поле comm может содержать пробелы и скобки: ppid идёт
            # после последней закрывающей скобки.
            after = stat.rsplit(")", 1)[1].split()
            ppid = int(after[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    return children


def tree_memory_kb(root_pid=None):
    """Суммарные RSS и PSS процесса и всех его потомков, КБ.

    RSS считает общие библиотеки по разу на каждый процесс, поэтому
    восемь воркеров дают несколько гигабайт «лишнего». PSS делит общие
    страницы между всеми, кто их отобразил, и ближе к реальному объёму.
    """
    root_pid = root_pid or os.getpid()
    children = _children_map()
    rss_total = pss_total = 0
    stack = [root_pid]
    seen = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        rss = _status_rss_kb(pid)
        pss = _pss_kb(pid)
        rss_total += rss
        pss_total += pss if pss is not None else rss
        stack.extend(children.get(pid, ()))
    return rss_total, pss_total


def tree_rss_kb(root_pid=None):
    return tree_memory_kb(root_pid)[0]


class RSSMonitor:
    """Фоновый сэмплер пика памяти дерева процессов."""

    def __init__(self, interval=0.2):
        self.interval = interval
        self.peak_rss_kb = 0
        self.peak_pss_kb = 0
        self.baseline_rss_kb = None
        self.baseline_pss_kb = None
        self._stop = threading.Event()
        self._thread = None

    def _sample(self):
        rss, pss = tree_memory_kb()
        if self.baseline_rss_kb is None:
            self.baseline_rss_kb = rss
            self.baseline_pss_kb = pss
        if rss > self.peak_rss_kb:
            self.peak_rss_kb = rss
        if pss > self.peak_pss_kb:
            self.peak_pss_kb = pss

    def _loop(self):
        while not self._stop.is_set():
            self._sample()
            self._stop.wait(self.interval)

    def start(self):
        self._sample()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._sample()
        return {
            "peak_rss_mb": round(self.peak_rss_kb / 1024.0, 1),
            "peak_pss_mb": round(self.peak_pss_kb / 1024.0, 1),
            "baseline_rss_mb": (round(self.baseline_rss_kb / 1024.0, 1)
                                if self.baseline_rss_kb is not None else None),
            "baseline_pss_mb": (round(self.baseline_pss_kb / 1024.0, 1)
                                if self.baseline_pss_kb is not None else None),
        }


def cgroup_memory():
    """Вернуть (peak_mb, current_mb, cgroup_path) текущего процесса.

    Пик имеет смысл только в отдельном transient scope; значение
    включает страничный кэш, поэтому это вспомогательная метрика.
    """
    try:
        relative = ""
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == "0":
                relative = parts[2]
                break
        if not relative:
            return None, None, ""
        base = Path("/sys/fs/cgroup") / relative.lstrip("/")
        peak = int((base / "memory.peak").read_text().strip()) / 1048576
        current = int((base / "memory.current").read_text().strip()) / 1048576
        return round(peak, 1), round(current, 1), relative
    except (OSError, ValueError):
        return None, None, ""


def loadavg():
    try:
        return [round(float(value), 2)
                for value in Path("/proc/loadavg").read_text().split()[:3]]
    except (OSError, ValueError):
        return []


def cpu_count():
    return os.cpu_count() or 1
