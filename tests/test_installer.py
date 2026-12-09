import importlib.util
import os
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "installer"


def _read(path):
    return path.read_text(encoding="utf-8")


def _load_build_plugin():
    path = ROOT / "tools" / "build_plugin.py"
    spec = importlib.util.spec_from_file_location("build_plugin", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstallerTest(unittest.TestCase):
    def test_script_exists(self):
        self.assertTrue((INSTALLER / "qgis-xtopo.iss").exists())
        self.assertTrue((INSTALLER / "scripts" / "install-qgis.ps1").exists())
        self.assertTrue((INSTALLER / "build-installer.sh").exists())
        self.assertTrue((INSTALLER / "build-installer.ps1").exists())

    def test_version_matches_metadata(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        match = re.search(r'#define MyAppVersion "([^"]+)"', text)
        self.assertIsNotNone(match)
        metadata = _read(ROOT / "metadata.txt")
        version = re.search(r"^version=(.+)$", metadata, re.MULTILINE).group(1).strip()
        self.assertEqual(match.group(1), version)

    def test_plugin_goes_to_the_qgis_profile(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("QGIS\\QGIS3\\profiles\\default", text)
        self.assertIn("python\\plugins\\qgis_xtopo", text)

    def test_plugin_is_enabled_in_ini(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("[PythonPlugins]", text)
        self.assertIn("qgis_xtopo=true", text)

    def test_shortcut_is_created(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("{autodesktop}\\QGIS-xtopo", text)
        self.assertIn("{group}\\QGIS-xtopo", text)
        self.assertIn("QGIS_XTOPO_OPEN=1", text)

    def test_qgis_is_searched_and_installed(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("qgis-bin.exe", text)
        self.assertIn("SOFTWARE\\QGIS\\QGIS3", text)
        self.assertIn("OSGeo4W", text)
        self.assertIn("install-qgis.ps1", text)

    def test_helper_downloads_qgis_installer(self):
        text = _read(INSTALLER / "scripts" / "install-qgis.ps1")
        self.assertIn("https://qgis.org/download/", text)
        self.assertIn("download.qgis.org/downloads", text)
        self.assertIn("msiexec.exe", text)
        self.assertIn("qgis-bin.exe", text)

    def test_qgis_is_installed_through_osgeo4w(self):
        # Сетевой установщик OSGeo4W с фиксированным списком пакетов:
        # качает только QGIS LTR вместо полного standalone-MSI.
        text = _read(INSTALLER / "scripts" / "install-qgis.ps1")
        self.assertIn("osgeo4w-setup.exe", text)
        self.assertIn("download.osgeo.org/osgeo4w/v2/", text)
        self.assertIn("qgis-ltr", text)
        self.assertIn("-P", text)
        self.assertIn("LOCALAPPDATA", text)

    def test_msi_stays_as_a_fallback(self):
        text = _read(INSTALLER / "scripts" / "install-qgis.ps1")
        self.assertIn("Install-Osgeo4W", text)
        self.assertIn("Install-Msi", text)
        # Сначала пробуем OSGeo4W, и только потом MSI.
        self.assertLess(text.index("Install-Osgeo4W)"), text.index("Install-Msi)"))

    def test_both_qgis_layouts_are_supported(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("qgis-bin.exe", text)
        self.assertIn("qgis-ltr-bin.exe", text)
        self.assertIn("qgis-ltr.bat", text)

    def test_installer_works_without_admin_rights(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("PrivilegesRequired=lowest", text)

    def test_qgis_install_is_verified_not_trusted(self):
        # Код возврата скрипта не признак успеха: заглушка powershell.exe
        # (в wine) выходит с 0, ничего не сделав. Проверяем результат.
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("Installed := QgisExe;", text)
        self.assertIn("FileExists(LogFile)", text)

    def test_qgis_question_is_asked_on_a_visible_page(self):
        # Вопрос задаётся при нажатии «Далее» на странице выбора каталога:
        # из CurPageChanged мастер после ответа сразу завершается.
        text = _read(INSTALLER / "qgis-xtopo.iss")
        self.assertIn("AskInstallQgis", text)
        self.assertIn("wpSelectDir", text)
        self.assertIn("NextButtonClick", text)

    def test_helper_writes_log_at_start(self):
        text = _read(INSTALLER / "scripts" / "install-qgis.ps1")
        self.assertIn("Скрипт установки QGIS запущен", text)

    def test_install_check_script_exists(self):
        script = INSTALLER / "scripts" / "check-qgis-install.py"
        self.assertTrue(script.exists())
        text = _read(script)
        self.assertIn("qgis_xtopo", text)
        self.assertIn("GetDriverByName", text)

    def test_ci_can_verify_the_installation(self):
        workflow = ROOT / ".github" / "workflows" / "verify-qgis-install.yml"
        self.assertTrue(workflow.exists())
        text = _read(workflow)
        self.assertIn("install-qgis.ps1", text)
        self.assertIn("check-qgis-install.py", text)

    def test_version_info_is_set_for_code_signing(self):
        text = _read(INSTALLER / "qgis-xtopo.iss")
        for directive in (
            "VersionInfoVersion={#MyAppVersion}",
            "VersionInfoTextVersion={#MyAppVersion}",
            "VersionInfoProductVersion={#MyAppVersion}",
            "VersionInfoProductTextVersion={#MyAppVersion}",
            "VersionInfoCompany={#MyAppPublisher}",
            "VersionInfoDescription={#MyAppName} Setup",
            "VersionInfoCopyright=",
            "VersionInfoProductName={#MyAppName}",
            "VersionInfoOriginalFileName=",
        ):
            self.assertIn(directive, text)

    def test_signing_workflow_signs_the_installer(self):
        workflow = ROOT / ".github" / "workflows" / "sign-installer.yml"
        self.assertTrue(workflow.exists())
        text = _read(workflow)
        self.assertIn("signpath/github-action-submit-signing-request", text)
        self.assertIn("actions/upload-artifact", text)
        self.assertIn("SIGNPATH_ORGANIZATION_ID", text)
        self.assertIn("Get-AuthenticodeSignature", text)
        self.assertIn("release_tag", text)

    def test_signpath_artifact_configuration_restricts_metadata(self):
        config = ROOT / ".signpath" / "artifact-configurations" / "default.xml"
        self.assertTrue(config.exists())
        text = _read(config)
        for attribute in (
            "product-name=",
            "product-version=",
            "file-version=",
            "company-name=",
            "copyright=",
            "original-filename=",
        ):
            self.assertIn(attribute, text)

    def test_launcher_installs_the_latest_dist_build(self):
        text = _read(INSTALLER / "install-and-run.sh")
        self.assertIn("QGIS_XTOPO_DIST", text)
        self.assertIn('$ROOT/dist', text)
        self.assertNotIn("qgis-xtopo-ready", text)

    def test_build_does_not_make_a_ready_bundle(self):
        text = _read(ROOT / "tools" / "build_plugin.py")
        self.assertNotIn("qgis-xtopo-ready", text)


class DistPruningTest(unittest.TestCase):
    """dist не разрастается: остаются пять последних сборок одного типа."""

    def test_old_builds_are_removed(self):
        module = _load_build_plugin()
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            names = []
            for index in range(7):
                path = directory / f"qgis_xtopo-0.{index}.zip"
                path.write_text("x", encoding="utf-8")
                os.utime(path, (1000 + index, 1000 + index))
                names.append(path.name)
            setup = directory / "qgis-xtopo-setup-0.7.exe"
            setup.write_text("x", encoding="utf-8")

            removed = module.prune_builds(directory, "qgis_xtopo-*.zip")

            self.assertEqual(sorted(path.name for path in removed), names[:2])
            self.assertEqual(
                sorted(path.name for path in directory.glob("*.zip")), names[2:]
            )
            # Сборки другого типа чистка не затрагивает.
            self.assertTrue(setup.exists())

    def test_installer_prunes_setup_builds(self):
        text = _read(INSTALLER / "build-installer.sh")
        self.assertIn("prune_builds", text)
        self.assertIn("qgis-xtopo-setup-*.exe", text)
        text = _read(INSTALLER / "build-installer.ps1")
        self.assertIn("Remove-OldBuilds", text)
        self.assertIn("qgis-xtopo-setup-*.exe", text)


if __name__ == "__main__":
    unittest.main()
