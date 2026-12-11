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

    def test_api_reader_lists_and_downloads_adm_files(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
            "admin_log_path": "dayzxb/config",
        }
        with patch.object(dayz_sources, "_api_json", side_effect=[
            {"entries": [
                {"name": "server.ADM", "type": "file"},
                {"name": "settings.cfg", "type": "file"},
            ]},
            {"token": {"url": "https://download.example/file", "token": "temporary"}},
        ]), patch.object(dayz_sources.urllib.request, "urlopen") as open_url:
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return b"Player log line"
            open_url.return_value = Response()
            logs = dayz_sources.fetch_logs_api(config)
        self.assertEqual(logs, [("server.ADM", "Player log line")])
        request = open_url.call_args.args[0]
        self.assertIn("token=temporary", request.full_url)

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
