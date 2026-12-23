"""Tests for normalize-audio.py: `_replace_and_tag` (atomic swap + idempotency tag) and `_check_stream_regression`.

On tag-write failure the original is restored and False returned (caller reports TAG_FAIL),
so no replaced-but-untagged file is left for the driver to re-normalize every sweep.
"""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tests._scripts import load_script

na = load_script("normalize-audio.py", "normalize_audio")

_REAL_PLAYBACK_BUSY = na._playback_busy


@pytest.fixture(autouse=True)
def _playback_idle(monkeypatch):
    """Every swap asks Jellyfin first and fails closed (no key or any error counts as playing), so the
    tests run with an idle gate. The gate tests below call `_REAL_PLAYBACK_BUSY` or re-patch it."""
    monkeypatch.setattr(na, "_playback_busy", lambda: False)
    monkeypatch.setattr(na, "_jellyfin", None)


def _setup(tmp_path, suffix):
    src = tmp_path / f"Movie (2024){suffix}"
    src.write_bytes(b"ORIGINAL")
    remux_out = tmp_path / ".Movie.123.remux.mkv"
    remux_out.write_bytes(b"NORMALIZED")
    final_path = src.with_suffix(".mkv")
    backup_path = src.with_suffix(src.suffix + ".pre-norm.bak")
    return src, remux_out, final_path, backup_path


@pytest.mark.parametrize("suffix", [".mkv", ".mp4"])
def test_replace_and_tag_success(tmp_path, suffix):
    src, remux_out, final_path, backup_path = _setup(tmp_path, suffix)
    with patch.object(na, "set_normalized_tag", return_value=True):
        ok = na._replace_and_tag(src, remux_out, final_path, backup_path)
    assert ok is True
    assert final_path.read_bytes() == b"NORMALIZED"   # new file in place
    assert src.exists() == (final_path == src)        # an .mp4 source is replaced by the .mkv
    assert not backup_path.exists()                   # backup dropped after tag
    assert not remux_out.exists()                     # consumed by the swap


@pytest.mark.parametrize("suffix, tag_effect", [
    (".mkv", dict(return_value=False)),
    (".mp4", dict(side_effect=OSError("xml write failed"))),
], ids=["mkv-tag-false", "mp4-tag-raises"])
def test_replace_and_tag_tagfail_rolls_back(tmp_path, suffix, tag_effect):
    src, remux_out, final_path, backup_path = _setup(tmp_path, suffix)
    with patch.object(na, "set_normalized_tag", **tag_effect):
        ok = na._replace_and_tag(src, remux_out, final_path, backup_path)
    assert ok is False                                # caller -> TAG_FAIL, driver retries
    assert src.read_bytes() == b"ORIGINAL"            # original restored, not left untagged
    assert final_path.exists() == (final_path == src)  # an .mp4 source's orphan .mkv is removed
    assert not backup_path.exists()                   # backup consumed by restore


def test_replace_and_tag_raises_when_dest_locked_mp4(tmp_path):
    from media_stack.locking import acquire_file_lock
    src, remux_out, final_path, backup_path = _setup(tmp_path, ".mp4")
    with acquire_file_lock(final_path) as held:
        assert held
        with patch.object(na, "set_normalized_tag", return_value=True):
            with pytest.raises(RuntimeError):
                na._replace_and_tag(src, remux_out, final_path, backup_path)
    assert src.read_bytes() == b"ORIGINAL"          # nothing swapped


def test_replace_and_tag_raises_on_collision_under_lock_mp4(tmp_path):
    # A sibling .mkv that appeared after the pre-lock check: refuse, don't overwrite its output.
    src, remux_out, final_path, backup_path = _setup(tmp_path, ".mp4")
    final_path.write_bytes(b"SIBLING")              # collision present
    with patch.object(na, "set_normalized_tag", return_value=True):
        with pytest.raises(RuntimeError):
            na._replace_and_tag(src, remux_out, final_path, backup_path)
    assert src.read_bytes() == b"ORIGINAL"          # untouched
    assert final_path.read_bytes() == b"SIBLING"    # sibling not overwritten


# --- _check_stream_regression: pass 2's cover-art strip must not trip the video-count guard ---

def _vid(codec, attached_pic=False):
    return {"codec_type": "video", "codec_name": codec,
            "disposition": {"attached_pic": 1} if attached_pic else {}}


def _aud():
    return {"codec_type": "audio", "codec_name": "aac", "disposition": {}}


def _sub():
    return {"codec_type": "subtitle", "codec_name": "subrip", "disposition": {}}


@pytest.mark.parametrize("before, after", [
    ([_vid("hevc"), _vid("mjpeg"), _aud()], [_vid("hevc"), _aud()]),
    ([_vid("hevc"), _vid("mjpeg", attached_pic=True), _aud()], [_vid("hevc"), _aud()]),
    ([_vid("hevc"), _aud(), _sub()], [_vid("hevc"), _aud(), _sub()]),
], ids=["malformed-cover-art-removed", "attached-pic-removed", "unchanged"])
def test_guard_allows(before, after):
    na._check_stream_regression({"streams": before}, {"streams": after})   # must not raise


@pytest.mark.parametrize("before, after, match", [
    ([_vid("hevc"), _vid("h264"), _aud()], [_vid("hevc"), _aud()], "real video count regressed"),
    ([_vid("hevc"), _aud(), _sub(), _sub()], [_vid("hevc"), _aud(), _sub()], "sub count regressed"),
    ([_vid("hevc"), _aud(), _aud()], [_vid("hevc"), _aud()], "audio count regressed"),
], ids=["real-video-loss", "subtitle-loss", "audio-loss"])
def test_guard_rejects(before, after, match):
    with pytest.raises(RuntimeError, match=match):
        na._check_stream_regression({"streams": before}, {"streams": after})


# --- duration guard: a processed output shorter than its source never replaces it ---

def _info_with_duration(duration):
    info = {"streams": [_vid("h264"), {"codec_type": "audio", "codec_name": "ac3", "channels": 2}],
            "format": {"tags": {}}}
    if duration is not None:
        info["format"]["duration"] = duration
    return info


def _normalize(tmp_path, monkeypatch, src_duration, out_duration):
    """`process_file` over `Movie (2024).mkv` with every external tool faked; returns (result, src, tag mock)."""
    monkeypatch.setattr(na, "LOG_FILE", tmp_path / "normalize-audio.log")
    src = tmp_path / "Movie (2024).mkv"
    src.write_bytes(b"ORIGINAL")
    src_info, out_info = _info_with_duration(src_duration), _info_with_duration(out_duration)

    def fake_ffprobe(p):
        return out_info if Path(p).name.endswith(".remux.mkv") else src_info

    def fake_render(src_, dst, *a, **k):
        Path(dst).write_bytes(b"PASS2")

    def fake_remux(src_, dst):
        Path(dst).write_bytes(b"NORMALIZED")

    measured = {"input_i": "-30.0", "input_tp": "-5.0", "input_lra": "6.0",
                "input_thresh": "-40.0", "target_offset": "7.0"}
    with patch.object(na, "ffprobe", side_effect=fake_ffprobe), \
         patch.object(na, "measure_loudness", return_value=measured), \
         patch.object(na, "closed_caption_video_indices", return_value=[]), \
         patch.object(na, "keyframe_count", return_value=1), \
         patch.object(na, "render_normalized", side_effect=fake_render), \
         patch.object(na, "mkvmerge_remux", side_effect=fake_remux), \
         patch.object(na, "set_normalized_tag", return_value=True) as tag:
        result = na.process_file(str(src))
    return result, src, tag


@pytest.mark.parametrize("src_duration, out_duration", [
    ("1320.0", "169.0"),     # Family Guy S19E01: 22 min in, 2:49 out
    ("1320.0", None),        # output with no readable duration
], ids=["truncated", "output-duration-missing"])
def test_short_normalize_output_is_rejected_and_the_original_is_untouched(
        tmp_path, monkeypatch, src_duration, out_duration):
    result, src, tag = _normalize(tmp_path, monkeypatch, src_duration, out_duration)
    assert result["status"] == "FAIL"
    assert "duration regressed" in result["detail"]
    assert src.read_bytes() == b"ORIGINAL"                 # never swapped
    assert not src.with_suffix(".mkv.pre-norm.bak").exists()
    assert not (tmp_path / ".normalize-tmp").exists()      # pass-2 and remux temps removed
    tag.assert_not_called()


@pytest.mark.parametrize("src_duration, out_duration", [
    ("1320.0", "1320.0"),    # equal
    (None, "169.0"),         # source duration unknown: the check is skipped, not a block
], ids=["equal", "source-duration-missing"])
def test_normalize_output_within_tolerance_or_unchecked_replaces_the_original(
        tmp_path, monkeypatch, src_duration, out_duration):
    result, src, tag = _normalize(tmp_path, monkeypatch, src_duration, out_duration)
    assert result["status"] == "FIXED"
    assert src.read_bytes() == b"NORMALIZED"
    tag.assert_called_once()


# --- PCE-layout AAC: a 5.1(side) track encoded by ffmpeg 4.4 has channel_layout=unknown, which
# --- Apple's player cannot play, so it must be re-encoded even when tagged v1 or on target ---

OFF_TARGET = {"input_i": "-30.0", "input_tp": "-5.0", "input_lra": "6.0",
              "input_thresh": "-40.0", "target_offset": "7.0"}
ON_TARGET = {"input_i": "-23.0", "input_tp": "-5.0", "input_lra": "6.0",
             "input_thresh": "-33.0", "target_offset": "0.0"}


def _audio_info(codec, channels, layout, tagged):
    audio = {"codec_type": "audio", "codec_name": codec, "channels": channels,
             "disposition": {"default": 1}}
    if layout is not None:
        audio["channel_layout"] = layout
    return {"streams": [{**_vid("h264"), "index": 0}, {**audio, "index": 1}],
            "format": {"duration": "1320.0",
                       "tags": {"NORMALIZED_AUDIO": "v1"} if tagged else {}}}


def _process(tmp_path, monkeypatch, info, measured, dry_run=False, cc=(), remux_cc=(),
             keyframes=(100, 100), during_render=None):
    """`process_file` with every external tool faked; returns (result, mocks).
    `cc` / `remux_cc`: the closed-caption video indices the source / the remux output report.
    `keyframes`: the (source, remux output) keyframe counts. `during_render(src)` runs inside the
    faked render (the minutes in which the real source can change)."""
    monkeypatch.setattr(na, "LOG_FILE", tmp_path / "normalize-audio.log")
    src = tmp_path / "Movie (2024).mkv"
    src.write_bytes(b"ORIGINAL")

    def fake_render(src_, dst, *a, **k):
        Path(dst).write_bytes(b"PASS2")
        if during_render:
            during_render(Path(src_))

    def fake_remux(src_, dst):
        Path(dst).write_bytes(b"NORMALIZED")

    def fake_cc(p):
        return list(remux_cc if Path(p).name.endswith(".remux.mkv") else cc)

    def fake_keyframes(p, spec):
        return keyframes[1 if Path(p).name.endswith(".remux.mkv") else 0]

    with patch.object(na, "ffprobe", return_value=info), \
         patch.object(na, "closed_caption_video_indices", side_effect=fake_cc), \
         patch.object(na, "keyframe_count", side_effect=fake_keyframes) as kf, \
         patch.object(na, "measure_loudness", return_value=measured) as measure, \
         patch.object(na, "render_normalized", side_effect=fake_render) as render, \
         patch.object(na, "mkvmerge_remux", side_effect=fake_remux), \
         patch.object(na, "set_normalized_tag", return_value=True) as tag:
        result = na.process_file(str(src), dry_run=dry_run)
    return result, {"measure": measure, "render": render, "tag": tag, "src": src, "kf": kf}


@pytest.mark.parametrize("measured", [OFF_TARGET, ON_TARGET], ids=["off-target", "on-target"])
@pytest.mark.parametrize("tagged", [True, False], ids=["tagged-v1", "untagged"])
def test_pce_layout_primary_is_reencoded_never_skipped_or_tag_only(
        tmp_path, monkeypatch, tagged, measured):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "unknown", tagged), measured)
    assert result["status"] == "FIXED"
    m["render"].assert_called_once()
    m["tag"].assert_called_once()


def _render_measured_arg(render):
    """The `measured` argument render_normalized was called with (positional index 4)."""
    return render.call_args.args[4]


@pytest.mark.parametrize("measured", [OFF_TARGET, ON_TARGET], ids=["off-target", "on-target"])
def test_v1_tagged_pce_primary_takes_the_layout_only_fast_path(tmp_path, monkeypatch, measured):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "unknown", tagged=True), measured)
    assert result["status"] == "FIXED"
    assert result["relayout_only"] is True
    m["measure"].assert_not_called()                    # no pass 1
    m["render"].assert_called_once()
    assert _render_measured_arg(m["render"]) is None    # and no loudnorm in pass 2
    m["tag"].assert_called_once()


def test_v1_tagged_pce_primary_dry_run_reports_dry_without_measuring(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "unknown", tagged=True), OFF_TARGET, dry_run=True)
    assert result["status"] == "DRY"
    assert result["relayout_only"] is True
    m["measure"].assert_not_called()
    m["render"].assert_not_called()
    m["tag"].assert_not_called()


@pytest.mark.parametrize("measured", [OFF_TARGET, ON_TARGET], ids=["off-target", "on-target"])
def test_untagged_pce_primary_still_measures_and_gets_loudnorm(tmp_path, monkeypatch, measured):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "unknown", tagged=False), measured)
    assert result["status"] == "FIXED"
    assert "relayout_only" not in result
    m["measure"].assert_called_once()
    assert _render_measured_arg(m["render"]) is measured


def test_untagged_pce_primary_dry_run_still_measures(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "unknown", tagged=False), OFF_TARGET, dry_run=True)
    assert result["status"] == "DRY"
    assert "relayout_only" not in result
    m["measure"].assert_called_once()
    m["render"].assert_not_called()


@pytest.mark.parametrize("codec, channels, layout", [
    ("aac", 6, "5.1"),
    ("aac", 2, "unknown"),
    ("aac", 7, "unknown"),     # never convertible to a standard layout: re-encoding would loop
    ("aac", 8, "unknown"),
    ("eac3", 6, "unknown"),
], ids=["standard-5.1-aac", "stereo-aac", "7ch-aac", "8ch-aac", "non-aac"])
def test_v1_tagged_file_without_pce_layout_is_still_skipped(
        tmp_path, monkeypatch, codec, channels, layout):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info(codec, channels, layout, tagged=True), OFF_TARGET)
    assert result["status"] == "SKIP"
    assert result["detail"] == "already v1"
    m["measure"].assert_not_called()
    m["render"].assert_not_called()


def test_on_target_file_with_standard_layout_still_takes_the_tag_only_shortcut(
        tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=False), ON_TARGET)
    assert result["status"] == "TAG_ONLY"
    m["render"].assert_not_called()


# --- embedded CEA-608/708 closed captions: Jellyfin's NVENC transcode passes them through and
# --- iOS shows them as an always-on subtitle, so the pass strips them from H.264 video ---

def _render_audio_index_arg(render):
    """The `audio_index` argument render_normalized was called with (positional index 2)."""
    return render.call_args.args[2]


def test_v1_tagged_file_with_captions_gets_a_caption_only_pass_not_a_skip(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=True), OFF_TARGET, cc=[0])
    assert result["status"] == "FIXED"
    assert result["cc_only"] is True
    m["measure"].assert_not_called()                    # loudness is already done
    m["render"].assert_called_once()
    assert _render_audio_index_arg(m["render"]) is None  # every audio track copied
    assert _render_measured_arg(m["render"]) is None
    assert m["render"].call_args.kwargs["strip_cc"] == [0]
    m["tag"].assert_called_once()
    assert m["src"].read_bytes() == b"NORMALIZED"


def test_v1_tagged_file_with_captions_dry_run_reports_dry_without_rendering(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=True), OFF_TARGET,
                         dry_run=True, cc=[0])
    assert result == {"path": str(m["src"]), "status": "DRY", "cc_only": True}
    m["measure"].assert_not_called()
    m["render"].assert_not_called()
    m["tag"].assert_not_called()


def test_v1_tagged_file_without_captions_is_still_skipped(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=True), OFF_TARGET, cc=[])
    assert result["status"] == "SKIP"
    assert result["detail"] == "already v1"
    m["render"].assert_not_called()


def test_on_target_untagged_mkv_with_captions_is_not_tag_only(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=False), ON_TARGET, cc=[0])
    assert result["status"] == "FIXED"
    assert result["cc_only"] is True
    assert result["in_i"] == -23.0                      # the measurement is still reported
    m["measure"].assert_called_once()
    m["render"].assert_called_once()
    assert _render_audio_index_arg(m["render"]) is None
    assert _render_measured_arg(m["render"]) is None    # audio copied, so no loudnorm
    assert m["render"].call_args.kwargs["strip_cc"] == [0]
    m["tag"].assert_called_once()


def test_off_target_untagged_file_with_captions_gets_the_full_pass_and_the_strip(
        tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 2, "stereo", tagged=False), OFF_TARGET, cc=[0])
    assert result["status"] == "FIXED"
    assert "cc_only" not in result
    assert _render_audio_index_arg(m["render"]) == 0    # the primary is still re-encoded
    assert _render_measured_arg(m["render"]) is OFF_TARGET
    assert m["render"].call_args.kwargs["strip_cc"] == [0]


def test_pce_layout_fast_path_also_strips_captions(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "unknown", tagged=True), OFF_TARGET, cc=[0])
    assert result["status"] == "FIXED"
    assert result["relayout_only"] is True
    assert _render_audio_index_arg(m["render"]) == 0    # the layout fix still re-encodes
    assert m["render"].call_args.kwargs["strip_cc"] == [0]


def test_file_without_captions_passes_an_empty_strip_list(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 2, "stereo", tagged=False), OFF_TARGET, cc=[])
    assert result["status"] == "FIXED"
    assert list(m["render"].call_args.kwargs["strip_cc"]) == []


@pytest.mark.parametrize("tagged, measured", [(True, OFF_TARGET), (False, ON_TARGET)],
                         ids=["caption-only-v1", "caption-only-on-target"])
def test_captions_surviving_the_strip_fail_the_file_and_keep_the_original(
        tmp_path, monkeypatch, tagged, measured):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=tagged), measured,
                         cc=[0], remux_cc=[0])
    assert result["status"] == "FAIL"
    assert "closed captions survived the strip" in result["detail"]
    src = m["src"]
    assert src.read_bytes() == b"ORIGINAL"              # never swapped
    assert not src.with_suffix(".mkv.pre-norm.bak").exists()
    assert not (tmp_path / ".normalize-tmp").exists()   # temps removed
    m["tag"].assert_not_called()


# --- keyframe guard: dropping every SEI also drops recovery-point SEI, so an open-GOP stream can
# --- lose keyframes (seeking breaks) while packet count and duration still match ---

def test_caption_strip_compares_keyframes_of_the_stripped_stream_before_and_after(
        tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=True), OFF_TARGET, cc=[0])
    assert result["status"] == "FIXED"
    (src_call, out_call) = m["kf"].call_args_list
    assert (src_call.args[0], src_call.args[1]) == (m["src"], "0")     # absolute input index
    assert out_call.args[0].name.endswith(".remux.mkv") and out_call.args[1] == "v:0"


@pytest.mark.parametrize("keyframes, detail", [
    ((100, 3), "caption strip lost keyframes: 100->3"),
    ((100, None), "caption strip lost keyframes: 100->None"),
    ((None, 100), "caption strip lost keyframes: None->100"),
], ids=["lost", "output-unreadable", "source-unreadable"])
def test_lost_or_uncountable_keyframes_fail_the_file_and_keep_the_original(
        tmp_path, monkeypatch, keyframes, detail):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 6, "5.1", tagged=True), OFF_TARGET,
                         cc=[0], keyframes=keyframes)
    assert result["status"] == "FAIL"
    assert detail in result["detail"]
    src = m["src"]
    assert src.read_bytes() == b"ORIGINAL"              # never swapped
    assert not src.with_suffix(".mkv.pre-norm.bak").exists()
    assert not (tmp_path / ".normalize-tmp").exists()   # temps removed
    m["tag"].assert_not_called()


def test_a_file_without_captions_never_counts_keyframes(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch,
                         _audio_info("aac", 2, "stereo", tagged=False), OFF_TARGET, cc=[])
    assert result["status"] == "FIXED"
    m["kf"].assert_not_called()


# --- the swap: a source replaced during the render, or playback during it, never gets overwritten ---
# Every swap path (full pass 2, layout-only, caption-only) ends in `_replace_and_tag`; the checks sit
# right before it.

SWAP_PATHS = pytest.mark.parametrize("info, measured, cc", [
    (_audio_info("aac", 2, "stereo", tagged=False), OFF_TARGET, []),
    (_audio_info("aac", 6, "unknown", tagged=True), OFF_TARGET, []),
    (_audio_info("aac", 6, "5.1", tagged=True), OFF_TARGET, [0]),
], ids=["full-pass", "layout-only", "caption-only"])

NEW_IMPORT = b"A NEW IMPORT, LONGER THAN THE ORIGINAL"


def _assert_original_kept(tmp_path, m, expected=b"ORIGINAL"):
    assert m["src"].read_bytes() == expected
    assert not m["src"].with_suffix(".mkv.pre-norm.bak").exists()
    assert not (tmp_path / ".normalize-tmp").exists()      # pass-2 and remux temps removed
    m["tag"].assert_not_called()


@SWAP_PATHS
def test_a_source_replaced_during_the_render_is_not_overwritten(tmp_path, monkeypatch, info, measured, cc):
    result, m = _process(tmp_path, monkeypatch, info, measured, cc=cc,
                         during_render=lambda src: src.write_bytes(NEW_IMPORT))
    assert result["status"] == "FAIL" and result["detail"] == "source changed during normalize"
    _assert_original_kept(tmp_path, m, expected=NEW_IMPORT)


def _swap_in_same_size_file(src):
    other = src.with_name("import.tmp")
    other.write_bytes(src.read_bytes())
    os.replace(other, src)                                  # a new inode, the same bytes


def _touch(src):
    st = src.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


@pytest.mark.parametrize("change", [_swap_in_same_size_file, _touch],
                         ids=["same-size-new-inode", "mtime-moved"])
def test_any_change_to_the_source_identity_blocks_the_swap(tmp_path, monkeypatch, change):
    result, m = _process(tmp_path, monkeypatch, _audio_info("aac", 2, "stereo", tagged=False),
                         OFF_TARGET, during_render=change)
    assert result["status"] == "FAIL" and result["detail"] == "source changed during normalize"
    _assert_original_kept(tmp_path, m)


def test_an_unchanged_source_is_swapped(tmp_path, monkeypatch):
    result, m = _process(tmp_path, monkeypatch, _audio_info("aac", 2, "stereo", tagged=False),
                         OFF_TARGET)
    assert result["status"] == "FIXED" and m["src"].read_bytes() == b"NORMALIZED"


@SWAP_PATHS
def test_nothing_is_swapped_while_playback_is_active(tmp_path, monkeypatch, info, measured, cc):
    monkeypatch.setattr(na, "_playback_busy", lambda: True)
    result, m = _process(tmp_path, monkeypatch, info, measured, cc=cc)
    assert result["status"] == "FAIL" and result["detail"] == "playback active, swap skipped"
    m["render"].assert_called_once()                       # the render ran; only the swap was refused
    _assert_original_kept(tmp_path, m)


def test_the_source_is_rechecked_after_the_playback_call(tmp_path, monkeypatch):
    """The Jellyfin request takes time: an import landing during it must still block the swap, so the
    identity re-stat is the LAST check."""
    src = tmp_path / "Movie (2024).mkv"

    def idle_but_the_source_is_replaced_meanwhile():
        src.write_bytes(NEW_IMPORT)
        return False

    monkeypatch.setattr(na, "_playback_busy", idle_but_the_source_is_replaced_meanwhile)
    result, m = _process(tmp_path, monkeypatch, _audio_info("aac", 2, "stereo", tagged=False),
                         OFF_TARGET)
    assert result["status"] == "FAIL" and result["detail"] == "source changed during normalize"
    _assert_original_kept(tmp_path, m, expected=NEW_IMPORT)


@SWAP_PATHS
def test_an_import_landing_while_the_sessions_request_is_in_flight_blocks_the_swap(
        tmp_path, monkeypatch, info, measured, cc):
    src = tmp_path / "Movie (2024).mkv"

    def sessions():
        src.write_bytes(NEW_IMPORT)                         # replaced while /Sessions is being answered
        return []

    _fake_jellyfin(monkeypatch, sessions)
    monkeypatch.setattr(na, "_playback_busy", _REAL_PLAYBACK_BUSY)
    result, m = _process(tmp_path, monkeypatch, info, measured, cc=cc)
    assert result["status"] == "FAIL" and result["detail"] == "source changed during normalize"
    _assert_original_kept(tmp_path, m, expected=NEW_IMPORT)


def test_a_failed_swap_exits_non_zero_so_the_caller_can_retry(tmp_path, monkeypatch):
    """The real `main()` maps only FIXED/SKIP/TAG_ONLY/DRY to exit 0; a refused swap must not be one."""
    monkeypatch.setattr(na, "_playback_busy", lambda: True)
    refused, _ = _process(tmp_path, monkeypatch, _audio_info("aac", 2, "stereo", tagged=False),
                          OFF_TARGET)
    assert refused["detail"] == "playback active, swap skipped"
    monkeypatch.setattr(na, "process_file", lambda *a, **k: refused)
    monkeypatch.setattr(sys, "argv", ["normalize-audio.py", refused["path"]])
    with pytest.raises(SystemExit) as exit_info:
        na.main()
    assert exit_info.value.code not in (0, None)


def test_the_in_place_tag_edit_is_not_gated_on_playback(tmp_path, monkeypatch):
    """TAG_ONLY (on target, mkvpropedit) is not a swap."""
    monkeypatch.setattr(na, "_playback_busy", lambda: pytest.fail("the gate must not be asked"))
    result, m = _process(tmp_path, monkeypatch, _audio_info("aac", 2, "stereo", tagged=False),
                         ON_TARGET)
    assert result["status"] == "TAG_ONLY"
    m["render"].assert_not_called()


# --- the playback gate itself (fail closed) ---

def _fake_jellyfin(monkeypatch, sessions, *, key="k", url=None):
    monkeypatch.setattr(na, "load_env_file", lambda _p: {})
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
        elif callable(sessions):                     # answers late, after something else happened
            client.now_playing_sessions.side_effect = lambda key: sessions()
        else:
            client.now_playing_sessions.return_value = sessions
        built.append((base_url, client))
        return client

    monkeypatch.setattr(na, "JellyfinClient", factory)
    monkeypatch.setattr(na, "_jellyfin", None)
    return built


@pytest.mark.parametrize("sessions, busy", [
    ([], False),
    ([{"NowPlayingItem": {"Name": "x"}}], True),
    (None, True),                                    # unreachable, bad key, malformed: unknown
    (RuntimeError("boom"), True),                    # any other client error
], ids=["idle", "playing", "unknown", "client-error"])
def test_the_gate_is_busy_unless_jellyfin_reports_nothing_playing(monkeypatch, sessions, busy):
    _fake_jellyfin(monkeypatch, sessions)
    assert _REAL_PLAYBACK_BUSY() is busy


def test_the_gate_is_busy_without_an_api_key_and_never_asks_jellyfin(monkeypatch):
    built = _fake_jellyfin(monkeypatch, [], key=None)
    assert _REAL_PLAYBACK_BUSY() is True
    assert all(c.now_playing_sessions.call_count == 0 for _, c in built)


def test_the_gate_builds_one_client_on_first_use_from_the_environment(monkeypatch):
    built = _fake_jellyfin(monkeypatch, [], url="http://jellyfin.example:8096")
    assert built == []
    _REAL_PLAYBACK_BUSY()
    _REAL_PLAYBACK_BUSY()
    assert [b for b, _ in built] == ["http://jellyfin.example:8096"]
    assert built[0][1].now_playing_sessions.call_args.args == ("k",)


@SWAP_PATHS
@pytest.mark.parametrize("sessions, key, swapped", [
    ([], "k", True),
    ([{"NowPlayingItem": {"Name": "x"}}], "k", False),
    (None, "k", False),
    ([], None, False),
], ids=["idle", "playing", "unknown", "no-api-key"])
def test_the_real_gate_decides_the_swap_on_every_path(
        tmp_path, monkeypatch, info, measured, cc, sessions, key, swapped):
    _fake_jellyfin(monkeypatch, sessions, key=key)
    monkeypatch.setattr(na, "_playback_busy", _REAL_PLAYBACK_BUSY)
    result, m = _process(tmp_path, monkeypatch, info, measured, cc=cc)
    if swapped:
        assert result["status"] == "FIXED" and m["src"].read_bytes() == b"NORMALIZED"
    else:
        assert result["status"] == "FAIL" and result["detail"] == "playback active, swap skipped"
        _assert_original_kept(tmp_path, m)


# --- the contract `_normalize_audio_inline` reads: a locked file is a SKIP on stderr with exit 0 ---

def test_a_locked_file_is_skipped_with_the_message_on_stderr_and_exit_0(tmp_path):
    from media_stack.locking import acquire_file_lock
    media = tmp_path / "Movie (2024).mkv"
    media.write_bytes(b"x")
    env = {k: v for k, v in os.environ.items() if k != "NORMALIZE_INHERIT_LOCK_PATH"}
    env["VAR_DIR"] = str(tmp_path / "var")
    with acquire_file_lock(media) as held:
        assert held
        r = subprocess.run([sys.executable, str(PROJECT_ROOT / "normalize-audio.py"), str(media)],
                           capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0
    assert "locked by other pipeline" in r.stderr.strip().splitlines()[-1]
    assert "locked by other pipeline" not in r.stdout


def test_walk_videos_skips_hidden_directories_below_the_root_only(tmp_path):
    root = tmp_path / ".hidden" / "library"
    for rel in ("Show/a.mkv", ".dupe-recycle/x/b.mkv", ".normalize-tmp/c.mkv"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"x")
    assert list(na.walk_videos(root)) == [root / "Show" / "a.mkv"]
