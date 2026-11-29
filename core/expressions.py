import importlib.util
import inspect
import sys
from pathlib import Path

from .resources import resource_path


_LOADED = False

# Обёртки QGIS, которые заменили загруженные функции выражений.
# QGIS не владеет ими (registerFunction без передачи владения), поэтому
# ссылка должна жить: иначе Python удалит объект, а QGIS останется с
# указателем на освобождённую память.
_KEEP_ALIVE = []

# Класс быстрой обёртки: создаётся один раз, иначе повторная замена
# не отличила бы уже заменённые функции от обычных.
_FAST_CLASS = None


def load_expressions(progress=None, force=False):
    """Загружает пользовательские выражения QGIS.

    Модули выполняются заново при каждой загрузке: функции выражений
    регистрируются в QGIS по имени, поэтому после обновления плагина
    старые копии модулей из памяти Python не должны оставаться — иначе
    выражения проекта ссылались бы на несуществующие функции.
    """
    global _LOADED
    if _LOADED and not force:
        return []
    errors = []
    names = set()
    directory = Path(resource_path("expressions"))
    for path in sorted(directory.glob("*.py")):
        if path.name == "__init__.py":
            continue
        module_name = f"qgis_xtopo_expr_{path.stem}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            names.update(_module_function_names(module))
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")
            if progress:
                progress(f"WARNING: expression {path.name} failed: {exc}")
    _LOADED = True
    speed_up_functions(names)
    return errors


def _module_function_names(module):
    """Имена функций выражений, зарегистрированных модулем."""
    try:
        from qgis.core.additions.qgsfunction import QgsPyExpressionFunction
    except ImportError:
        return set()
    return {
        value.name() for value in vars(module).values()
        if isinstance(value, QgsPyExpressionFunction)
    }


def _fast_function_class():
    """Класс QGIS-обёртки с разбором сигнатуры один раз."""
    global _FAST_CLASS
    if _FAST_CLASS is not None:
        return _FAST_CLASS
    try:
        from qgis.core.additions.qgsfunction import QgsPyExpressionFunction
    except ImportError:
        return None

    class FastExpressionFunction(QgsPyExpressionFunction):
        """Функция выражения без `inspect.signature` на каждый вызов.

        QGIS на каждый вызов разбирает сигнатуру функции, это около
        7 мкс.  Вызовов на кадр тысячи, поэтому подпись разбирается
        один раз — при регистрации.
        """

        def __init__(self, source):
            super().__init__(
                source.function,
                source.name(),
                source.group(),
                source.helpText(),
                source.usesGeometry(None),
                source.referencedColumns(None),
                source.handlesNull(),
                source.params_as_list,
            )
            parameters = inspect.signature(source.function).parameters
            self._specials = tuple(
                name for name in ("context", "feature", "parent")
                if name in parameters
            )

        def func(self, values, context, parent, node):
            kwargs = {}
            for name in self._specials:
                if name == "context":
                    kwargs["context"] = context
                elif name == "feature":
                    kwargs["feature"] = context.feature() if context else None
                else:
                    kwargs["parent"] = parent
            try:
                if self.params_as_list:
                    return self.function(values, **kwargs)
                return self.function(*values, **kwargs)
            except Exception as exc:  # noqa: BLE001 - ошибка в выражении
                parent.setEvalErrorString(f"{exc}")
                return None

    _FAST_CLASS = FastExpressionFunction
    return FastExpressionFunction


def speed_up_functions(names=None):
    """Заменяет обёртки QGIS на свои: без разбора сигнатуры на вызов.

    ``names`` ограничивает замену функциями плагина: чужие
    ``QgsPyExpressionFunction`` из других плагинов не трогаем, иначе у
    них теряются вычисляемые ``usesGeometry``/``referencedColumns``.

    Возвращает число заменённых функций.  Функции-выражения вызываются
    тысячи раз на кадр, и разбор сигнатуры (`inspect.signature`) стоит
    около 7 мкс на вызов — это заметная доля времени подписей.
    """
    try:
        from qgis.core import QgsExpression
    except ImportError:
        return 0
    fast_class = _fast_function_class()
    if fast_class is None:
        return 0
    base_class = fast_class.__bases__[0]
    wanted = None if names is None else set(names)
    sources = [
        function for function in list(QgsExpression.Functions())
        if isinstance(function, base_class)
        and not isinstance(function, fast_class)
        and (wanted is None or function.name() in wanted)
    ]
    replaced = 0
    for source in sources:
        try:
            fast = fast_class(source)
        except Exception:
            continue
        name = source.name()
        if not QgsExpression.unregisterFunction(name):
            continue
        if not QgsExpression.registerFunction(fast):
            # Имя занято — возвращаем как было.
            QgsExpression.registerFunction(source)
            continue
        _KEEP_ALIVE.append(fast)
        replaced += 1
    return replaced


def registered_functions():
    """Имена зарегистрированных в QGIS пользовательских функций."""
    try:
        from qgis.core import QgsExpression
    except ImportError:
        return set()
    try:
        getter = getattr(QgsExpression, "Functions", None)
        if getter is None:
            getter = getattr(QgsExpression, "functions", None)
        if getter is None:
            return set()
        return {
            str(function.name()).lower() for function in getter()
        }
    except Exception:
        return set()
