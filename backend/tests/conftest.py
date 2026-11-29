"""Keep the default suite hermetic even when a developer has live keys in .env."""

import os
import tempfile
from pathlib import Path

TEST_TEMP = Path(__file__).parents[1] / ".pytest-tmp-runtime"
TEST_TEMP.mkdir(exist_ok=True)
os.environ["QWEN_API_KEY"] = ""
os.environ["TUSHARE_TOKEN"] = ""
os.environ["TEMP"] = str(TEST_TEMP)
os.environ["TMP"] = str(TEST_TEMP)
tempfile.tempdir = str(TEST_TEMP)
