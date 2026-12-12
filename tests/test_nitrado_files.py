import unittest

from nitrado_files import remote_directory, safe_filename


class NitradoFilePathTests(unittest.TestCase):
    def test_resolves_folder_under_configured_root(self):
        self.assertEqual(
            remote_directory({"nitrado_file_root": "/games/example/noftp"}, "dayzxb/custom"),
            "/games/example/noftp/dayzxb/custom",
        )

    def test_rejects_absolute_or_traversal_folder(self):
        for folder in ("/etc", "../outside", "dayzxb/../../outside", ""):
            with self.subTest(folder=folder):
                with self.assertRaises(ValueError):
                    remote_directory({}, folder)

    def test_normalizes_windows_separators(self):
        self.assertEqual(
            remote_directory({}, "dayzxb\\custom"),
            "/games/ni9706689_1/noftp/dayzxb/custom",
        )

    def test_rejects_filename_with_path(self):
        for filename in ("../config.json", "folder/file.txt", "..", ""):
            with self.subTest(filename=filename):
                with self.assertRaises(ValueError):
                    safe_filename(filename)

    def test_accepts_plain_filename(self):
        self.assertEqual(safe_filename("types.xml"), "types.xml")


if __name__ == "__main__":
    unittest.main()
