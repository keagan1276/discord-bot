import unittest
from unittest.mock import patch

import dayz_sources


class NitradoSourceTests(unittest.TestCase):
    def test_entry_path_joins_filename_to_configured_directory(self):
        self.assertEqual(
            dayz_sources._entry_remote_path({"name": "server.ADM"}, "dayzxb/config"),
            "dayzxb/config/server.ADM",
        )

    def test_entry_path_keeps_full_relative_path(self):
        self.assertEqual(
            dayz_sources._entry_remote_path({"path": "dayzxb/config/server.ADM"}, "x"),
            "dayzxb/config/server.ADM",
        )

    def test_api_reader_downloads_latest_modified_adm_only(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
            "admin_log_path": "dayzxb/config",
        }
        with patch.object(dayz_sources, "_api_json", side_effect=[
            {"entries": [
                {"name": "older.ADM", "modified_at": "2026-12-10T18:00:00Z"},
                {"name": "newest.ADM", "modified_at": "2026-12-10T19:00:00Z"},
                {"name": "settings.cfg", "modified_at": "2026-12-10T20:00:00Z"},
            ]},
            {"token": {"url": "https://download.example/file", "token": "temporary"}},
        ]) as api_json, patch.object(dayz_sources.urllib.request, "urlopen") as open_url:
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return b"Player log line"
            open_url.return_value = Response()
            logs = dayz_sources.fetch_logs_api(config)
        self.assertEqual(logs, [("newest.ADM", "Player log line")])
        request = open_url.call_args.args[0]
        self.assertIn("token=temporary", request.full_url)
        self.assertEqual(api_json.call_count, 2)

    def test_api_reader_uses_recursive_search_when_directory_listing_has_no_adm(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
            "admin_log_path": "dayzxb/config",
        }
        with patch.object(dayz_sources, "_api_json", side_effect=[
            {"entries": [{"name": "settings.cfg"}]},
            {"entries": [{"name": "nested/server.ADM", "modified_at": "2026-12-10T19:00:00Z"}]},
            {"token": {"url": "https://download.example/file", "token": "temporary"}},
        ]) as api_json, patch.object(dayz_sources.urllib.request, "urlopen") as open_url:
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return b"new admin log"
            open_url.return_value = Response()
            logs = dayz_sources.fetch_logs_api(config)
        self.assertEqual(logs, [("server.ADM", "new admin log")])
        self.assertEqual(api_json.call_count, 3)
        self.assertIn("search=%2A.ADM", api_json.call_args_list[1].args[1])

    def test_latest_adm_prefers_modified_at_metadata(self):
        entries = [
            {"name": "DayZServer_X1_x64_2026-12-10_20-00-00.ADM", "modified_at": "2026-12-10T20:10:00Z"},
            {"name": "DayZServer_X1_x64_2026-12-10_19-00-00.ADM", "modified_at": "2026-12-10T21:10:00Z"},
        ]
        self.assertTrue(
            dayz_sources._latest_adm_path(entries, "dayzxb/config").endswith("19-00-00.ADM")
        )

    def test_latest_adm_falls_back_to_filename_timestamp(self):
        entries = [
            {"name": "DayZServer_X1_x64_2026-12-10_18-00-00.ADM"},
            {"name": "DayZServer_X1_x64_2026-12-10_20-00-00.ADM"},
        ]
        self.assertTrue(
            dayz_sources._latest_adm_path(entries, "dayzxb/config").endswith("20-00-00.ADM")
        )

    def test_api_failure_falls_back_to_ftps(self):
        expected = [("server.ADM", "new line")]
        with patch.object(dayz_sources, "fetch_logs_api", side_effect=RuntimeError("API down")), \
             patch.object(dayz_sources, "fetch_logs_ftps", return_value=expected) as fallback:
            self.assertEqual(dayz_sources.fetch_dayz_logs({}), expected)
            fallback.assert_called_once_with({})

    def test_both_sources_failed_reports_both_reasons(self):
        with patch.object(dayz_sources, "fetch_logs_api", side_effect=RuntimeError("API down")), \
             patch.object(dayz_sources, "fetch_logs_ftps", side_effect=RuntimeError("FTP down")):
            with self.assertRaisesRegex(RuntimeError, "API down.*FTP down"):
                dayz_sources.fetch_dayz_logs({})


if __name__ == "__main__":
    unittest.main()
