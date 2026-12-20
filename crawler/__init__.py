"""AU-Guide Module A: content discovery, parsing, chunking, indexing and refresh."""
import pathlib as _pathlib
import sys as _sys

try:  # make the shared `au_common` package importable when run as `python -m crawler.worker`
    import au_common as _au_common  # noqa: F401
except ImportError:  # pragma: no cover
    _sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "common"))
