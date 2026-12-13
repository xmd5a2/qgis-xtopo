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

## Подпись Windows-инсталлятора

SmartScreen предупреждает о неподписанном exe, поэтому релизный инсталлятор
подписывается через [SignPath Foundation](https://signpath.org) (бесплатно
для open-source). Workflow — `.github/workflows/sign-installer.yml`,
конфигурация артефакта — `.signpath/artifact-configurations/default.xml`.

Подписывается только сборка, сделанная в GitHub Actions: SignPath проверяет
происхождение артефакта. Поэтому exe собирается заново, и его SHA-256
отличается от локальной сборки; актуальная сумма — в `SHA256SUMS` рядом с
файлом.

### Настройка (один раз)

1. Подать заявку в SignPath Foundation и дождаться одобрения. Условия:
   GPL-3.0, публичный репозиторий, MFA у мейнтейнеров, ручное подтверждение
   каждого релиза, раздел «Code signing policy» на главной странице (он есть
   в README).
2. В SignPath создать проект:
   - slug `qgis-xtopo`, repository URL
     `https://github.com/xmd5a2/qgis-xtopo`;
   - artifact configuration slug `default` — вставить XML из
     `.signpath/artifact-configurations/default.xml`;
   - signing policy `release-signing`: сертификат, trusted build system
     `GitHub.com`, origin verification для ветки `master`, approval process
     (ручное подтверждение; при одном мейнтейнере включить Allow
     self-approval, иначе подтвердить релиз некому).
3. В GitHub добавить:
   - секрет `SIGNPATH_API_TOKEN` — API-токен пользователя-субмиттера;
   - переменную `SIGNPATH_ORGANIZATION_ID`;
   - при других slug'ах — переменные `SIGNPATH_PROJECT_SLUG`,
     `SIGNPATH_SIGNING_POLICY_SLUG`, `SIGNPATH_ARTIFACT_CONFIGURATION_SLUG`
     (по умолчанию `qgis-xtopo`, `release-signing`, `default`).
4. Установить GitHub App SignPath, если SignPath требует его для проверки
   аудита.

### Выпуск с подписью

1. Собрать и проверить `master`, поднять версию, создать тег и **черновик**
   релиза с zip и инсталлятором.
2. Actions → `sign-installer` → Run workflow из `master`; указать
   `release_tag` (например, `v0.26.123`). Workflow проверит, что тег
   указывает на текущий `master`, соберёт инсталлятор, отправит его в
   SignPath и дождётся решения (до 60 минут).
3. Подтвердить запрос в SignPath (Approvers). Workflow проверит
   `Get-AuthenticodeSignature`, заменит exe в релизе и положит `SHA256SUMS`.
4. Опубликовать релиз; в описании сослаться на `SHA256SUMS` и раздел «Code
   signing policy» в README.

Подписывается только внешний exe: SmartScreen смотрит на него. Вложенные
бинарники (osmium) и uninstaller, который Inno Setup создаёт при установке,
не подписываются; на предупреждение SmartScreen это не влияет. Если
понадобится глубокая подпись, бинарники подписывают до сборки инсталлятора,
а uninstaller — через `SignTool` в Inno Setup.
