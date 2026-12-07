import importlib
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import pyappify


ENV_KEYS = (
    "PYAPPIFY_VERSION",
    "PYAPPIFY_EXECUTABLE",
    "PYAPPIFY_APP_VERSION",
    "PYAPPIFY_APP_STARTING_VERSION",
    "PYAPPIFY_UPDATE_NOTE",
    "PYAPPIFY_APP_JSON_PATH",
    "PYAPPIFY_LOCALE",
)


class TestUpdateEnv(unittest.TestCase):
    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        # This checkout's HEAD may carry a version tag; keep these tests about the env.
        detect = mock.patch.object(
            pyappify.standalone, "detect_app_checkout", return_value=(None, None)
        )
        detect.start()
        self.addCleanup(detect.stop)

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(pyappify)

    def _reload_with_env(self, **env):
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        for key, value in env.items():
            os.environ[key] = value
        return importlib.reload(pyappify)

    def test_starting_version_falls_back_to_app_version(self):
        module = self._reload_with_env(PYAPPIFY_APP_VERSION="1.2.3")

        self.assertEqual("1.2.3", module.app_version)
        self.assertEqual("1.2.3", module.app_starting_version)
        self.assertFalse(module.is_app_updated())
        self.assertFalse(module.is_updated())
        self.assertFalse(module.is_app_downgraded())
        self.assertFalse(module.is_downgrade())

    def test_missing_versions_are_not_update_or_downgrade(self):
        module = self._reload_with_env()

        self.assertIsNone(module.app_version)
        self.assertIsNone(module.app_starting_version)
        self.assertFalse(module.is_app_updated())
        self.assertFalse(module.is_app_downgraded())

    def test_detects_update_and_downgrade(self):
        module = self._reload_with_env(
            PYAPPIFY_APP_VERSION="2.0.0",
            PYAPPIFY_APP_STARTING_VERSION="1.0.0",
        )

        self.assertTrue(module.is_app_updated())
        self.assertTrue(module.is_updated())
        self.assertFalse(module.is_app_downgraded())
        self.assertFalse(module.is_downgrade())

        module = self._reload_with_env(
            PYAPPIFY_APP_VERSION="1.0.0",
            PYAPPIFY_APP_STARTING_VERSION="2.0.0",
        )

        self.assertFalse(module.is_app_updated())
        self.assertFalse(module.is_updated())
        self.assertTrue(module.is_app_downgraded())
        self.assertTrue(module.is_downgrade())

    def test_returns_update_notes_from_json_array(self):
        module = self._reload_with_env(
            PYAPPIFY_UPDATE_NOTE='["first change", "second change"]'
        )

        self.assertEqual(["first change", "second change"], module.get_update_notes())
        self.assertEqual(["first change", "second change"], module.get_update_note())

    def test_invalid_or_missing_update_notes_return_empty_list(self):
        self.assertEqual([], self._reload_with_env().get_update_notes())
        self.assertEqual(
            [],
            self._reload_with_env(PYAPPIFY_UPDATE_NOTE="not json").get_update_notes(),
        )
        self.assertEqual(
            [],
            self._reload_with_env(PYAPPIFY_UPDATE_NOTE='"single note"').get_update_notes(),
        )

    def test_without_launcher_uses_version_tag_of_the_checkout(self):
        pyappify.standalone.detect_app_checkout.return_value = ("v1.4.0", "main")
        module = self._reload_with_env()

        self.assertEqual("v1.4.0", module.app_version)
        self.assertEqual("main", module.app_ref)
        self.assertEqual("v1.4.0", module.app_starting_version)
        self.assertFalse(module.is_app_updated())

    def test_direct_start_with_launcher_file_detects_installed_version(self):
        pyappify.standalone.detect_app_checkout.return_value = ("v1.4.0", None)
        with TemporaryDirectory() as directory:
            executable = Path(directory) / "demo.exe"
            executable.touch()
            module = self._reload_with_env(PYAPPIFY_EXECUTABLE=str(executable))

        self.assertEqual("v1.4.0", module.app_version)
        self.assertEqual("v1.4.0", module.app_starting_version)
        self.assertIsNone(module.app_ref)
        self.assertFalse(module.is_app_updated())

    def test_launcher_metadata_takes_precedence(self):
        detect = pyappify.standalone.detect_app_checkout
        detect.reset_mock()
        for launcher in ("1.2.1", "1.2.2"):
            with self.subTest(launcher=launcher):
                module = self._reload_with_env(PYAPPIFY_VERSION=launcher, PYAPPIFY_APP_VERSION="v2.0.0")
                self.assertEqual("v2.0.0", module.app_version)
                module = self._reload_with_env(PYAPPIFY_VERSION=launcher)
                self.assertIsNone(module.app_version)
        detect.assert_not_called()

    def test_without_dulwich_import_and_launcher_query_still_work(self):
        # -S disables site packages; no Dulwich import hook or package mutation.
        script = """
import importlib.util
import sys
from unittest import mock
assert importlib.util.find_spec("dulwich") is None
import pyappify
if sys.argv[1] == "launcher":
    assert pyappify.pyappify_version == "1.2.2"
    assert pyappify.app_version == "v1.2.0"
    assert pyappify.app_starting_version == "v1.2.0"
    assert not pyappify.is_app_updated()
    with mock.patch.object(pyappify.launcher, "_run_launcher_api") as api:
        api.return_value = [{"version": "v1.2.0"}]
        assert pyappify.get_version_list() == api.return_value
        assert api.call_args[0][0][0] == "--get-version-list"
        api.assert_called_once()
    sys.exit(0)
assert pyappify.app_version is None
assert pyappify.app_starting_version is None
assert not pyappify.is_app_updated()
with mock.patch.object(pyappify.launcher, "_run_launcher_api") as api:
    for launcher_file in (None, "demo.exe"):
        pyappify.pyappify_executable = launcher_file
        try:
            pyappify.get_version_list()
        except pyappify.standalone.StandaloneUpdateError as exc:
            assert "Dulwich" in str(exc) and "Python 3.10+" in str(exc), str(exc)
        else:
            raise AssertionError("Missing standalone dependency was not reported")
    api.assert_not_called()
"""
        source = Path(pyappify.__file__).resolve().parent.parent
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYAPPIFY_")}
        env["PYTHONPATH"] = str(source)
        for mode in ("direct", "launcher"):
            with self.subTest(mode=mode):
                if mode == "launcher":
                    env.update(PYAPPIFY_VERSION="1.2.2", PYAPPIFY_APP_VERSION="v1.2.0")
                result = subprocess.run(
                    [sys.executable, "-S", "-c", script, mode], env=env, cwd=str(source),
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_reads_locale_with_english_fallback(self):
        self.assertEqual("zh-CN", self._reload_with_env(PYAPPIFY_LOCALE="zh-CN").get_locale())
        self.assertEqual("en", self._reload_with_env().get_locale())


class TestPipIndexTestMode(unittest.TestCase):
    def test_round_trip_and_validation(self):
        with mock.patch.dict(os.environ, {"PYAPPIFY_PYTHON_TEST": "1"}), mock.patch.object(
            pyappify.updates, "_test_pip_index_url", ""
        ), mock.patch.object(pyappify.launcher, "_run_launcher_api") as run:
            self.assertEqual("", pyappify.get_pip_index_config()["pip_index_url"])
            for url in pyappify.PIP_INDEX_URLS:
                result = pyappify.set_pip_index_url(url)
                self.assertEqual(result, pyappify.get_pip_index_config())
                self.assertEqual(url, result["pip_index_url"])
                self.assertEqual("", result["default"])
                self.assertEqual(list(pyappify.PIP_INDEX_URLS), result["options"])
            with self.assertRaises(ValueError):
                pyappify.set_pip_index_url("default")
            for value in (None, 1, False):
                with self.assertRaises(TypeError):
                    pyappify.set_pip_index_url(value)
            event = __import__("threading").Event()
            event.set()
            with self.assertRaises(InterruptedError):
                pyappify.get_pip_index_config(exit_event=event)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
