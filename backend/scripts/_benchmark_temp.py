"""Keep benchmark databases and their sidecars in the backend workspace."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from shutil import rmtree
from uuid import uuid4

BACKEND_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def benchmark_directory() -> Iterator[Path]:
    root = BACKEND_ROOT / ".tmp_bench"
    root.mkdir(exist_ok=True)
    directory = root / uuid4().hex
    directory.mkdir()
    try:
        yield directory
    finally:
        rmtree(directory)
