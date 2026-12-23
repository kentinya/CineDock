import unittest
from unittest.mock import patch

from cinedock.core import runtime, secret_store
from cinedock.core.config import normalize_config
from cinedock.plugins.jellyfin import connection


class TestJellyfinSettings(unittest.TestCase):
    def test_jellyfin_fields_are_normalized_and_validated(self):
        config = normalize_config({"jellyfin": {"url": " http://media:8096/ ", "library_ids": " movies, shows "}})
        self.assertEqual(config["jellyfin"], {"url": "http://media:8096", "library_ids": "movies, shows"})
        with self.assertRaisesRegex(ValueError, "jellyfin.url"):
            normalize_config({"jellyfin": {"url": 123}})

    def test_ui_config_and_secret_are_used_for_connection(self):
        config = normalize_config({"jellyfin": {"url": " http://media:8096/ ", "library_ids": "a, b"}})
        with patch.object(runtime, "_PROCESS", config), secret_store.override(jellyfin_api_key="from-ui"):
            url, key, libraries, fingerprint = connection()
        self.assertEqual((url, key, libraries), ("http://media:8096", "from-ui", ["a", "b"]))
        self.assertTrue(fingerprint)

    def test_environment_configuration_remains_supported(self):
        with patch.object(runtime, "_PROCESS", normalize_config({})), \
                patch.dict("os.environ", {"JELLYFIN_URL": "http://legacy:8096", "JELLYFIN_API_KEY": "legacy-key",
                                          "JELLYFIN_LIBRARY_IDS": "one"}), \
                secret_store.override():
            self.assertEqual(connection()[:3], ("http://legacy:8096", "legacy-key", ["one"]))


if __name__ == "__main__":
    unittest.main()
