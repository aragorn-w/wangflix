"""Keep the suite out of the checkout's real `var/` (logs, run, state)."""

import os
import shutil
import tempfile

_VAR_DIR = tempfile.mkdtemp(prefix="wangflix-test-var-")
# Set before any repo module is imported: `media_stack.paths` reads these once, and child processes
# inherit them. Empty means "derive from VAR_DIR" and still wins over `.env`.
os.environ["VAR_DIR"] = _VAR_DIR
for _key in ("VAR_LOG", "VAR_RUN", "VAR_STATE", "VAR_REVIEWS", "VAR_QUARANTINE_SUBTITLES"):
    os.environ[_key] = ""


def pytest_unconfigure(config):
    shutil.rmtree(_VAR_DIR, ignore_errors=True)
