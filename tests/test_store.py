import io
import json
import os
import runpy
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

import store


class BlobTransport:
    """Contract fake at the HTTP boundary; no real credentials or network."""
    def __init__(self):
        self.data = None
        self.version = 0
        self.requests = []
        self.conflict = False

    def __call__(self, request, timeout):
        self.requests.append(request)
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["authorization"] == "Bearer vercel_blob_rw_example_secret"
        if request.method == "GET":
            assert request.full_url == "https://example.private.blob.vercel-storage.com/downloads.json?cache=0"
            if self.data is None:
                raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, io.BytesIO(b""))
            msg = Message()
            msg["ETag"] = str(self.version)
            response = io.BytesIO(json.dumps(self.data).encode())
            response.status, response.headers = 200, msg
            return response
        assert request.method == "PUT"
        assert request.full_url == "https://vercel.com/api/blob/?pathname=downloads.json"
        assert headers["x-api-version"] == "13"
        assert headers["x-vercel-blob-access"] == "private"
        assert headers["x-vercel-blob-store-id"] == "example"
        assert headers["x-add-random-suffix"] == "0"
        if self.conflict:
            self.conflict = False
            self.data = [{"url": "https://other/download"}] + (self.data or [])
            self.version += 1
        if self.data is not None and headers["x-allow-overwrite"] == "0":
            body = b'{"error":{"code":"bad_request","message":"Blob already exists"}}'
            raise urllib.error.HTTPError(request.full_url, 400, "exists", {}, io.BytesIO(body))
        if self.data is not None and headers.get("x-if-match") != str(self.version):
            body = b'{"error":{"code":"precondition_failed"}}'
            raise urllib.error.HTTPError(request.full_url, 412, "conflict", {}, io.BytesIO(body))
        self.data = json.loads(request.data)
        self.version += 1
        response = io.BytesIO(b'{}')
        response.status, response.headers = 200, {}
        return response


class StoreTests(unittest.TestCase):
    def test_standard_environment_and_private_access(self):
        with patch.dict(os.environ, {
            "BLOB_READ_WRITE_TOKEN": "vercel_blob_rw_example_secret",
            "BLOB_STORE_ID": "store_example",
            "BLOB_WEBHOOK_PUBLIC_KEY": "webhook-key-not-a-storage-token",
            "NEW_READ_WRITE_TOKEN": "stale-token",
            "NEW_STORE_ID": "stale-store",
            "BLOB_ACCESS": "public",
        }, clear=True):
            configured = runpy.run_path(store.__file__)
        self.assertEqual(configured["BLOB_TOKEN"], "vercel_blob_rw_example_secret")
        self.assertEqual(configured["BLOB_STORE_ID"], "store_example")
        self.assertEqual(configured["BLOB_ACCESS"], "private")
        self.assertEqual(configured["_store_id"](), "example")

    def setUp(self):
        self.settings = patch.multiple(store, BLOB_TOKEN="vercel_blob_rw_example_secret",
            BLOB_STORE_ID="", BLOB_ACCESS="private", BLOB_BASE="https://vercel.com/api/blob")
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.transport = BlobTransport()
        self.network = patch.object(store.urllib.request, "urlopen", self.transport)
        self.network.start()
        self.addCleanup(self.network.stop)
        self.sleep = patch.object(store.time, "sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def test_create_update_list_and_clear(self):
        self.assertTrue(store.log_download("https://one", title="one"))
        self.assertTrue(store.log_download("https://two"))
        self.assertTrue(store.log_download("https://one", title="updated"))
        records = store.list_downloads()
        self.assertEqual([r["url"] for r in records], ["https://one", "https://two"])
        self.assertEqual(records[0]["title"], "updated")
        self.assertTrue(store.clear_downloads())
        self.assertEqual(store.list_downloads(), [])

    def test_concurrent_update_keeps_both_records(self):
        store.log_download("https://original")
        self.transport.conflict = True
        self.assertTrue(store.log_download("https://mine"))
        self.assertEqual({r["url"] for r in store.list_downloads()},
                         {"https://original", "https://mine", "https://other/download"})

    def test_concurrent_first_creation_keeps_both_records(self):
        self.transport.conflict = True
        self.assertTrue(store.log_download("https://mine"))
        self.assertEqual(len(store.list_downloads()), 2)

    def test_failed_read_never_writes(self):
        for status in (403, 500):
            with self.subTest(status=status), patch.object(store, "_request", return_value=(status, b"denied", {})) as req:
                self.assertFalse(store.log_download("https://mine"))
                self.assertEqual(req.call_count, 1)
                self.assertFalse(store.health()["ok"])
                with self.assertRaises(store.StorageError):
                    store.list_downloads()

    def test_invalid_history_never_overwrites(self):
        for body in (b"invalid", b"{}", b"null", b"[1]", b'[{}]'):
            with self.subTest(body=body), patch.object(store, "_request", return_value=(200, body, {"ETag": "1"})) as req:
                self.assertFalse(store.log_download("https://mine"))
                self.assertEqual(req.call_count, 1)

    def test_missing_etag_never_overwrites(self):
        with patch.object(store, "_request", return_value=(200, b"[]", {})) as req:
            self.assertFalse(store.log_download("https://mine"))
            self.assertEqual(req.call_count, 1)

    def test_retry_exhaustion_is_reported(self):
        with patch.object(store, "_put", side_effect=store.Conflict("busy")) as put:
            self.assertFalse(store.log_download("https://mine"))
            self.assertEqual(put.call_count, store.MAX_ATTEMPTS)
            self.assertIn("busy", store.health()["detail"])

    def test_disabled_storage(self):
        with patch.object(store, "BLOB_TOKEN", ""):
            self.assertFalse(store.log_download("https://mine"))
            self.assertEqual(store.list_downloads(), [])
            self.assertFalse(store.ping()["ok"])
            self.assertEqual(self.transport.requests, [])

    def test_store_id_normalization_and_mismatch(self):
        with patch.object(store, "BLOB_STORE_ID", "store_example"):
            self.assertEqual(store._store_id(), "example")
        with patch.object(store, "BLOB_STORE_ID", "different"):
            self.assertFalse(store.log_download("https://mine"))
            self.assertEqual(self.transport.requests, [])

    def test_delete_contract(self):
        with patch.object(store, "_request", return_value=(204, b"", {})) as req:
            store._delete("ping.json")
            args = req.call_args.args
            self.assertEqual(args[:2], ("https://vercel.com/api/blob/delete", "POST"))
            self.assertEqual(json.loads(args[2]), {"urls": ["https://example.private.blob.vercel-storage.com/ping.json"]})

    def test_ping_checks_content_overwrite_and_cleanup(self):
        data = {}
        def put(key, value, etag=None):
            data[key] = dict(value)
        def read(key):
            return data[key], "1"
        with patch.object(store, "_put", side_effect=put) as write, patch.object(store, "_read", side_effect=read), patch.object(store, "_delete") as delete:
            self.assertTrue(store.ping()["ok"])
            self.assertEqual(write.call_count, 2)
            self.assertEqual(write.call_args.args[2], "1")
            delete.assert_called_once()
            self.assertNotEqual(delete.call_args.args[0], store.BLOB_KEY)

    def test_ping_cleans_up_on_read_failure(self):
        with patch.object(store, "_put"), patch.object(store, "_read", side_effect=store.StorageError("read failed")), patch.object(store, "_delete") as delete:
            self.assertFalse(store.ping()["ok"])
            delete.assert_called_once()

    def test_ping_reports_delete_failure(self):
        with patch.object(store, "_put"), patch.object(store, "_read", side_effect=store.StorageError("read failed")), patch.object(store, "_delete", side_effect=store.StorageError("delete failed")):
            result = store.ping()
            self.assertFalse(result["ok"])
            self.assertIn("delete failed", result["detail"])

    def test_errors_redact_token(self):
        error = store._error("write", 403, store.BLOB_TOKEN.encode())
        self.assertNotIn(store.BLOB_TOKEN, str(error))


if __name__ == "__main__":
    unittest.main()
