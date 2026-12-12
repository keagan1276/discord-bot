import unittest
import ftplib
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

    def test_api_reader_downloads_all_discoverable_adm_files(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
            "admin_log_path": "dayzxb/config",
        }

        def fake_api_json(_config, path):
            if path.startswith("file_server/list?"):
                from urllib.parse import parse_qs, urlsplit
                params = parse_qs(urlsplit(path).query)
                if params.get("dir") == ["dayzxb/config"] and "search" not in params:
                    return {"entries": [
                        {"name": "older.ADM", "modified_at": "2026-12-10T18:00:00Z"},
                        {"name": "newest.ADM", "modified_at": "2026-12-10T19:00:00Z"},
                        {"name": "settings.cfg", "modified_at": "2026-12-10T20:00:00Z"},
                    ]}
                return {"entries": []}
            return {"token": {"url": "https://download.example/file", "token": "temporary"}}

        with patch.object(dayz_sources, "_api_json", side_effect=fake_api_json) as api_json, \
             patch.object(dayz_sources.urllib.request, "urlopen") as open_url:
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return b"Player log line"
            open_url.return_value = Response()
            logs = dayz_sources.fetch_logs_api(config)
        self.assertEqual(
            [name for name, _ in logs],
            ["older.ADM", "newest.ADM"],
        )
        self.assertTrue(all(raw == "Player log line" for _, raw in logs))
        self.assertEqual(open_url.call_count, 2)
        self.assertIn("token=temporary", open_url.call_args.args[0].full_url)
        self.assertEqual(api_json.call_count, 8)

    def test_api_reader_uses_recursive_search_when_directory_listing_has_no_adm(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
            "admin_log_path": "dayzxb/config",
        }

        def fake_api_json(_config, path):
            if path.startswith("file_server/list?"):
                from urllib.parse import parse_qs, urlsplit
                params = parse_qs(urlsplit(path).query)
                if params.get("dir") == ["dayzxb/config"] and params.get("search") == ["*.ADM"]:
                    return {"entries": [{"name": "nested/server.ADM"}]}
                return {"entries": []}
            return {"token": {"url": "https://download.example/file", "token": "temporary"}}

        with patch.object(dayz_sources, "_api_json", side_effect=fake_api_json) as api_json, \
             patch.object(dayz_sources.urllib.request, "urlopen") as open_url:
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return b"new admin log"
            open_url.return_value = Response()
            logs = dayz_sources.fetch_logs_api(config)
        self.assertEqual(logs, [("server.ADM", "new admin log")])
        self.assertEqual(open_url.call_count, 1)
        self.assertGreaterEqual(api_json.call_count, 7)

    def test_api_reader_tries_web_interface_noftp_directory(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "20220220",
            "admin_log_path": "dayzxb/config",
        }

        def fake_api_json(_config, path):
            if path.startswith("file_server/list?"):
                from urllib.parse import parse_qs, urlsplit
                params = parse_qs(urlsplit(path).query)
                if (
                    params.get("dir") == ["/games/ni9706689_1/noftp/dayzxb/config"]
                    and "search" not in params
                ):
                    return {"entries": [
                        {"name": "DayZServer_X1_x64_2026-12-11_00-20-26.ADM"}
                    ]}
                return {"entries": []}
            return {"token": {"url": "https://download.example/file", "token": "temporary"}}

        with patch.object(dayz_sources, "_api_json", side_effect=fake_api_json) as api_json, \
             patch.object(dayz_sources.urllib.request, "urlopen") as open_url:
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return b"fresh web-interface log"
            open_url.return_value = Response()
            logs = dayz_sources.fetch_logs_api(config)
        self.assertEqual(
            logs,
            [("DayZServer_X1_x64_2026-12-11_00-20-26.ADM", "fresh web-interface log")],
        )
        self.assertEqual(open_url.call_count, 1)
        self.assertTrue(any(
            "dir=%2Fgames%2Fni9706689_1%2Fnoftp%2Fdayzxb%2Fconfig" in call.args[1]
            for call in api_json.call_args_list
        ))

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

    def test_ftps_reader_downloads_all_adm_files_not_only_newest_filename(self):
        class FakeFTP:
            def __init__(self, timeout=25):
                self.downloaded = []
            def connect(self, host, port): pass
            def login(self, username, password): pass
            def prot_p(self): pass
            def nlst(self, directory):
                return [
                    "DayZServer_X1_x64_2026-12-10_22-20-58.ADM",
                    "DayZServer_X1_x64_2026-12-11_00-20-26.ADM",
                ]
            def sendcmd(self, command):
                if "22-20-58" in command:
                    return "213 20261211050725"
                return "213 20261211052026"
            def size(self, path): return 100
            def retrbinary(self, command, callback):
                self.downloaded.append(command)
                callback(("contents of " + command.split()[-1]).encode())
            def quit(self): pass
            def close(self): pass

        config = {
            "ftp_host": "ftp.example",
            "ftp_username": "user",
            "ftp_password": "pass",
            "ftp_port": 21,
            "admin_log_path": "dayzxb/config",
        }
        with patch.object(dayz_sources.ftplib, "FTP_TLS", FakeFTP):
            logs = dayz_sources.fetch_logs_ftps(config)
        self.assertEqual(len(logs), 2)
        self.assertEqual(
            {name for name, _ in logs},
            {
                "DayZServer_X1_x64_2026-12-10_22-20-58.ADM",
                "DayZServer_X1_x64_2026-12-11_00-20-26.ADM",
            },
        )
        self.assertTrue(all(raw.startswith("contents of ") for _, raw in logs))

    def test_ftps_reader_uses_mlsd_and_absolute_path_to_find_current_log(self):
        class FakeFTP:
            def __init__(self, timeout=25):
                self.cwd_path = "/"
            def connect(self, host, port): pass
            def login(self, username, password): pass
            def prot_p(self): pass
            def mlsd(self, directory):
                if directory == "/dayzxb/config":
                    return iter([
                        ("DayZServer_X1_x64_2026-12-11_00-20-26.ADM", {"type": "file"}),
                    ])
                raise ftplib.error_perm("not found")
            def nlst(self, directory=None):
                return ["DayZServer_X1_x64_2026-12-07_15-56-13.ADM"]
            def pwd(self): return self.cwd_path
            def cwd(self, path): self.cwd_path = path
            def sendcmd(self, command): return "213 20261211002026"
            def size(self, path): return 120
            def retrbinary(self, command, callback):
                callback(b"fresh admin log")
            def quit(self): pass
            def close(self): pass

        config = {
            "ftp_host": "ftp.example",
            "ftp_username": "user",
            "ftp_password": "pass",
            "ftp_port": 21,
            "admin_log_path": "dayzxb/config",
        }
        with patch.object(dayz_sources.ftplib, "FTP_TLS", FakeFTP):
            logs = dayz_sources.fetch_logs_ftps(config)
        self.assertIn(
            ("DayZServer_X1_x64_2026-12-11_00-20-26.ADM", "fresh admin log"),
            logs,
        )

    def test_dedicated_admin_logs_endpoint_returns_plain_text_log(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
        }
        raw = 'AdminLog started on 2026-12-11 at 00:20:26\\n00:24:58 | Player "Example" is connected'
        with patch.object(dayz_sources, "_api_json", return_value={"admin_logs": raw}) as api_json:
            logs = dayz_sources.fetch_logs_admin_api(config)
        self.assertEqual(logs, [("nitrado-admin-logs.ADM", raw)])
        api_json.assert_called_once_with(config, "admin_logs")

    def test_dedicated_admin_logs_endpoint_rejects_metadata_only_response(self):
        config = {
            "nitrado_api_token": "test-token",
            "nitrado_service_id": "123456",
        }
        with patch.object(dayz_sources, "_api_json", return_value={"admin_logs": [{"filename": "current.ADM"}]}):
            with self.assertRaisesRegex(RuntimeError, "no readable plain-text log"):
                dayz_sources.fetch_logs_admin_api(config)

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
