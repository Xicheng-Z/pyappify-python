import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import pyappify
from pyappify import shortcut, standalone_updater


def read_shortcut(path):
    """Read a .lnk back through WScript.Shell, plus its "Run as administrator" bit."""
    script = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); "
        "@{target=$s.TargetPath; arguments=$s.Arguments; working_dir=$s.WorkingDirectory; "
        "icon=$s.IconLocation; description=$s.Description} | ConvertTo-Json -Compress"
    )
    completed = subprocess.run(
        [shortcut._powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
        env=dict(os.environ, LNK=path), capture_output=True, encoding="utf-8", check=True,
    )
    details = json.loads(completed.stdout)
    with open(path, "rb") as link_file:
        link_file.seek(0x14)
        details["run_as_admin"] = bool(int.from_bytes(link_file.read(4), "little") & 0x2000)
    return details


@unittest.skipUnless(os.name == "nt", "Windows shortcuts")
class TestCreateShortcut(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.working = os.path.join(self.root, "My App")
        self.out = os.path.join(self.root, "Start Menu")
        os.makedirs(os.path.join(self.working, "icons"))
        admin_patch = mock.patch.object(shortcut, "_is_current_user_admin", return_value=False)
        self.mock_is_admin = admin_patch.start()
        self.addCleanup(admin_patch.stop)

    def write_yml(self, text):
        with open(os.path.join(self.working, "pyappify.yml"), "w", encoding="utf-8") as file:
            file.write(text)

    def test_explicit_values_and_unicode(self):
        icon = os.path.join(self.working, "icons", "app.ico")
        open(icon, "wb").close()

        paths = pyappify.create_shortcut(
            name='Démo: "App"',
            target=sys.executable,
            arguments=["main.py", "--profile", "two words"],
            working_dir=self.working,
            icon=icon,
            run_as_admin=True,
            directories=[self.out],
        )

        self.assertEqual([os.path.join(self.out, "Démo_ _App_ (Admin).lnk")], paths)
        details = read_shortcut(paths[0])
        self.assertEqual(os.path.normcase(sys.executable), os.path.normcase(details["target"]))
        self.assertEqual('main.py --profile "two words"', details["arguments"])
        self.assertEqual(self.working, details["working_dir"])
        self.assertEqual(icon + ",0", details["icon"])
        self.assertEqual('Démo_ _App_ (Admin)', details["description"])
        self.assertTrue(details["run_as_admin"])

    def test_defaults_come_from_pyappify_yml_and_current_user_admin(self):
        self.write_yml(
            'name: "ok-demo"\n'
            'icon: "icons/icon.png"\n'
            "profiles:\n"
            '  - name: "China"\n'
            "    admin: true\n"
            '  - name: "Global"\n'
            '    main_script: "main.py"\n'
        )
        open(os.path.join(self.working, "icons", "icon.ico"), "wb").close()

        with mock.patch.object(pyappify, "app_profile", "Global"), mock.patch.object(
            shortcut.standalone, "_relaunch_argv",
            return_value=[sys.executable, "main.py", "--start"],
        ):
            self.mock_is_admin.return_value = False
            normal_paths = pyappify.create_shortcut(working_dir=self.working, directories=[self.out])
            self.mock_is_admin.return_value = True
            admin_paths = pyappify.create_shortcut(working_dir=self.working, directories=[self.out])

        normal_details = read_shortcut(normal_paths[0])
        self.assertEqual(os.path.join(self.out, "ok-demo.lnk"), normal_paths[0])
        # The profile's main_script, not the running command line (main.py --start).
        self.assertEqual(os.path.normcase(sys.executable), os.path.normcase(normal_details["target"]))
        self.assertEqual(
            subprocess.list2cmdline([os.path.join(self.working, "main.py")]), normal_details["arguments"]
        )
        self.assertEqual(os.path.join(self.working, "icons", "icon.ico") + ",0", normal_details["icon"])
        self.assertFalse(normal_details["run_as_admin"])

        admin_details = read_shortcut(admin_paths[0])
        self.assertEqual(os.path.join(self.out, "ok-demo (Admin).lnk"), admin_paths[0])
        self.assertEqual("ok-demo (Admin)", admin_details["description"])
        self.assertTrue(admin_details["run_as_admin"])

    def test_admin_and_normal_shortcuts_coexist_and_ignore_outside_icons(self):
        self.write_yml('icon: "../outside.ico"\n')
        open(os.path.join(self.root, "outside.ico"), "wb").close()
        kwargs = dict(target=sys.executable, arguments="", working_dir=self.working,
                      directories=[self.out])

        admin_path = pyappify.create_shortcut(run_as_admin=True, **kwargs)[0]
        normal_path = pyappify.create_shortcut(run_as_admin=None, **kwargs)[0]
        dedup_admin_paths = pyappify.create_shortcut(name="My App (Admin)", run_as_admin=True, **kwargs)

        self.assertEqual(os.path.join(self.out, "My App (Admin).lnk"), admin_path)
        self.assertEqual(os.path.join(self.out, "My App.lnk"), normal_path)
        self.assertEqual([], dedup_admin_paths, "existing (Admin) postfix is not duplicated")
        self.assertTrue(read_shortcut(admin_path)["run_as_admin"])
        normal_details = read_shortcut(normal_path)
        self.assertFalse(normal_details["run_as_admin"])
        self.assertNotIn("outside", normal_details["icon"])

    def test_returns_only_shortcuts_created_or_changed(self):
        icon = os.path.join(self.working, "icons", "app.ico")
        open(icon, "wb").close()
        kwargs = dict(name="Demo", target=sys.executable, arguments=["main.py"],
                      working_dir=self.working, icon=icon, run_as_admin=False)
        other = os.path.join(self.root, "Desktop")
        path = os.path.join(self.out, "Demo.lnk")

        self.assertEqual([path], pyappify.create_shortcut(directories=[self.out], **kwargs))
        before = os.stat(path).st_mtime_ns
        self.assertEqual([], pyappify.create_shortcut(directories=[self.out], **kwargs))
        self.assertEqual(before, os.stat(path).st_mtime_ns, "an up-to-date shortcut is not rewritten")

        # A new location is created while the up-to-date one is skipped.
        self.assertEqual(
            [os.path.join(other, "Demo.lnk")],
            pyappify.create_shortcut(directories=[self.out, other], **kwargs),
        )
        for change in (dict(arguments=["main.py", "--x"]), dict(icon=""),
                       dict(working_dir=self.root), dict(target=os.path.join(self.root, "x.exe"))):
            with self.subTest(change=change):
                self.assertEqual(
                    [path], pyappify.create_shortcut(directories=[self.out], **dict(kwargs, **change))
                )
                pyappify.create_shortcut(directories=[self.out], **kwargs)
        shortcut._set_run_as_admin(path, True)
        self.assertEqual([path], pyappify.create_shortcut(directories=[self.out], **kwargs))
        self.assertFalse(read_shortcut(path)["run_as_admin"])
        self.assertEqual("", read_shortcut(path)["arguments"].replace("main.py", ""))

    def test_disabled_locations_are_not_created_or_updated(self):
        kwargs = dict(name="Demo", target=sys.executable, arguments="", working_dir=self.working)
        with self.fake_known_folders():
            self.assertEqual([], pyappify.create_shortcut(start_menu=False, desktop=False, **kwargs))
            only_desktop = pyappify.create_shortcut(start_menu=False, **kwargs)
        self.assertEqual([os.path.join(self.root, "Desktop", "Demo.lnk")], only_desktop)
        self.assertFalse(os.path.exists(os.path.join(self.root, "Programs")))

    def fake_known_folders(self):
        folders = {
            shortcut._CSIDL_PROGRAMS: os.path.join(self.root, "Programs"),
            shortcut._CSIDL_DESKTOPDIRECTORY: os.path.join(self.root, "Desktop"),
        }
        return mock.patch.object(shortcut, "_known_folder", side_effect=folders.__getitem__)

    def fake_desktop_roots(self, **roots):
        environ = {k: v for k, v in os.environ.items()
                   if k.upper() not in {n.upper() for n in shortcut._DESKTOP_ROOT_VARIABLES}}
        environ.update(roots)
        return mock.patch.dict(os.environ, environ, clear=True)

    def test_refresh_updates_existing_onedrive_desktop_shortcuts(self):
        self.write_yml('name: "ok-demo"\n')
        onedrive = os.path.join(self.root, "OneDrive")
        business = os.path.join(self.root, "OneDrive - Work")
        os.makedirs(os.path.join(onedrive, "Desktop"))
        kwargs = dict(target=sys.executable, arguments=["main.py"], working_dir=self.working)
        onedrive_link = os.path.join(onedrive, "Desktop", "ok-demo.lnk")
        local_link = os.path.join(self.root, "Desktop", "ok-demo.lnk")
        pyappify.create_shortcut(directories=[os.path.join(onedrive, "Desktop")], **kwargs)
        pyappify.create_shortcut(directories=[os.path.join(self.root, "Desktop")], **kwargs)

        with self.fake_known_folders(), self.fake_desktop_roots(
            OneDrive=onedrive, OneDriveConsumer=onedrive, OneDriveCommercial=business,
            USERPROFILE=self.root,
        ):
            refreshed = pyappify.refresh_shortcuts(
                target=sys.executable, arguments=["main.py", "--v2"], working_dir=self.working
            )

        self.assertEqual(
            [os.path.join(self.root, "Programs", "ok-demo.lnk"), local_link, onedrive_link], refreshed
        )
        self.assertEqual("main.py --v2", read_shortcut(onedrive_link)["arguments"])
        self.assertFalse(os.path.exists(business), "a missing Desktop is not created")

    def test_refresh_writes_start_menu_and_only_an_existing_desktop_shortcut(self):
        self.write_yml('name: "ok-demo"\n')
        kwargs = dict(target=sys.executable, arguments=["main.py"], working_dir=self.working)
        desktop_link = os.path.join(self.root, "Desktop", "ok-demo.lnk")

        with self.fake_known_folders(), self.fake_desktop_roots():
            first = pyappify.refresh_shortcuts(**kwargs)
            self.assertEqual([os.path.join(self.root, "Programs", "ok-demo.lnk")], first)
            self.assertFalse(os.path.exists(desktop_link))

            pyappify.create_shortcut(desktop=True, start_menu=False, **kwargs)
            second = pyappify.refresh_shortcuts(
                target=sys.executable, arguments=["main.py", "--v2"], working_dir=self.working
            )

        self.assertEqual(first + [desktop_link], second)
        self.assertEqual("main.py --v2", read_shortcut(desktop_link)["arguments"])
        with self.fake_known_folders(), self.fake_desktop_roots():
            self.assertEqual([], pyappify.refresh_shortcuts(
                target=sys.executable, arguments=["main.py", "--v2"], working_dir=self.working
            ))

    def test_updater_refreshes_shortcuts_with_the_job_command_and_profile(self):
        self.write_yml(
            "profiles:\n"
            '  - name: "China"\n'
            '  - name: "Global"\n'
            "    admin: true\n"
        )
        job = {
            "repo_path": self.working,
            "profile": "Global",
            "relaunch": {"argv": [sys.executable, "main.py"], "cwd": self.working},
            "refresh_shortcuts": True,
        }
        self.mock_is_admin.return_value = True
        with self.fake_known_folders():
            paths = standalone_updater.refresh_shortcuts(job, mock.Mock())
            skipped = standalone_updater.refresh_shortcuts(
                dict(job, refresh_shortcuts=False), mock.Mock()
            )

        self.assertEqual([os.path.join(self.root, "Programs", "My App (Admin).lnk")], paths)
        self.assertEqual([], skipped)
        details = read_shortcut(paths[0])
        self.assertEqual("main.py", details["arguments"])
        self.assertTrue(details["run_as_admin"])

    def test_updater_only_logs_shortcut_failures(self):
        job = {"repo_path": self.working, "relaunch": {"argv": [sys.executable]},
               "refresh_shortcuts": True}
        log = mock.Mock()
        with mock.patch.object(shortcut, "refresh_shortcuts", side_effect=OSError("boom")):
            self.assertEqual([], standalone_updater.refresh_shortcuts(job, log))
        log.warning.assert_called_once()

    def test_shortcuts_use_pythonw_so_no_console_window_opens(self):
        scripts = os.path.join(self.root, "venv", "Scripts")
        os.makedirs(scripts)
        python = os.path.join(scripts, "python.exe")
        pythonw = os.path.join(scripts, "pythonw.exe")
        for path in (python, pythonw):
            open(path, "wb").close()

        self.assertEqual(pythonw, shortcut.windowless_python(python))
        self.assertEqual(pythonw, shortcut.windowless_python(os.path.join(scripts, "Python.EXE")))
        self.assertEqual(pythonw, shortcut.windowless_python(pythonw))
        other = os.path.join(self.root, "app.exe")
        self.assertEqual(other, shortcut.windowless_python(other))
        os.remove(pythonw)
        self.assertEqual(python, shortcut.windowless_python(python), "kept without a pythonw.exe")
        open(pythonw, "wb").close()

        # The default target (the running interpreter) and the updater's refresh.
        with mock.patch.object(shortcut.standalone, "_relaunch_argv",
                               return_value=[python, "-X", "utf8", "main.py"]):
            path = pyappify.create_shortcut(name="Demo", working_dir=self.working,
                                            directories=[self.out])[0]
        self.assertEqual(os.path.normcase(pythonw), os.path.normcase(read_shortcut(path)["target"]))
        self.assertEqual("-X utf8 main.py", read_shortcut(path)["arguments"])

        job = {"repo_path": self.working, "refresh_shortcuts": True,
               "relaunch": {"argv": [python, "main.py"], "cwd": self.working}}
        with self.fake_known_folders():
            refreshed = standalone_updater.refresh_shortcuts(job, mock.Mock())
        self.assertEqual(os.path.normcase(pythonw), os.path.normcase(read_shortcut(refreshed[0])["target"]))

    def make_python(self):
        scripts = os.path.join(self.root, "venv", "Scripts")
        os.makedirs(scripts, exist_ok=True)
        for name in ("python.exe", "pythonw.exe"):
            open(os.path.join(scripts, name), "wb").close()
        return os.path.join(scripts, "python.exe"), os.path.join(scripts, "pythonw.exe")

    def test_dev_checkout_shortcut_follows_main_script_and_use_pythonw(self):
        python, pythonw = self.make_python()
        self.write_yml(
            "profiles:\n"
            '  - name: "China"\n'
            '    main_script: "main.py"\n'
            "    use_pythonw: true\n"
            '  - name: "Global"\n'
        )
        main = os.path.join(self.working, "main.py")
        open(main, "w").close()
        # Started for debugging with a console Python and another script.
        debug_command = [python, "-X", "utf8", "-u", "main_debug.py"]

        with mock.patch.object(pyappify, "app_profile", "Global"):
            path = pyappify.create_shortcut(working_dir=self.working, directories=[self.out],
                                            command=debug_command)[0]
            details = read_shortcut(path)
            self.assertEqual(os.path.normcase(pythonw), os.path.normcase(details["target"]))
            self.assertEqual(subprocess.list2cmdline([main]), details["arguments"])

            self.write_yml(
                "profiles:\n"
                '  - name: "Global"\n'
                '    main_script: "main.py"\n'
            )
            path = pyappify.create_shortcut(working_dir=self.working, directories=[self.out],
                                            command=debug_command)[0]
            self.assertEqual(
                os.path.normcase(python), os.path.normcase(read_shortcut(path)["target"]),
                "use_pythonw defaults to false, as in the launcher",
            )

            exe = os.path.join(self.working, "app.exe")
            open(exe, "wb").close()
            self.write_yml('profiles:\n  - name: "Global"\n    main_script: "app.exe"\n')
            path = pyappify.create_shortcut(working_dir=self.working, directories=[self.out],
                                            command=debug_command)[0]
            details = read_shortcut(path)
            self.assertEqual(os.path.normcase(exe), os.path.normcase(details["target"]))
            self.assertEqual("", details["arguments"])

    def test_updater_refresh_runs_main_script_with_the_apps_python(self):
        python, pythonw = self.make_python()
        self.write_yml('profiles:\n  - name: "Global"\n    main_script: "main.py"\n    use_pythonw: true\n')
        job = {"repo_path": self.working, "refresh_shortcuts": True, "profile": "Global",
               "relaunch": {"argv": [python, "main_debug.py"], "cwd": self.working}}
        with self.fake_known_folders():
            path = standalone_updater.refresh_shortcuts(job, mock.Mock())[0]
        details = read_shortcut(path)
        self.assertEqual(os.path.normcase(pythonw), os.path.normcase(details["target"]))
        self.assertEqual(
            subprocess.list2cmdline([os.path.join(self.working, "main.py")]), details["arguments"]
        )

    def test_default_locations_are_start_menu_and_desktop(self):
        with mock.patch.object(shortcut, "_known_folder", side_effect=lambda csidl: str(csidl)):
            self.assertEqual(["2", "16"], shortcut._default_directories(True, True))
            self.assertEqual(["2"], shortcut._default_directories(True, False))
        programs = shortcut._known_folder(shortcut._CSIDL_PROGRAMS)
        self.assertTrue(programs.endswith(os.path.join("Start Menu", "Programs")))


class TestCreateShortcutPlatform(unittest.TestCase):
    def test_other_platforms_raise(self):
        with mock.patch.object(shortcut.os, "name", "posix"):
            with self.assertRaisesRegex(OSError, "only be created on Windows"):
                shortcut.create_shortcut()


if __name__ == "__main__":
    unittest.main()
