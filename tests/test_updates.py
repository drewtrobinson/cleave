"""Tests for update checks and the self-update swap, against a fake GitHub API."""
import http.server
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

from cleave import updater  # noqa: E402


def make_zip(exe=b"NEW-EXE", manifest=b'{"version": "9.9.9"}'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Cleave/Cleave.exe", exe)
        z.writestr("Cleave/Browser Extension/manifest.json", manifest)
        z.writestr("Cleave/Browser Extension/background.js", "// new")
        z.writestr("Cleave/README.txt", "new readme")
    return buf.getvalue()


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(handler):
    srv = _Srv(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class FakeGitHub:
    """api host = 127.0.0.1:<api>, file storage host = localhost:<cdn> (a different host, like GitHub)."""

    def __init__(self, version="9.9.9", private=False, with_asset=True):
        self.version, self.private, self.with_asset = version, private, with_asset
        self.zip = make_zip()
        self.setup = b"MZ pretend installer " * 2000
        self.setup_digest = None  # None = the real sha256
        self.cdn_saw_auth = []
        fake = self

        class CDN(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.cdn_saw_auth.append(self.headers.get("Authorization"))
                if self.headers.get("Authorization"):  # S3 rejects requests that carry a GitHub token
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = fake.setup if "/setup" in self.path else fake.zip
                rng = self.headers.get("Range")
                if rng:
                    a, _, b = rng.split("=")[1].partition("-")
                    a, b = int(a), int(b or len(body) - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{len(body)}")
                    body = body[a:b + 1]
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(body)

        self.cdn, self.cdn_port = start(CDN)

        class API(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def reply(self, code, obj=None, headers=None):
                body = json.dumps(obj or {}).encode()
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                auth = self.headers.get("Authorization")
                if fake.private and auth is None:
                    return self.reply(404, {"message": "Not Found"})
                if auth and auth != "Bearer good-token":
                    return self.reply(401, {"message": "Bad credentials"})
                if self.path == "/repos/me/cleave/releases/latest":
                    import hashlib
                    assets = [{"name": "Cleave-portable.zip", "size": len(fake.zip),
                               "url": f"http://127.0.0.1:{fake.api_port}/repos/me/cleave/releases/assets/1"},
                              {"name": "Cleave-setup.exe", "size": len(fake.setup),
                               "digest": "sha256:" + (fake.setup_digest or hashlib.sha256(fake.setup).hexdigest()),
                               "url": f"http://127.0.0.1:{fake.api_port}/repos/me/cleave/releases/assets/2"}]
                    return self.reply(200, {"tag_name": f"v{fake.version}", "name": f"Cleave {fake.version}",
                                            "body": "New things", "html_url": "https://github.com/me/cleave/releases/x",
                                            "assets": assets if fake.with_asset else []})
                if self.path == "/repos/me/cleave/releases/assets/1":
                    assert self.headers.get("Accept") == "application/octet-stream"
                    return self.reply(302, headers={"Location": f"http://localhost:{fake.cdn_port}/signed/zip?sig=1"})
                if self.path == "/repos/me/cleave/releases/assets/2":
                    return self.reply(302, headers={"Location": f"http://localhost:{fake.cdn_port}/signed/setup?sig=1"})
                self.reply(404)

        self.api, self.api_port = start(API)
        self.base = f"http://127.0.0.1:{self.api_port}"

    def close(self):
        for s in (self.api, self.cdn):
            s.shutdown()
            s.server_close()


class InstalledTests(unittest.TestCase):
    """A copy installed with Cleave-setup.exe: data in the user profile, updates via the installer."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_installed_copy_downloads_the_installer(self):
        gh = FakeGitHub()
        try:
            rel = updater.check("me/cleave", api=gh.base)
            self.assertTrue(rel.setup_url and rel.setup_sha256)
            staged = updater.download_setup(rel, workdir=self.tmp)
            with open(staged["setup"], "rb") as f:
                self.assertEqual(f.read(), gh.setup)
            self.assertTrue(staged["setup"].endswith("Cleave-setup.exe"))
            gh.setup_digest = "0" * 64  # a damaged or tampered installer is refused
            with self.assertRaises(updater.UpdateError):
                updater.download_setup(updater.check("me/cleave", api=gh.base), workdir=self.tmp)
        finally:
            gh.close()

    def test_run_setup_is_silent(self):
        from unittest import mock
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            updater.run_setup(os.path.join(self.tmp, "Cleave-setup.exe"))
        args = popen.call_args[0][0]
        self.assertTrue(args[0].endswith("Cleave-setup.exe"))
        self.assertIn("/SILENT", args)
        self.assertIn("/CLOSEAPPLICATIONS", args)

    def test_data_location(self):
        from unittest import mock
        from cleave import paths
        exe = os.path.join(self.tmp, "app", "Cleave.exe")
        os.makedirs(os.path.dirname(exe))
        home = os.path.join(self.tmp, "home")
        env = {"APPDATA": home, "HOME": home, "USERPROFILE": home}
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", exe), \
                mock.patch.dict(os.environ, env):
            self.assertFalse(paths.is_installed())
            self.assertEqual(paths.data_dir(), os.path.join(self.tmp, "app", "Cleave Data"))  # portable
            open(os.path.join(self.tmp, "app", paths.INSTALLED_MARKER), "w").close()
            self.assertTrue(paths.is_installed())
            self.assertIsNone(paths.portable_dir())
            self.assertEqual(paths.data_dir(), paths.user_dir())  # installed: the user profile
            self.assertTrue(paths.data_dir().startswith(home))


class VersionTests(unittest.TestCase):
    def test_compare(self):
        self.assertTrue(updater.is_newer("1.3.0", "1.2.0"))
        self.assertTrue(updater.is_newer("v1.10.0", "1.9.9"))
        self.assertTrue(updater.is_newer("1.2.1", "1.2"))
        self.assertFalse(updater.is_newer("1.2.0", "1.2.0"))
        self.assertFalse(updater.is_newer("1.2", "1.2.0"))
        self.assertFalse(updater.is_newer("1.1.9", "1.2.0"))

    def test_secret_round_trip(self):
        stored = updater.protect_secret("ghp_example")
        self.assertNotEqual(stored, "")
        self.assertEqual(updater.unprotect_secret(stored), "ghp_example")
        self.assertEqual(updater.unprotect_secret(""), "")


class CheckTests(unittest.TestCase):
    def test_public_repo(self):
        gh = FakeGitHub()
        try:
            r = updater.check("me/cleave", api=gh.base)
            self.assertEqual(r.version, "9.9.9")
            self.assertTrue(r.newer)
            self.assertTrue(r.asset_url.endswith("/assets/1"))
        finally:
            gh.close()

    def test_private_repo_needs_token(self):
        gh = FakeGitHub(private=True)
        try:
            with self.assertRaises(updater.UpdateError) as cm:
                updater.check("me/cleave", api=gh.base)
            self.assertIn("token", str(cm.exception))
            with self.assertRaises(updater.UpdateError) as cm:
                updater.check("me/cleave", token="wrong", api=gh.base)
            self.assertIn("refused the token", str(cm.exception))
            self.assertEqual(updater.check("me/cleave", token="good-token", api=gh.base).version, "9.9.9")
        finally:
            gh.close()

    def test_bad_repo_name(self):
        with self.assertRaises(updater.UpdateError):
            updater.check("not a repo")


class SelfUpdateTests(unittest.TestCase):
    def setUp(self):
        self.app = tempfile.mkdtemp()
        self.exe = os.path.join(self.app, "Cleave.exe")
        with open(self.exe, "wb") as f:
            f.write(b"OLD-EXE")
        os.makedirs(os.path.join(self.app, "Browser Extension"))
        with open(os.path.join(self.app, "Browser Extension", "manifest.json"), "w") as f:
            f.write('{"version": "1.2.0"}')

    def tearDown(self):
        shutil.rmtree(self.app, ignore_errors=True)

    def read(self, *p):
        with open(os.path.join(self.app, *p), "rb") as f:
            return f.read()

    def test_download_stage_swap_and_cleanup(self):
        gh = FakeGitHub(private=True)
        try:
            rel = updater.check("me/cleave", token="good-token", api=gh.base)
            staged = updater.download_and_stage(rel, token="good-token", exe_path=self.exe)
            self.assertEqual(self.read("Cleave.exe"), b"OLD-EXE")  # nothing replaced yet
            self.assertTrue(gh.cdn_saw_auth and not any(gh.cdn_saw_auth), "token must not go to the file host")
            updater.swap_in(staged, exe_path=self.exe)
            self.assertEqual(self.read("Cleave.exe"), b"NEW-EXE")
            self.assertEqual(self.read("Cleave.exe.old"), b"OLD-EXE")
            self.assertEqual(self.read("Browser Extension", "manifest.json"), b'{"version": "9.9.9"}')
            self.assertEqual(self.read("Browser Extension", "background.js"), b"// new")
            self.assertEqual(self.read("README.txt"), b"new readme")
            updater.cleanup_after_update(exe_path=self.exe)
            self.assertEqual(sorted(os.listdir(self.app)), ["Browser Extension", "Cleave.exe", "README.txt"])
        finally:
            gh.close()

    def test_release_without_zip_yet(self):
        gh = FakeGitHub(with_asset=False)
        try:
            rel = updater.check("me/cleave", api=gh.base)
            with self.assertRaises(updater.UpdateError) as cm:
                updater.download_and_stage(rel, exe_path=self.exe)
            self.assertIn("build may still be running", str(cm.exception))
        finally:
            gh.close()

    def test_damaged_download(self):
        gh = FakeGitHub()
        gh.zip = b"this is not a zip"
        try:
            rel = updater.check("me/cleave", api=gh.base)
            with self.assertRaises(updater.UpdateError):
                updater.download_and_stage(rel, exe_path=self.exe)
            self.assertEqual(self.read("Cleave.exe"), b"OLD-EXE")
        finally:
            gh.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
