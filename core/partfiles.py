"""Блокировка файла загрузки и уникальные временные имена.

Два экземпляра QGIS с общим каталогом карт писали в один и тот же
``.part``: докачка с ``O_APPEND`` давала смешанный файл, а удаление
общего куска ломало загрузку у другого процесса.  Теперь загрузка
занимает блокировку на файле: второй процесс ждёт её освобождения, а
не пишет в тот же inode.

Блокировка — обычный файл ``<имя>.lock``, созданный с ``O_EXCL``.
Устаревшая блокировка (процесс упал) снимается по возрасту.
"""

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

# Сколько ждать освобождения блокировки, секунды.
LOCK_TIMEOUT = 60.0
# После какого возраста блокировка считается устаревшей, секунды.
LOCK_STALE = 1800.0


@contextmanager
def part_lock(path, timeout=LOCK_TIMEOUT, stale=LOCK_STALE):
    """Блокировка на файл загрузки.

    Исключение внутри блока означает, что загрузка не удалась: файл
    освобождается, а следующий процесс может повторить попытку.
    """
    lock = Path(f"{path}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            handle = os.open(
                str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                age = 0.0
            if age > stale:
                # Процесс упал, не сняв блокировку.
                lock.unlink(missing_ok=True)
                continue
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"Файл {path} уже скачивается другим процессом"
                )
            time.sleep(0.5)
            continue
        try:
            os.write(handle, str(os.getpid()).encode("ascii", "replace"))
        except OSError:
            pass
        finally:
            os.close(handle)
        break
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def unique_part(path):
    """Временное имя рядом с файлом: своё на каждый поток и процесс."""
    path = Path(path)
    return path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.part"
    )
