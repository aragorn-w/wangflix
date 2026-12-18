"""`bazarr-profile-audit.py`: the singleton lock that keeps a slow run (a bulk import, 30 s per
assignment) from overlapping the next 5-minute cron run. Bazarr is a mock; nothing touches the network."""

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from media_stack.locking import acquire_singleton_lock
from tests._scripts import load_script

bpa = load_script("bazarr-profile-audit.py", "bazarr_profile_audit")


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(bpa, "LOCK_FILE", tmp_path / "bazarr-profile-audit.lock")
    monkeypatch.setattr(bpa, "ensure_var_dirs", Mock())
    monkeypatch.setattr(bpa, "apikey_from_container", Mock(return_value="KEY"))
    monkeypatch.setattr(bpa, "BazarrClient", Mock())


def test_a_run_while_the_lock_is_held_exits_0_silently_without_calling_bazarr(capsys):
    held = acquire_singleton_lock(bpa.LOCK_FILE)
    assert held is not None
    try:
        assert bpa.main() == 0
    finally:
        held.close()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    bpa.apikey_from_container.assert_not_called()
    bpa.BazarrClient.assert_not_called()


def test_the_lock_is_held_during_the_run_and_free_after_it():
    seen = []

    def movies():
        seen.append(acquire_singleton_lock(bpa.LOCK_FILE))  # None while main() holds it
        return []

    client = bpa.BazarrClient.return_value
    client.movies.side_effect = movies
    client.series.return_value = []
    assert bpa.main() == 0
    assert seen == [None]
    free = acquire_singleton_lock(bpa.LOCK_FILE)
    assert free is not None
    free.close()
