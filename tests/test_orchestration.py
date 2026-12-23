"""Mock-based tests for `_process_locked`'s early returns, `_expose_tag_normalize` and `_normalize_audio_inline`
in consolidate-subs.py (no ffprobe/mkvmerge/real normalize child)."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from media_stack.config import TMP_MKV_RE
from tests._scripts import load_script

cs = load_script("consolidate-subs.py", "consolidate_subs_orch")


@pytest.fixture(autouse=True)
def _isolate_needs_english_state(tmp_path, monkeypatch):
    """Point NEEDS_ENGLISH_STATE_FILE at `tmp_path` so no test writes the checkout's real tracker."""
    monkeypatch.setattr(cs, "NEEDS_ENGLISH_STATE_FILE", tmp_path / "needs-english.json")


@pytest.fixture(autouse=True)
def _no_real_ffprobe(monkeypatch):
    """The swap helper probes the source and the output for the duration guard: never the real ffprobe
    (a readable file with no duration, so the guard skips)."""
    monkeypatch.setattr(cs, "probe", lambda p: {"streams": []})


def _media(tmp_path: Path) -> Path:
    p = tmp_path / "Movie (2024).mkv"
    p.write_bytes(b"\x1a\x45\xdf\xa3")
    return p


def test_file_gone_after_lock_returns_skip(tmp_path):
    """A peer removed the file between scan and lock acquisition: skip cleanly, no crash."""
    ghost = tmp_path / "vanished.mkv"
    result = cs._process_locked(ghost, str(ghost), dry_run=False)
    assert result["status"] == "SKIP"
    assert "gone" in result["detail"].lower()


def test_state_cache_hit_returns_skip(tmp_path):
    media = _media(tmp_path)
    fake_state = {
        str(media.resolve()): {
            "size": media.stat().st_size,
            "mtime": int(media.stat().st_mtime),   # file_key() stores the int cast
            "v": cs.PIPELINE_VERSION,
            "status": "fixed",
        }
    }
    with patch.object(cs, "load_state", return_value=fake_state):
        result = cs._process_locked(media, str(media), dry_run=False)
    assert result["status"] == "SKIP"
    assert result["detail"] == "state cache"


def test_probe_failure_returns_fail(tmp_path):
    media = _media(tmp_path)
    with patch.object(cs, "load_state", return_value={}), \
         patch.object(cs, "probe", return_value=None):
        result = cs._process_locked(media, str(media), dry_run=False)
    assert result["status"] == "FAIL"
    assert "probe" in result["detail"]


def test_already_processed_returns_skip(tmp_path):
    media = _media(tmp_path)
    with patch.object(cs, "load_state", return_value={}), \
         patch.object(cs, "probe", return_value={"streams": []}), \
         patch.object(cs, "already_processed", return_value=True), \
         patch.object(cs, "update_state_entry"):
        result = cs._process_locked(media, str(media), dry_run=False)
    assert result["status"] == "SKIP"
    assert "tag" in result["detail"]


@pytest.mark.parametrize("lang", ["eng", "en-US"])
def test_dry_run_short_circuits_before_mutation(tmp_path, lang):
    """dry_run=True must not call extract/remux/replace, even with an actionable (regional) English sub."""
    media = _media(tmp_path)
    streams = [
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 1, "codec_type": "audio", "codec_name": "ac3",
         "tags": {"language": "eng"}},
        {"index": 2, "codec_type": "subtitle", "codec_name": "subrip",
         "tags": {"language": lang}},
    ]
    with patch.object(cs, "load_state", return_value={}), \
         patch.object(cs, "probe", return_value={"streams": streams}), \
         patch.object(cs, "already_processed", return_value=False), \
         patch.object(cs, "find_sidecar_subs", return_value=[]), \
         patch.object(cs, "extract_track") as mock_extract, \
         patch.object(cs, "remux") as mock_remux:
        result = cs._process_locked(media, str(media), dry_run=True)
    assert result["status"] == "SKIP"
    assert "dry-run" in result["detail"]
    assert "would FIX" in result["detail"] and "embedded=1" in result["detail"]
    assert mock_extract.call_count == 0
    assert mock_remux.call_count == 0


# --- _expose_tag_normalize: destination .mkv lock + tag-return ---

def _mux_and_dest(tmp_path: Path, suffix: str):
    """A muxed temp output + a source path (.mkv: replacement == path; .mp4: a distinct .mkv)."""
    path = tmp_path / f"Movie (2024){suffix}"
    path.write_bytes(b"ORIGINAL")
    out = tmp_path / ".Movie.123.tmp.mkv"
    out.write_bytes(b"MUXED")
    return out, path, path.with_suffix(".mkv")


@pytest.mark.parametrize("suffix", [".mkv", ".mp4"])
def test_expose_tag_normalize_success(tmp_path, suffix):
    out, path, replacement = _mux_and_dest(tmp_path, suffix)   # .mp4: the replacement is a distinct .mkv
    with patch.object(cs, "set_consolidated_tag", return_value=True), \
         patch.object(cs, "_normalize_audio_inline") as norm:
        skip, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert skip is None and tag_written is True
    assert replacement.read_bytes() == b"MUXED"             # swapped into place
    assert path.exists() == (replacement == path)           # an original .mp4 is removed
    # normalize must inherit the destination lock, not `path`
    assert norm.call_args.kwargs["locked_path"] == replacement


def test_expose_tag_normalize_normalize_false_skips_normalize(tmp_path):
    """normalize=False (the cleanup's usage, with tag=False) skips normalization; the swap still happens."""
    out, path, replacement = _mux_and_dest(tmp_path, ".mkv")
    with patch.object(cs, "set_consolidated_tag") as tag, \
         patch.object(cs, "_normalize_audio_inline") as norm:
        skip, tag_written, _ = cs._expose_tag_normalize(
            out, path, replacement, str(path), tag=False, normalize=False)
    assert skip is None and tag_written is False
    assert replacement.read_bytes() == b"MUXED"   # swap still happened
    assert tag.call_count == 0                     # tag=False: never attempted
    norm.assert_not_called()                       # normalize=False: never run


def test_expose_tag_normalize_skips_when_dest_locked(tmp_path):
    # a watcher/scan already holding the destination .mkv's lock: back off (SKIP), don't mutate
    from media_stack.locking import acquire_file_lock
    out, path, replacement = _mux_and_dest(tmp_path, ".mp4")
    with acquire_file_lock(replacement) as held:
        assert held
        with patch.object(cs, "set_consolidated_tag") as tag, \
             patch.object(cs, "_normalize_audio_inline") as norm:
            skip, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
        assert skip is not None and skip["status"] == "SKIP"
        assert tag.call_count == 0 and norm.call_count == 0  # no mutation
        assert path.exists()                                 # original untouched


def test_expose_tag_normalize_tag_failure_does_not_roll_back(tmp_path):
    """Unlike normalize-audio, a failed tag write leaves the file consolidated (tag_written=False; state.json
    is the idempotency backstop) and normalization still runs."""
    out, path, replacement = _mux_and_dest(tmp_path, ".mkv")
    with patch.object(cs, "set_consolidated_tag", return_value=False), \
         patch.object(cs, "_normalize_audio_inline") as norm:
        skip, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert skip is None and tag_written is False
    assert replacement.read_bytes() == b"MUXED"     # NOT rolled back
    norm.assert_called_once()


def test_expose_tag_normalize_collision_under_lock_fails(tmp_path):
    # a sibling .mkv that appeared between the pre-lock check and the destination lock: FAIL
    out, path, replacement = _mux_and_dest(tmp_path, ".mp4")  # replacement != path
    replacement.write_bytes(b"SIBLING")              # collision present under lock
    with patch.object(cs, "set_consolidated_tag", return_value=True), \
         patch.object(cs, "_normalize_audio_inline") as norm:
        early, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert early is not None and early["status"] == "FAIL"
    assert replacement.read_bytes() == b"SIBLING"    # not overwritten
    assert norm.call_count == 0                       # never reached normalize


# --- duration guard: the swap helper refuses an output shorter than the source ---

def _timed(src_duration, out_duration):
    """A `probe` fake: the temp output (`*.tmp.mkv`) gets `out_duration`, any other file `src_duration`
    (None = ffprobe reported no duration)."""
    def fake(p):
        d = out_duration if Path(p).name.endswith(".tmp.mkv") else src_duration
        return {"streams": [], "format": {} if d is None else {"duration": d}}
    return fake


@pytest.mark.parametrize("suffix", [".mkv", ".mp4"])
def test_expose_tag_normalize_refuses_an_output_shorter_than_the_source(tmp_path, suffix):
    out, path, replacement = _mux_and_dest(tmp_path, suffix)
    with patch.object(cs, "probe", side_effect=_timed("1320.0", "169.0")), \
         patch.object(cs, "set_consolidated_tag") as tag, \
         patch.object(cs, "_normalize_audio_inline") as norm:
        early, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert early is not None and early["status"] == "FAIL"
    assert early["detail"].startswith("duration verify: ")
    assert tag_written is False
    assert path.read_bytes() == b"ORIGINAL"                # original untouched
    assert replacement.exists() == (replacement == path)   # no .mkv created beside an .mp4
    assert not out.exists()                                # temp output removed
    assert tag.call_count == 0 and norm.call_count == 0


@pytest.mark.parametrize("src_duration, out_duration", [
    ("1320.0", "1320.0"),    # equal
    (None, "169.0"),         # source duration unknown: skipped, not a block
], ids=["equal", "source-duration-missing"])
def test_expose_tag_normalize_swaps_an_output_within_tolerance_or_unchecked(
        tmp_path, src_duration, out_duration):
    out, path, replacement = _mux_and_dest(tmp_path, ".mp4")
    with patch.object(cs, "probe", side_effect=_timed(src_duration, out_duration)), \
         patch.object(cs, "set_consolidated_tag", return_value=True), \
         patch.object(cs, "_normalize_audio_inline"):
        early, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert early is None and tag_written is True
    assert replacement.read_bytes() == b"MUXED"
    assert not path.exists()                                # the .mp4 original is replaced by the .mkv


@pytest.mark.parametrize("failing", ["source", "output"])
def test_expose_tag_normalize_refuses_when_a_file_cannot_be_probed(tmp_path, failing):
    """A transient ffprobe failure at the swap is not a licence to skip the check."""
    out, path, replacement = _mux_and_dest(tmp_path, ".mkv")

    def fake(p):
        unprobeable = out if failing == "output" else path
        return None if Path(p) == unprobeable else {"streams": [], "format": {"duration": "1320.0"}}

    with patch.object(cs, "probe", side_effect=fake), \
         patch.object(cs, "set_consolidated_tag") as tag, \
         patch.object(cs, "_normalize_audio_inline") as norm:
        early, tag_written, _ = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert early is not None and early["status"] == "FAIL"
    assert early["detail"] == f"duration verify: {failing} could not be probed"
    assert path.read_bytes() == b"ORIGINAL" and not out.exists()
    assert tag.call_count == 0 and norm.call_count == 0


_ENGLISH_SRT = ("1\n00:00:01,000 --> 00:00:03,000\nI don't know what you want from me.\n\n"
                "2\n00:00:04,000 --> 00:00:06,000\nWe should get out of here before they come back.\n")


def _full_pass(tmp_path, src_duration, out_duration, normalize_result=None, sync=None):
    """The ordinary full pass through `_process_locked` (English sidecar muxed in), every external tool faked;
    the fake remux writes `MUXED` and the probes report the given container durations. `normalize_result` is what
    the faked `_normalize_audio_inline` returns; `sync` replaces the faked `run_ffsubsync` (default: it fails)."""
    media = _media(tmp_path)
    sidecar = tmp_path / "Movie (2024).en.srt"
    sidecar.write_text(_ENGLISH_SRT)
    streams = [{"index": 0, "codec_type": "video", "codec_name": "h264"},
               {"index": 1, "codec_type": "audio", "codec_name": "ac3", "tags": {"language": "eng"}}]

    def fake_probe(p):
        d = out_duration if Path(p).name.endswith(".tmp.mkv") else src_duration
        return {"streams": streams, "format": {} if d is None else {"duration": d}}

    def fake_remux(src, dst, *a, **k):
        Path(dst).write_bytes(b"MUXED")
        return True, "ok"

    with patch.object(cs, "load_state", return_value={}), \
         patch.object(cs, "probe", side_effect=fake_probe), \
         patch.object(cs, "already_processed", return_value=False), \
         patch.object(cs, "find_sidecar_subs", return_value=[(sidecar, False, False)]), \
         patch.object(cs, "run_ffsubsync", **(sync or {"return_value": False})), \
         patch.object(cs, "original_language_for", return_value=None), \
         patch.object(cs, "get_audio_lang_pref", return_value=({"eng"}, "eng", False)), \
         patch.object(cs, "select_keep_audio", return_value=[1]), \
         patch.object(cs, "remux", side_effect=fake_remux), \
         patch.object(cs, "set_consolidated_tag", return_value=True) as tag, \
         patch.object(cs, "_normalize_audio_inline", return_value=normalize_result) as norm, \
         patch.object(cs, "update_state_entry") as state:
        result = cs._process_locked(media, str(media), dry_run=False)
    return result, media, sidecar, tag, norm, state


def test_full_pass_remux_shorter_than_the_source_fails_and_leaves_the_original(tmp_path):
    """The Family Guy S19E01 case: 22 min in, a 2:49 mux out. The pass FAILs with the file, its sidecar and the
    state cache exactly as they were."""
    result, media, sidecar, tag, norm, state = _full_pass(tmp_path, "1320.0", "169.0")

    assert result["status"] == "FAIL" and result["detail"].startswith("duration verify: ")
    assert media.read_bytes() == b"\x1a\x45\xdf\xa3"           # original untouched
    assert not list(tmp_path.glob("*.tmp.mkv"))                  # tmp output removed
    assert sidecar.exists()                                      # subtitle not consumed
    assert tag.call_count == 0 and norm.call_count == 0
    state.assert_not_called()


@pytest.mark.parametrize("src_duration, out_duration", [
    ("1320.0", "1320.0"), (None, "169.0"),
], ids=["equal", "source-duration-missing"])
def test_full_pass_remux_as_long_as_the_source_or_unchecked_swaps(tmp_path, src_duration, out_duration):
    result, media, sidecar, tag, norm, _ = _full_pass(tmp_path, src_duration, out_duration)

    assert result["status"] == "FIXED"
    assert media.read_bytes() == b"MUXED"
    assert not sidecar.exists()                                  # consumed as usual
    tag.assert_called_once()


# --- _normalize_audio_inline: size-scaled timeout + process-group kill -------
# A fixed cap killed long runs, and killing only the python child orphaned its ffmpeg grandchildren.

@pytest.fixture
def _norm_log(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "LOG_FILE", tmp_path / "consolidate-subs.log")


def _fake_proc(communicate, returncode=0, pid=4242):
    proc = MagicMock()
    proc.pid = pid
    proc.returncode = returncode
    proc.communicate.side_effect = communicate
    return proc


def _timeout(seconds=1):
    return subprocess.TimeoutExpired("normalize-audio.py", seconds)


def _fake_killpg(group_stays_alive=False):
    """Stand-in for `os.killpg`: the `sig == 0` liveness probe raises ProcessLookupError at once unless
    `group_stays_alive` (a member ignoring SIGTERM); real signals are recorded in `.signals`."""
    signals = []

    def killpg(pgid, sig):
        if sig == 0:
            if group_stays_alive:
                return
            raise ProcessLookupError
        signals.append((pgid, sig))

    killpg.signals = signals
    return killpg


def _fast_clock():
    """`time.monotonic` advancing 5 s per call plus a no-op `sleep`: the 15 s grace passes in three polls."""
    return (patch.object(cs.time, "monotonic", side_effect=iter(range(0, 10**6, 5))),
            patch.object(cs.time, "sleep"))


def test_normalize_inline_uses_the_real_budget_for_a_big_file(tmp_path, _norm_log):
    from media_stack.loudness import normalize_budget_s
    media = tmp_path / "Movie.mkv"
    with media.open("wb") as fh:
        fh.truncate(30 * 10**9)                      # sparse: 30 GB apparent size
    proc = _fake_proc([("", "")])
    with patch.object(cs.subprocess, "Popen", return_value=proc):
        cs._normalize_audio_inline(media)
    (_, kwargs), = proc.communicate.call_args_list
    assert kwargs["timeout"] == normalize_budget_s(30 * 10**9) == 31400   # well past the old 7200


def test_normalize_inline_runs_the_child_in_its_own_session_with_the_lock_env(
        tmp_path, _norm_log, monkeypatch):
    media = tmp_path / "Movie.mkv"
    media.write_bytes(b"x")
    monkeypatch.setenv("SOME_INHERITED_VAR", "kept")
    proc = _fake_proc([("", "")])
    with patch.object(cs.subprocess, "Popen", return_value=proc) as popen:
        cs._normalize_audio_inline(media, locked_path=tmp_path / "Movie.mkv")
    (argv,), kwargs = popen.call_args
    assert argv[0] == sys.executable and argv[-1] == str(media)
    assert Path(argv[1]).name == "normalize-audio.py"
    assert kwargs["start_new_session"] is True
    assert kwargs["env"]["NORMALIZE_INHERIT_LOCK_PATH"] == str(tmp_path / "Movie.mkv")
    assert kwargs["env"]["SOME_INHERITED_VAR"] == "kept"


def test_normalize_inline_timeout_kills_the_process_group_with_sigterm(tmp_path, _norm_log, capsys):
    media = tmp_path / "Movie.mkv"
    media.write_bytes(b"x")
    # 1st communicate: the budget expires. 2nd: the final drain after the group is gone.
    proc = _fake_proc([_timeout(), ("", "")])
    killpg = _fake_killpg()
    with patch.object(cs.subprocess, "Popen", return_value=proc), \
         patch.object(cs, "normalize_budget_s", return_value=31400), \
         patch.object(cs.os, "killpg", side_effect=killpg):
        cs._normalize_audio_inline(media)                # must not raise
    assert killpg.signals == [(4242, signal.SIGTERM)]    # the group went away: no SIGKILL
    assert proc.communicate.call_args_list[1] == call(timeout=15)
    out = capsys.readouterr().out
    assert "audio-normalize TIMEOUT" in out and "audio-normalize OK" not in out


def test_normalize_inline_timeout_sigkills_a_group_that_outlives_sigterm(tmp_path, _norm_log):
    """The leader may exit on SIGTERM while a grandchild (ffmpeg) ignores it: the group, not the leader,
    decides whether SIGKILL is needed."""
    media = tmp_path / "Movie.mkv"
    media.write_bytes(b"x")
    proc = _fake_proc([_timeout(), ("", "")])
    killpg = _fake_killpg(group_stays_alive=True)
    clock, sleep = _fast_clock()
    with patch.object(cs.subprocess, "Popen", return_value=proc), \
         patch.object(cs.os, "killpg", side_effect=killpg), clock, sleep:
        cs._normalize_audio_inline(media)
    assert killpg.signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]


def test_normalize_inline_interrupt_kills_the_group_and_propagates(tmp_path, _norm_log):
    """Ctrl-C reaches us, not the child (own session): the group must be stopped and the interrupt not swallowed."""
    media = tmp_path / "Movie.mkv"
    media.write_bytes(b"x")
    proc = _fake_proc([KeyboardInterrupt(), ("", "")])
    killpg = _fake_killpg()
    with patch.object(cs.subprocess, "Popen", return_value=proc), \
         patch.object(cs.os, "killpg", side_effect=killpg):
        with pytest.raises(KeyboardInterrupt):
            cs._normalize_audio_inline(media)
    assert killpg.signals == [(4242, signal.SIGTERM)]


@pytest.fixture
def _sigterm_sentinel():
    """A recognisable SIGTERM handler standing in for the one installed before `_normalize_audio_inline`."""
    def sentinel(signum, frame):
        pass

    original = signal.signal(signal.SIGTERM, sentinel)
    yield sentinel
    signal.signal(signal.SIGTERM, original)


def test_normalize_inline_sigterm_during_the_wait_kills_the_group_and_restores_the_handler(
        tmp_path, _norm_log, _sigterm_sentinel):
    """The temporary handler raises, the child's group is killed, and the old handler is restored."""
    media = tmp_path / "Movie.mkv"
    media.write_bytes(b"x")
    seen = {}
    calls = []

    def communicate(timeout=None):
        calls.append(timeout)
        if len(calls) == 1:                              # the wait: SIGTERM arrives
            seen["handler"] = signal.getsignal(signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)                                # not reached: the handler raises
            raise AssertionError("the SIGTERM handler did not interrupt the wait")
        return ("", "")                                  # the drain after the kill

    proc = MagicMock(pid=4242, returncode=None)
    proc.communicate.side_effect = communicate
    killpg = _fake_killpg()
    with patch.object(cs.subprocess, "Popen", return_value=proc), \
         patch.object(cs.os, "killpg", side_effect=killpg):
        with pytest.raises(SystemExit) as exc:
            cs._normalize_audio_inline(media)
    assert exc.value.code == 128 + signal.SIGTERM
    assert seen["handler"] is not _sigterm_sentinel      # a temporary handler was in place
    assert killpg.signals == [(4242, signal.SIGTERM)]    # the child's group was stopped
    assert signal.getsignal(signal.SIGTERM) is _sigterm_sentinel   # ...and the old one restored


def _running(pid: int) -> bool:
    try:   # a zombie (killed, not yet reaped by init) is not running
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_kill_process_group_takes_down_grandchildren():
    """Real (trivial) processes: a child in its own session spawns a sleeping grandchild, as
    normalize-audio.py spawns ffmpeg; killing only the python child once orphaned it."""
    proc = subprocess.Popen(
        ["bash", "-c", "sleep 300 & echo $!; wait"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    grandchild = int(proc.stdout.readline())
    time.sleep(0.2)                                      # let the subshell start its sleep
    try:
        cs._kill_process_group(proc, grace_s=1)

        deadline = time.monotonic() + 5
        while _running(grandchild) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _running(grandchild), "the grandchild survived the group kill"
        assert proc.returncode is not None               # the child was reaped too
    finally:
        try:
            os.kill(grandchild, signal.SIGKILL)
        except ProcessLookupError:
            pass


# --- the normalize outcome: `_normalize_audio_inline` return value, `_expose_tag_normalize`, the state entry ---

def _inline(tmp_path, proc=None, popen_error=None):
    media = tmp_path / "Movie.mkv"
    media.write_bytes(b"x")
    popen = (patch.object(cs.subprocess, "Popen", side_effect=popen_error) if popen_error
             else patch.object(cs.subprocess, "Popen", return_value=proc))
    killpg = _fake_killpg()
    with popen, patch.object(cs.os, "killpg", side_effect=killpg):
        return cs._normalize_audio_inline(media)


def test_normalize_inline_returns_true_only_for_ok(tmp_path, _norm_log):
    assert _inline(tmp_path, _fake_proc([("FIXED Movie.mkv\n", "")])) is True


@pytest.mark.parametrize("proc, popen_error", [
    (_fake_proc([_timeout(), ("", "")]), None),
    # normalize-audio.py logs its result line to STDERR and exits 0 (see its main())
    (_fake_proc([("", "2026-01-01 00:00:00 pid=1 SKIP     /m/Movie.mkv -- {'detail': 'locked by other "
                      "pipeline (consolidate or sibling normalize)'}\n")]), None),
    (_fake_proc([("SKIP locked by other pipeline (consolidate or sibling normalize)\n", "")]), None),
    (_fake_proc([("", "ffmpeg: boom\n")], returncode=1), None),
    (None, OSError("no fork")),
], ids=["timeout", "lock-conflict-skip-on-stderr", "lock-conflict-skip-on-stdout", "nonzero-exit",
        "exception"])
def test_normalize_inline_returns_false_when_the_file_was_not_normalized(
        tmp_path, _norm_log, proc, popen_error):
    assert _inline(tmp_path, proc, popen_error) is False


@pytest.mark.parametrize("inline_result, expected", [(True, True), (False, False)])
def test_expose_tag_normalize_reports_the_normalize_outcome(tmp_path, inline_result, expected):
    out, path, replacement = _mux_and_dest(tmp_path, ".mkv")
    with patch.object(cs, "set_consolidated_tag", return_value=True), \
         patch.object(cs, "_normalize_audio_inline", return_value=inline_result):
        skip, _, normalized = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert skip is None and normalized is expected


def test_expose_tag_normalize_reports_none_when_normalization_was_not_attempted(tmp_path):
    out, path, replacement = _mux_and_dest(tmp_path, ".mkv")
    with patch.object(cs, "set_consolidated_tag", return_value=True), \
         patch.object(cs, "_normalize_audio_inline", return_value=True):
        _, _, normalized = cs._expose_tag_normalize(
            out, path, replacement, str(path), normalize=False)
    assert normalized is None


def test_expose_tag_normalize_reports_none_on_an_early_result(tmp_path):
    out, path, replacement = _mux_and_dest(tmp_path, ".mp4")
    replacement.write_bytes(b"SIBLING")
    with patch.object(cs, "_normalize_audio_inline", return_value=True):
        early, _, normalized = cs._expose_tag_normalize(out, path, replacement, str(path))
    assert early is not None and normalized is None


@pytest.mark.parametrize("inline_result", [True, False])
def test_full_pass_records_whether_the_audio_was_normalized(tmp_path, inline_result):
    result, _, _, _, norm, state = _full_pass(tmp_path, "1320.0", "1320.0",
                                              normalize_result=inline_result)
    assert result["status"] == "FIXED"
    norm.assert_called_once()
    (_, _, entry), _ = state.call_args
    assert entry["status"] == "fixed" and entry["normalized"] is inline_result


def test_full_pass_logs_why_ffsubsync_failed(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cs, "LOG_FILE", tmp_path / "consolidate-subs.log")

    def failing_sync(video, srt_in, srt_out, log=None):
        log("ffsubsync failed: rc=1: no speech found")
        return False

    result, media, *_ = _full_pass(tmp_path, "1320.0", "1320.0",
                                   sync={"side_effect": failing_sync})
    assert result["status"] == "FIXED"
    assert f"ffsubsync failed: rc=1: no speech found: {media}" in capsys.readouterr().out


def test_the_remux_temp_output_is_a_hidden_sibling_the_sweep_still_recognizes(tmp_path):
    """Jellyfin ignores dotfiles, so a long remux is never indexed as a second item; every matcher
    that finds the temp output by its `.consol.<pid>.tmp.mkv` suffix keeps working."""
    media = tmp_path / "Movie (2024).mkv"
    out = cs._tmp_output(media)
    assert out == tmp_path / f".Movie (2024).mkv.consol.{os.getpid()}.tmp.mkv"
    assert out.name.startswith(".") and out.parent == media.parent
    m = TMP_MKV_RE.search(out.name)
    assert m is not None and int(m.group(1)) == os.getpid()
    assert cs._tmp_output(tmp_path / "Show") == tmp_path / f".Show.consol.{os.getpid()}.tmp.mkv"


def test_scan_walk_skips_hidden_directories(tmp_path):
    for rel in ("Show/a.mkv", ".dupe-recycle/x/b.mkv", ".normalize-tmp/c.mkv"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"x")
    assert list(cs.walk(tmp_path)) == [tmp_path / "Show" / "a.mkv"]
