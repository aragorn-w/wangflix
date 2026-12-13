"""consolidate-subs.py --strip-metadata and --strip-metadata-recent.

`strip_metadata_file` and `main()` run through the real guards, per-file lock, `_strip_metadata_locked`
and state merge, with `metaads.strip_metadata_ads` faked (what it does to a file is in
`test_metaads.py`; `void_ad_tags`, the second step, is faked clean unless a test says otherwise) and
`_playback_busy` scripted. The last tests run the whole chain on a real tiny
MKV (`tests/_tinymkv.py`) and are skipped without the Matroska tools.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from media_stack import metaads
from media_stack.metaads import MetadataResult
from media_stack.mux import identify
from tests import _tinymkv
from tests._scripts import load_script

with patch("media_stack.paths.ensure_var_dirs"):   # the script creates var/ at import
    cs = load_script("consolidate-subs.py", "consolidate_subs_strip_metadata")

CHANGES = ["remove container title 'PSArips.com'", "remove track 0 (video) name 'KONTRAST'"]


def _no_tags(path, *, dry_run=False, before_write=None):
    return MetadataResult(str(path), "SKIP", "clean: no hidden tag to void")


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch, request):
    if "tiny_source" not in request.fixturenames:          # a test on a real file runs the real second step
        monkeypatch.setattr(metaads, "void_ad_tags", _no_tags)
    monkeypatch.setattr(cs, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(cs, "NEEDS_ENGLISH_STATE_FILE", tmp_path / "needs-english.json")
    monkeypatch.setattr(cs, "LOG_FILE", tmp_path / "consolidate.log")
    monkeypatch.setattr(cs, "probe", lambda p: {"streams": []})
    monkeypatch.setattr(cs, "_playback_busy", lambda: False)


def _log(tmp_path):
    return (tmp_path / "consolidate.log").read_text()


def _media(tmp_path, name="Movie (2024).mkv", data=b"ORIGINAL"):
    p = tmp_path / name
    p.write_bytes(data)
    return p


class _Strip:
    """A fake `strip_metadata_ads`: records its calls, returns `result`, and may run `effect(path)`
    first (a change to the file, say) or call the `before_write` hook."""
    def __init__(self, result=None, effect=None, hook=False):
        self.calls, self.result, self.effect, self.hook = [], result, effect, hook

    def __call__(self, path, *, dry_run=False, before_write=None):
        path = Path(path)
        self.calls.append((path, dry_run, before_write is not None))
        if self.effect:
            self.effect(path)
        if self.hook and before_write is not None:
            refusal = before_write()
            if refusal:
                return MetadataResult(str(path), "SKIP", refusal, list(CHANGES))
        res = self.result(path, dry_run) if callable(self.result) else self.result
        if res is None:
            return MetadataResult(str(path), "SKIP", "clean: no ad text in the metadata")
        return res


def _fixed(path, dry_run=False, changes=CHANGES):
    return MetadataResult(str(path), "FIXED", f"removed {len(changes)} item(s)", list(changes))


# --- --strip-metadata for one file ---

def _run(tmp_path, monkeypatch, fake, *, media=None, dry_run=False, busy=(False, False), state=None):
    media = media or _media(tmp_path)
    script = iter(busy)
    monkeypatch.setattr(cs, "_playback_busy", lambda: next(script, False))
    monkeypatch.setattr(metaads, "strip_metadata_ads", fake)
    if state is not None:
        cs.update_state_entry(cs.STATE_FILE, str(media.resolve()), state(media) if callable(state) else state)
    return cs.strip_metadata_file(str(media), dry_run=dry_run), media


def test_a_fixed_file_is_logged_per_change_and_reported(tmp_path, monkeypatch):
    result, media = _run(tmp_path, monkeypatch, _Strip(_fixed))
    assert result == {"path": str(media), "status": "FIXED", "detail": "removed 2 item(s)"}
    log = _log(tmp_path)
    assert f"meta-strip: remove container title 'PSArips.com': {media}" in log
    assert f"meta-strip: remove track 0 (video) name 'KONTRAST': {media}" in log


def test_dry_run_is_passed_on_and_logged_as_such(tmp_path, monkeypatch):
    fake = _Strip(lambda p, dry: MetadataResult(str(p), "SKIP", "dry-run: would remove 2 item(s)", list(CHANGES)))
    result, media = _run(tmp_path, monkeypatch, fake, dry_run=True)
    assert [(c[1], c[2]) for c in fake.calls] == [(True, True)]
    assert (result["status"], result["detail"]) == ("SKIP", "dry-run: would remove 2 item(s)")
    assert f"meta-strip (dry-run): remove container title 'PSArips.com': {media}" in _log(tmp_path)


def test_a_clean_file_is_a_skip_and_says_so(tmp_path, monkeypatch):
    result, media = _run(tmp_path, monkeypatch, _Strip())
    assert result["status"] == "SKIP" and result["detail"].startswith("clean")
    assert f"meta-strip clean: {media}" in _log(tmp_path)


def test_a_failure_is_reported_and_logged(tmp_path, monkeypatch):
    fake = _Strip(lambda p, d: MetadataResult(str(p), "FAIL", "verify: the tags changed"))
    result, media = _run(tmp_path, monkeypatch, fake)
    assert (result["status"], result["detail"]) == ("FAIL", "verify: the tags changed")
    assert f"meta-strip: verify: the tags changed: {media}" in _log(tmp_path)


def test_a_non_mkv_is_a_skip_and_nothing_is_read(tmp_path, monkeypatch):
    fake = _Strip()
    result, _ = _run(tmp_path, monkeypatch, fake, media=_media(tmp_path, "Movie.mp4"))
    assert (result["status"], result["detail"]) == ("SKIP", "not an mkv") and fake.calls == []


def test_a_missing_file_fails_and_a_tmp_file_is_skipped(tmp_path, monkeypatch):
    fake = _Strip()
    monkeypatch.setattr(metaads, "strip_metadata_ads", fake)
    assert cs.strip_metadata_file(str(tmp_path / "missing.mkv"))["status"] == "FAIL"
    leftover = _media(tmp_path, "Movie.mkv.consol.123.tmp.mkv")
    assert cs.strip_metadata_file(str(leftover))["status"] == "SKIP"
    assert fake.calls == []


def test_the_playback_gate_is_checked_before_any_work_and_fails_closed(tmp_path, monkeypatch):
    fake = _Strip()
    result, media = _run(tmp_path, monkeypatch, fake, busy=(True,))
    assert result["status"] == "SKIP" and "playback" in result["detail"] and fake.calls == []
    assert media.read_bytes() == b"ORIGINAL"


def test_the_playback_gate_is_checked_again_right_before_the_edit(tmp_path, monkeypatch):
    fake = _Strip(hook=True)
    result, media = _run(tmp_path, monkeypatch, fake, busy=(False, True))
    assert result["status"] == "SKIP" and "playback active or Jellyfin status unknown" in result["detail"]
    assert "playback active or unknown, left alone" in _log(tmp_path)


def test_a_file_that_changes_before_the_edit_is_left_alone(tmp_path, monkeypatch):
    """An *arr import landing between the first check and the edit: the identity (inode, size, mtime, ctime)
    is re-checked LAST, right before the write."""
    fake = _Strip(hook=True, effect=lambda p: p.write_bytes(b"A NEW RELEASE"))
    result, media = _run(tmp_path, monkeypatch, fake)
    assert (result["status"], result["detail"]) == ("SKIP", "the file changed, left alone")
    assert "changed while it was read; left alone" in _log(tmp_path)


def test_the_baseline_is_taken_before_the_first_playback_check_and_the_gate_asks_playback_before_the_identity(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(cs, "_playback_busy", lambda: order.append("busy") or False)
    real_baseline, real_changed = cs._selection_identity, cs._changed_since_selected
    monkeypatch.setattr(cs, "_selection_identity", lambda st: order.append("baseline") or real_baseline(st))
    monkeypatch.setattr(cs, "_changed_since_selected", lambda p, ident: order.append("identity") or real_changed(p, ident))
    monkeypatch.setattr(metaads, "strip_metadata_ads", _Strip(hook=True))
    cs.strip_metadata_file(str(_media(tmp_path)))
    assert order[:4] == ["baseline", "busy", "busy", "identity"]                  # (the identity check then looks at the file)


def test_an_unexpected_error_is_a_fail_not_a_crash(tmp_path, monkeypatch):
    def boom(path, **kw):
        raise RuntimeError("boom")

    result, _ = _run(tmp_path, monkeypatch, boom)
    assert result["status"] == "FAIL" and "RuntimeError" in result["detail"]


# --- the names and the hidden tags: two steps, one result per file ---

TAG_CHANGES = ["void tag COMMENT='GalaxyRG x' (global)", "void tag HANDLER_NAME='SEPH1' (track 1)", "void tag GROUP='HHWEB' (global)"]


class _Tags:
    """A fake `void_ad_tags`, the second step: records its calls (path, dry_run, had a gate), may run the gate, returns `result`."""
    def __init__(self, result=None, hook=False):
        self.calls, self.result, self.hook = [], result, hook

    def __call__(self, path, *, dry_run=False, before_write=None):
        path = Path(path)
        self.calls.append((path, dry_run, before_write is not None))
        if self.hook and before_write is not None:
            refusal = before_write()
            if refusal:
                return MetadataResult(str(path), "SKIP", refusal, list(TAG_CHANGES))
        res = self.result(path, dry_run) if callable(self.result) else self.result
        return _no_tags(path) if res is None else res


def _voided(path, dry_run=False):
    return MetadataResult(str(path), "FIXED", "voided 3 tag(s)", list(TAG_CHANGES))


def _two(tmp_path, monkeypatch, names, tags, **kw):
    monkeypatch.setattr(metaads, "void_ad_tags", tags)
    return _run(tmp_path, monkeypatch, names, **kw)


def test_the_names_and_the_tags_are_one_result_and_every_change_is_logged_like_the_names(tmp_path, monkeypatch):
    tags = _Tags(_voided)
    result, media = _two(tmp_path, monkeypatch, _Strip(_fixed), tags)
    assert result == {"path": str(media), "status": "FIXED", "detail": "removed 2 item(s); voided 3 tag(s)"}
    assert [(c[0], c[1], c[2]) for c in tags.calls] == [(media.resolve(), False, True)]
    log = _log(tmp_path)
    assert f"meta-strip: remove container title 'PSArips.com': {media}" in log
    assert all(f"meta-strip: {change}: {media}" in log for change in TAG_CHANGES)
    assert log.index("remove container title") < log.index(TAG_CHANGES[0])           # the names first
    assert "meta-strip clean" not in log


def test_the_tags_alone_can_be_the_fix_and_the_names_alone_too(tmp_path, monkeypatch):
    result, _ = _two(tmp_path, monkeypatch, _Strip(), _Tags(_voided))
    assert (result["status"], result["detail"]) == ("FIXED", "voided 3 tag(s)")
    result, _ = _two(tmp_path, monkeypatch, _Strip(_fixed), _Tags())
    assert (result["status"], result["detail"]) == ("FIXED", "removed 2 item(s)")


def test_a_file_clean_in_both_steps_is_clean_and_says_so_once(tmp_path, monkeypatch):
    tags = _Tags()
    result, media = _two(tmp_path, monkeypatch, _Strip(), tags)
    assert (result["status"], result["detail"]) == ("SKIP", "clean: no ad text in the metadata") and len(tags.calls) == 1
    assert _log(tmp_path).count(f"meta-strip clean: {media}") == 1


def test_a_clean_name_step_does_not_make_a_file_with_tags_to_void_clean(tmp_path, monkeypatch):
    tags = _Tags(lambda p, dry: MetadataResult(str(p), "SKIP", "the tag block is malformed; left alone", list(TAG_CHANGES),
                                                warnings=["tag COMMENT='GalaxyRG x' (global): left as it is, it cannot be voided: x"]))
    result, media = _two(tmp_path, monkeypatch, _Strip(), tags)
    assert (result["status"], result["detail"]) == ("SKIP", "the tag block is malformed; left alone")
    log = _log(tmp_path)
    assert "meta-strip clean" not in log and "meta-strip: WARN tag COMMENT='GalaxyRG x' (global): left as it is" in log
    assert f"meta-strip: the tag block is malformed; left alone: {media}" in log


def test_a_tag_step_that_leaves_the_file_alone_without_a_plan_is_logged_even_behind_a_fixed_name_edit(tmp_path, monkeypatch):
    reason = "mkvextract could not read the tags; left alone"
    tags = _Tags(lambda p, dry: MetadataResult(str(p), "SKIP", reason))
    result, media = _two(tmp_path, monkeypatch, _Strip(_fixed), tags)
    assert (result["status"], result["detail"]) == ("FIXED", "removed 2 item(s)")           # the status is still the name edit's
    log = _log(tmp_path)
    assert f"meta-strip: {reason}: {media}" in log and "meta-strip clean" not in log
    result, media = _two(tmp_path, monkeypatch, _Strip(), tags)                                # behind a clean name step: once, and the result says it
    assert (result["status"], result["detail"]) == ("SKIP", reason) and _log(tmp_path).count(f"meta-strip: {reason}: {media}") == 2


def test_a_name_step_that_could_not_read_the_metadata_is_logged_even_when_the_tag_step_fixed_something(tmp_path, monkeypatch):
    reason = "mkvmerge or mkvextract could not read the metadata; left alone"
    names = _Strip(lambda p, dry: MetadataResult(str(p), "SKIP", reason))
    result, media = _two(tmp_path, monkeypatch, names, _Tags(_voided))
    assert (result["status"], result["detail"]) == ("FIXED", "voided 3 tag(s)")              # the status is the tag step's
    log = _log(tmp_path)
    assert f"meta-strip: {reason}: {media}" in log and f"meta-strip: {TAG_CHANGES[0]}: {media}" in log
    assert log.count(f"meta-strip: {reason}: {media}") == 1 and "meta-strip clean" not in log
    result, media = _two(tmp_path, monkeypatch, names, _Tags())                                # and when the tag step is clean too
    assert (result["status"], result["detail"]) == ("SKIP", reason) and _log(tmp_path).count(f"meta-strip: {reason}: {media}") == 2


def test_the_name_steps_quiet_skips_stay_quiet_whatever_the_tag_step_does(tmp_path, monkeypatch):
    for detail in ("clean: no ad text in the metadata", "nothing to remove; 3 warning(s)"):
        names = _Strip(lambda p, dry, d=detail: MetadataResult(str(p), "SKIP", d, warnings=["w"]))
        _two(tmp_path, monkeypatch, names, _Tags(_voided))
        assert f"meta-strip: {detail}" not in _log(tmp_path)


def test_a_clean_tag_step_and_a_refused_one_are_not_logged_as_skips_and_the_name_steps_own_skips_stay_quiet(tmp_path, monkeypatch):
    result, media = _two(tmp_path, monkeypatch, _Strip(_fixed), _Tags())
    assert "clean: no hidden tag" not in _log(tmp_path)
    tags = _Tags(_voided, hook=True)
    result, media = _two(tmp_path, monkeypatch, _Strip(_fixed, hook=True), tags, busy=(False, False, True))
    assert _log(tmp_path).count("playback active or unknown, left alone") == 1 and "Jellyfin status unknown, left alone:" not in _log(tmp_path)
    quiet = _Strip(lambda p, dry: MetadataResult(str(p), "SKIP", "nothing to remove; 2 warning(s)", warnings=["w"]))
    result, media = _two(tmp_path, monkeypatch, quiet, _Tags())
    assert "nothing to remove; 2 warning(s)" not in _log(tmp_path)                       # the name step's own skip is the result line's


def test_a_failure_of_the_name_step_stops_there_and_a_failure_of_the_tag_step_is_the_result(tmp_path, monkeypatch):
    tags = _Tags(_voided)
    result, media = _two(tmp_path, monkeypatch, _Strip(lambda p, d: MetadataResult(str(p), "FAIL", "verify: the tags changed")), tags)
    assert (result["status"], result["detail"]) == ("FAIL", "verify: the tags changed") and tags.calls == []
    tags = _Tags(lambda p, d: MetadataResult(str(p), "FAIL", "the voids were written, but a Tags element is not what was planned"))
    result, media = _two(tmp_path, monkeypatch, _Strip(_fixed), tags)
    assert result["status"] == "FAIL" and result["detail"].startswith("the voids were written")
    log = _log(tmp_path)
    assert f"meta-strip: remove container title 'PSArips.com': {media}" in log           # the first step's fix is on record
    assert f"meta-strip: the voids were written, but a Tags element is not what was planned: {media}" in log


def test_both_steps_are_dry_runs_and_the_plan_says_both(tmp_path, monkeypatch):
    tags = _Tags(lambda p, dry: MetadataResult(str(p), "SKIP", "dry-run: would void 3 tag(s)", list(TAG_CHANGES)))
    names = _Strip(lambda p, dry: MetadataResult(str(p), "SKIP", "dry-run: would remove 2 item(s)", list(CHANGES)))
    result, media = _two(tmp_path, monkeypatch, names, tags, dry_run=True)
    assert [c[1] for c in names.calls] == [True] and [c[1] for c in tags.calls] == [True]
    assert (result["status"], result["detail"]) == ("SKIP", "dry-run: would remove 2 item(s); would void 3 tag(s)")
    log = _log(tmp_path)
    assert f"meta-strip (dry-run): remove container title 'PSArips.com': {media}" in log
    assert f"meta-strip (dry-run): {TAG_CHANGES[1]}: {media}" in log


def test_a_dry_run_of_the_tags_alone_says_so(tmp_path, monkeypatch):
    tags = _Tags(lambda p, dry: MetadataResult(str(p), "SKIP", "dry-run: would void 3 tag(s)", list(TAG_CHANGES)))
    result, _ = _two(tmp_path, monkeypatch, _Strip(), tags, dry_run=True)
    assert (result["status"], result["detail"]) == ("SKIP", "dry-run: would void 3 tag(s)")


def test_the_gate_of_the_tag_step_compares_with_the_file_the_name_edit_left(tmp_path, monkeypatch):
    """The name edit puts the modification time back but not the change time: without a fresh baseline the gate of the
    second step would call the file changed."""
    names = _Strip(lambda p, dry: (os.chmod(p, 0o640), _fixed(p))[1], hook=True)
    tags = _Tags(_voided, hook=True)
    result, _ = _two(tmp_path, monkeypatch, names, tags)
    assert (result["status"], result["detail"]) == ("FIXED", "removed 2 item(s); voided 3 tag(s)") and len(tags.calls) == 1


def test_a_file_replaced_after_the_name_edit_is_not_given_to_the_tag_step(tmp_path, monkeypatch):
    names = _Strip(lambda p, dry: (p.write_bytes(b"A NEW RELEASE"), _fixed(p))[1], hook=True)
    tags = _Tags(_voided, hook=True)
    result, media = _two(tmp_path, monkeypatch, names, tags)
    assert (result["status"], result["detail"]) == ("FIXED", "removed 2 item(s)") and tags.calls == []
    assert f"meta-strip: {media.name} changed while it was read; left alone" in _log(tmp_path)


def test_the_tag_step_has_its_own_playback_gate_and_a_refused_name_step_is_the_end(tmp_path, monkeypatch):
    tags = _Tags(_voided, hook=True)
    result, _ = _two(tmp_path, monkeypatch, _Strip(_fixed, hook=True), tags, busy=(False, False, True))
    assert (result["status"], result["detail"]) == ("FIXED", "removed 2 item(s)")           # the second gate was playback
    assert _log(tmp_path).count("playback active or unknown, left alone") == 1
    tags = _Tags(_voided, hook=True)
    result, _ = _two(tmp_path, monkeypatch, _Strip(_fixed, hook=True), tags, busy=(False, True))
    assert result["status"] == "SKIP" and "playback" in result["detail"] and tags.calls == []   # refused before the names


def test_a_dry_run_whose_file_changes_during_the_tag_step_reports_no_plan(tmp_path, monkeypatch):
    tags = _Tags(lambda p, dry: (p.write_bytes(b"A NEW RELEASE"), _voided(p))[1])
    result, _ = _two(tmp_path, monkeypatch, _Strip(), tags, dry_run=True)
    assert (result["status"], result["detail"]) == ("SKIP", "changed since it was selected")
    assert "meta-strip (dry-run): void tag" not in _log(tmp_path)


def test_the_same_reason_from_both_steps_is_said_once(tmp_path, monkeypatch):
    linked = "hard-linked (2 links): an in-place edit would change every link; left alone"
    names = _Strip(lambda p, dry: MetadataResult(str(p), "SKIP", linked, list(CHANGES)))
    tags = _Tags(lambda p, dry: MetadataResult(str(p), "SKIP", linked, list(TAG_CHANGES)))
    result, media = _two(tmp_path, monkeypatch, names, tags)
    assert (result["status"], result["detail"]) == ("SKIP", linked)
    assert _log(tmp_path).count(f"meta-strip: {linked}: {media}") == 1


@pytest.mark.parametrize("steps,expected", [
    ([("SKIP", "clean: no ad text in the metadata"), ("SKIP", "clean: no hidden tag to void")], ("SKIP", "clean: no ad text in the metadata")),
    ([("SKIP", "nothing to remove; 2 warning(s)"), ("SKIP", "clean: no hidden tag to void")], ("SKIP", "nothing to remove; 2 warning(s)")),
    ([("FIXED", "removed 2 item(s)"), ("FIXED", "voided 3 tag(s)")], ("FIXED", "removed 2 item(s); voided 3 tag(s)")),
    ([("FIXED", "removed 2 item(s)"), ("SKIP", "playback active")], ("FIXED", "removed 2 item(s)")),
    ([("SKIP", "clean: x"), ("FIXED", "voided 3 tag(s)")], ("FIXED", "voided 3 tag(s)")),
    ([("FIXED", "removed 2 item(s)"), ("FAIL", "verify: x")], ("FAIL", "verify: x")),
    ([("FAIL", "verify: y")], ("FAIL", "verify: y")),
    ([("SKIP", "dry-run: would remove 2 item(s)"), ("SKIP", "dry-run: would void 3 tag(s)")],
     ("SKIP", "dry-run: would remove 2 item(s); would void 3 tag(s)")),
    ([("SKIP", "clean: x"), ("SKIP", "dry-run: would void 3 tag(s)")], ("SKIP", "dry-run: would void 3 tag(s)")),
    ([("SKIP", "dry-run: would remove 2 item(s)"), ("SKIP", "clean: x")], ("SKIP", "dry-run: would remove 2 item(s)")),
    ([("SKIP", "nothing to remove; 1 warning(s)"), ("SKIP", "dry-run: would void 3 tag(s)")],
     ("SKIP", "nothing to remove; 1 warning(s); dry-run: would void 3 tag(s)")),
])
def test_the_outcome_of_a_file_from_its_steps(steps, expected):
    results = [MetadataResult("p", status, detail) for status, detail in steps]
    assert cs._meta_outcome(results) == expected


# --- the state entry stays valid: an edit that passes keeps the size and the modification time ---

def _entry(media, **extra):
    size, mtime = cs.file_key(media)
    return {"size": size, "mtime": mtime, "v": cs.PIPELINE_VERSION, "status": "fixed", "normalized": True, **extra}


def test_a_fixed_edit_leaves_the_state_entry_untouched(tmp_path, monkeypatch):
    result, media = _run(tmp_path, monkeypatch, _Strip(_fixed), state=_entry)
    assert result["status"] == "FIXED"
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())] == _entry(media)       # nothing moved, nothing needed to


# --- the command line ---

def _main(monkeypatch, files, results, *flags, option="--strip-metadata"):
    calls = []

    def _fake(path, dry_run=False):
        calls.append((path, dry_run))
        return {"path": path, "status": results[Path(path).name], "detail": "d"}

    monkeypatch.setattr(cs, "strip_metadata_file", _fake)
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", option, *files, *flags])
    return cs.main(), calls


def test_every_file_is_tried_in_order_and_one_failure_makes_the_exit_status_nonzero(tmp_path, monkeypatch):
    files = [str(tmp_path / n) for n in ("a.mkv", "b.mkv", "c.mkv")]
    status, calls = _main(monkeypatch, files, {"a.mkv": "FIXED", "b.mkv": "FAIL", "c.mkv": "SKIP"})
    assert status == 1 and calls == [(f, False) for f in files]
    log = _log(tmp_path)
    assert "FIXED: a.mkv | d" in log and "FAIL: b.mkv | d" in log and "SKIP: c.mkv | d" in log


def test_skips_and_fixes_alone_exit_zero_and_dry_run_is_passed_on(tmp_path, monkeypatch):
    files = [str(tmp_path / n) for n in ("a.mkv", "b.mkv")]
    status, calls = _main(monkeypatch, files, {"a.mkv": "FIXED", "b.mkv": "SKIP"}, "--dry-run")
    assert status == 0 and [c[1] for c in calls] == [True, True]


def test_strip_ads_still_runs_its_own_function(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(cs, "strip_ads_file", lambda p, dry_run=False: seen.append(("ads", p)) or
                        {"path": p, "status": "SKIP", "detail": ""})
    monkeypatch.setattr(cs, "strip_metadata_file", lambda p, dry_run=False: seen.append(("meta", p)) or
                        {"path": p, "status": "SKIP", "detail": ""})
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-ads", "a.mkv"])
    assert cs.main() == 0 and seen == [("ads", "a.mkv")]


@pytest.mark.parametrize("mode", ["target", "scan", "sweep-only", "empty-scan", "empty-sweep-only", "empty-target",
                                  "strip-ads"])
def test_strip_metadata_is_not_combined_with_another_mode(tmp_path, monkeypatch, capsys, mode):
    here = str(tmp_path)
    others = {"target": [here], "scan": ["--scan", here], "sweep-only": ["--sweep-only", here],
              "empty-scan": ["--scan", ""], "empty-sweep-only": ["--sweep-only", ""], "empty-target": [""],
              "strip-ads": ["--strip-ads", "b.mkv"]}[mode]
    calls = []
    for name in ("strip_ads_file", "strip_metadata_file", "process_file", "sweep_orphans"):   # none may run
        monkeypatch.setattr(cs, name, lambda *a, _name=name, **k: calls.append(_name))
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", *others, "--strip-metadata", "a.mkv"])

    with pytest.raises(SystemExit) as exc:
        cs.main()

    assert exc.value.code == 2 and calls == []
    assert "--strip-metadata" in capsys.readouterr().err


# --- the whole chain on a real file ---

needs_tools = pytest.mark.skipif(bool(_tinymkv.MISSING), reason=f"missing {_tinymkv.MISSING}")


@pytest.fixture(scope="module")
def tiny_source(tmp_path_factory):
    return _tinymkv.build(tmp_path_factory.mktemp("tiny"))


@pytest.fixture
def real_file(tiny_source, tmp_path, monkeypatch):
    media = tmp_path / "Movie (2023).mkv"
    media.write_bytes(tiny_source.read_bytes())
    os.utime(media, ns=(1_500_000_000_000_000_000, 1_600_000_000_123_456_789))
    return media


@needs_tools
def test_a_dry_run_on_a_real_file_lists_the_changes_and_writes_nothing(tmp_path, monkeypatch, real_file):
    snapshot = (real_file.read_bytes(), real_file.stat().st_mtime_ns, real_file.stat().st_ctime_ns)
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--dry-run", "--strip-metadata", str(real_file)])

    assert cs.main() == 0

    assert (real_file.read_bytes(), real_file.stat().st_mtime_ns, real_file.stat().st_ctime_ns) == snapshot
    log = _log(tmp_path)
    assert "SKIP: Movie (2023).mkv | dry-run: would remove 4 item(s); would void 5 tag(s)" in log
    assert f"meta-strip (dry-run): remove container title 'PSArips.com | Napoleon.2023': {real_file}" in log
    assert "remove attachment" not in log and "WARN attachment 'mkvking.png' (image/png) left as it is" in log
    # the hidden tags the rule takes are planned as voids (dry run: nothing written); the ones it leaves are a WARN line
    assert f"meta-strip (dry-run): void tag COMMENT='GalaxyRG - Hello Bitches(:' (global): {real_file}" in log
    assert f"meta-strip (dry-run): void tag HANDLER_NAME='Ups.2010.1080p.BrRip.x264.BOKUTOX.YIFY.mkv.264#trackID=1' (track 0): {real_file}" in log
    assert (f"meta-strip: WARN tag ARTIST='UnknOwN' (global; release-text tag): "
            f"left as it is (report only): {real_file}") in log and "remove tag" not in log and "WARN tag COMMENT" not in log
    assert "meta-strip: WARN chapter 2 name 'www.torrentgalaxy.to' has ad text: left as it is" in log
    assert not list(tmp_path.glob("*.tmp.mkv")) and not list(tmp_path.glob("*.xml"))


@needs_tools
def test_a_name_with_unknown_words_and_no_ad_is_kept_and_reported_with_a_warn_line(tmp_path, monkeypatch, real_file):
    """Only a definite ad is ever deleted: the made-up name of a legitimate track stays, the ads of the file go."""
    subprocess.run(["mkvpropedit", str(real_file), "--edit", "track:3", "--set", "name=Crowd Pleaser Edition"],
                   check=True, capture_output=True, timeout=60)
    os.utime(real_file, ns=(1_500_000_000_000_000_000, 1_600_000_000_123_456_789))
    warn = f"meta-strip: WARN kept track 2 (subtitles) name 'Crowd Pleaser Edition': unknown words, no ad signal: {real_file}"

    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--dry-run", "--strip-metadata", str(real_file)])
    assert cs.main() == 0
    assert warn in _log(tmp_path)

    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata", str(real_file)])
    assert cs.main() == 0
    names = {t["id"]: t["properties"].get("track_name") for t in identify(real_file)["tracks"]}
    assert names == {0: None, 1: None, 2: "Crowd Pleaser Edition", 3: None}      # the ads went, the unknown name stayed
    assert _log(tmp_path).count(warn) == 2 and "remove track 3 (subtitles) name 'Subs by YIFY'" in _log(tmp_path)


@needs_tools
def test_a_real_run_cleans_the_file_and_keeps_its_time_and_its_state_entry(tmp_path, monkeypatch, real_file):
    cs.update_state_entry(cs.STATE_FILE, str(real_file.resolve()), _entry(real_file))
    old_key = cs.file_key(real_file)
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata", str(real_file)])

    assert cs.main() == 0

    assert real_file.stat().st_mtime_ns == 1_600_000_000_123_456_789
    entry = cs.load_state(cs.STATE_FILE)[str(real_file.resolve())]
    assert (entry["size"], entry["mtime"]) == cs.file_key(real_file) and entry["mtime"] == old_key[1]
    log = _log(tmp_path)
    assert "FIXED: Movie (2023).mkv | removed 4 item(s); voided 5 tag(s)" in log and "WARN tag ARTIST='UnknOwN'" in log
    assert f"meta-strip: remove track 0 (video) name 'KONTRAST': {real_file}" in log
    assert f"meta-strip: void tag GROUP='HHWEB' (global): {real_file}" in log and "WARN tag GROUP" not in log
    ident = identify(real_file)
    assert ident["container"]["properties"].get("title") is None
    assert [a["file_name"] for a in ident["attachments"]] == ["OpenSans.ttf", "mkvking.png", "release.nfo"]    # none deleted
    # and the next run has nothing to do
    assert cs.strip_metadata_file(str(real_file))["detail"] == "nothing to remove; 4 warning(s)"   # attachments, a tag, a chapter: never edited
    assert cs.strip_metadata_file(str(real_file))["status"] == "SKIP"
    assert not [t for t in metaads._pairs(metaads._parse(metaads._extract(real_file, "tags"), "Tags")) if metaads.tag_is_voided(*t)]


# --- hard links ---

def _snapshot_of(path):
    st = path.stat()
    return (path.read_bytes(), st.st_ino, st.st_mtime_ns, st.st_ctime_ns)


@needs_tools
def test_a_hard_linked_file_is_a_skip_for_the_command_and_its_other_link_is_untouched(tmp_path, real_file):
    seed = tmp_path / "seeding" / "payload.mkv"
    seed.parent.mkdir()
    os.link(real_file, seed)
    entry = _entry(real_file)
    cs.update_state_entry(cs.STATE_FILE, str(real_file.resolve()), entry)
    before = (_snapshot_of(real_file), _snapshot_of(seed))

    result = cs.strip_metadata_file(str(real_file))

    assert result["status"] == "SKIP" and result["detail"].startswith("hard-linked (2 links)")
    assert (_snapshot_of(real_file), _snapshot_of(seed)) == before
    assert cs.load_state(cs.STATE_FILE)[str(real_file.resolve())] == entry
    assert f"meta-strip: {result['detail']}: {real_file}" in _log(tmp_path)


@needs_tools
def test_a_dry_run_on_a_hard_linked_file_does_not_promise_changes_it_would_not_make(tmp_path, real_file):
    os.link(real_file, tmp_path / "payload.mkv")
    result = cs.strip_metadata_file(str(real_file), dry_run=True)
    assert result["status"] == "SKIP" and result["detail"].startswith("hard-linked")
    log = _log(tmp_path)
    assert "meta-strip (dry-run)" not in log and ": remove " not in log     # no line promising a removal


@needs_tools
def test_the_exit_status_of_the_command_is_zero_for_a_hard_linked_file(tmp_path, monkeypatch, real_file):
    os.link(real_file, tmp_path / "payload.mkv")
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata", str(real_file)])
    assert cs.main() == 0
    assert "SKIP: Movie (2023).mkv | hard-linked (2 links)" in _log(tmp_path)


@needs_tools
def test_a_replaced_file_is_a_fail_for_the_command_and_leaves_the_state_alone(tmp_path, tiny_source, monkeypatch, real_file):
    entry = _entry(real_file)
    cs.update_state_entry(cs.STATE_FILE, str(real_file.resolve()), entry)
    new = tmp_path / "incoming.mkv"
    new.write_bytes(tiny_source.read_bytes())
    os.utime(new, ns=(1_700_000_000_000_000_000, 1_700_000_000_987_654_321))
    new_snapshot = _snapshot_of(new)
    real_run = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            os.replace(new, real_file)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    result = cs.strip_metadata_file(str(real_file))

    assert result["status"] == "FAIL" and "replaced while it was edited" in result["detail"]
    assert _snapshot_of(real_file)[0] == new_snapshot[0] and real_file.stat().st_mtime_ns == 1_700_000_000_987_654_321
    assert cs.load_state(cs.STATE_FILE)[str(real_file.resolve())] == entry


# --- the command's gates and state update, on a real file ---

@needs_tools
def test_a_file_replaced_right_after_the_edit_leaves_the_state_entry_untouched(tmp_path, tiny_source, monkeypatch, real_file):
    entry = _entry(real_file)
    cs.update_state_entry(cs.STATE_FILE, str(real_file.resolve()), entry)
    new = tmp_path / "incoming.mkv"
    new.write_bytes(tiny_source.read_bytes())
    os.utime(new, ns=(1_700_000_000_000_000_000, 1_700_000_000_987_654_321))
    real_run = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        done = real_run(cmd, *args, **kwargs)
        if cmd[0] == "mkvpropedit":
            os.replace(new, real_file)          # an import lands the moment the edit is done
        return done

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    result = cs.strip_metadata_file(str(real_file))

    assert result["status"] == "FAIL" and "replaced while it was edited" in result["detail"]
    assert cs.load_state(cs.STATE_FILE)[str(real_file.resolve())] == entry           # not moved to the old file's new size
    assert real_file.stat().st_mtime_ns == 1_700_000_000_987_654_321 and identify(real_file)["container"]["properties"]["title"]


@needs_tools
def test_a_real_edit_leaves_the_state_entry_valid_because_size_and_mtime_are_the_same(tmp_path, monkeypatch, real_file):
    entry = _entry(real_file)
    cs.update_state_entry(cs.STATE_FILE, str(real_file.resolve()), entry)
    key_before = cs.file_key(real_file)

    result = cs.strip_metadata_file(str(real_file))

    assert result["status"] == "FIXED"
    assert cs.file_key(real_file) == key_before and cs.load_state(cs.STATE_FILE)[str(real_file.resolve())] == entry


@needs_tools
def test_a_second_link_added_while_the_command_measures_the_file_is_a_skip_with_no_edit(tmp_path, monkeypatch, real_file):
    entry = _entry(real_file)
    cs.update_state_entry(cs.STATE_FILE, str(real_file.resolve()), entry)
    other = tmp_path / "payload.mkv"
    real_media, real_run, edits = metaads._media_before, metaads.subprocess.run, []

    def _media_before(*args):
        done = real_media(*args)
        os.link(real_file, other)             # an import hard-links the file after the plan, before the gates
        return done

    monkeypatch.setattr(metaads, "_media_before", _media_before)
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: (edits.append(cmd[0]) if cmd[0] == "mkvpropedit" else None)
                        or real_run(cmd, *a, **k))
    snapshot = real_file.read_bytes()

    result = cs.strip_metadata_file(str(real_file))

    # the gate of the command sees the link (creating it changed the file's ctime) before the tool does;
    # either way: no edit
    assert result["status"] == "SKIP" and result["detail"] == "the file changed, left alone" and edits == []
    assert real_file.read_bytes() == snapshot == other.read_bytes()
    assert cs.load_state(cs.STATE_FILE)[str(real_file.resolve())] == entry


# --- --strip-metadata-recent: the nightly job for new imports ---

DAY = 86400


def _aged(path, days_old, data=b"ORIGINAL"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    when = time.time() - days_old * DAY
    os.utime(path, (when, when))
    return path


def _library(tmp_path):
    """A small library with files in and out of a 3-day window and the kinds of file that are never taken."""
    root = tmp_path / "library"
    files = {
        "in": [_aged(root / "movies" / "New (2024)" / "New (2024).mkv", 0.1),
               _aged(root / "tv" / "Show" / "Season 1" / "Show - S01E01.mkv", 2.9),
               _aged(root / "tv" / "Show" / "Season 1" / "Show - S01E02.MKV", 1)],
        "out": [_aged(root / "movies" / "Old (1999)" / "Old (1999).mkv", 3.1),
                _aged(root / "movies" / "Older" / "Older.mkv", 400),
                _aged(root / "movies" / "New (2024)" / "New (2024).mp4", 0.1),        # not a Matroska file
                _aged(root / "movies" / "New (2024)" / "New (2024).en.srt", 0.1),
                _aged(root / "movies" / "New (2024)" / "Movie.mkv.consol.123.tmp.mkv", 0.1),   # a pipeline's temp output
                _aged(root / "movies" / "New (2024)" / ".hidden.mkv", 0.1),
                _aged(root / ".dupe-recycle" / "Gone.mkv", 0.1),                       # a recoverable leftover
                _aged(root / "movies" / ".normalize-tmp" / "x.pass2.mkv", 0.1)],
    }
    return root, files


def _recent(root, days, **kw):
    """The paths `recent_mkvs` selects."""
    return [s.path for s in cs.recent_mkvs(root, days, **kw)]


def test_recent_mkvs_takes_the_matroska_files_modified_inside_the_window_and_nothing_else(tmp_path):
    root, files = _library(tmp_path)
    found = _recent(root, 3)
    assert found == sorted(files["in"]) and all(isinstance(s.path, Path) for s in cs.recent_mkvs(root, 3))
    assert set(found).isdisjoint(files["out"])
    assert _recent(root, 3, now=time.time() + DAY) == sorted([files["in"][0], files["in"][2]])   # a day on: the 2.9-day-old is out
    assert _recent(root, 1000) == sorted(files["in"] + [files["out"][0], files["out"][1]])
    assert _recent(tmp_path / "nowhere", 3) == []


def test_the_window_is_a_number_of_days_back_from_now(tmp_path):
    f = _aged(tmp_path / "a.mkv", 2.5)
    now = time.time()
    assert _recent(tmp_path, 3, now=now) == [f] and _recent(tmp_path, 2, now=now) == []
    assert _recent(tmp_path, 3, now=now + 1 * DAY) == []


def _recent_main(monkeypatch, root, *flags, results=None):
    """`root` None: the option is given without a directory."""
    calls = []

    def _fake(path, identity, dry_run=False):
        calls.append((Path(path).name, dry_run))
        return {"path": str(path), "status": (results or {}).get(Path(path).name, "SKIP"), "detail": "d"}

    monkeypatch.setattr(cs, "strip_metadata_selected", _fake)
    monkeypatch.setattr(cs, "strip_metadata_file", lambda *a, **k: pytest.fail("the nightly mode resolves nothing"))
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent",
                                      *([] if root is None else [str(root)]), *flags])
    return cs.main(), calls


def test_the_option_runs_every_recent_file_through_the_per_file_path_in_order(tmp_path, monkeypatch):
    root, files = _library(tmp_path)
    status, calls = _recent_main(monkeypatch, root)         # the window defaults to 3 days
    assert status == 0
    assert calls == [(p.name, False) for p in sorted(files["in"])]
    assert f"strip-metadata-recent: 3 .mkv file(s) under {root} modified in the last 3 day(s) (dry_run=False)" \
        in _log(tmp_path)


def test_days_sets_the_window_and_dry_run_is_passed_on(tmp_path, monkeypatch):
    root, files = _library(tmp_path)
    status, calls = _recent_main(monkeypatch, root, "--days", "2", "--dry-run")
    assert status == 0 and calls == [(files["in"][0].name, True), (files["in"][2].name, True)]   # 0.1 and 1 day old
    assert "modified in the last 2 day(s) (dry_run=True)" in _log(tmp_path)
    status, calls = _recent_main(monkeypatch, root, "--days", "1000")
    assert len(calls) == 5


def test_one_failure_makes_the_exit_status_nonzero_and_the_others_still_run(tmp_path, monkeypatch):
    root, files = _library(tmp_path)
    status, calls = _recent_main(monkeypatch, root, results={files["in"][2].name: "FAIL", files["in"][0].name: "FIXED"})
    assert status == 1 and len(calls) == 3
    log = _log(tmp_path)
    assert f"FAIL: {files['in'][2].name} | d" in log and f"FIXED: {files['in'][0].name} | d" in log


def test_an_empty_window_is_a_clean_exit(tmp_path, monkeypatch):
    status, calls = _recent_main(monkeypatch, tmp_path)
    assert (status, calls) == (0, []) and "strip-metadata-recent: 0 .mkv file(s)" in _log(tmp_path)


@pytest.mark.parametrize("flags", [
    ["target.mkv"], ["--scan", "{d}"], ["--sweep-only", "{d}"], ["--strip-ads", "a.mkv"], ["--strip-metadata", "a.mkv"],
    ["--scan", ""], ["--sweep-only", ""], [""],
], ids=["target", "scan", "sweep-only", "strip-ads", "strip-metadata", "empty-scan", "empty-sweep-only", "empty-target"])
def test_the_option_is_not_combined_with_another_mode(tmp_path, monkeypatch, capsys, flags):
    others = [f.format(d=tmp_path) for f in flags]
    calls = []
    for name in ("strip_ads_file", "strip_metadata_file", "strip_metadata_selected", "process_file", "sweep_orphans"):    # none may run
        monkeypatch.setattr(cs, name, lambda *a, _name=name, **k: calls.append(_name))
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent", str(tmp_path), *others])
    with pytest.raises(SystemExit) as exc:
        cs.main()
    assert exc.value.code == 2 and calls == []
    assert "--strip-metadata-recent" in capsys.readouterr().err


@pytest.mark.parametrize("argv,message", [
    (["--days", "3"], "--days only goes with --strip-metadata-recent"),
    (["--strip-metadata-recent", "{d}", "--days", "0"], "--days must be at least 1"),
    (["--strip-metadata-recent", "{d}", "--days", "-2"], "--days must be at least 1"),
    (["--strip-metadata-recent", "{d}/missing"], "is not a directory"),
    (["--strip-metadata-recent", ""], "is not a directory"),
    (["--strip-metadata-recent", "{d}/a.mkv"], "is not a directory"),
])
def test_a_bad_window_or_directory_is_refused_before_anything_runs(tmp_path, monkeypatch, capsys, argv, message):
    (tmp_path / "a.mkv").write_bytes(b"x")
    calls = []
    monkeypatch.setattr(cs, "strip_metadata_file", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(cs, "strip_metadata_selected", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", *[a.format(d=tmp_path) for a in argv]])
    with pytest.raises(SystemExit) as exc:
        cs.main()
    assert exc.value.code == 2 and calls == [] and message in capsys.readouterr().err


@needs_tools
def test_the_nightly_job_end_to_end_cleans_new_files_only_and_leaves_them_in_the_window_cleaned(
        tmp_path, tiny_source, monkeypatch):
    root = tmp_path / "library"
    new = _aged(root / "New (2024)" / "New (2024).mkv", 0.5, tiny_source.read_bytes())
    old = _aged(root / "Old (1999)" / "Old (1999).mkv", 30, tiny_source.read_bytes())
    old_before, new_mtime = old.read_bytes(), new.stat().st_mtime_ns
    entry = _entry(new)
    cs.update_state_entry(cs.STATE_FILE, str(new.resolve()), entry)

    # a dry run lists the new file's changes and writes nothing
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--dry-run", "--strip-metadata-recent", str(root)])
    assert cs.main() == 0
    assert new.read_bytes() == tiny_source.read_bytes() and "meta-strip (dry-run): remove container title" in _log(tmp_path)
    assert "SKIP: New (2024).mkv | dry-run: would remove 4 item(s)" in _log(tmp_path)
    assert "Old (1999)" not in _log(tmp_path)

    # the real run: the new file is cleaned and keeps its mtime, the old one is not looked at
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent", str(root), "--days", "3"])
    assert cs.main() == 0
    assert identify(new)["container"]["properties"].get("title") is None
    assert new.stat().st_mtime_ns == new_mtime and old.read_bytes() == old_before
    assert identify(old)["container"]["properties"]["title"]
    assert "FIXED: New (2024).mkv | removed 4 item(s); voided 5 tag(s)" in _log(tmp_path)
    assert cs.load_state(cs.STATE_FILE)[str(new.resolve())]["size"] == new.stat().st_size

    # tomorrow night: still inside the window (the edit kept its mtime), already clean, nothing to do
    assert _recent(root, 3) == [new]
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent", str(root)])
    assert cs.main() == 0 and "SKIP: New (2024).mkv | nothing to remove; 4 warning(s)" in _log(tmp_path)


@needs_tools
def test_an_old_file_that_is_edited_by_hand_stays_out_of_the_window(tmp_path, tiny_source):
    """The edit puts the modification time back: cleaning an old file does not make it new."""
    old = _aged(tmp_path / "Old (1999).mkv", 30, tiny_source.read_bytes())
    assert _recent(tmp_path, 3) == []
    assert cs.strip_metadata_file(str(old))["status"] == "FIXED"
    assert _recent(tmp_path, 3) == []


# --- the identity recorded at selection and checked at processing ---

def _lstat_identity(path):
    st = os.lstat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def test_a_selected_file_carries_its_lstat_identity_and_no_link_is_followed(tmp_path):
    root = tmp_path / "library"
    own = _aged(root / "Own.mkv", 0.1, b"PAYLOAD")
    (root / "Link.mkv").symlink_to(own)
    [selected] = cs.recent_mkvs(root, 3)
    assert selected.path == own and selected.identity == _lstat_identity(own)
    st = os.lstat(own)
    assert selected.identity == (st.st_dev, st.st_ino, 7, st.st_mtime_ns, st.st_ctime_ns)


def _selected_run(tmp_path, monkeypatch, fake, *, between=None, locked_between=None, dry_run=False):
    """Select a file the nightly way, run `between(path)` (what happens to it after the selection), then process it.
    `locked_between` runs after the first check and before the lock is held: the window the second check is for."""
    media = _aged(tmp_path / "library" / "Movie (2024).mkv", 0.1, b"ORIGINAL")
    [selected] = cs.recent_mkvs(tmp_path / "library", 3)
    monkeypatch.setattr(metaads, "strip_metadata_ads", fake)
    if between:
        between(media)
    if locked_between:
        real_lock = cs.acquire_file_lock

        def lock(path):
            locked_between(path)
            return real_lock(path)

        monkeypatch.setattr(cs, "acquire_file_lock", lock)
    return cs.strip_metadata_selected(selected.path, selected.identity, dry_run=dry_run), media


def test_a_file_that_is_still_what_was_selected_is_processed(tmp_path, monkeypatch):
    fake = _Strip(_fixed)
    result, media = _selected_run(tmp_path, monkeypatch, fake)
    assert result["status"] == "FIXED" and [c[0] for c in fake.calls] == [media]


def _replace_by_another_file(path):
    other = path.parent / "incoming.mkv"
    other.write_bytes(b"ANOTHER RELEASE")
    os.replace(other, path)


def _rewrite_in_place(path):
    st = path.stat()
    path.write_bytes(b"REWRITTEN IN PLACE")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))            # same inode, same time: the size is what differs


def _same_size_same_time_other_bytes(path):
    """A rewrite in place that keeps everything but the bytes: the same inode, the same size and the modification
    time put back. Only the change time, which no user-space call can set, shows it."""
    st = path.stat()
    time.sleep(0.05)                                      # the change time ticks in milliseconds
    with path.open("r+b") as fh:
        fh.write(b"X" * st.st_size)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (st.st_ino, st.st_size, st.st_mtime_ns)
    assert after.st_ctime_ns != st.st_ctime_ns


def _touch_in_place(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))        # same inode and size, a later time


def _same_size_other_inode(path):
    other = path.parent / "incoming.mkv"
    other.write_bytes(b"EXCHANGE")                                  # as long as the original, another inode
    st = path.stat()
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))            # and the same time
    os.replace(other, path)


def _symlink_in_its_place(path):
    elsewhere = path.parent.parent / "elsewhere.mkv"
    elsewhere.write_bytes(b"A FILE ELSEWHERE")
    path.unlink()
    path.symlink_to(elsewhere)


CHANGES_AFTER_SELECTION = {
    "replaced by another file": _replace_by_another_file, "rewritten in place": _rewrite_in_place,
    "touched": _touch_in_place, "same size and time, other inode": _same_size_other_inode,
    "same size, mtime restored": _same_size_same_time_other_bytes,
    "turned into a symlink": _symlink_in_its_place,
}


@pytest.mark.parametrize("name", sorted(CHANGES_AFTER_SELECTION))
def test_a_file_changed_between_selection_and_processing_is_skipped_and_never_edited(tmp_path, monkeypatch, name):
    fake = _Strip(_fixed)
    result, media = _selected_run(tmp_path, monkeypatch, fake, between=CHANGES_AFTER_SELECTION[name])
    assert (result["status"], result["detail"]) == ("SKIP", "changed since it was selected")
    assert fake.calls == []                                                    # the editor was never asked
    assert not list(media.parent.glob(".consolidate-*.lock"))                  # not even a lock was made for it


@pytest.mark.parametrize("name", sorted(CHANGES_AFTER_SELECTION))
def test_a_file_changed_after_the_first_check_is_caught_under_the_lock(tmp_path, monkeypatch, name):
    fake = _Strip(_fixed)
    result, media = _selected_run(tmp_path, monkeypatch, fake, locked_between=CHANGES_AFTER_SELECTION[name])
    assert (result["status"], result["detail"]) == ("SKIP", "changed since it was selected")
    assert fake.calls == []


def _processed_with_a_change_during_the_playback_check(tmp_path, monkeypatch, change, *, explicit=False):
    """The file is selected, then it changes DURING the first request to Jellyfin (`_playback_busy`), which is when
    the old baseline of the final gate was taken. The editor, a fake that asks the gate as the real one does,
    must be refused by it."""
    media = _aged(tmp_path / "library" / "Movie (2024).mkv", 0.1, b"ORIGINAL")
    [selected] = cs.recent_mkvs(tmp_path / "library", 3)
    calls = []

    def busy():
        calls.append("playback")
        if len(calls) == 1:
            change(media)                                 # the import lands while Jellyfin is being asked
        return False

    fake = _Strip(_fixed, hook=True)
    monkeypatch.setattr(cs, "_playback_busy", busy)
    monkeypatch.setattr(metaads, "strip_metadata_ads", fake)
    result = (cs.strip_metadata_file(str(media)) if explicit else cs.strip_metadata_selected(selected.path, selected.identity))
    return result, media, fake


@pytest.mark.parametrize("name", sorted(CHANGES_AFTER_SELECTION))
def test_an_import_during_the_playback_check_is_refused_by_the_final_gate_against_the_identity_at_discovery(
        tmp_path, monkeypatch, name):
    result, media, fake = _processed_with_a_change_during_the_playback_check(tmp_path, monkeypatch, CHANGES_AFTER_SELECTION[name])
    assert result["status"] == "SKIP" and result["detail"] == "the file changed, left alone", result
    assert "changed while it was read; left alone" in _log(tmp_path)
    assert all(c[1] is False for c in fake.calls) and len(fake.calls) == 1        # the editor was asked, and its gate said no


def test_a_file_named_on_the_command_line_has_its_baseline_taken_before_the_first_playback_request_too(tmp_path, monkeypatch):
    result, media, fake = _processed_with_a_change_during_the_playback_check(
        tmp_path, monkeypatch, _replace_by_another_file, explicit=True)
    assert result["status"] == "SKIP" and result["detail"] == "the file changed, left alone", result
    assert media.read_bytes() == b"ANOTHER RELEASE"


def test_a_file_that_does_not_change_passes_the_gate_it_was_selected_with(tmp_path, monkeypatch):
    result, media, fake = _processed_with_a_change_during_the_playback_check(tmp_path, monkeypatch, lambda path: None)
    assert result["status"] == "FIXED" and len(fake.calls) == 1


@needs_tools
def test_a_real_file_replaced_during_the_playback_check_is_never_edited(tmp_path, monkeypatch, tiny_source):
    """With the real editor: the import's bytes are what is on disk afterwards, title and all."""
    media = _aged(tmp_path / "library" / "Movie (2024).mkv", 0.1, tiny_source.read_bytes())
    [selected] = cs.recent_mkvs(tmp_path / "library", 3)
    incoming = tmp_path / "incoming.mkv"
    incoming.write_bytes(tiny_source.read_bytes())
    calls = []

    def busy():
        calls.append(1)
        if len(calls) == 1:
            os.replace(incoming, media)
        return False

    monkeypatch.setattr(cs, "_playback_busy", busy)
    result = cs.strip_metadata_selected(selected.path, selected.identity)
    assert result["status"] == "SKIP" and result["detail"] == "the file changed, left alone"
    assert media.read_bytes() == tiny_source.read_bytes()


def test_a_symlink_installed_after_selection_is_not_followed_and_its_target_is_left_alone(tmp_path, monkeypatch):
    fake = _Strip(_fixed)
    result, media = _selected_run(tmp_path, monkeypatch, fake, between=_symlink_in_its_place)
    assert result["detail"] == "changed since it was selected" and media.is_symlink()
    assert (media.parent.parent / "elsewhere.mkv").read_bytes() == b"A FILE ELSEWHERE"
    log = tmp_path / "consolidate.log"
    assert "working on the file it points to" not in (log.read_text() if log.exists() else "")   # it resolves nothing


def _dry_processed_with_a_change_during_the_playback_check(tmp_path, monkeypatch, change, *, explicit=False):
    """A DRY run of a file that changes DURING the first request to Jellyfin. The fake editor answers as the real one
    does in a dry run: it plans, asks no gate, and reports `dry-run: would remove ...`."""
    media = _aged(tmp_path / "library" / "Movie (2024).mkv", 0.1, b"ORIGINAL")
    [selected] = cs.recent_mkvs(tmp_path / "library", 3)
    calls = []

    def busy():
        calls.append("playback")
        if len(calls) == 1:
            change(media)
        return False

    fake = _Strip(lambda p, dry: MetadataResult(str(p), "SKIP", "dry-run: would remove 2 item(s)", list(CHANGES), True,
                                                ["attachment 'x.png' (image/png) left as it is (attachments are not deleted)"]))
    monkeypatch.setattr(cs, "_playback_busy", busy)
    monkeypatch.setattr(metaads, "strip_metadata_ads", fake)
    if explicit:
        result = cs.strip_metadata_file(str(media), dry_run=True)
    else:
        result = cs.strip_metadata_selected(selected.path, selected.identity, dry_run=True)
    return result, media, fake


@pytest.mark.parametrize("explicit", [False, True], ids=["nightly", "named on the command line"])
@pytest.mark.parametrize("name", sorted(CHANGES_AFTER_SELECTION))
def test_a_dry_run_whose_file_changes_during_the_playback_check_reports_no_plan(tmp_path, monkeypatch, name, explicit):
    result, media, fake = _dry_processed_with_a_change_during_the_playback_check(
        tmp_path, monkeypatch, CHANGES_AFTER_SELECTION[name], explicit=explicit)
    assert (result["status"], result["detail"]) == ("SKIP", "changed since it was selected"), result
    log = _log(tmp_path)
    assert "would remove" not in log and "meta-strip (dry-run)" not in log and "WARN" not in log    # no plan, no warnings
    assert f"meta-strip: {media.name} changed while it was read; left alone" in log


def test_a_dry_run_of_a_file_that_does_not_change_still_reports_its_plan(tmp_path, monkeypatch):
    result, media, fake = _dry_processed_with_a_change_during_the_playback_check(tmp_path, monkeypatch, lambda path: None)
    assert result["status"] == "SKIP" and result["detail"] == "dry-run: would remove 2 item(s)", result
    assert f"meta-strip (dry-run): remove container title 'PSArips.com': {media}" in _log(tmp_path)
    assert "WARN attachment 'x.png'" in _log(tmp_path)


@needs_tools
def test_a_real_file_replaced_during_the_playback_check_of_a_dry_run_gives_no_plan(tmp_path, monkeypatch, tiny_source):
    media = _aged(tmp_path / "library" / "Movie (2024).mkv", 0.1, tiny_source.read_bytes())
    [selected] = cs.recent_mkvs(tmp_path / "library", 3)
    incoming = tmp_path / "incoming.mkv"
    incoming.write_bytes(tiny_source.read_bytes())
    calls = []

    def busy():
        calls.append(1)
        if len(calls) == 1:
            os.replace(incoming, media)
        return False

    monkeypatch.setattr(cs, "_playback_busy", busy)
    result = cs.strip_metadata_selected(selected.path, selected.identity, dry_run=True)
    assert (result["status"], result["detail"]) == ("SKIP", "changed since it was selected"), result
    assert "meta-strip (dry-run)" not in _log(tmp_path) and media.read_bytes() == tiny_source.read_bytes()


@needs_tools
def test_a_sigterm_while_the_editor_child_runs_does_not_end_the_run_and_the_lock_is_held_until_it_has_exited(
        tmp_path, monkeypatch, real_file):
    """The per-file lock is this process's flock: a process that ends while mkvpropedit is writing frees it, and another
    runner could take the file. A slow stand-in editor says when it is running; only then is the signal sent (to the
    process and to the editor) and a competing runner tries for the lock."""
    (tmp_path / "standin").mkdir()
    editor = _tinymkv.SlowEditor(tmp_path / "standin")
    monkeypatch.setenv("PATH", editor.path)
    events = []

    def competing_runner():
        with cs.acquire_file_lock(real_file) as got:
            return got

    previous = signal.signal(signal.SIGTERM, lambda signum, frame: events.append(
        ("SIGTERM handled", editor.exit_status(), real_file.stat().st_mtime_ns == 1_600_000_000_123_456_789)))
    helper = _tinymkv.signal_the_run_while_the_editor_runs(editor, events, competing_runner)
    try:
        result = cs.strip_metadata_file(str(real_file))
    finally:
        signal.signal(signal.SIGTERM, previous)
        helper.join(30)
    assert events[:4] == ["editor running", "signals sent", ("editor has exited", False), ("competing runner got the file", False)], events
    assert events[4][0] == "SIGTERM handled" and len(events) == 5, events
    assert events[4][1] in (0, 1) and events[4][2] is True       # the editor finished its write; the times were back
    assert result["status"] == "FIXED", result
    assert identify(real_file)["container"]["properties"].get("title") is None
    with cs.acquire_file_lock(real_file) as got:                  # and the lock is free again afterwards
        assert got


@needs_tools
def test_main_holds_a_sigterm_until_the_result_line_is_logged(tmp_path, monkeypatch, real_file):
    """A signal sent while the editor child runs is acted on only after the read-back and after the result line of the
    file is in the log (a Python handler stands in for "acting on it" here; the next test uses the real default)."""
    (tmp_path / "standin").mkdir()
    editor = _tinymkv.SlowEditor(tmp_path / "standin")
    monkeypatch.setenv("PATH", editor.path)
    events = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: events.append(
        ("SIGTERM handled", "FIXED: Movie (2023).mkv | removed 4 item(s)" in _log(tmp_path))))
    helper = _tinymkv.signal_the_run_while_the_editor_runs(editor, events)
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata", str(real_file)])
    try:
        assert cs.main() == 0
    finally:
        signal.signal(signal.SIGTERM, previous)
        helper.join(30)
    assert events[:3] == ["editor running", "signals sent", ("editor has exited", False)], events
    assert events[3] == ("SIGTERM handled", True) and len(events) == 4, events          # the result line was on record first
    assert identify(real_file)["container"]["properties"].get("title") is None


DRIVER = """
import signal, sys
from pathlib import Path
from unittest.mock import patch

root, tmp, target = sys.argv[1:4]
sys.path.insert(0, root)
from tests._scripts import load_script

with patch("media_stack.paths.ensure_var_dirs"):
    cs = load_script("consolidate-subs.py", "consolidate_subs_sigterm_driver")
cs.STATE_FILE = Path(tmp) / "state.json"
cs.NEEDS_ENGLISH_STATE_FILE = Path(tmp) / "needs-english.json"
cs.LOG_FILE = Path(tmp) / "consolidate.log"
cs.probe = lambda p: {"streams": []}
cs._playback_busy = lambda: False

from media_stack import metaads                       # the same module the script uses


def mark_when_it_returns(name):
    # the comparison of the read-back `name` writes `TOOL <name> returned` into the log when it RETURNS (not when it is
    # called), the way the stand-in tools write their own lines, so the log shows, in order, what was compared
    real = getattr(metaads, name)

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        with (Path(tmp) / "consolidate.log").open("a") as fh:
            fh.write(f"TOOL {name} returned\\n")
        return result

    setattr(metaads, name, wrapped)


for comparison in ("_verify", "_verify_media", "_verify_header"):    # tags and chapters, media and attachments, raw header
    mark_when_it_returns(comparison)
print("SIGTERM is the default:", signal.getsignal(signal.SIGTERM) == signal.SIG_DFL, flush=True)   # no Python handler
sys.argv = ["consolidate-subs.py", "--strip-metadata", target]
sys.exit(cs.main())
"""


@needs_tools
def test_a_real_sigterm_during_the_edit_does_not_end_the_cli_before_the_file_is_verified_and_its_result_is_logged(
        tmp_path, real_file):
    """The real default disposition of SIGTERM (the process is killed, no handler runs), a real CLI process on a tiny file
    and a slow editor stand-in: the signal arrives while the editor child is running. The process may die of it, but not
    before the file was read back and its result line is in the log."""
    (tmp_path / "standin").mkdir()
    # the stand-ins write `TOOL ...` lines into the very log the program writes its own lines into, so that the log shows,
    # in order, the reads before the edit, the editor, the reads AFTER it and the result line
    editor = _tinymkv.SlowEditor(tmp_path / "standin", pause=1.5, trace=tmp_path / "consolidate.log")
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    before = {"size": real_file.stat().st_size, "mtime": real_file.stat().st_mtime_ns,
              "tags": metaads._extract(real_file, "tags"), "chapters": metaads._extract(real_file, "chapters")}
    proc = subprocess.Popen([sys.executable, str(driver), str(PROJECT_ROOT), str(tmp_path), str(real_file)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=tmp_path,
                            env={**os.environ, "PATH": editor.path})
    try:
        pid = editor.wait_ready()
        proc.send_signal(signal.SIGTERM)                  # to the CLI, while the editor child is running ...
        os.kill(pid, signal.SIGTERM)                      # ... and to the editor, as a signal to the whole group would
        output, _ = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert "SIGTERM is the default: True" in output, output
    assert proc.returncode == -signal.SIGTERM, (proc.returncode, output)          # it did die of the signal, by the default
    log = (tmp_path / "consolidate.log").read_text()
    assert "FIXED: Movie (2023).mkv | removed 4 item(s); voided 5 tag(s)" in log, log   # ... after the result line was logged
    assert log.index("meta-strip: remove container title") < log.index("FIXED: Movie (2023).mkv")
    assert editor.exit_status() in (0, 1)                                         # the editor was not killed
    # THE ORDER: the reads before the edit, the editor, then the whole read-back, and only then the result line
    lines = log.splitlines()
    started, exited = lines.index("TOOL editor started"), next(i for i, l in enumerate(lines) if l.startswith("TOOL editor exited"))
    fixed = next(i for i, l in enumerate(lines) if "FIXED: Movie (2023).mkv" in l)
    before_the_edit, read_back = lines[:started], lines[exited + 1:fixed]
    assert started < exited < fixed
    for read in ("TOOL mkvmerge -J", "TOOL mkvextract tags", "TOOL mkvextract chapters", "TOOL mkvextract attachments"):
        assert read in before_the_edit, (read, lines)                             # what the plan was made from
        assert read in read_back, (read, lines)                                   # the read-back of the edited file: after the
                                                                                  # editor exited and before FIXED was logged
    # ... and the COMPARISONS were made, each marked when it returned: the tags and chapters, the media and the attachments,
    # the raw header. A run that reads the file back and skips one of them has no marker and fails here.
    comparisons = ["TOOL _verify returned", "TOOL _verify_media returned", "TOOL _verify_header returned"]
    assert [line for line in read_back if line in comparisons] == comparisons, lines
    assert not [line for line in before_the_edit if line in comparisons]
    assert read_back.index("TOOL _verify returned") > read_back.index("TOOL mkvextract chapters")   # compared once it was read
    # and the file was edited AND is as it should be: verified by the run, and again here
    ident = identify(real_file)
    assert ident["container"]["properties"].get("title") is None
    assert {t["id"]: t["properties"].get("track_name") for t in ident["tracks"]} == {0: None, 1: None, 2: "English (SDH)", 3: None}
    assert real_file.stat().st_size == before["size"] and real_file.stat().st_mtime_ns == before["mtime"]
    assert metaads._extract(real_file, "chapters") == before["chapters"]
    assert metaads._extract(real_file, "tags") != before["tags"]                    # the second step ran under the same hold ...
    assert metaads.void_ad_tags(real_file, dry_run=True).detail.startswith("clean")       # ... and finished
    assert metaads.strip_metadata_ads(real_file, dry_run=True).detail.startswith("nothing to remove")   # nothing left to do


def test_the_dry_run_checks_the_identity_too(tmp_path, monkeypatch):
    fake = _Strip(_fixed)
    result, _ = _selected_run(tmp_path, monkeypatch, fake, between=_replace_by_another_file, dry_run=True)
    assert result["detail"] == "changed since it was selected" and fake.calls == []


def test_the_nightly_run_skips_the_file_that_changed_and_goes_on_with_the_others(tmp_path, monkeypatch):
    root = tmp_path / "library"
    first = _aged(root / "A.mkv", 0.1, b"A")
    second = _aged(root / "B.mkv", 0.1, b"B")
    fake = _Strip(_fixed)
    monkeypatch.setattr(metaads, "strip_metadata_ads", fake)
    real = cs.recent_mkvs

    def select_then_change(*args, **kwargs):
        selected = real(*args, **kwargs)
        _symlink_in_its_place(first)                  # between the discovery and the processing, an import lands
        return selected

    monkeypatch.setattr(cs, "recent_mkvs", select_then_change)
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent", str(root)])
    assert cs.main() == 0
    assert [c[0] for c in fake.calls] == [second]
    log = _log(tmp_path)
    assert "SKIP: A.mkv | changed since it was selected" in log and "FIXED: B.mkv" in log


# --- symlinks ---

def test_recent_mkvs_skips_symlinked_files_and_symlinked_directories(tmp_path):
    outside = tmp_path / "outside"
    elsewhere = _aged(outside / "Elsewhere.mkv", 0.1)
    linked_dir = outside / "somedir"
    _aged(linked_dir / "InLinkedDir.mkv", 0.1)
    root = tmp_path / "library"
    own = _aged(root / "movies" / "Own.mkv", 0.1)
    (root / "movies" / "Link.mkv").symlink_to(elsewhere)                       # a symlinked file
    (root / "movies" / "Alias.mkv").symlink_to(own)                           # a symlink to a file of the tree itself
    (root / "linked-dir").symlink_to(linked_dir, target_is_directory=True)    # a symlinked directory
    (root / "movies" / "broken.mkv").symlink_to(tmp_path / "nowhere.mkv")      # and a dangling one

    assert _recent(root, 3) == [own]                   # only the real file, once, under its own name

    link_root = tmp_path / "linked-root"               # the root the operator names may itself be a link
    link_root.symlink_to(root, target_is_directory=True)
    assert _recent(link_root, 3) == [link_root / "movies" / "Own.mkv"]


def test_the_nightly_run_never_passes_a_symlink_to_the_per_file_path(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    elsewhere = _aged(outside / "Elsewhere.mkv", 0.1)
    root = tmp_path / "library"
    own = _aged(root / "Own.mkv", 0.1)
    (root / "Link.mkv").symlink_to(elsewhere)
    status, calls = _recent_main(monkeypatch, root)
    assert status == 0 and calls == [(own.name, False)]


@needs_tools
def test_the_editor_refuses_a_symlink_and_the_real_file_is_untouched(tmp_path, tiny_source):
    real = _aged(tmp_path / "real" / "Movie.mkv", 1, tiny_source.read_bytes())
    link = tmp_path / "Link.mkv"
    link.symlink_to(real)
    snapshot = (real.read_bytes(), real.stat().st_mtime_ns, real.stat().st_ctime_ns)
    for dry_run in (True, False):
        result = metaads.strip_metadata_ads(link, dry_run=dry_run)
        assert (result.status, result.detail) == ("SKIP", "a symlink: left alone (name the file it points to)")
    assert (real.read_bytes(), real.stat().st_mtime_ns, real.stat().st_ctime_ns) == snapshot and link.is_symlink()


@needs_tools
def test_a_symlink_given_to_the_command_is_locked_and_edited_as_the_real_file(tmp_path, tiny_source):
    """The pipeline locks `.consolidate-<name>.lock` beside the REAL file: a lock beside the link would not
    keep it out. So the link stands for its target, under the target's lock, and the link stays a link."""
    real = _aged(tmp_path / "real" / "Movie (2023).mkv", 1, tiny_source.read_bytes())
    link = tmp_path / "Link.mkv"
    link.symlink_to(real)
    other = tmp_path / "linked-dir"                                             # a directory spelling of the same file
    other.symlink_to(real.parent, target_is_directory=True)

    with cs.acquire_file_lock(real) as held:                                    # something else holds the real lock
        assert held
        by_link = cs.strip_metadata_file(str(link))
        by_dir = cs.strip_metadata_file(str(other / real.name))
    assert (by_link["status"], by_link["detail"]) == ("SKIP", "locked by other runner")
    assert (by_dir["status"], by_dir["detail"]) == ("SKIP", "locked by other runner")
    assert identify(real)["container"]["properties"]["title"]           # nothing was edited

    result = cs.strip_metadata_file(str(link))

    assert result["status"] == "FIXED" and result["path"] == str(link)         # reported under the name it was given
    assert link.is_symlink() and identify(real)["container"]["properties"].get("title") is None
    assert not (tmp_path / ".consolidate-Link.mkv.lock").exists()               # no lock beside the link
    assert (real.parent / ".consolidate-Movie (2023).mkv.lock").exists()
    assert "is a symlink; working on the file it points to" in _log(tmp_path)


# --- the default directory is the configured media root ---

def test_the_directory_defaults_to_the_configured_media_root(tmp_path, monkeypatch):
    root, files = _library(tmp_path)
    monkeypatch.setattr(cs, "MEDIA_ROOT", root)
    status, calls = _recent_main(monkeypatch, None)
    assert status == 0 and calls == [(p.name, False) for p in sorted(files["in"])]
    assert f"strip-metadata-recent: 3 .mkv file(s) under {root} modified in the last 3 day(s)" in _log(tmp_path)
    status, calls = _recent_main(monkeypatch, None, "--days", "2", "--dry-run")
    assert status == 0 and [dry for _, dry in calls] == [True, True]            # --days and --dry-run after it


def test_the_option_may_come_after_the_other_flags_and_a_given_directory_wins(tmp_path, monkeypatch):
    root, files = _library(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    only = _aged(elsewhere / "Only.mkv", 0.1)
    monkeypatch.setattr(cs, "MEDIA_ROOT", root)
    calls = []
    monkeypatch.setattr(cs, "strip_metadata_selected", lambda p, ident, dry_run=False: calls.append(Path(p).name) or
                        {"path": str(p), "status": "SKIP", "detail": "d"})
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--days", "2", "--dry-run", "--strip-metadata-recent"])
    assert cs.main() == 0 and len(calls) == 2                                    # the default, flags before it
    calls.clear()
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent", str(elsewhere)])
    assert cs.main() == 0 and calls == [only.name]


def test_a_default_root_that_is_not_a_directory_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cs, "MEDIA_ROOT", tmp_path / "gone")
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-metadata-recent"])
    with pytest.raises(SystemExit) as exc:
        cs.main()
    assert exc.value.code == 2 and "is not a directory" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--strip-metadata-recent", "--scan", "{d}"], ["--strip-metadata-recent", "--strip-ads", "a.mkv"]])
def test_the_bare_option_is_still_not_combined_with_another_mode(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setattr(cs, "MEDIA_ROOT", tmp_path)
    monkeypatch.setattr(cs, "strip_metadata_file", lambda *a, **k: pytest.fail("ran"))
    monkeypatch.setattr(cs, "strip_metadata_selected", lambda *a, **k: pytest.fail("ran"))
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", *[a.format(d=tmp_path) for a in argv]])
    with pytest.raises(SystemExit) as exc:
        cs.main()
    assert exc.value.code == 2 and "--strip-metadata-recent" in capsys.readouterr().err


def test_the_media_root_is_the_one_every_script_reads_from_the_environment():
    from media_stack import paths
    assert cs.MEDIA_ROOT is paths.MEDIA_ROOT


def test_the_cron_entry_runs_nightly_after_the_sweep_with_no_path_of_its_own():
    lines = [ln for ln in (PROJECT_ROOT / "ops/cron.d/media-stack.crontab").read_text().splitlines()
             if ln.strip() and not ln.startswith("#") and "=" not in ln.split()[0]]
    [sweep] = [ln for ln in lines if "consolidate-subs.py --scan" in ln]
    [ours] = [ln for ln in lines if "--strip-metadata-recent" in ln]
    fields = ours.split()
    assert fields[:5] == ["0", "7", "*", "*", "*"] and int(fields[1]) > int(sweep.split()[1])        # after the 05:00 sweep
    command = ours.split(None, 5)[5]
    assert command == ("nice -n19 ionice -c3 python3 $HOME/media-stack/consolidate-subs.py --strip-metadata-recent "
                       "--days 3 > /dev/null 2>> $HOME/media-stack/var/log/consolidate-subs.log")
    assert "data/media" not in ours and "MEDIA_ROOT" not in command         # the default is the configured root


def test_consolidate_subs_cron_entries_drop_stdout_because_log_writes_the_file_itself():
    # log() prints AND appends to var/log/consolidate-subs.log, so `>> log 2>&1` wrote each line twice.
    lines = [ln for ln in (PROJECT_ROOT / "ops/cron.d/media-stack.crontab").read_text().splitlines()
             if ln.strip() and not ln.startswith("#") and "consolidate-subs.py" in ln]
    assert len(lines) == 2
    for ln in lines:
        assert ln.endswith(" > /dev/null 2>> $HOME/media-stack/var/log/consolidate-subs.log"), ln


def test_a_log_line_that_cannot_reach_its_file_goes_to_stderr(tmp_path, monkeypatch, capsys):
    # The cron entries send stdout to /dev/null, so a line log() cannot append must not vanish.
    monkeypatch.setattr(cs, "LOG_FILE", tmp_path)                 # a directory: opening it for append fails
    cs.log("meta-strip: hello")
    out, err = capsys.readouterr()
    assert out.rstrip().endswith("meta-strip: hello") and err.rstrip().endswith("meta-strip: hello")


def test_a_log_line_that_reaches_neither_its_file_nor_stderr_does_not_stop_the_run(tmp_path, monkeypatch):
    class Broken:
        def write(self, _):
            raise OSError(28, "No space left on device")

        def flush(self):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(cs, "LOG_FILE", tmp_path)
    monkeypatch.setattr(sys, "stderr", Broken())
    cs.log("meta-strip: hello")                                   # does not raise
