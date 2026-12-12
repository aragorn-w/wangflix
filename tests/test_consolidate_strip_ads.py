"""consolidate-subs.py --strip-ads: ad/credit text removed from already-processed files.

Through the real `strip_ads_file` (guards, per-file lock, `_strip_ads_locked`, track pairing, plan,
output verification, the swap helper and the state file). Real: the ad filter, the mkvmerge plan,
verification, duration guard, identity check, state merge. Faked: ffprobe and `mkvmerge -J`
(both derived from one list of streams), the packet-level stream ends (`stream_end_times`),
track extraction, mkvmerge, Jellyfin's playback status, the tag writers and the normalize child
(neither may run).
"""

import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import srt

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tests._scripts import load_script

with patch("media_stack.paths.ensure_var_dirs"):   # the script creates var/ at import
    cs = load_script("consolidate-subs.py", "consolidate_subs_strip_ads")

ORIGINAL = b"\x1a\x45\xdf\xa3 original"
AD = "Sync & corrections by nickone\nwww.addic7ed.com"
BODY = [f"Line number {i}." for i in range(10)]


def _srt(*texts):
    return "\n".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\n{t}\n" for i, t in enumerate(texts, 1))


DIRTY = _srt(AD, *BODY)
CLEAN = _srt(*BODY)


def _stream(index, codec_type, codec_name, lang=None, title=None, **disp):
    s = {"index": index, "codec_type": codec_type, "codec_name": codec_name, "disposition": disp}
    tags = {k: v for k, v in (("language", lang), ("title", title)) if v}
    if tags:
        s["tags"] = tags
    return s


def _sub(index, title="English", lang="eng", codec="subrip", **disp):
    return _stream(index, "subtitle", codec, lang, title, **disp)


VIDEO = _stream(0, "video", "h264", default=1)
AUDIO = _stream(1, "audio", "aac", "eng", default=1)
MAIN = _sub(2, default=1)
FORCED = _sub(3, "Forced", forced=1)
PGS = _sub(4, "English", codec="hdmv_pgs_subtitle")
ATTACHMENT = {"index": 9, "codec_type": "attachment", "codec_name": "ttf", "disposition": {}}

_MKV_TYPES = {"video": "video", "audio": "audio", "subtitle": "subtitles"}
# ffprobe 4.4 names Matroska's S_TEXT/WEBVTT "unknown" and ffmpeg's own D_WEBVTT/SUBTITLES "webvtt"
_CODEC_IDS = {"h264": "V_MPEG4/ISO/AVC", "mjpeg": "V_MJPEG", "aac": "A_AAC", "subrip": "S_TEXT/UTF8", "ass": "S_TEXT/ASS",
              "hdmv_pgs_subtitle": "S_HDMV/PGS", "unknown": "S_TEXT/WEBVTT", "webvtt": "D_WEBVTT/SUBTITLES"}
_REPLACED_CODEC = {".ass": "S_TEXT/ASS", ".vtt": "S_TEXT/WEBVTT", ".srt": "S_TEXT/UTF8"}
_NEW_UID = 5000     # what mkvmerge gives a track it writes from a new file


def _tag(**simple):
    """A track-targeted `<Tag>` with the given simple tags (as `read_track_tags` returns them)."""
    body = "".join(f"<Simple><Name>{k}</Name><String>{v}</String></Simple>" for k, v in simple.items())
    return ET.fromstring(f"<Tag><Targets><TargetTypeValue>50</TargetTypeValue></Targets>{body}</Tag>")


def _ident(streams, props=None):
    """What `mkvmerge -J` says about `streams`: ids follow the position among the tracks, the
    properties come from the stream's tags and disposition, plus `props[stream index]`."""
    tracks = [s for s in streams if s["codec_type"] != "attachment"]
    attachments = [{"file_name": "font.ttf", "content_type": "font/ttf", "size": 11}
                   for s in streams if s["codec_type"] == "attachment"]
    out = []
    for n, s in enumerate(tracks):
        d, tags = s.get("disposition") or {}, s.get("tags") or {}
        p = {"codec_id": _CODEC_IDS[s["codec_name"]], "uid": 1000 + n, "default_track": bool(d.get("default")),
             "forced_track": bool(d.get("forced")), "enabled_track": True,
             "language": tags.get("language", "und"), "language_ietf": tags.get("language", "und")}
        if tags.get("title"):
            p["track_name"] = tags["title"]
        out.append({"id": n, "type": _MKV_TYPES[s["codec_type"]], "properties": p | (props or {}).get(s["index"], {})})
    return {"tracks": out, "attachments": attachments, "chapters": [{"num_entries": 2}],
            "global_tags": [{"num_entries": 3}]}


def _format(duration="1400.0", tagged=True, normalized=True, start_time=None):
    tags = {}
    if tagged:
        tags["CONSOLIDATED_SUBS"] = f"v{cs.PIPELINE_VERSION}"
    if normalized:
        tags["NORMALIZED_AUDIO"] = "v1"
    fmt = {"duration": duration, "tags": tags}
    if start_time is not None:
        fmt["start_time"] = start_time
    return fmt


def _ends_at(seconds):
    """A `stream_end_times` script: every stream asked about ends at `seconds`."""
    return lambda indices: {i: seconds for i in indices}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(cs, "NEEDS_ENGLISH_STATE_FILE", tmp_path / "needs-english.json")
    monkeypatch.setattr(cs, "LOG_FILE", tmp_path / "consolidate.log")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))


def _log(tmp_path):
    return (tmp_path / "consolidate.log").read_text()


def _strip(tmp_path, *, streams=(VIDEO, AUDIO, MAIN, FORCED, PGS, ATTACHMENT), texts=None, busy=(False, False),
           props=None, ident_edit=None, info_edit=None, ident=None, mux_edit=None,
           mux_result=(True, "ok"), extract_ok=True, dry_run=False, fmt=None, out_duration="1400.0",
           name="Show S01E01.mkv", state=None, events=None, tags=None, out_tags_edit=None, tags_ok=True,
           shared_uids=(), src_ends=_ends_at(1400.0), out_ends=_ends_at(1400.0)):
    """Run `strip_ads_file` on a media file. `texts` maps a stream index to its extracted SRT
    (default: the main track dirty, every other clean). `props` adds mkvmerge properties per
    stream index. `busy` scripts `_playback_busy` (False once exhausted). `ident_edit` and
    `info_edit` edit what `mkvmerge -J` / ffprobe say about the muxed output; `ident` replaces
    what mkvmerge says about the source (None makes the call fail). `state` is the file's state
    entry (or a function of the media path returning it). `events`, a list, collects
    "busy" per playback check and "probe-out" per ffprobe of the output. `tags` maps a stream index
    to the track-targeted tags (a dict) the source has on it; `out_tags_edit` edits what `mkvextract`
    says about the output's tags (None makes the call fail); `tags_ok=False` makes it fail on the
    source; `shared_uids` are the UIDs of the source tracks with a tag that also targets a chapter,
    edition or attachment. `src_ends` and `out_ends` script `stream_end_times` for the source and the
    muxed output: a function of the asked-for stream indices returning `{index: end}` or None
    (unmeasurable); `run.end_calls` lists `(is_output, indices, approx_end)`. Returns
    `(result, run, media)`."""
    streams = list(streams)
    texts = {s["index"]: CLEAN for s in streams} | {2: DIRTY} if texts is None else texts
    media = tmp_path / name
    media.write_bytes(ORIGINAL)
    src_info = {"streams": streams, "format": fmt or _format()}
    src_ident = _ident(streams, props) if ident is None else ident or None
    run = SimpleNamespace(extracted=[], extracted_vtt=[], plans=[], muxed={}, tag_files={}, busy_calls=0, end_calls=[])
    non_att = [t for t in streams if t["codec_type"] != "attachment"]
    src_tags = {1000 + n: [_tag(**tags[t["index"]])] for n, t in enumerate(non_att) if tags and t["index"] in tags}
    script = iter(busy)

    def _busy():
        run.busy_calls += 1
        if events is not None:
            events.append("busy")
        return next(script, False)

    def _probe(p):
        if not Path(p).name.endswith(".tmp.mkv"):
            return src_info
        if events is not None:
            events.append("probe-out")
        info = {"streams": streams, "format": {**src_info["format"], "duration": out_duration}}
        return info_edit(info) if info_edit else info

    def _identify(p):
        if not Path(p).name.endswith(".tmp.mkv"):
            return src_ident
        replaced = {t.id: _REPLACED_CODEC[t.replacement.text_file.suffix] for t in run.plans[-1] if t.replacement}
        out = {**src_ident, "tracks": [
            {**t, "properties": {**t["properties"], "codec_id": replaced[t["id"]], "uid": _NEW_UID + t["id"]}}
            if t["id"] in replaced else t for t in src_ident["tracks"]]}
        return ident_edit(out) if ident_edit else out

    def _extract(src, idx, codec, dst, keep_timestamps=False):
        assert keep_timestamps is True          # the cues go back into the same file: no rebasing
        # ffmpeg picks the muxer by the extension
        assert Path(dst).suffix == (".ass" if codec in cs.ASS_CODECS else ".vtt" if codec == "webvtt" else ".srt")
        run.extracted.append(idx)
        if not extract_ok:
            return False
        Path(dst).write_text(texts[idx], encoding="utf-8")
        return True

    def _extract_vtt(src, track_id, dst):
        run.extracted_vtt.append(track_id)
        if not extract_ok:
            return False
        Path(dst).write_bytes(("\ufeff" + texts[non_att[track_id]["index"]]).encode("utf-8"))   # mkvextract writes a BOM
        return True

    def _read_tags(p):
        if not Path(p).name.endswith(".tmp.mkv"):
            return src_tags if tags_ok else None
        out = dict(src_tags)
        for t in run.plans[-1]:
            if t.replacement:
                out.pop(1000 + t.id, None)       # mkvmerge does not carry a replaced track's tags over
                if t.replacement.tags_file:
                    out[_NEW_UID + t.id] = list(ET.parse(t.replacement.tags_file).getroot().findall("Tag"))
        return out_tags_edit(out) if out_tags_edit else out

    def _ends(p, indices, approx_end=None):
        is_out = Path(p).name.endswith(".tmp.mkv")
        run.end_calls.append((is_out, list(indices), approx_end))
        return (out_ends if is_out else src_ends)(list(indices))

    def _mux(src, dst, plan):
        run.plans.append(plan)
        run.muxed = {t.id: t.replacement.text_file.read_text(encoding="utf-8") for t in plan if t.replacement}
        run.tag_files = {t.id: t.replacement.tags_file.read_text(encoding="utf-8")
                         for t in plan if t.replacement and t.replacement.tags_file}
        Path(dst).write_bytes(b"MUXED")
        if mux_edit:
            mux_edit(src)
        return mux_result

    if state is not None:
        cs.update_state_entry(cs.STATE_FILE, str(media.resolve()), state(media) if callable(state) else state)
    run.tag = MagicMock(return_value=True)
    run.normalize = MagicMock(return_value=True)
    with patch.object(cs, "probe", side_effect=_probe), \
         patch.object(cs, "identify", side_effect=_identify), \
         patch.object(cs, "extract_track", side_effect=_extract), \
         patch.object(cs, "extract_webvtt", side_effect=_extract_vtt), \
         patch.object(cs, "read_track_tags", side_effect=_read_tags), \
         patch.object(cs, "shared_tag_track_uids", side_effect=lambda p: set(shared_uids) if tags_ok else None), \
         patch.object(cs, "stream_end_times", side_effect=_ends), \
         patch.object(cs, "replace_subtitle_tracks", side_effect=_mux), \
         patch.object(cs, "_playback_busy", side_effect=_busy), \
         patch.object(cs, "set_consolidated_tag", run.tag), \
         patch.object(cs, "_normalize_audio_inline", run.normalize):
        result = cs.strip_ads_file(str(media), dry_run=dry_run)
    return result, run, media


def _contents(text):
    return [c.content for c in srt.parse(text)]


def _assert_untouched(tmp_path, media):
    assert media.read_bytes() == ORIGINAL
    assert not list(media.parent.glob("*.tmp.mkv"))
    assert list((tmp_path / "scratch").iterdir()) == []


# --- the happy path ---

def test_only_the_dirty_text_track_is_replaced_and_keeps_its_properties(tmp_path):
    result, run, media = _strip(tmp_path)

    assert (result["status"], result["detail"]) == ("FIXED", "ad text stripped from track(s) 2")
    assert run.extracted == [2, 3]                                   # the PGS track is never read
    [plan] = run.plans
    assert [(t.id, t.kind, t.default, t.forced, t.replacement is not None) for t in plan] == [
        (0, "video", True, False, False), (1, "audio", True, False, False),
        (2, "subtitle", True, False, True), (3, "subtitle", False, True, False),
        (4, "subtitle", False, False, False)]
    new = plan[2].replacement
    assert (new.language, new.name, new.default, new.forced, new.extra_flags, new.enabled) == (
        "eng", "English", True, False, (), True)
    assert _contents(run.muxed[2]) == BODY                           # the credit cue is gone, dialogue intact
    assert [c.index for c in srt.parse(run.muxed[2])] == list(range(1, 11))
    assert media.read_bytes() == b"MUXED"
    assert not list(media.parent.glob("*.tmp.mkv")) and list((tmp_path / "scratch").iterdir()) == []
    run.tag.assert_not_called()
    run.normalize.assert_not_called()
    log = _log(tmp_path)
    assert "ad-strip: track 2 of" in log and "addic7ed" in log


def test_the_state_entry_takes_the_new_size_and_mtime_and_keeps_its_other_fields(tmp_path):
    result, _, media = _strip(tmp_path, state={
        "size": 1, "mtime": 1, "v": cs.PIPELINE_VERSION, "status": "fixed", "normalized": True, "synced": True})

    assert result["status"] == "FIXED"
    entry = cs.load_state(cs.STATE_FILE)[str(media.resolve())]
    assert entry["size"] == 5 and (entry["size"], entry["mtime"]) == cs.file_key(media)
    assert entry["v"] == cs.PIPELINE_VERSION
    assert (entry["status"], entry["normalized"], entry["synced"]) == ("fixed", True, True)


def test_a_file_without_a_state_entry_gets_one_so_the_watcher_skips_it(tmp_path):
    _, _, media = _strip(tmp_path)

    size, mtime = cs.file_key(media)
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())] == {
        "status": "skip-tag", "size": size, "mtime": mtime, "v": cs.PIPELINE_VERSION}


def test_the_state_entry_is_the_verified_outputs_even_if_another_file_lands_after_the_swap(tmp_path, monkeypatch):
    """An *arr import can replace the destination right after the rename: the new, unprocessed
    file must not be recorded under the processed entry."""
    real = cs._expose_tag_normalize
    verified = {}

    def _swap_then_import(out, path, replacement, *args, **kwargs):
        verified["key"] = cs.file_key(out)
        outcome = real(out, path, replacement, *args, **kwargs)
        Path(replacement).write_bytes(b"A NEW, LONGER RELEASE")
        os.utime(replacement, (2_000_000_000, 2_000_000_000))
        return outcome

    monkeypatch.setattr(cs, "_expose_tag_normalize", _swap_then_import)
    result, _, media = _strip(tmp_path)

    assert result["status"] == "FIXED"
    entry = cs.load_state(cs.STATE_FILE)[str(media.resolve())]
    assert entry["size"] == 5                                              # b"MUXED", not the new file
    assert (entry["size"], entry["mtime"]) == verified["key"] != cs.file_key(media)


def test_track_ids_count_tracks_only_even_when_an_attachment_comes_first(tmp_path):
    attachment = {**ATTACHMENT, "index": 0}
    streams = [attachment, {**VIDEO, "index": 1}, {**AUDIO, "index": 2}, {**MAIN, "index": 3}]
    result, run, _ = _strip(tmp_path, streams=streams, texts={3: DIRTY})

    assert result["status"] == "FIXED" and run.extracted == [3]      # ffmpeg is given the ffprobe index
    assert [(t.id, t.kind, t.replacement is not None) for t in run.plans[0]] == [
        (0, "video", False), (1, "audio", False), (2, "subtitle", True)]   # mkvmerge counts tracks
    assert list(run.muxed) == [2] and "track 2 of" in _log(tmp_path)


def test_what_only_mkvmerge_sees_travels_with_a_replaced_track(tmp_path):
    """ffprobe 4.4 reads `en-GB` as `eng` and shows no accessibility flags; mkvmerge's view decides."""
    props = {2: {"language_ietf": "en-GB", "flag_text_descriptions": True, "flag_hearing_impaired": True,
                 "enabled_track": False}}
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, MAIN), texts={2: DIRTY}, props=props)

    assert result["status"] == "FIXED"
    new = run.plans[0][2].replacement
    assert new.language == "en-GB" and not new.enabled
    assert new.extra_flags == ("flag_hearing_impaired", "flag_text_descriptions")


def test_attached_cover_art_is_not_a_track(tmp_path):
    """ffprobe lists a cover attachment as a video stream with `attached_pic`; mkvmerge does not count it."""
    cover = {**_stream(5, "video", "mjpeg", attached_pic=1)}
    streams = (VIDEO, AUDIO, MAIN, cover)
    ident = _ident([VIDEO, AUDIO, MAIN])                              # mkvmerge counts three tracks
    result, run, _ = _strip(tmp_path, streams=streams, ident=ident, texts={2: DIRTY})

    assert result["status"] == "FIXED" and run.extracted == [2]


def test_a_genuine_still_image_video_track_is_a_track(tmp_path):
    still = _stream(5, "video", "mjpeg")                              # no attached_pic: a real mkv track
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, MAIN, still), texts={2: DIRTY})
    assert result["status"] == "FIXED" and [t.id for t in run.plans[0]] == [0, 1, 2, 3]


def test_a_legacy_language_that_mkvmerge_rewrites_with_a_plain_bcp47_tag_is_the_same_language(tmp_path):
    props = {2: {"language": "eng", "language_ietf": None}}           # an old file: the legacy code only
    result, run, _ = _strip(tmp_path, props=props, ident_edit=_track_edit(2, language_ietf="en"))

    assert result["status"] == "FIXED" and run.plans[0][2].replacement.language == "eng"


ASS_HEAD = (
    "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize\nStyle: Default,Arial,20\n\n"
    "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
ASS_AD = "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Sync & corrections by nickone\\Nwww.addic7ed.com\n"
ASS_DRAWN = ("Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,"
             "{\\p1}m 0 0 l 50 0 50 50 0 50{\\p0}Hello there, this is dialogue\n")
ASS_BODY = "".join(f"Dialogue: 0,0:00:{10 + i:02d}.00,0:00:{10 + i:02d}.50,Default,,0,0,0,,Line number {i}.\n" for i in range(8))
ASS_DIRTY = ASS_HEAD + ASS_AD + ASS_DRAWN + ASS_BODY
ASS_CLEAN = ASS_HEAD + ASS_DRAWN + ASS_BODY


def test_an_ass_track_is_cleaned_natively_and_replaced_by_an_ass_with_every_other_event_intact(tmp_path):
    """Converting to SRT drops an event that starts with a drawing and goes on with dialogue (the
    mixed event below): the track is filtered as ASS and muxed as ASS, styles and all."""
    ass = _sub(2, "English", codec="ass", default=1)
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, ass), texts={2: ASS_DIRTY})

    assert result["status"] == "FIXED"
    assert run.muxed[2] == ASS_CLEAN                                   # the ad event gone, nothing else touched
    assert run.plans[0][2].replacement.text_file.suffix == ".ass"
    assert "ad-strip: track 2 of" in _log(tmp_path)


def test_a_clean_ass_track_is_left_alone(tmp_path):
    ass = _sub(2, "English", codec="ass", default=1)
    result, run, media = _strip(tmp_path, streams=(VIDEO, AUDIO, ass), texts={2: ASS_CLEAN})
    assert result["status"] == "SKIP" and run.plans == [] and media.read_bytes() == ORIGINAL


def test_an_ass_track_that_comes_out_as_srt_is_never_swapped_in(tmp_path):
    ass = _sub(2, "English", codec="ass", default=1)
    result, _, media = _strip(tmp_path, streams=(VIDEO, AUDIO, ass), texts={2: ASS_DIRTY},
                              ident_edit=_track_edit(2, codec_id="S_TEXT/UTF8"))
    assert result["status"] == "FAIL" and result["detail"].startswith("verify: ")
    _assert_untouched(tmp_path, media)


def test_an_ssa_track_that_mkvmerge_names_ass_is_the_same_codec(tmp_path):
    ssa = _sub(2, "English", codec="ass", default=1)
    result, _, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, ssa), texts={2: ASS_DIRTY},
                          props={2: {"codec_id": "S_TEXT/SSA"}})
    assert result["status"] == "FIXED"


def test_an_unnamed_track_stays_unnamed_and_a_missing_language_becomes_und(tmp_path):
    bare = _stream(2, "subtitle", "subrip", default=1)
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, bare), texts={2: DIRTY},
                            props={2: {"language": None, "language_ietf": None}})

    assert result["status"] == "FIXED"
    new = run.plans[0][2].replacement
    assert (new.language, new.name) == ("und", None)


# --- WebVTT: Matroska's own codec, which ffprobe 4.4 does not know ---

VTT_HEAD = "WEBVTT\n\nNOTE kept as it is\n\n"
VTT_AD = "intro\n00:00:01.000 --> 00:00:02.500 line:90% align:start\n<v Bob>Sync & corrections by nickone\nwww.addic7ed.com\n\n"
VTT_BODY = "".join(f"c{i}\n00:00:{10 + i:02d}.000 --> 00:00:{10 + i:02d}.500 position:10%\n<v Bob>Line number {i}.\n\n"
                   for i in range(8))
VTT_DIRTY = VTT_HEAD + VTT_AD + VTT_BODY
VTT_CLEAN = VTT_HEAD + VTT_BODY
VTT = _sub(2, "English", codec="unknown", default=1)       # ffprobe's name for S_TEXT/WEBVTT


def test_a_webvtt_track_is_read_by_codec_id_and_rewritten_natively_with_its_identifiers_and_settings(tmp_path):
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, VTT), texts={2: VTT_DIRTY})

    assert (result["status"], result["detail"]) == ("FIXED", "ad text stripped from track(s) 2")
    assert run.extracted == [] and run.extracted_vtt == [2]            # not ffmpeg, which cannot read it or drops settings
    assert run.muxed[2] == VTT_CLEAN
    assert run.plans[0][2].replacement.text_file.suffix == ".vtt"
    assert "ad-strip: track 2 of" in _log(tmp_path)


def test_a_clean_webvtt_track_is_left_alone_not_reported_as_having_no_text_track(tmp_path):
    result, run, media = _strip(tmp_path, streams=(VIDEO, AUDIO, VTT), texts={2: VTT_CLEAN})

    assert result["status"] == "SKIP" and result["detail"].startswith("clean: no ad text in 1 text subtitle")
    assert run.extracted_vtt == [2] and run.plans == [] and media.read_bytes() == ORIGINAL


def test_a_webvtt_track_that_comes_out_as_srt_is_never_swapped_in(tmp_path):
    result, _, media = _strip(tmp_path, streams=(VIDEO, AUDIO, VTT), texts={2: VTT_DIRTY},
                              ident_edit=_track_edit(2, codec_id="S_TEXT/UTF8"))
    assert result["status"] == "FAIL" and result["detail"].startswith("verify: ")
    _assert_untouched(tmp_path, media)


def test_an_unreadable_webvtt_track_fails_the_file(tmp_path):
    result, run, media = _strip(tmp_path, streams=(VIDEO, AUDIO, VTT), texts={2: VTT_DIRTY}, extract_ok=False)
    assert (result["status"], result["detail"]) == ("FAIL", "could not read subtitle track 2")
    assert run.plans == []
    _assert_untouched(tmp_path, media)


LEGACY_VTT = _sub(2, "English", codec="webvtt", default=1)    # ffprobe's name for ffmpeg's D_WEBVTT/SUBTITLES


def test_ffmpegs_own_webvtt_form_is_copied_as_webvtt_and_replaced_by_a_matroska_webvtt_track(tmp_path):
    """`mkvextract` cannot read `D_WEBVTT/SUBTITLES`; ffmpeg copies it as WebVTT with the cue identifiers
    and settings, where converting to SRT would drop them."""
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, LEGACY_VTT), texts={2: VTT_DIRTY})

    assert (result["status"], result["detail"]) == ("FIXED", "ad text stripped from track(s) 2")
    assert run.extracted == [2] and run.extracted_vtt == []
    assert run.muxed[2] == VTT_CLEAN
    assert run.plans[0][2].replacement.text_file.suffix == ".vtt"
    assert "ad-strip: track 2 of" in _log(tmp_path)


def test_a_clean_legacy_webvtt_track_does_not_block_the_cleaning_of_its_neighbour(tmp_path):
    result, run, media = _strip(tmp_path, streams=(VIDEO, AUDIO, LEGACY_VTT, _sub(3, "SDH")),
                                texts={2: VTT_CLEAN, 3: DIRTY})

    assert (result["status"], result["detail"]) == ("FIXED", "ad text stripped from track(s) 3")
    assert run.extracted == [2, 3]
    assert [(t.id, t.replacement is not None) for t in run.plans[0] if t.kind == "subtitle"] == [(2, False), (3, True)]
    assert _contents(run.muxed[3]) == BODY and media.read_bytes() == b"MUXED"


def test_a_dirty_legacy_webvtt_track_beside_a_clean_one_is_the_only_one_replaced(tmp_path):
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, MAIN, LEGACY_VTT.copy() | {"index": 3}),
                            texts={2: CLEAN, 3: VTT_DIRTY})

    assert result["status"] == "FIXED" and list(run.muxed) == [3]


def test_a_clean_legacy_webvtt_track_alone_leaves_the_file_untouched(tmp_path):
    result, run, media = _strip(tmp_path, streams=(VIDEO, AUDIO, LEGACY_VTT), texts={2: VTT_CLEAN})

    assert result["status"] == "SKIP" and result["detail"].startswith("clean: no ad text in 1 text subtitle")
    assert run.extracted == [2] and run.plans == [] and media.read_bytes() == ORIGINAL


def test_an_unreadable_legacy_webvtt_track_fails_the_file(tmp_path):
    result, run, media = _strip(tmp_path, streams=(VIDEO, AUDIO, LEGACY_VTT), texts={2: VTT_DIRTY}, extract_ok=False)

    assert (result["status"], result["detail"]) == ("FAIL", "could not read subtitle track 2")
    _assert_untouched(tmp_path, media)


# --- track tags: mkvmerge does not carry them to a track made from a new file ---

def test_the_tags_of_a_replaced_track_travel_to_its_replacement_and_no_other_track_gets_a_file(tmp_path):
    result, run, _ = _strip(tmp_path, tags={2: {"SOURCE_ID": "abc", "CUSTOM": "keepme"}, 3: {"KEPT": "x"}})

    assert result["status"] == "FIXED" and sorted(run.tag_files) == [2]
    assert "SOURCE_ID" in run.tag_files[2] and "keepme" in run.tag_files[2] and "KEPT" not in run.tag_files[2]
    assert run.plans[0][3].replacement is None                        # track 3 is copied: mkvmerge keeps its tags


def test_a_replaced_track_without_tags_gets_no_tags_file(tmp_path):
    result, run, _ = _strip(tmp_path, tags={3: {"KEPT": "x"}})
    assert result["status"] == "FIXED" and run.tag_files == {}


@pytest.mark.parametrize("edit, which", [
    (lambda out: {u: t for u, t in out.items() if u != 5002}, 2),                                  # the replacement lost them
    (lambda out: {**out, 5002: [_tag(SOURCE_ID="other", CUSTOM="keepme")]}, 2),                    # or changed a value
    (lambda out: {u: t for u, t in out.items() if u != 1003}, 3),                                  # a copied track lost its
], ids=["replacement-lost-them", "value-changed", "copied-track-lost-them"])
def test_an_output_that_lost_or_changed_the_tags_of_a_track_is_never_swapped_in(tmp_path, edit, which):
    result, _, media = _strip(tmp_path, out_tags_edit=edit,
                              tags={2: {"SOURCE_ID": "abc", "CUSTOM": "keepme"}, 3: {"KEPT": "x"}})

    assert (result["status"], result["detail"]) == ("FAIL", f"verify: track {which} lost or changed its tags")
    _assert_untouched(tmp_path, media)


def test_tags_that_cannot_be_read_stop_the_file_before_the_remux_or_before_the_swap(tmp_path):
    result, run, media = _strip(tmp_path, tags_ok=False)
    assert (result["status"], result["detail"]) == ("FAIL", "mkvextract could not read the track tags")
    assert run.plans == []
    _assert_untouched(tmp_path, media)

    result, run, media = _strip(tmp_path, out_tags_edit=lambda out: None)
    assert (result["status"], result["detail"]) == ("FAIL", "verify: mkvextract could not read the track tags of the remuxed file")
    _assert_untouched(tmp_path, media)


@pytest.mark.parametrize("shared_uid, status", [(1002, "SKIP"), (1003, "FIXED")], ids=["replaced-track", "copied-track"])
def test_a_replaced_track_with_a_tag_that_also_targets_a_chapter_or_attachment_is_left_alone(tmp_path, shared_uid, status):
    """mkvmerge would give the new track that tag without its other target and nothing in the
    verification compares targets: the file keeps its ads. A copied track keeps its tags as they are."""
    result, run, media = _strip(tmp_path, tags={2: {"SOURCE_ID": "abc"}, 3: {"KEPT": "x"}}, shared_uids={shared_uid})

    assert result["status"] == status
    if status == "SKIP":
        assert result["detail"] == "track tags with chapter/edition/attachment targets; left alone"
        assert run.plans == [] and run.tag_files == {}
        _assert_untouched(tmp_path, media)
    else:
        assert len(run.plans) == 1


def test_a_dry_run_does_not_read_the_tags(tmp_path):
    result, _, _ = _strip(tmp_path, dry_run=True, tags_ok=False)
    assert result["status"] == "SKIP" and result["detail"].startswith("dry-run")


# --- nothing to do, or not now ---

def test_a_clean_file_is_not_written(tmp_path):
    result, run, media = _strip(tmp_path, texts={2: CLEAN, 3: CLEAN})
    before = media.stat().st_mtime_ns

    assert (result["status"], result["detail"]) == ("SKIP", "clean: no ad text in 2 text subtitle track(s)")
    assert run.plans == [] and media.read_bytes() == ORIGINAL and media.stat().st_mtime_ns == before
    assert cs.load_state(cs.STATE_FILE) == {} and "strip-ads clean" in _log(tmp_path)
    run.tag.assert_not_called()


def test_a_file_without_text_subtitles_is_clean_without_reading_anything(tmp_path):
    result, run, _ = _strip(tmp_path, streams=(VIDEO, AUDIO, PGS))
    assert result["status"] == "SKIP" and result["detail"].startswith("clean") and run.extracted == []


def test_playback_before_the_start_skips_without_reading_the_file(tmp_path):
    result, run, media = _strip(tmp_path, busy=(True,))

    assert result["status"] == "SKIP" and "playback" in result["detail"]
    assert run.extracted == [] and run.plans == [] and run.busy_calls == 1
    _assert_untouched(tmp_path, media)


def test_playback_that_starts_during_the_work_keeps_the_original(tmp_path):
    result, run, media = _strip(tmp_path, busy=(False, True), state={
        "size": 1, "mtime": 1, "v": cs.PIPELINE_VERSION, "status": "skip-tag"})

    assert result["status"] == "SKIP" and "original kept" in result["detail"]
    assert len(run.plans) == 1 and run.busy_calls == 2               # the mux ran, the swap did not
    _assert_untouched(tmp_path, media)
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())]["size"] == 1


def test_the_swap_gates_run_after_the_duration_probes_jellyfin_first_then_the_identity(tmp_path):
    """The swap helper probes both files for the duration guard; a gate run before that would leave
    a window for an import or a playback to start. normalize-audio's order: Jellyfin, then identity."""
    events = []
    real_identity, real_mutate = cs.file_identity, cs.mutate_state

    def _identity(p):
        events.append("identity")
        return real_identity(p)

    def _mutate(state_file, fn):
        events.append("state")
        return real_mutate(state_file, fn)

    with patch.object(cs, "file_identity", side_effect=_identity), patch.object(cs, "mutate_state", _mutate):
        result, _, _ = _strip(tmp_path, events=events)

    assert result["status"] == "FIXED"
    assert events == ["busy", "identity",            # the start gate
                      "probe-out", "probe-out",      # verification, then the duration guard
                      "state",                       # the entry of the new file: it takes the state lock and a rewrite
                      "busy", "identity"]            # the swap gates, last, right before the rename


def test_a_video_replaced_during_the_work_is_not_overwritten(tmp_path):
    result, _, media = _strip(tmp_path, mux_edit=lambda src: Path(src).write_bytes(b"A NEW RELEASE"))

    assert result["status"] == "SKIP" and "changed" in result["detail"]
    assert media.read_bytes() == b"A NEW RELEASE" and not list(media.parent.glob("*.tmp.mkv"))
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_file_that_is_not_consolidated_yet_is_left_to_the_normal_pass(tmp_path):
    result, run, media = _strip(tmp_path, fmt=_format(tagged=False))

    assert result["status"] == "SKIP" and "normal pass" in result["detail"]
    assert run.extracted == []
    _assert_untouched(tmp_path, media)


def test_a_file_whose_tag_write_failed_but_has_a_current_fixed_entry_is_processed(tmp_path):
    """The tag write can fail after a good pass; the state entry is then the only proof, and the normal
    pass would skip the file on that cache: the same proof the generated-upgrade check accepts."""
    def entry(media):
        size, mtime = cs.file_key(media)
        return {"size": size, "mtime": mtime, "v": cs.PIPELINE_VERSION, "status": "fixed", "normalized": True}

    result, run, media = _strip(tmp_path, fmt=_format(tagged=False), state=entry)

    assert result["status"] == "FIXED" and run.extracted == [2, 3]
    kept = cs.load_state(cs.STATE_FILE)[str(media.resolve())]
    assert kept["status"] == "fixed" and kept["normalized"] is True and (kept["size"], kept["mtime"]) == cs.file_key(media)
    run.tag.assert_not_called()


@pytest.mark.parametrize("entry", [
    {"status": "skip-tag"},                         # not "fixed"
    {"v": 0},                                       # an older pipeline version
    {"size": 1},                                    # the file changed since
    {"mtime": 1},
], ids=["skip-tag", "old-version", "size-differs", "mtime-differs"])
def test_an_untagged_file_without_a_matching_fixed_entry_is_left_to_the_normal_pass(tmp_path, entry):
    def state(media):
        size, mtime = cs.file_key(media)
        return {"size": size, "mtime": mtime, "v": cs.PIPELINE_VERSION, "status": "fixed"} | entry

    result, run, media = _strip(tmp_path, fmt=_format(tagged=False), state=state)

    assert result["status"] == "SKIP" and "normal pass" in result["detail"] and run.extracted == []
    _assert_untouched(tmp_path, media)


def test_only_mkv_files_are_handled(tmp_path):
    result, run, _ = _strip(tmp_path, name="Show S01E01.mp4")
    assert (result["status"], result["detail"]) == ("SKIP", "not an mkv") and run.busy_calls == 0


def test_dry_run_reports_what_would_be_stripped_and_writes_nothing(tmp_path):
    result, run, media = _strip(tmp_path, dry_run=True)

    assert result["status"] == "SKIP" and result["detail"] == "dry-run: would strip ad text from track(s) 2"
    assert run.plans == []
    _assert_untouched(tmp_path, media)


def test_a_file_locked_by_another_runner_is_skipped(tmp_path):
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(ORIGINAL)
    with cs.acquire_file_lock(media) as held:
        assert held
        result = cs.strip_ads_file(str(media))
    assert (result["status"], result["detail"]) == ("SKIP", "locked by other runner")


def test_the_entry_guards_of_the_normal_pass_apply(tmp_path):
    assert cs.strip_ads_file(str(tmp_path / "missing.mkv"))["status"] == "FAIL"
    leftover = tmp_path / "Show.mkv.consol.1.tmp.mkv"
    leftover.write_bytes(ORIGINAL)
    assert cs.strip_ads_file(str(leftover))["status"] == "SKIP"


def test_an_unexpected_error_is_a_failed_result_not_a_crash(tmp_path):
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(ORIGINAL)
    with patch.object(cs, "_strip_ads_locked", side_effect=RuntimeError("boom")):
        result = cs.strip_ads_file(str(media))
    assert result["status"] == "FAIL" and "RuntimeError: boom" in result["detail"]


# --- failures leave the file alone ---

def test_an_unreadable_track_fails_the_file_and_writes_nothing(tmp_path):
    result, run, media = _strip(tmp_path, extract_ok=False)

    assert (result["status"], result["detail"]) == ("FAIL", "could not read subtitle track 2")
    assert run.plans == []
    _assert_untouched(tmp_path, media)


def test_a_failed_mkvmerge_fails_the_file_and_cleans_up(tmp_path):
    result, _, media = _strip(tmp_path, mux_result=(False, "Error: disk full"))

    assert (result["status"], result["detail"]) == ("FAIL", "remux: Error: disk full")
    _assert_untouched(tmp_path, media)


def _track_edit(track_id, **props):
    def edit(ident):
        ident["tracks"] = [{**t, "properties": {**t["properties"], **props}} if t["id"] == track_id else t
                           for t in ident["tracks"]]
        return ident
    return edit


def _without_track(track_id):
    return lambda ident: {**ident, "tracks": [t for t in ident["tracks"] if t["id"] != track_id]}


def _with(**fields):
    return lambda ident: {**ident, **fields}


VERIFY_CASES = {
    "a-subtitle-track-is-missing": _without_track(3),
    "an-audio-track-is-missing": _without_track(1),
    "a-default-flag-changed": _track_edit(3, default_track=True),
    "a-forced-flag-was-lost": _track_edit(3, forced_track=False),
    "the-enabled-flag-changed": _track_edit(1, enabled_track=False),
    "an-accessibility-flag-was-lost-by-a-copied-track": _track_edit(3, flag_hearing_impaired=True),
    "the-language-changed": _track_edit(2, language_ietf="fr", language="fre"),
    "the-bcp47-language-was-narrowed": _track_edit(2, language_ietf="en"),
    "the-name-changed": _track_edit(2, track_name="Anglais"),
    "the-name-was-lost": _track_edit(2, track_name=None),
    "the-replaced-track-is-not-srt": _track_edit(2, codec_id="S_TEXT/ASS"),
    "a-copied-track-changed-codec": _track_edit(3, codec_id="S_TEXT/ASS"),
    "an-attachment-was-dropped": _with(attachments=[]),
    "chapters-were-dropped": _with(chapters=[]),
    "global-tags-were-dropped": _with(global_tags=[]),
}


@pytest.mark.parametrize("ident_edit", list(VERIFY_CASES.values()), ids=list(VERIFY_CASES))
def test_an_output_that_differs_from_the_source_beyond_the_ads_is_never_swapped_in(tmp_path, ident_edit):
    props = {2: {"language_ietf": "en-GB"}, 3: {"flag_hearing_impaired": False}}
    result, _, media = _strip(tmp_path, ident_edit=ident_edit, props=props)

    assert result["status"] == "FAIL" and result["detail"].startswith("verify: ")
    _assert_untouched(tmp_path, media)


def test_a_source_track_that_looks_odd_still_verifies_when_nothing_but_the_text_changed(tmp_path):
    """The comparison is source versus output, so a flag the source already has is no mismatch."""
    props = {2: {"language_ietf": "en-GB", "flag_text_descriptions": True}, 3: {"flag_hearing_impaired": True}}
    result, _, _ = _strip(tmp_path, props=props)
    assert result["status"] == "FIXED"


@pytest.mark.parametrize("info_edit, ident_edit, detail", [
    (lambda info: None, None, "verify: probe of the remuxed file failed"),
    (lambda info: {**info, "format": {**info["format"], "tags": {"NORMALIZED_AUDIO": "v1"}}}, None,
     "verify: the CONSOLIDATED_SUBS or NORMALIZED_AUDIO tag changed"),
    (lambda info: {**info, "format": {**info["format"], "tags": {"CONSOLIDATED_SUBS": f"v{cs.PIPELINE_VERSION}"}}},
     None, "verify: the CONSOLIDATED_SUBS or NORMALIZED_AUDIO tag changed"),
    (None, lambda ident: None, "verify: mkvmerge could not read the remuxed file"),
], ids=["output-not-probeable", "consolidated-tag-lost", "normalized-tag-lost", "output-not-identifiable"])
def test_an_output_ffprobe_or_mkvmerge_cannot_vouch_for_is_never_swapped_in(tmp_path, info_edit, ident_edit, detail):
    result, _, media = _strip(tmp_path, info_edit=info_edit, ident_edit=ident_edit)

    assert (result["status"], result["detail"]) == ("FAIL", detail)
    _assert_untouched(tmp_path, media)


def test_source_and_ffprobe_that_disagree_on_the_tracks_are_left_alone(tmp_path):
    ident = _ident([VIDEO, AUDIO, MAIN])                      # mkvmerge sees one subtitle fewer than ffprobe
    result, run, media = _strip(tmp_path, ident=ident)

    assert (result["status"], result["detail"]) == ("FAIL", "ffprobe and mkvmerge disagree on the tracks; left alone")
    assert run.extracted == []
    _assert_untouched(tmp_path, media)


def test_a_file_mkvmerge_cannot_identify_fails_before_any_work(tmp_path):
    result, run, media = _strip(tmp_path, ident={})

    assert (result["status"], result["detail"]) == ("FAIL", "mkvmerge could not identify the file")
    assert run.extracted == []
    _assert_untouched(tmp_path, media)


def test_a_file_with_other_track_types_is_left_alone(tmp_path):
    ident = _ident([VIDEO, AUDIO, MAIN, FORCED, PGS])
    ident["tracks"][4]["type"] = "buttons"
    result, run, _ = _strip(tmp_path, ident=ident)
    assert result["status"] == "SKIP" and "unsupported" in result["detail"] and run.extracted == []


def test_a_shortened_output_is_caught_by_the_duration_guard(tmp_path):
    result, _, media = _strip(tmp_path, out_duration="600.0")

    assert result["status"] == "FAIL" and result["detail"].startswith("duration verify: ")
    _assert_untouched(tmp_path, media)


# --- the video and audio must end where they did, whatever a subtitle cue did to the container ---

_REAL_ENDS = {0: 706.8, 1: 706.77}      # video, audio: the last cue (710.4 to 718.4 s) is an ad past both


def test_an_ad_cue_past_the_end_of_the_video_is_stripped_not_flagged_as_a_shortfall(tmp_path):
    """The real failure: the container is 718.4 s because of the cue, the remux without it 707.7 s,
    and both streams end where they did. The duration guard compares with where the media ends."""
    result, run, media = _strip(tmp_path, fmt=_format("718.381"), out_duration="707.7",
                                src_ends=lambda idx: _REAL_ENDS, out_ends=lambda idx: _REAL_ENDS)

    assert (result["status"], result["detail"]) == ("FIXED", "ad text stripped from track(s) 2")
    assert media.read_bytes() == b"MUXED"
    assert run.end_calls == [(False, [0, 1], 718.381),      # the source, before the remux, near its container end
                             (True, [0, 1], 706.8)]         # the output, near where the source's streams end



def test_a_container_that_starts_late_is_measured_from_its_start(tmp_path):
    """Packet ends are absolute (185 s) and the container duration counts from the start time (5 s):
    an intact 180 s remux is no shortfall."""
    ends = {0: 185.0, 1: 185.001}
    result, _, _ = _strip(tmp_path, fmt=_format("181.023", start_time="5.000000"), out_duration="180.024",
                          src_ends=lambda idx: ends, out_ends=lambda idx: ends)
    assert (result["status"], result["detail"]) == ("FIXED", "ad text stripped from track(s) 2")

def test_the_duration_guard_still_catches_an_output_shorter_than_the_media_it_replaces(tmp_path):
    result, _, media = _strip(tmp_path, fmt=_format("718.381"), out_duration="690.0",
                              src_ends=lambda idx: _REAL_ENDS, out_ends=lambda idx: _REAL_ENDS)

    assert (result["status"], result["detail"]) == (
        "FAIL", "duration verify: output is 690.0s, source 706.8s (over 7.1s shorter)")
    _assert_untouched(tmp_path, media)


def test_the_duration_guard_compares_with_the_latest_ending_stream(tmp_path):
    ends = {0: 700.0, 1: 706.77}
    result, _, _ = _strip(tmp_path, fmt=_format("718.381"), out_duration="698.0",
                          src_ends=lambda idx: ends, out_ends=lambda idx: ends)
    assert (result["status"], result["detail"]) == (
        "FAIL", "duration verify: output is 698.0s, source 706.8s (over 7.1s shorter)")


@pytest.mark.parametrize("out_ends, detail", [
    ({0: 700.0, 1: 706.77}, "verify: stream 0 ends at 700.000 s, source 706.800 s"),     # the video was cut short
    ({0: 706.8, 1: 700.0}, "verify: stream 1 ends at 700.000 s, source 706.770 s"),      # the audio was
    ({0: 706.86, 1: 706.77}, "verify: stream 0 ends at 706.860 s, source 706.800 s"),     # or runs on
    ({0: 5.0, 1: 706.77}, "verify: stream 0 ends at 5.000 s, source 706.800 s"),
], ids=["video-short", "audio-short", "video-long", "video-gutted"])
def test_an_output_whose_video_or_audio_ends_elsewhere_is_never_swapped_in(tmp_path, out_ends, detail):
    result, _, media = _strip(tmp_path, fmt=_format("718.381"), out_duration="707.7",
                              src_ends=lambda idx: _REAL_ENDS, out_ends=lambda idx: out_ends)

    assert (result["status"], result["detail"]) == ("FAIL", detail)
    _assert_untouched(tmp_path, media)


def test_a_stream_end_that_moves_less_than_a_packet_is_the_muxers_rounding(tmp_path):
    ends = {0: 706.84, 1: 706.73}
    result, _, _ = _strip(tmp_path, fmt=_format("718.381"), out_duration="707.7",
                          src_ends=lambda idx: _REAL_ENDS, out_ends=lambda idx: ends)
    assert result["status"] == "FIXED"


def test_streams_are_paired_by_position_when_the_output_numbers_them_differently(tmp_path):
    """The output's ffprobe indices need not equal the source's (here every one is shifted): the
    first video/audio stream of the output is compared with the first of the source."""
    def renumbered(info):
        return {**info, "streams": [{**s, "index": s["index"] + 10} for s in info["streams"]]}

    result, run, _ = _strip(tmp_path, info_edit=renumbered,
                            src_ends=lambda idx: dict(zip(idx, (706.8, 706.77))),
                            out_ends=lambda idx: dict(zip(idx, (706.8, 706.77))))

    assert result["status"] == "FIXED"
    assert [(is_out, idx) for is_out, idx, _ in run.end_calls] == [(False, [0, 1]), (True, [10, 11])]


def test_a_source_whose_stream_ends_cannot_be_measured_fails_before_the_remux(tmp_path):
    result, run, media = _strip(tmp_path, src_ends=lambda idx: None)

    assert (result["status"], result["detail"]) == ("FAIL", "could not measure the stream ends")
    assert run.plans == [] and len(run.end_calls) == 1
    _assert_untouched(tmp_path, media)


def test_a_source_without_video_or_audio_cannot_be_checked_and_is_not_rewritten(tmp_path):
    result, run, media = _strip(tmp_path, streams=({**MAIN, "index": 0},), texts={0: DIRTY})

    assert (result["status"], result["detail"]) == ("FAIL", "could not measure the stream ends")
    assert run.plans == []
    _assert_untouched(tmp_path, media)


def test_an_output_whose_stream_ends_cannot_be_measured_is_never_swapped_in(tmp_path):
    result, _, media = _strip(tmp_path, out_ends=lambda idx: None)

    assert (result["status"], result["detail"]) == (
        "FAIL", "verify: could not measure the stream ends of the remuxed file")
    _assert_untouched(tmp_path, media)


def test_an_output_with_a_different_number_of_video_and_audio_streams_is_never_swapped_in(tmp_path):
    def drop_audio(info):
        return {**info, "streams": [s for s in info["streams"] if s["codec_type"] != "audio"]}

    result, run, media = _strip(tmp_path, info_edit=drop_audio)

    assert (result["status"], result["detail"]) == ("FAIL", "verify: the number of video and audio streams changed")
    assert [c for c in run.end_calls if c[0]] == []
    _assert_untouched(tmp_path, media)


def test_only_real_video_and_audio_streams_are_measured_by_their_ffprobe_index(tmp_path):
    """Not the subtitles, the attachment or the cover art; the index is ffprobe's, not the track ID."""
    cover = _stream(5, "video", "mjpeg", attached_pic=1)
    streams = [{**ATTACHMENT, "index": 0}, {**VIDEO, "index": 1}, {**AUDIO, "index": 2}, {**MAIN, "index": 3},
               {**PGS, "index": 4}, cover]
    result, run, _ = _strip(tmp_path, streams=streams, texts={3: DIRTY},
                            ident=_ident([s for s in streams if s["index"] != 5]))

    assert result["status"] == "FIXED"
    assert [(is_out, idx) for is_out, idx, _ in run.end_calls] == [(False, [1, 2]), (True, [1, 2])]


@pytest.mark.parametrize("kwargs", [
    {"dry_run": True},
    {"texts": {s["index"]: CLEAN for s in (VIDEO, AUDIO, MAIN, FORCED, PGS)}},
    {"busy": (True,)},
], ids=["dry-run", "clean", "playback"])
def test_nothing_is_measured_when_nothing_will_be_rewritten(tmp_path, kwargs):
    result, run, _ = _strip(tmp_path, **kwargs)

    assert result["status"] == "SKIP"
    assert run.end_calls == []


# --- the state entry is written before the swap ---

def _untagged_entry(media):
    size, mtime = cs.file_key(media)
    return {"size": size, "mtime": mtime, "v": cs.PIPELINE_VERSION, "status": "fixed", "normalized": True}


def _failing_state_writes(monkeypatch):
    real = cs.mutate_state

    def _mutate(state_file, fn):
        if state_file == cs.STATE_FILE:
            raise OSError("disk full")
        return real(state_file, fn)

    monkeypatch.setattr(cs, "mutate_state", _mutate)


def test_the_entry_of_the_new_file_exists_before_the_rename_so_the_watcher_never_sees_an_unknown_file(tmp_path, monkeypatch):
    real, seen = cs._expose_tag_normalize, {}

    def _spy(out, path, replacement, path_str, **kwargs):
        hook = kwargs["before_swap"]

        def _before():
            refusal = hook()
            seen["entry"] = cs.load_state(cs.STATE_FILE).get(str(path.resolve()))
            seen["media"] = path.read_bytes()
            return refusal

        return real(out, path, replacement, path_str, **{**kwargs, "before_swap": _before})

    monkeypatch.setattr(cs, "_expose_tag_normalize", _spy)
    result, _, media = _strip(tmp_path, fmt=_format(tagged=False), state=_untagged_entry)

    assert result["status"] == "FIXED"
    assert seen["media"] == ORIGINAL and seen["entry"]["size"] == 5       # the entry is the muxed output's, the swap not done
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())] == seen["entry"]


def test_an_untagged_file_keeps_its_original_when_its_entry_cannot_be_written(tmp_path, monkeypatch):
    """Its entry is the only proof it was processed: swapping without one would send the file through the
    whole pass again."""
    _failing_state_writes(monkeypatch)
    result, run, media = _strip(tmp_path, fmt=_format(tagged=False), state=_untagged_entry)

    assert (result["status"], result["detail"]) == ("FAIL", "state write failed, original kept")
    assert len(run.plans) == 1
    _assert_untouched(tmp_path, media)
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())] == _untagged_entry(media)


def test_a_tagged_file_is_swapped_even_if_its_entry_cannot_be_written(tmp_path, monkeypatch):
    _failing_state_writes(monkeypatch)
    result, _, media = _strip(tmp_path)

    assert result["status"] == "FIXED" and media.read_bytes() == b"MUXED"
    assert "WARNING: state update failed" in _log(tmp_path)


@pytest.mark.parametrize("tagged, prev", [(False, "entry"), (True, "entry"), (True, None)])
def test_a_rename_that_fails_puts_the_old_entry_back(tmp_path, monkeypatch, tagged, prev):
    def _boom(out, path, replacement, path_str, **kwargs):
        assert kwargs["before_swap"]() is None                             # the entry for the new file is in place
        assert cs.load_state(cs.STATE_FILE)[str(path.resolve())]["size"] == 5
        raise OSError("rename failed")

    monkeypatch.setattr(cs, "_expose_tag_normalize", _boom)
    result, _, media = _strip(tmp_path, fmt=_format(tagged=tagged), state=_untagged_entry if prev else None)

    assert result["status"] == "FAIL" and "rename failed" in result["detail"]
    _assert_untouched(tmp_path, media)
    state = cs.load_state(cs.STATE_FILE)
    assert state.get(str(media.resolve())) == (_untagged_entry(media) if prev else None)


@pytest.mark.parametrize("kwargs", [
    {"out_duration": "600.0"},                                         # the duration guard
    {"busy": (False, True)},                                           # playback started during the work
    {"mux_edit": lambda src: Path(src).write_bytes(b"A NEW RELEASE")},   # an import landed
], ids=["duration", "playback", "changed-video"])
def test_a_swap_that_is_refused_leaves_the_entry_as_it_was(tmp_path, kwargs):
    before = {}

    def state(media):
        before["entry"] = _untagged_entry(media)
        return before["entry"]

    result, _, media = _strip(tmp_path, fmt=_format(tagged=False), state=state, **kwargs)

    assert result["status"] in ("FAIL", "SKIP")
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())] == before["entry"]


class _BusyOnceWritten:
    """A `busy` script for `_strip`: idle until `written` is set, then playing."""
    written = False

    def __iter__(self):
        return self

    def __next__(self):
        return self.written


def _after_state_write(monkeypatch, action):
    """Run `action()` right after every write to the state file: the time in which a playback can start
    or an *arr import can land, between the entry being written and the rename."""
    real = cs.mutate_state

    def _mutate(state_file, fn):
        out = real(state_file, fn)
        if state_file == cs.STATE_FILE:
            action()
        return out

    monkeypatch.setattr(cs, "mutate_state", _mutate)


def test_playback_that_starts_while_the_entry_is_written_keeps_the_original_and_the_old_entry(tmp_path, monkeypatch):
    """The playback gate is the last thing before the rename, so it sees a start during the state write."""
    gate = _BusyOnceWritten()
    _after_state_write(monkeypatch, lambda: setattr(gate, "written", True))
    result, run, media = _strip(tmp_path, fmt=_format(tagged=False), state=_untagged_entry, busy=gate)

    assert result["status"] == "SKIP" and result["detail"] == "playback active or Jellyfin status unknown, original kept"
    assert len(run.plans) == 1
    _assert_untouched(tmp_path, media)
    assert cs.load_state(cs.STATE_FILE)[str(media.resolve())] == _untagged_entry(media)


def test_a_video_replaced_while_the_entry_is_written_is_not_overwritten_and_keeps_the_old_entry(tmp_path, monkeypatch):
    """The identity gate is the last thing before the rename, so it sees an import during the state write."""
    media = tmp_path / "Show S01E01.mkv"
    _after_state_write(monkeypatch, lambda: media.write_bytes(b"A NEW RELEASE"))
    result, _, media = _strip(tmp_path, fmt=_format(tagged=False), state=_untagged_entry)

    assert (result["status"], result["detail"]) == ("SKIP", "the video changed, original kept")
    assert media.read_bytes() == b"A NEW RELEASE" and not list(media.parent.glob("*.tmp.mkv"))
    assert list((tmp_path / "scratch").iterdir()) == []
    entry = cs.load_state(cs.STATE_FILE)[str(media.resolve())]
    assert entry["size"] != 5 and entry["status"] == "fixed" and entry["normalized"] is True   # not the muxed output's


# --- the command line ---

def _main(monkeypatch, files, results, *flags):
    calls = []

    def _fake(path, dry_run=False):
        calls.append((path, dry_run))
        return {"path": path, "status": results[Path(path).name], "detail": "d"}

    monkeypatch.setattr(cs, "strip_ads_file", _fake)
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", "--strip-ads", *files, *flags])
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


@pytest.mark.parametrize("mode", ["target", "scan", "sweep-only", "empty-scan", "empty-sweep-only", "empty-target"])
def test_strip_ads_is_not_combined_with_another_mode(tmp_path, monkeypatch, capsys, mode):
    here = str(tmp_path)
    others = {"target": [here], "scan": ["--scan", here], "sweep-only": ["--sweep-only", here],
              "empty-scan": ["--scan", ""], "empty-sweep-only": ["--sweep-only", ""], "empty-target": [""]}[mode]
    calls = []
    for name in ("strip_ads_file", "process_file", "sweep_orphans"):      # none may run, least of all a sweep
        monkeypatch.setattr(cs, name, lambda *a, _name=name, **k: calls.append(_name))
    monkeypatch.setattr(sys, "argv", ["consolidate-subs.py", *others, "--strip-ads", "a.mkv"])

    with pytest.raises(SystemExit) as exc:
        cs.main()

    assert exc.value.code == 2 and calls == []
    assert "--strip-ads" in capsys.readouterr().err


# --- the cleaning step shared by every text path ---

def test_the_pipeline_cleaning_step_logs_what_it_removed(tmp_path):
    out = cs._clean_text(DIRTY, "main subtitle of /x/Show.mkv")

    assert _contents(out) == BODY
    assert "ad-strip: main subtitle of /x/Show.mkv: removed 2:" in _log(tmp_path)
    cs._clean_text(CLEAN, "nothing here")
    assert "nothing here" not in _log(tmp_path)


def test_a_long_removal_list_is_summarised_in_the_log(tmp_path):
    cs._log_ads_stripped("track 2", [f"credit {i}" for i in range(12)])
    line = _log(tmp_path).strip()
    assert "removed 12:" in line and "credit 7" in line and "credit 8" not in line and line.endswith("(+4 more)")
