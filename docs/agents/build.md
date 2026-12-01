# Сборка, установка и выпуск

Справочная часть `AGENTS.md`. Команды — в `AGENTS.md`, проверка в реальном
QGIS и Windows-инсталлятор — `docs/agents/runtime.md`.

- После изменения поведения: тесты зелёные →
  `python3 tools/build_plugin.py --install` → `./installer/build-installer.sh`.
  Инсталлятор собирается всегда, даже если правка не про Windows: он
  содержит ту же копию плагина.
- `tools/build_plugin.py` кладёт сборку в `dist/qgis_xtopo-<версия>.zip`;
  `--install` ставит её в профиль QGIS. `installer/install-and-run.sh`
  запускает последнюю сборку из `dist/`, `tools/run_qgis.sh` собирает,
  ставит и открывает QGIS с панелью.
- Сборка Windows-инсталлятора под Wine занимает около 95 минут (два
  замера: 5 719 и 5 753 с). Ставьте таймаут не меньше 100 минут. Это
  холодные замеры; при уже прогретом `~/.cache/wineprefix-inno` повторная
  компиляция Inno Setup идёт секунды (проверено: 5 с), но таймаут всё равно
  оставляйте с запасом.
- При смене версии правьте `metadata.txt` **и** `#define MyAppVersion`
  в `installer/qgis-xtopo.iss`. Правила нумерации — `docs/agents/git.md`.
- **В `dist/` — не больше 5 сборок одного типа.** Устаревшие однотипные
  файлы (`qgis_xtopo-<версия>.zip`, `qgis-xtopo-setup-<версия>.exe`)
  удаляют при новой сборке сами `tools/build_plugin.py` и
  `installer/build-installer.sh`/`.ps1`, чтобы каталог не разрастался.
  При сборке в отдельном worktree его `dist/` пуст, и автоочистка не видит
  корневой `dist/`: после копирования артефактов лишние файлы удаляйте
  вручную, иначе лимит нарушится.
- `dist/`, `output/`, `installer/payload/`, `__pycache__/`,
  `resources/automap.qgz` — артефакты, не редактировать.
- **Каталог сборки не должен содержать `build` или `dist` в пути.**
  `tools/build_plugin.py` исключает каталоги `EXCLUDE_DIRS` (`build`,
  `dist`, `__pycache__`) по любой компоненте пути, поэтому сборка в
  worktree вида `…/build` молча теряет `core/`, `gui/`, `tests/`: в
  архиве остаётся несколько файлов, а установленный плагин не
  запускается. Собирайте в каталоге без таких компонент и проверяйте
  архив — записей в полном пакете сотни:
  `python3 -c "import zipfile; print(len(zipfile.ZipFile('dist/qgis_xtopo-<версия>.zip').namelist()))"`.
- CI тесты не запускает: workflows собирают Windows-инсталлятор и
  бинарники osmium и проверяют установку QGIS через OSGeo4W.
