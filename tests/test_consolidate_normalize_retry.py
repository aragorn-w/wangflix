"""consolidate-subs.py: retrying an inline audio normalization that failed once.

A FIXED pass records `normalized: False` when `_normalize_audio_inline` fails. The state-cache and
tag-present SKIP paths of the real `_process_locked` then retry it, but only for an explicit False, a real run,
an idle Jellyfin (fail closed) and a file that did not change meanwhile. Real: `_process_locked`, the
state file (in `tmp_path`), the playback gate in the gate tests. Faked: ffprobe, the normalize child, and the
late-sidecar sweep (a spy, to pin its order).
"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

_spec = importlib.util.spec_from_file_location(
    "consolidate_subs_normretry", str(PROJECT_ROOT / "consolidate-subs.py")
)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

BOTH_PATHS = pytest.mark.parametrize(
    "state_matches, detail", [(True, "state cache"), (False, "tag present")],
    ids=["state-cache", "tag-present"])


class World:
    """One consolidated `Movie (2024).mkv` and a real state file holding `entry` for it.

    `state_matches=False` makes the entry's size differ from the file, so the pass skips on the tag instead of
    the state cache. `busy` fakes the playback gate (None: the real gate runs).
    """

    def __init__(self, tmp_path, monkeypatch, *, entry, state_matches=True, busy=False,
                 normalize_ok=True, has_audio_tag=False):
        self.log_file = tmp_path / "consolidate.log"
        monkeypatch.setattr(cs, "STATE_FILE", tmp_path / "state.json")
        monkeypatch.setattr(cs, "NEEDS_ENGLISH_STATE_FILE", tmp_path / "needs-english.json")
        monkeypatch.setattr(cs, "LOG_FILE", self.log_file)
        monkeypatch.setattr(cs, "VAR_QUARANTINE_SUBTITLES", tmp_path / "quarantine")
        monkeypatch.setattr(cs, "QUARANTINE_LOG", tmp_path / "sub-quarantine.jsonl")
        monkeypatch.setattr(cs, "_jellyfin", None)
        self.media = tmp_path / "Movie (2024).mkv"
        self.media.write_bytes(b"\x1a\x45\xdf\xa3 original")
        self.key = str(self.media.resolve())
        size, mtime = cs.file_key(self.media)
        if entry is not None:
            cs.update_state_entry(cs.STATE_FILE, self.key, {
                "size": size if state_matches else size + 1, "mtime": mtime,
                "v": cs.PIPELINE_VERSION, "status": "fixed", "synced": True,
                "tag_written": True, **entry})
        self.busy = busy
        self.normalize_ok = normalize_ok
        self.has_audio_tag = has_audio_tag
        self.late_dub_result = None
        self.order = []             # "sweep", "busy", "normalize" in call order
        self.normalize_calls = []   # (path, locked_path)
        self.during_normalize = None   # called with the path inside the faked normalize child
        self.during_busy = None        # called inside the (faked) playback check, before it answers

    def _probe(self, _path):
        tags = {"CONSOLIDATED_SUBS": f"v{cs.PIPELINE_VERSION}"}
        if self.has_audio_tag:
            tags["NORMALIZED_AUDIO"] = "v1"
        return {"streams": [], "format": {"tags": tags}}

    def _normalize(self, path, locked_path=None):
        self.order.append("normalize")
        self.normalize_calls.append((path, locked_path))
        if self.during_normalize:
            self.during_normalize(path)
        if self.normalize_ok:   # a real run rewrites the file
            path.write_bytes(path.read_bytes() + b" normalized")
        return self.normalize_ok

    def _busy(self):
        self.order.append("busy")
        if self.during_busy:
            self.during_busy()
        return self.busy

    def _sweep(self, *args, **kwargs):
        self.order.append("sweep")
        return 0, 0

    def run(self, dry_run=False, via_process_file=False):
        """Calls `_process_locked`, or the real entry point `process_file` (which takes the file lock) when
        `via_process_file`."""
        patches = [
            patch.object(cs, "probe", side_effect=self._probe),
            patch.object(cs, "_normalize_audio_inline", side_effect=self._normalize),
            patch.object(cs, "_late_sidecar_sweep", side_effect=self._sweep),
            patch.object(cs, "_add_late_dub", return_value=self.late_dub_result),
        ]
        if self.busy is not None:
            patches.append(patch.object(cs, "_playback_busy", side_effect=self._busy))
        for p in patches:
            p.start()
        try:
            if via_process_file:
                self.result = cs.process_file(str(self.media), dry_run=dry_run)
            else:
                self.result = cs._process_locked(self.media, str(self.media), dry_run=dry_run)
        finally:
            for p in reversed(patches):
                p.stop()
        return self.result

    def state(self):
        return cs.load_state(cs.STATE_FILE).get(self.key)

    def log(self):
        return self.log_file.read_text() if self.log_file.exists() else ""


def _unnormalized(**kw):
    return {"normalized": False, **kw}


# --- the retry itself ---

@BOTH_PATHS
def test_a_file_recorded_as_unnormalized_is_normalized_and_the_state_updated(
        tmp_path, monkeypatch, state_matches, detail):
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches)
    result = w.run()

    assert result["status"] == "SKIP" and result["detail"] == detail
    assert w.normalize_calls == [(w.media, w.media)]      # inherits the lock this pass holds
    st = w.state()
    assert st["normalized"] is True
    assert (st["size"], st["mtime"]) == cs.file_key(w.media)   # the rewritten file's key, so the next scan hits the cache
    assert st["size"] == len(b"\x1a\x45\xdf\xa3 original normalized")
    assert st["status"] == "fixed" and st["v"] == cs.PIPELINE_VERSION
    if state_matches:   # merged into the entry, not replaced (the tag-present rewrite never kept these)
        assert st["synced"] is True and st["tag_written"] is True
    assert "audio-normalize RETRY OK" in w.log()

    w.run()                                                # nothing left to retry
    assert len(w.normalize_calls) == 1


@BOTH_PATHS
def test_a_failed_retry_leaves_the_file_marked_for_the_next_scan(
        tmp_path, monkeypatch, state_matches, detail):
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches,
              normalize_ok=False)
    result = w.run()

    assert result["status"] == "SKIP" and result["detail"] == detail
    st = w.state()
    assert st["normalized"] is False and st["status"] == "fixed"
    assert "audio-normalize RETRY FAILED" in w.log() and "RETRY OK" not in w.log()

    w.run()
    assert len(w.normalize_calls) == 2                     # the next scan tries again

    w.normalize_ok = True
    w.run()
    assert len(w.normalize_calls) == 3 and w.state()["normalized"] is True


# --- when it must NOT run ---

@BOTH_PATHS
@pytest.mark.parametrize("entry", [
    {}, {"normalized": True}, {"normalized": None}, {"status": "skip-tag", "normalized": False},
], ids=["key-missing", "already-normalized", "null", "not-a-fixed-entry"])
def test_only_an_explicit_false_on_a_fixed_entry_triggers_a_retry(
        tmp_path, monkeypatch, state_matches, detail, entry):
    w = World(tmp_path, monkeypatch, entry=entry, state_matches=state_matches)
    w.run()
    assert w.normalize_calls == [] and "busy" not in w.order


def test_a_file_with_no_state_entry_is_not_retried(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, entry=None)
    w.run()
    assert w.normalize_calls == [] and "busy" not in w.order


@BOTH_PATHS
def test_nothing_is_normalized_while_jellyfin_is_playing(tmp_path, monkeypatch, state_matches, detail):
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches, busy=True)
    result = w.run()
    assert result["status"] == "SKIP" and result["detail"] == detail
    assert w.normalize_calls == [] and w.order.count("busy") == 1
    st = w.state()
    assert st["normalized"] is False and st["status"] == "fixed"   # still pending
    assert "RETRY deferred" in w.log()

    w.busy = False                                         # playback stopped
    w.run()
    assert len(w.normalize_calls) == 1 and w.state()["normalized"] is True


@BOTH_PATHS
def test_a_dry_run_changes_nothing_and_does_not_ask_jellyfin(
        tmp_path, monkeypatch, state_matches, detail):
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches)
    before = w.state()
    result = w.run(dry_run=True)
    assert result["status"] == "SKIP"
    assert w.normalize_calls == [] and "busy" not in w.order
    assert w.state() == before


@BOTH_PATHS
def test_a_file_that_already_carries_the_audio_tag_is_still_retried(
        tmp_path, monkeypatch, state_matches, detail):
    """The tag does not prove the work is done (a playback-blocked layout repair or caption strip on a file
    tagged v1): normalize-audio.py decides, so the retry runs and records its outcome."""
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches,
              has_audio_tag=True)
    w.run()
    assert len(w.normalize_calls) == 1
    assert w.state()["normalized"] is True and w.state()["status"] == "fixed"


@BOTH_PATHS
def test_a_file_replaced_while_jellyfin_was_asked_is_not_retried_or_recorded(
        tmp_path, monkeypatch, state_matches, detail):
    """An import landing during the playback check: the child would start on the NEW file, and its size/mtime
    would be stored in the old entry, hiding the new import from later scans."""
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches)
    old_size = len(w.media.read_bytes())
    w.during_busy = lambda: w.media.write_bytes(b"A NEW IMPORT, LONGER THAN THE ORIGINAL ONE")
    result = w.run()

    assert result["status"] == "SKIP" and result["detail"] == detail
    assert w.normalize_calls == []
    st = w.state()
    assert st["normalized"] is False and st["status"] == "fixed"
    assert st["size"] == old_size                            # never the new file's key
    assert "RETRY skipped (the file changed" in w.log()


def test_a_late_dub_that_changed_the_file_ends_the_pass_before_any_retry(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, entry=_unnormalized())
    w.late_dub_result = {"path": str(w.media), "status": "FIXED", "detail": "dub subtitle added"}
    assert w.run()["status"] == "FIXED"
    assert w.normalize_calls == [] and w.order == []


@BOTH_PATHS
def test_the_late_sidecar_sweep_still_runs_and_runs_before_the_retry(
        tmp_path, monkeypatch, state_matches, detail):
    """The sweep compares the video's identity from the start of the pass, so the retry (which rewrites
    the file) comes after it."""
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches)
    w.run()
    assert w.order == ["sweep", "busy", "normalize"]


@BOTH_PATHS
def test_the_retry_runs_while_the_entry_point_holds_the_file_lock(
        tmp_path, monkeypatch, state_matches, detail):
    """`locked_path=path` hands the child a lock this process must really hold: a second non-blocking
    acquire of the same file lock, made from inside the normalize call, has to fail."""
    from media_stack.locking import acquire_file_lock
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches)
    held = []

    def try_to_lock(path):
        with acquire_file_lock(path) as acquired:
            held.append(not acquired)

    w.during_normalize = try_to_lock
    result = w.run(via_process_file=True)

    assert result["status"] == "SKIP" and result["detail"] == detail
    assert held == [True]
    assert w.state()["normalized"] is True


def test_a_retry_that_raises_still_returns_the_skip(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, entry=_unnormalized())
    with patch.object(cs, "mutate_state", side_effect=OSError("state unreadable")):
        result = w.run()
    assert result["status"] == "SKIP" and "RETRY ERR" in w.log()


# --- the playback gate ---

def _fake_jellyfin(monkeypatch, sessions, *, key="k", url=None):
    """Replace `JellyfinClient` with a counting fake; the environment gets `key` (None: no key)."""
    monkeypatch.setattr(cs, "load_env_file", lambda _p: {})
    monkeypatch.delenv("JELLYFIN_API_KEY", raising=False)
    monkeypatch.delenv("JELLYFIN_URL", raising=False)
    if key is not None:
        monkeypatch.setenv("JELLYFIN_API_KEY", key)
    if url is not None:
        monkeypatch.setenv("JELLYFIN_URL", url)
    built = []

    def factory(base_url, **kw):
        client = MagicMock()
        if isinstance(sessions, Exception):
            client.now_playing_sessions.side_effect = sessions
        else:
            client.now_playing_sessions.return_value = sessions
        built.append((base_url, client))
        return client

    monkeypatch.setattr(cs, "JellyfinClient", factory)
    monkeypatch.setattr(cs, "_jellyfin", None)
    return built


@pytest.mark.parametrize("sessions, busy", [
    ([], False),
    ([{"NowPlayingItem": {"Name": "x"}}], True),
    (None, True),                                    # unreachable, bad key, malformed: unknown
    (RuntimeError("boom"), True),                    # any other client error
], ids=["idle", "playing", "unknown", "client-error"])
def test_the_gate_is_busy_unless_jellyfin_reports_nothing_playing(monkeypatch, sessions, busy):
    _fake_jellyfin(monkeypatch, sessions)
    assert cs._playback_busy() is busy


def test_the_gate_is_busy_without_an_api_key_and_never_asks_jellyfin(monkeypatch):
    built = _fake_jellyfin(monkeypatch, [], key=None)
    assert cs._playback_busy() is True
    assert all(c.now_playing_sessions.call_count == 0 for _, c in built)


def test_the_gate_builds_one_client_on_first_use_from_the_environment(monkeypatch):
    built = _fake_jellyfin(monkeypatch, [], url="http://jellyfin.example:8096")
    assert built == []                                # nothing at import or setup
    cs._playback_busy()
    cs._playback_busy()
    assert [b for b, _ in built] == ["http://jellyfin.example:8096"]
    assert built[0][1].now_playing_sessions.call_count == 2
    assert built[0][1].now_playing_sessions.call_args.args == ("k",)


def test_the_gate_defaults_the_url_to_the_lan_address(monkeypatch):
    built = _fake_jellyfin(monkeypatch, [])
    cs._playback_busy()
    assert [b for b, _ in built] == [f"http://{cs.MEDIA_LAN_IP}:8096"]


@BOTH_PATHS
@pytest.mark.parametrize("sessions, key, retried", [
    ([], "k", True), ([{"NowPlayingItem": {}}], "k", False), (None, "k", False), ([], None, False),
], ids=["idle", "playing", "unknown", "no-api-key"])
def test_the_retry_goes_through_the_real_gate_and_fails_closed(
        tmp_path, monkeypatch, state_matches, detail, sessions, key, retried):
    built = _fake_jellyfin(monkeypatch, sessions, key=key)
    w = World(tmp_path, monkeypatch, entry=_unnormalized(), state_matches=state_matches, busy=None)
    monkeypatch.setattr(cs, "_jellyfin", None)
    w.run()
    assert bool(w.normalize_calls) is retried
    assert len(built) == 1


def test_a_pass_that_needs_no_retry_never_builds_a_jellyfin_client(tmp_path, monkeypatch):
    built = _fake_jellyfin(monkeypatch, [])
    for entry in ({}, {"normalized": True}, _unnormalized(status="skip-tag")):
        World(tmp_path, monkeypatch, entry=entry, busy=None).run()
    assert built == [] and cs._jellyfin is None
