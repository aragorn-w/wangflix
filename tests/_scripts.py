"""Load a hyphenated root script (`consolidate-subs.py`, ...) as a module for a test.

A script's name is not an importable identifier, so tests go through importlib. This is the one
place that does it, with the spec/loader None checks mypy needs.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_script(filename: str, name: str, *, register: bool = False,
                ignore_exit: bool = False) -> ModuleType:
    """Execute `<repo root>/<filename>` as module `name` and return it.

    register: put the module in `sys.modules` BEFORE executing it, and leave it there. A script
        that defines dataclasses under `from __future__ import annotations` needs this
        (dataclasses resolves string annotations through `sys.modules`). Callers that want it
        gone afterwards pop `name` themselves.
    ignore_exit: swallow a `SystemExit` raised at import time and return the module as far as it
        got.
    """
    spec = importlib.util.spec_from_file_location(name, str(PROJECT_ROOT / filename))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    if register:
        sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        if not ignore_exit:
            raise
    return mod
