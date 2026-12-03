"""Every test imports the Janus in this checkout, never an installed copy.

Several test modules put `src` on `sys.path` themselves and others did not, so
a module run on its own could import whatever `janus` the environment had
installed: an editable install of another checkout tested that checkout's
code and passed. This puts `src` first for every module and refuses to run
if `janus` still resolves elsewhere. Tests that deliberately exercise the
installed console script (tests/test_cli_roundtrip.py) run it as a separate
process and are unaffected.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path[:1]:
    sys.path.insert(0, str(SRC))

import janus  # noqa: E402

_IMPORTED = Path(janus.__file__).resolve()
if SRC.resolve() not in _IMPORTED.parents:
    raise pytest.UsageError(
        f"tests import janus from {_IMPORTED}, not this checkout's {SRC}; "
        "remove the other installation from sys.path or run from a clean environment"
    )
