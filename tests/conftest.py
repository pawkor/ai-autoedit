import os
import sys
from pathlib import Path

import pytest

# src/ modules import each other flatly (script-style)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# hf_policy runs at insta360_scan import — keep its marker inside the test
# tree, never in the real HF cache.
os.environ.setdefault("HF_HOME", "/tmp/hf_test_home")

# Many small matrices: numpy with one thread is far faster, and as training runs it.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


@pytest.fixture(autouse=True)
def no_ultralytics(monkeypatch):
    """Its import changes PIL and OpenCV for the whole process, so for later tests as well."""
    monkeypatch.setitem(sys.modules, "ultralytics", None)
