import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import env_utils  # noqa: E402


class EnvUtilsTests(unittest.TestCase):
    def test_load_dotenv_respects_existing_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("TEST_KEY=filevalue\nOTHER='quoted'\n# comment\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"TEST_KEY": "existing"}, clear=False):
                os.environ.pop("OTHER", None)
                env_utils.load_dotenv(path)
                self.assertEqual(os.environ["TEST_KEY"], "existing")
                self.assertEqual(os.environ["OTHER"], "quoted")
                env_utils.load_dotenv(path, override=True)
                self.assertEqual(os.environ["TEST_KEY"], "filevalue")

    def test_missing_file_is_noop(self):
        self.assertEqual(env_utils.load_dotenv("/no/such/file"), [])


if __name__ == "__main__":
    unittest.main()
