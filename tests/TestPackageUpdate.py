import functools
import hashlib
import http.server
import json
import logging
import os
import shutil
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

from pyappify import package_apply, package_range, package_update

LOG = logging.getLogger("test-package-update")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _sha_file(path):
    with open(path, "rb") as source:
        return _sha(source.read())


def write_files(root, files):
    for rel, data in files.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as target:
            target.write(data)


def meta(version, files, sources=None):
    return {
        "format": 1, "app": "app", "profile": "p", "platform": "win32", "version": version,
        "repository": "o/r", "index_name": "app-win32-p-update.json",
        "update": {"sources": sources or [{"type": "github", "repo": "o/r"}]},
        "files": {rel: {"size": len(data), "sha256": _sha(data)} for rel, data in files.items()},
    }


# Update packages are laid out like the portable install.
PREFIX = "data/apps/app/"
ROOT_FILES = {"app.cmd": b"@echo run", PREFIX + "app.json": b'{"new": 1}'}


# The portable archive's layout: everything in one top folder.
TOP = "app/"


def full_zip(path, version, files, sources=None, top=""):
    with zipfile.ZipFile(path, "w") as archive:
        for rel, data in files.items():
            archive.writestr(top + PREFIX + rel, data)
        for name, data in ROOT_FILES.items():
            archive.writestr(top + name, data)
        archive.writestr(top + PREFIX + package_apply.PACKAGE_FILE, json.dumps(meta(version, files, sources)))
    return path


def delta_zip(path, version, old, new, sources=None, top="", changes_in_top=False):
    """changes_in_top: changes.json in the top folder with paths from it, else at the
    zip's root with paths from the root."""
    changes = {
        "added": sorted(rel for rel in new if rel not in old),
        "modified": sorted([rel for rel in new if rel in old and old[rel] != new[rel]] + [package_apply.PACKAGE_FILE]),
        "deleted": sorted(rel for rel in old if rel not in new),
    }
    with zipfile.ZipFile(path, "w") as archive:
        for rel in changes["added"] + changes["modified"]:
            if rel in new:
                archive.writestr(top + PREFIX + rel, new[rel])
        archive.writestr(top + PREFIX + package_apply.PACKAGE_FILE, json.dumps(meta(version, new, sources)))
        # MirrorChyan's packages list root files too.
        changes["modified"].append("app.cmd")
        archive.writestr(top + "app.cmd", b"@echo run")
        base = "" if changes_in_top else top
        listed = {key: [base + (name if name == "app.cmd" else PREFIX + name) for name in names]
                  for key, names in changes.items()}
        archive.writestr((top if changes_in_top else "") + package_apply.CHANGES_FILE, json.dumps(listed))
    return path


V1 = {
    "python/python.exe": b"python",
    "python/Lib/site-packages/lib/__init__.py": b"lib 1",
    "python/Lib/site-packages/gone/__init__.py": b"gone",
    "working/main.py": b"print('v1')",
}
V2 = {
    "python/python.exe": b"python",
    "python/Lib/site-packages/lib/__init__.py": b"lib 2",
    "python/Lib/site-packages/new/__init__.py": b"new",
    "working/main.py": b"print('v2')",
}


class PackageTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.app = os.path.join(self.root, "data", "apps", "app")
        write_files(self.app, V1)
        write_files(self.app, {"working/configs/user.json": b"{}", "app.json": b"{}"})
        with open(os.path.join(self.app, package_apply.PACKAGE_FILE), "w", encoding="utf-8") as target:
            json.dump(meta("v1.0.0", V1), target)
        self.dist = os.path.join(self.root, "dist")
        os.makedirs(self.dist)

    def read(self, rel):
        with open(os.path.join(self.app, *rel.split("/")), "rb") as source:
            return source.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.app, *rel.split("/")))

    def assert_v2(self):
        for rel, data in V2.items():
            self.assertEqual(self.read(rel), data, rel)
        self.assertFalse(self.exists("python/Lib/site-packages/gone"))
        # Files in neither version stay.
        self.assertEqual(self.read("working/configs/user.json"), b"{}")
        self.assertEqual(self.read("app.json"), b"{}")
        # Root files of the package stay out of the app folder and the install root.
        self.assertFalse(self.exists("app.cmd"))
        self.assertFalse(os.path.exists(os.path.join(self.root, "app.cmd")))
        self.assertEqual(package_update.installed_version(self.app), "v1.1.0")


class TestApply(PackageTestCase):
    def test_incremental_package(self):
        # Python leaves caches in a deleted package's folder; the folder still goes.
        write_files(self.app, {"python/Lib/site-packages/gone/__pycache__/x.pyc": b"c"})
        path = delta_zip(os.path.join(self.dist, "d.zip"), "v1.1.0", V1, V2)
        package_apply.apply_package(self.app, path, LOG)
        self.assert_v2()
        self.assertEqual(os.listdir(os.path.join(self.app, ".update")), [])

    def test_full_package(self):
        path = full_zip(os.path.join(self.dist, "f.zip"), "v1.1.0", V2)
        exe = os.path.join(self.app, "python", "python.exe")
        before = os.stat(exe).st_mtime_ns
        package_apply.apply_package(self.app, path, LOG)
        self.assert_v2()
        # Unchanged files are left as they are.
        self.assertEqual(os.stat(exe).st_mtime_ns, before)

    def test_locked_backup_is_listed_for_later(self):
        path = full_zip(os.path.join(self.dist, "f.zip"), "v1.1.0", V2)
        real_rmtree = shutil.rmtree

        def rmtree(target, ignore_errors=False, **kwargs):
            if "backup-" in os.path.basename(target):
                return  # as if a locked file kept the folder
            return real_rmtree(target, ignore_errors=ignore_errors, **kwargs)

        with mock.patch.object(package_apply.shutil, "rmtree", side_effect=rmtree):
            package_apply.apply_package(self.app, path, LOG)
        leftovers = package_apply.read_json(os.path.join(self.app, ".update", "leftovers.json"))
        self.assertEqual(len(leftovers), 1)
        package_apply.remove_leftovers(self.app)
        self.assertFalse(os.path.exists(leftovers[0]))
        self.assertFalse(os.path.exists(os.path.join(self.app, ".update", "leftovers.json")))

    def test_incremental_refuses_changed_base(self):
        write_files(self.app, {"working/main.py": b"edited"})
        path = delta_zip(os.path.join(self.dist, "d.zip"), "v1.1.0", V1, V2)
        with self.assertRaises(package_apply.ApplyError):
            package_apply.apply_package(self.app, path, LOG)
        self.assertEqual(self.read("working/main.py"), b"edited")
        self.assertEqual(package_update.installed_version(self.app), "v1.0.0")

    def test_bad_file_rolls_back(self):
        path = full_zip(os.path.join(self.dist, "f.zip"), "v1.1.0", V2)
        broken = os.path.join(self.dist, "broken.zip")
        with zipfile.ZipFile(path) as source, zipfile.ZipFile(broken, "w") as target:
            for info in source.infolist():
                data = source.read(info)
                target.writestr(info, b"corrupt" if info.filename == PREFIX + "working/main.py" else data)
        with self.assertRaises(package_apply.ApplyError):
            package_apply.apply_package(self.app, broken, LOG)
        for rel, data in V1.items():
            self.assertEqual(self.read(rel), data, rel)
        self.assertFalse(self.exists("python/Lib/site-packages/new/__init__.py"))
        self.assertEqual(package_update.installed_version(self.app), "v1.0.0")

    def test_rejects_paths_outside_the_app(self):
        path = os.path.join(self.dist, "evil.zip")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(PREFIX + package_apply.PACKAGE_FILE, json.dumps(meta("v2", {})))
            archive.writestr(PREFIX + "../evil.txt", b"x")
        with self.assertRaises(package_apply.ApplyError):
            package_apply.apply_package(self.app, path, LOG)
        self.assertFalse(os.path.exists(os.path.join(self.root, "data", "apps", "evil.txt")))

    def test_packages_in_a_top_folder(self):
        for name, build in [
            ("full", lambda path: full_zip(path, "v1.1.0", V2, top=TOP)),
            ("delta, changes.json at the root", lambda path: delta_zip(path, "v1.1.0", V1, V2, top=TOP)),
            ("delta, changes.json in the top folder",
             lambda path: delta_zip(path, "v1.1.0", V1, V2, top=TOP, changes_in_top=True)),
        ]:
            with self.subTest(name):
                self.setUp()
                path = build(os.path.join(self.dist, "p.zip"))
                package_apply.apply_package(self.app, path, LOG)
                self.assert_v2()

    def test_rejects_a_package_without_the_app_folder(self):
        path = os.path.join(self.dist, "flat.zip")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(package_apply.PACKAGE_FILE, json.dumps(meta("v1.1.0", V2)))
            for rel, data in V2.items():
                archive.writestr(rel, data)
        with self.assertRaisesRegex(package_apply.ApplyError, "data/apps/<name>"):
            package_apply.apply_package(self.app, path, LOG)
        self.assertEqual(package_update.installed_version(self.app), "v1.0.0")

    def test_job_falls_back_to_full_package(self):
        write_files(self.app, {"working/main.py": b"edited"})
        job = {
            "app_dir": self.app, "version": "v1.1.0", "previous_version": "v1.0.0",
            "package_path": delta_zip(os.path.join(self.dist, "d.zip"), "v1.1.0", V1, V2),
            "full_fallback": {"path": full_zip(os.path.join(self.dist, "f.zip"), "v1.1.0", V2)},
            "pid": None, "relaunch": {"argv": None},
        }
        self.assertTrue(package_apply.run_job(job, LOG))
        self.assert_v2()


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class _Ranged(_Quiet):
    """Answers ``Range: bytes=a-b`` like GitHub and MirrorChyan do, and counts requests."""

    requests = []

    def do_GET(self):
        header = self.headers.get("Range")
        path = self.translate_path(self.path)
        if not header or not os.path.isfile(path):
            return super().do_GET()
        start, end = (int(part) for part in header.split("=", 1)[1].split("-"))
        with open(path, "rb") as source:
            size = os.fstat(source.fileno()).st_size
            end = min(end, size - 1)
            source.seek(start)
            data = source.read(end - start + 1)
        type(self).requests.append((start, end))
        self.send_response(206)
        self.send_header("Content-Range", "bytes {}-{}/{}".format(start, end, size))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestRanges(unittest.TestCase):
    def test_merge_spans(self):
        self.assertEqual(package_range.merge_spans([(0, 10), (20, 30), (10 ** 6, 10 ** 6 + 5)], gap=100),
                         [(0, 30), (10 ** 6, 10 ** 6 + 5)])
        spans = [(index * 1000, index * 1000 + 10) for index in range(100)]
        self.assertLessEqual(len(package_range.merge_spans(spans, gap=1, max_requests=10)), 10)

    def test_diff_files(self):
        old = {"a/x.py": {"sha256": "1"}, "a/b/y.py": {"sha256": "2"}, "keep.txt": {"sha256": "3"}}
        new = {"a/x.py": {"sha256": "9"}, "c/z.py": {"sha256": "4"}, "keep.txt": {"sha256": "3"}}
        self.assertEqual(package_range.diff_files(old, new), {
            "added": ["c/z.py"], "modified": ["a/x.py"], "deleted": ["a/b/y.py"],
            "added_dir": ["c"], "deleted_dir": ["a/b"]})


class TestClient(PackageTestCase):
    def serve(self, ranges=False):
        _Ranged.requests = []
        handler = functools.partial(_Ranged if ranges else _Quiet, directory=self.dist)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:{}/".format(server.server_address[1])

    def publish(self, deltas=True, top=""):
        full = full_zip(os.path.join(self.dist, "full.zip"), "v1.1.0", V2, top=top)
        index = {"version": "v1.1.0", "notes": "- Faster\n- Fixed", "deltas": [],
                 "full": {"file": "full.zip", "sha256": _sha_file(full), "size": os.path.getsize(full)}}
        if deltas:
            delta = delta_zip(os.path.join(self.dist, "delta.zip"), "v1.1.0", V1, V2)
            index["deltas"].append({"from": "v1.0.0", "file": "delta.zip", "sha256": _sha_file(delta)})
        with open(os.path.join(self.dist, "app-win32-p-update.json"), "w", encoding="utf-8") as target:
            json.dump(index, target)

    def use_sources(self, sources):
        path = os.path.join(self.app, package_apply.PACKAGE_FILE)
        with open(path, "w", encoding="utf-8") as target:
            json.dump(meta("v1.0.0", V1, sources), target)
        patcher = mock.patch.dict(os.environ, {package_update.PACKAGE_DIR_ENV: self.app})
        patcher.start()
        self.addCleanup(patcher.stop)

    def update(self, version="v1.1.0"):
        result = package_update.update_to_version(version, start=False, pid=0)
        with open(result["job_path"], "r", encoding="utf-8") as source:
            job = json.load(source)
        job["relaunch"] = {"argv": None}
        self.assertTrue(package_apply.run_job(job, LOG))
        return result

    def test_http_source_lists_and_applies_incremental_package(self):
        self.publish()
        self.use_sources([{"type": "http", "url": self.serve()}])
        versions = package_update.get_version_list()
        self.assertEqual([(item["version"], item["relation"]) for item in versions],
                         [("v1.1.0", "newer"), ("v1.0.0", "current")])
        self.assertEqual(versions[0]["update_note"], ["Faster", "Fixed"])
        result = self.update()
        self.assertEqual(result["package"], "incremental")
        self.assertEqual(result["update_note"], ["Faster", "Fixed"])
        self.assert_v2()
        self.assertFalse(os.path.exists(os.path.join(self.app, ".update", "incremental.zip")))

    def test_edited_install_downloads_full_package(self):
        self.publish()
        self.use_sources([{"type": "http", "url": self.serve()}])
        write_files(self.app, {"working/main.py": b"edited"})
        self.assertEqual(self.update()["package"], "full")
        self.assert_v2()

    def test_github_source_uses_release_bodies(self):
        self.use_sources([{"type": "github", "repo": "o/r"}])
        releases = [
            {"tag_name": "v1.1.0", "body": "## Changes\r\n* One\r\n- Two", "assets": [{"name": "app-win32-p-update.json"}]},
            {"tag_name": "v1.2.0-beta", "prerelease": True, "body": "- Beta", "assets": [{"name": "app-win32-p-update.json"}]},
            {"tag_name": "v0.9.0", "body": "- No packages", "assets": []},
        ]
        with mock.patch.object(package_update, "_get_json", return_value=releases) as get_json:
            versions = package_update.get_version_list()
        self.assertIn("api.github.com/repos/o/r/releases", get_json.call_args[0][0])
        self.assertEqual([item["version"] for item in versions], ["v1.1.0", "v1.0.0"])
        self.assertEqual(versions[0]["update_note"], ["One", "Two"])

    def test_github_download_urls(self):
        url, base = package_update._index_location(
            {"type": "github", "repo": "o/r"}, meta("v1", {}), "app/v1.1.0")
        self.assertEqual(url, "https://github.com/o/r/releases/download/app%2Fv1.1.0/app-win32-p-update.json")
        self.assertEqual(base, "https://github.com/o/r/releases/download/app%2Fv1.1.0")

    def test_mirrorchyan_with_cdk_downloads_its_package(self):
        self.publish(deltas=False)
        base = self.serve()
        self.use_sources([{"type": "mirrorchyan", "rid": "app"}, {"type": "http", "url": base}])
        delta = delta_zip(os.path.join(self.dist, "mc.zip"), "v1.1.0", V1, V2)
        answer = {"version_name": "v1.1.0", "release_note": "- From MirrorChyan", "update_type": "incremental",
                  "url": base + "mc.zip", "sha256": _sha_file(delta)}
        package_update.set_mirrorchyan_cdk("secret-cdk")
        with mock.patch.object(package_update, "_mirrorchyan_query", return_value=answer) as query:
            self.assertEqual(package_update.get_version_list()[0]["update_note"], ["From MirrorChyan"])
            result = self.update()
        self.assertEqual(query.call_args[0][3], "secret-cdk")
        self.assertEqual(result["package"], "incremental")
        self.assert_v2()

    def test_mirrorchyan_without_cdk_downloads_from_next_source(self):
        self.publish()
        self.use_sources([{"type": "mirrorchyan", "rid": "app"}, {"type": "http", "url": self.serve()}])
        answer = {"version_name": "v1.1.0", "release_note": "- From MirrorChyan"}
        with mock.patch.object(package_update, "_mirrorchyan_query", return_value=answer):
            self.assertEqual(package_update.get_version_list()[0]["version"], "v1.1.0")
            self.assertEqual(self.update()["package"], "incremental")
        self.assert_v2()

    def test_mirrorchyan_bad_cdk_still_lists(self):
        self.use_sources([{"type": "mirrorchyan", "rid": "app"}])
        package_update.set_mirrorchyan_cdk("bad")
        calls = []

        def query(source, package, current, cdk, timeout):
            calls.append(cdk)
            if cdk:
                raise package_update.MirrorChyanError(7002, "MirrorChyan error 7002")
            return {"version_name": "v1.1.0", "release_note": ""}

        with mock.patch.object(package_update, "_mirrorchyan_query", side_effect=query):
            self.assertEqual(package_update.get_version_list()[0]["version"], "v1.1.0")
        # Listing never sends the CDK: a query with it counts as a download.
        self.assertEqual(calls, [""])

    def test_source_settings(self):
        self.use_sources([{"type": "github", "repo": "o/r"}, {"type": "mirrorchyan", "rid": "app"}])
        self.assertEqual(package_update.get_update_sources()["selected"], "github")
        package_update.set_update_source("mirrorchyan")
        self.assertEqual(package_update.get_update_sources(),
                         {"sources": ["github", "mirrorchyan"], "selected": "mirrorchyan", "chosen": True,
                          "has_mirrorchyan_cdk": False, "mirrorchyan_rid": "app"})
        with self.assertRaises(ValueError):
            package_update.set_update_source("http")

    def test_app_rid_adds_mirrorchyan(self):
        self.use_sources([{"type": "github", "repo": "o/r"}])
        info = package_update.get_update_sources()
        self.assertEqual((info["sources"], info["chosen"], info["mirrorchyan_rid"]), (["github"], False, None))
        info = package_update.set_mirrorchyan_rid("my-rid")
        self.assertEqual((info["sources"], info["selected"], info["mirrorchyan_rid"]),
                         (["github", "mirrorchyan"], "github", "my-rid"))
        package_update.set_update_source("mirrorchyan")
        self.assertEqual(package_update.get_update_sources()["selected"], "mirrorchyan")
        self.assertEqual(package_update.set_mirrorchyan_rid("")["sources"], ["github"])

    def test_package_rid_wins_over_app_rid(self):
        self.use_sources([{"type": "mirrorchyan", "rid": "packaged"}])
        self.assertEqual(package_update.set_mirrorchyan_rid("other")["mirrorchyan_rid"], "packaged")

    def test_check_mirrorchyan_cdk(self):
        self.use_sources([{"type": "mirrorchyan", "rid": "app", "channel": "beta"}])
        answer = {"version_name": "v1.1.0", "cdk_expired_time": 1900000000}
        with mock.patch.object(package_update, "_mirrorchyan_query", return_value=answer) as query:
            self.assertEqual(package_update.check_mirrorchyan_cdk(" good "),
                             {"valid": True, "code": 0, "message": "", "expires_at": 1900000000})
        source, _, current, cdk, _ = query.call_args[0]
        self.assertEqual((source["rid"], source["channel"], current, cdk), ("app", "beta", "v1.0.0", "good"))
        error = package_update.MirrorChyanError(7002, "MirrorChyan error 7002")
        with mock.patch.object(package_update, "_mirrorchyan_query", side_effect=error):
            result = package_update.check_mirrorchyan_cdk("bad")
        self.assertEqual((result["valid"], result["code"]), (False, 7002))
        with mock.patch.object(package_update, "_mirrorchyan_query",
                               side_effect=package_update.PackageUpdateError("offline")):
            with self.assertRaises(package_update.PackageUpdateError):
                package_update.check_mirrorchyan_cdk("any")

    def test_purchase_url(self):
        self.assertEqual(package_update.mirrorchyan_purchase_url("r", "ok-script"),
                         "https://mirrorchyan.com/zh/projects?rid=r&source=ok-script")
        self.assertEqual(package_update.mirrorchyan_purchase_url("r", language="en_US"),
                         "https://mirrorchyan.com/en/projects?rid=r")

    def test_reads_changed_files_from_the_full_package_with_ranges(self):
        # An unchanged file larger than the index request, first in the zip.
        big = os.urandom(6 * 1024 * 1024)
        write_files(self.app, {"python/big.dll": big})
        global V1, V2
        old_v1, old_v2 = V1, V2
        V1, V2 = dict({"python/big.dll": big}, **V1), dict({"python/big.dll": big}, **V2)
        self.addCleanup(lambda: globals().update(V1=old_v1, V2=old_v2))
        self.publish(deltas=False)
        self.use_sources([{"type": "http", "url": self.serve(ranges=True)}])
        result = self.update()
        self.assertEqual(result["package"], "incremental")
        self.assert_v2()
        fetched = sum(end - start + 1 for start, end in _Ranged.requests)
        self.assertLess(fetched, len(big) // 2)
        self.assertLessEqual(len(_Ranged.requests), 4)

    def test_reads_changed_files_from_a_full_package_in_a_top_folder(self):
        self.publish(deltas=False, top=TOP)
        self.use_sources([{"type": "http", "url": self.serve(ranges=True)}])
        self.assertEqual(self.update()["package"], "incremental")
        self.assertTrue(_Ranged.requests)
        self.assert_v2()

    def test_server_without_ranges_gets_the_full_package(self):
        self.publish(deltas=False)
        self.use_sources([{"type": "http", "url": self.serve()}])
        self.assertEqual(self.update()["package"], "full")
        self.assert_v2()

    def test_prebuilt_incremental_package_comes_first(self):
        self.publish()
        self.use_sources([{"type": "http", "url": self.serve(ranges=True)}])
        self.assertEqual(self.update()["package"], "incremental")
        self.assertEqual(_Ranged.requests, [])
        self.assert_v2()

    def test_mirrorchyan_full_package_is_read_with_ranges(self):
        self.publish(deltas=False)
        base = self.serve(ranges=True)
        self.use_sources([{"type": "mirrorchyan", "rid": "app"}])
        package_update.set_mirrorchyan_cdk("secret-cdk")
        full = os.path.join(self.dist, "full.zip")
        answer = {"version_name": "v1.1.0", "release_note": "", "update_type": "full", "url": base + "full.zip",
                  "sha256": _sha_file(full), "filesize": os.path.getsize(full)}
        with mock.patch.object(package_update, "_mirrorchyan_query", return_value=answer):
            self.assertEqual(self.update()["package"], "incremental")
        self.assertTrue(_Ranged.requests)
        self.assert_v2()

    def test_finds_app_dir_from_bundled_python(self):
        executable = os.path.join(self.app, "python", "pythonw.exe")
        self.assertEqual(package_update.find_app_dir({}, executable), os.path.abspath(self.app))
        self.assertIsNone(package_update.find_app_dir({}, os.path.join(self.root, "python.exe")))


if __name__ == "__main__":
    unittest.main()
