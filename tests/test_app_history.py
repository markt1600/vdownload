import importlib
import os
import sys
import types
import unittest
from unittest.mock import patch

import store


class AppHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Keep media resolution outside these auth/history integration tests.
        download = types.ModuleType("download")
        streamlib = types.ModuleType("streamlib")
        streamlib.resolve_stream = lambda *a: {}
        streamlib.download_video = lambda *a: None
        with patch.dict(sys.modules, {"download": download, "streamlib": streamlib}):
            cls.module = importlib.import_module("app")

    def setUp(self):
        self.settings = patch.multiple(self.module, PASS="normal-test", ADMIN_PW="admin-test")
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.client = self.module.app.test_client()

    def login(self, password):
        self.assertEqual(self.client.post("/api/login", json={"pass": password}).status_code, 200)

    def test_only_admin_can_list(self):
        with patch.object(store, "list_downloads", return_value=[{"url": "https://one"}]):
            self.assertEqual(self.client.get("/api/admin/downloads").status_code, 401)
            self.login("normal-test")
            self.assertEqual(self.client.get("/api/admin/downloads").status_code, 403)
            self.login("admin-test")
            response = self.client.get("/api/admin/downloads")
            self.assertEqual(response.json["items"], [{"url": "https://one"}])
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_read_and_clear_failures_are_not_success(self):
        self.login("admin-test")
        with patch.object(store, "list_downloads", side_effect=store.StorageError("read failed")):
            response = self.client.get("/api/admin/downloads")
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json["ok"])
        with patch.object(store, "enabled", return_value=True), patch.object(store, "clear_downloads", return_value=False):
            self.assertEqual(self.client.post("/api/admin/clear").status_code, 503)

    def test_both_roles_record_downloads_and_report_storage_failure(self):
        def media(url, ref, tmpdir):
            path = os.path.join(tmpdir, "video.mp4")
            with open(path, "wb") as handle:
                handle.write(b"test video")
            return path, "mp4"
        for password in ("normal-test", "admin-test"):
            for recorded in (True, False):
                with self.subTest(password=password, recorded=recorded):
                    self.login(password)
                    with patch.object(self.module, "download_video", side_effect=media), patch.object(store, "log_download", return_value=recorded) as log, patch.object(store, "enabled", return_value=True):
                        response = self.client.get("/api/download?u=https://one&title=Title", buffered=True)
                        self.assertEqual(response.data, b"test video")
                        self.assertEqual(response.headers["X-Download-Recorded"], "yes" if recorded else "failed")
                        log.assert_called_once_with("https://one", title="Title", thumb="", site="", vid_id="")
                        response.close()


if __name__ == "__main__":
    unittest.main()
