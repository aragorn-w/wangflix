"""Tests for media_stack.mux.remux, the mkvmerge argv builder.

No real mkvmerge: subprocess.run is mocked. The full consolidate-subs call
(eng_srt given, cleanup_flags omitted) must keep building the exact same argv.
"""

import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_stack.mux import (
    SubtitleReplacement, TrackPlan, add_dub_subtitle, extract_webvtt, identify, mkvmerge_remux_simple,
    plan_from_identify, read_track_tags, remux, remux_timeout_s, replace_subtitle_tracks, shared_tag_track_uids,
    tag_signature, write_tags_file,
)


def _ok_result():
    return MagicMock(returncode=0, stdout="", stderr="")


@pytest.fixture
def files(tmp_path):
    """(src, dst): dst is pre-sized so remux's post-check passes."""
    src = tmp_path / "src.mkv"
    src.write_bytes(b"x" * 1000)
    dst = tmp_path / "out.tmp.mkv"
    dst.write_bytes(b"x" * 2_000_000)
    return src, dst


def _argv(files, *args, **kwargs):
    """The mkvmerge argv `remux(src, dst, *args, **kwargs)` runs; asserts it reports success."""
    with patch("media_stack.mux.subprocess.run", return_value=_ok_result()) as run:
        ok, _ = remux(*files, *args, **kwargs)
    assert ok is True
    return run.call_args.args[0]


def test_remux_full_path_argv_unchanged(files, tmp_path):
    """Pins the exact mkvmerge argv for the full mux (external English srt + forced srt)."""
    src, dst = files
    eng_srt = tmp_path / "main.srt"
    forced_srt = tmp_path / "forced.srt"

    assert _argv(files, [0], [2, 1], eng_srt, forced_srt) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:yes",
        "--audio-tracks", "2,1",
        "--default-track", "2:yes", "--default-track", "1:no",
        "--no-subtitles",
        str(src),
        "--language", "0:eng", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", str(eng_srt),
        "--language", "0:eng", "--track-name", "0:Forced",
        "--default-track", "0:no", "--forced-track", "0:yes", str(forced_srt),
    ]


def test_remux_dub_srt_sits_between_the_main_and_the_forced_track(files, tmp_path):
    """Main "English" (default), then "English (dub)" (neither default nor forced), then "Forced";
    without `dub_srt` the pinned argv above is unchanged."""
    src, dst = files
    eng_srt, dub_srt, forced_srt = tmp_path / "main.srt", tmp_path / "dub.srt", tmp_path / "forced.srt"

    assert _argv(files, [0], [2, 1], eng_srt, forced_srt, dub_srt=dub_srt) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:yes",
        "--audio-tracks", "2,1",
        "--default-track", "2:yes", "--default-track", "1:no",
        "--no-subtitles",
        str(src),
        "--language", "0:eng", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", str(eng_srt),
        "--language", "0:eng", "--track-name", "0:English (dub)",
        "--default-track", "0:no", "--forced-track", "0:no", str(dub_srt),
        "--language", "0:eng", "--track-name", "0:Forced",
        "--default-track", "0:no", "--forced-track", "0:yes", str(forced_srt),
    ]


def test_add_dub_subtitle_copies_the_source_untouched_and_appends_one_track(files, tmp_path):
    """No track selectors or flags for the source, so every track, attachment and tag survives."""
    src, dst = files
    dub_srt = tmp_path / "dub.srt"
    with patch("media_stack.mux.subprocess.run", return_value=_ok_result()) as run:
        assert add_dub_subtitle(src, dst, dub_srt) == (True, "ok")
    assert run.call_args.args[0] == [
        "mkvmerge", "--quiet", "--output", str(dst), str(src),
        "--language", "0:eng", "--track-name", "0:English (dub)",
        "--default-track", "0:no", "--forced-track", "0:no", str(dub_srt),
    ]


def test_add_dub_subtitle_reports_a_mkvmerge_error(files, tmp_path):
    src, dst = files
    failed = MagicMock(returncode=2, stdout="", stderr="Error: bad file\n")
    with patch("media_stack.mux.subprocess.run", return_value=failed):
        assert add_dub_subtitle(src, dst, tmp_path / "dub.srt") == (False, "Error: bad file")


def test_remux_kept_source_subs_stream_copies_them_ahead_of_the_external_srt(files, tmp_path):
    """The full path can keep a source subtitle (an embedded forced track whose
    text could not be read) unchanged, with explicit flags; video and audio are
    exactly the full path's, and without it the argv is the pinned one."""
    src, dst = files
    eng_srt = tmp_path / "main.srt"

    assert _argv(files, [0], [1], eng_srt, None,
                 kept_source_subs={3: {"default": False, "forced": True}}) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:yes",
        "--audio-tracks", "1", "--default-track", "1:yes",
        "--subtitle-tracks", "3", "--default-track", "3:no", "--forced-track", "3:yes",
        str(src),
        "--language", "0:eng", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", str(eng_srt),
    ]


def test_remux_eng_track_name_defaults_to_english_and_can_be_overridden(files, tmp_path):
    """`eng_track_name` only renames the re-attached English subtitle; the default argv is unchanged."""
    eng_srt = tmp_path / "main.srt"

    default_argv = _argv(files, [0], [1], eng_srt, None)
    generated_argv = _argv(files, [0], [1], eng_srt, None, eng_track_name="English (generated)")

    assert default_argv[default_argv.index("--track-name") + 1] == "0:English"
    assert generated_argv[generated_argv.index("--track-name") + 1] == "0:English (generated)"
    renamed = [a if a != "0:English (generated)" else "0:English" for a in generated_argv]
    assert renamed == default_argv


@pytest.mark.parametrize("kwargs, subtitle_args", [
    pytest.param({"keep_subtitle_indices": [2, 5]}, ["--subtitle-tracks", "2,5"], id="keeps-source-subtitle-tracks"),
    pytest.param({}, ["--no-subtitles"], id="nothing-to-keep-drops-all"),
])
def test_remux_cleanup_mode_subtitle_selection(files, kwargs, subtitle_args):
    """eng_srt=None (cleanup mode): kept source subtitle indices go via --subtitle-tracks, else --no-subtitles."""
    src, dst = files
    assert _argv(files, [0], [1], None, None, **kwargs) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:yes",
        "--audio-tracks", "1", "--default-track", "1:yes",
        *subtitle_args,
        str(src),
    ]


def test_remux_cleanup_flags_no_defaults_anywhere_emits_explicit_no(files):
    """A source with no default flag anywhere still gets an explicit default=no per kept track
    (mkvmerge auto-picks a default per type otherwise)."""
    src, dst = files
    cleanup_flags = {
        0: {"default": False},                    # video
        1: {"default": False},                    # audio
        2: {"default": False},                     # audio
        3: {"default": False, "forced": False},   # subtitle
    }

    assert _argv(files, [0], [1, 2], None, None,
                 keep_subtitle_indices=[3], cleanup_flags=cleanup_flags) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:no",
        "--audio-tracks", "1,2",
        "--default-track", "1:no", "--default-track", "2:no",
        "--subtitle-tracks", "3",
        "--default-track", "3:no", "--forced-track", "3:no",
        str(src),
    ]


def test_remux_cleanup_flags_confident_pick_changes_only_audio_defaults(files):
    """A confident audio pick (id=2) changes only the audio defaults; video and subtitle flags mirror the source."""
    src, dst = files
    cleanup_flags = {
        0: {"default": True},                      # video: source default=yes, preserved
        1: {"default": False},                     # audio: was wrongly default -- now no
        2: {"default": True},                       # audio: the confident pick -- now yes
        3: {"default": False, "forced": True},      # subtitle: forced, not default (source)
    }

    assert _argv(files, [0], [1, 2], None, None,
                 keep_subtitle_indices=[3], cleanup_flags=cleanup_flags) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:yes",
        "--audio-tracks", "1,2",
        "--default-track", "1:no", "--default-track", "2:yes",
        "--subtitle-tracks", "3",
        "--default-track", "3:no", "--forced-track", "3:yes",
        str(src),
    ]


def test_remux_upgrade_mode_explicit_av_flags_with_an_external_english_srt(files, tmp_path):
    """The generated -> real upgrade passes an external English srt and cleanup_flags:
    video/audio carry explicit default and forced, source subtitles are dropped, the new srt is default."""
    src, dst = files
    eng, forced = tmp_path / "eng.srt", tmp_path / "forced.srt"
    flags = {
        0: {"default": True, "forced": False},   # video
        3: {"default": False, "forced": False},  # second video
        1: {"default": False, "forced": False},  # audio, no default anywhere
        2: {"default": False, "forced": True},   # audio flagged forced
    }

    assert _argv(files, [0, 3], [1, 2], eng, forced, cleanup_flags=flags) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0,3",
        "--default-track", "0:yes", "--forced-track", "0:no",
        "--default-track", "3:no", "--forced-track", "3:no",
        "--audio-tracks", "1,2",
        "--default-track", "1:no", "--forced-track", "1:no",
        "--default-track", "2:no", "--forced-track", "2:yes",
        "--no-subtitles", str(src),
        "--language", "0:eng", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", str(eng),
        "--language", "0:eng", "--track-name", "0:Forced",
        "--default-track", "0:no", "--forced-track", "0:yes", str(forced),
    ]


def test_remux_upgrade_mode_keeps_source_subtitles_then_appends_the_new_main(files, tmp_path):
    """The upgrade keeps source forced English tracks via --subtitle-tracks with their exact
    flags; mkvmerge writes them first and the external srt after (checked against real mkvmerge)."""
    src, dst = files
    eng = tmp_path / "eng.srt"
    flags = {
        0: {"default": True, "forced": False},
        1: {"default": True, "forced": False},
        3: {"default": False, "forced": True},   # a forced PGS
        4: {"default": True, "forced": True},    # another, with its own (odd) flags
    }

    assert _argv(files, [0], [1], eng, None, keep_subtitle_indices=[3, 4], cleanup_flags=flags) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--video-tracks", "0", "--default-track", "0:yes", "--forced-track", "0:no",
        "--audio-tracks", "1", "--default-track", "1:yes", "--forced-track", "1:no",
        "--subtitle-tracks", "3,4",
        "--default-track", "3:no", "--forced-track", "3:yes",
        "--default-track", "4:yes", "--forced-track", "4:yes",
        str(src),
        "--language", "0:eng", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", str(eng),
    ]


def _replace_argv(files, tracks):
    src, dst = files
    with patch("media_stack.mux.subprocess.run", return_value=_ok_result()) as run:
        assert replace_subtitle_tracks(src, dst, tracks) == (True, "ok")
    return run.call_args.args[0]


def test_replace_subtitle_tracks_swaps_one_track_in_place_and_keeps_the_rest(files, tmp_path):
    """Video, audio and the untouched subtitles are copied with explicit default/forced flags;
    the replaced subtitle keeps its language, name and flags, and its place in the order."""
    src, dst = files
    clean = tmp_path / "clean.srt"
    tracks = [
        TrackPlan(0, "video", True),
        TrackPlan(1, "audio", True),
        TrackPlan(2, "audio", False),
        TrackPlan(3, "subtitle", True, False, SubtitleReplacement(clean, "eng", "English", True, False)),
        TrackPlan(4, "subtitle", False, True),
    ]

    assert _replace_argv(files, tracks) == [
        "mkvmerge", "--quiet", "--output", str(dst),
        "--subtitle-tracks", "4",
        "--default-track", "0:yes", "--default-track", "1:yes", "--default-track", "2:no",
        "--default-track", "4:no", "--forced-track", "4:yes",
        "--track-order", "0:0,0:1,0:2,1:0,0:4",
        str(src),
        "--language", "0:eng", "--sub-charset", "0:UTF-8", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", str(clean),
    ]


def test_replace_subtitle_tracks_with_two_replacements_and_no_kept_subtitle(files, tmp_path):
    a, b = tmp_path / "a.srt", tmp_path / "b.srt"
    tracks = [
        TrackPlan(0, "video", True),
        TrackPlan(1, "subtitle", False, True,
                  SubtitleReplacement(b, "fr-CA", None, False, True,
                                      ("flag_hearing_impaired", "flag_commentary"), enabled=False)),
        TrackPlan(2, "subtitle", True, False, SubtitleReplacement(a, "und", "Dub", True, False)),
    ]
    argv = _replace_argv(files, tracks)

    assert "--no-subtitles" in argv and "--subtitle-tracks" not in argv
    assert argv[argv.index("--track-order") + 1] == "0:0,1:0,2:0"      # file IDs follow the argv order
    tail = argv[argv.index(str(files[0])) + 1:]
    assert tail == [
        "--language", "0:fr-CA", "--sub-charset", "0:UTF-8",           # no name: none is invented
        "--default-track", "0:no", "--forced-track", "0:yes", "--track-enabled-flag", "0:no",
        "--hearing-impaired-flag", "0:yes", "--commentary-flag", "0:yes", str(b),
        "--language", "0:und", "--sub-charset", "0:UTF-8", "--track-name", "0:Dub",
        "--default-track", "0:yes", "--forced-track", "0:no", str(a),
    ]


def test_an_ass_replacement_is_passed_to_mkvmerge_as_it_is_with_the_same_declared_charset(files, tmp_path):
    """mkvmerge reads ASS/SSA by content: the same argv as for an SRT, with the `.ass` file."""
    src, dst = files
    clean = tmp_path / "clean.ass"
    argv = _replace_argv(files, [TrackPlan(0, "video", True),
                                 TrackPlan(1, "subtitle", True, False, SubtitleReplacement(clean, "jpn", "Signs", True, False))])

    assert argv[argv.index(str(src)) + 1:] == [
        "--language", "0:jpn", "--sub-charset", "0:UTF-8", "--track-name", "0:Signs",
        "--default-track", "0:yes", "--forced-track", "0:no", str(clean)]


def _identified():
    """`mkvmerge -J` of a file with video, audio, an English-GB text-descriptions subtitle (default) and a
    forced subtitle."""
    return {"tracks": [
        {"id": 0, "type": "video", "properties": {"default_track": True}},
        {"id": 1, "type": "audio", "properties": {"default_track": True}},
        {"id": 2, "type": "subtitles", "properties": {
            "default_track": True, "enabled_track": True, "language": "eng", "language_ietf": "en-GB",
            "track_name": "English", "flag_text_descriptions": True}},
        {"id": 3, "type": "subtitles", "properties": {"forced_track": True, "language": "ger"}},
    ]}


def test_the_plan_replaces_the_chosen_subtitles_and_keeps_their_properties(tmp_path):
    srt = tmp_path / "new.srt"
    plan = plan_from_identify(_identified(), {2: srt})

    assert plan == [
        TrackPlan(0, "video", True), TrackPlan(1, "audio", True),
        TrackPlan(2, "subtitle", True, False, SubtitleReplacement(
            srt, "en-GB", "English", True, False, ("flag_text_descriptions",), True)),
        TrackPlan(3, "subtitle", False, True)]
    again = plan_from_identify(_identified(), {3: srt})[3].replacement
    assert (again.language, again.name, again.enabled) == ("ger", None, True)      # no BCP 47 tag: the legacy code


def test_the_plan_refuses_a_track_type_it_cannot_copy_faithfully():
    ident = {"tracks": [{"id": 0, "type": "buttons", "properties": {}}]}
    with pytest.raises(ValueError):
        plan_from_identify(ident, {})


def test_identify_parses_mkvmerge_json_and_fails_soft(tmp_path):
    ok = MagicMock(returncode=0, stdout='{"tracks": []}', stderr="")
    with patch("media_stack.mux.subprocess.run", return_value=ok) as run:
        assert identify(tmp_path / "a.mkv") == {"tracks": []}
    assert run.call_args.args[0] == ["mkvmerge", "-J", str(tmp_path / "a.mkv")]
    for bad in (MagicMock(returncode=2, stdout="", stderr="x"), MagicMock(returncode=0, stdout="not json", stderr=""),
                MagicMock(returncode=0, stdout="[1]", stderr="")):
        with patch("media_stack.mux.subprocess.run", return_value=bad):
            assert identify(tmp_path / "a.mkv") is None
    with patch("media_stack.mux.subprocess.run", side_effect=subprocess.TimeoutExpired("mkvmerge", 1)):
        assert identify(tmp_path / "a.mkv") is None


def test_replace_subtitle_tracks_copies_chapters_attachments_and_tags_by_default(files, tmp_path):
    argv = _replace_argv(files, [TrackPlan(0, "video", True), TrackPlan(
        1, "subtitle", True, False, SubtitleReplacement(tmp_path / "c.srt", "eng", "English", True, False))])
    for refusal in ("--no-chapters", "--no-attachments", "--no-global-tags", "--no-track-tags"):
        assert refusal not in argv


@pytest.mark.parametrize("rc, size, expected", [
    (2, 2_000_000, (False, "Error: bad file")),
    (0, 10, (False, "output too small")),
    (1, 2_000_000, (True, "ok")),                                      # 1 = warnings only
], ids=["hard-error", "tiny-output", "warnings-only"])
def test_replace_subtitle_tracks_reports_failures(files, tmp_path, rc, size, expected):
    src, dst = files
    dst.write_bytes(b"x" * size)
    result = MagicMock(returncode=rc, stdout="", stderr="Error: bad file")
    plan = [TrackPlan(0, "subtitle", True, False, SubtitleReplacement(tmp_path / "c.srt", "eng", None, True, False))]
    with patch("media_stack.mux.subprocess.run", return_value=result):
        assert replace_subtitle_tracks(src, dst, plan) == expected


def test_replace_subtitle_tracks_reports_a_timeout(files, tmp_path):
    src, dst = files
    plan = [TrackPlan(0, "subtitle", True, False, SubtitleReplacement(tmp_path / "c.srt", "eng", None, True, False))]
    with patch("media_stack.mux.subprocess.run", side_effect=subprocess.TimeoutExpired("mkvmerge", 1)):
        assert replace_subtitle_tracks(src, dst, plan) == (False, "mkvmerge timeout")


def test_a_replacement_with_tags_gets_them_through_the_tags_option_of_its_own_file(files, tmp_path):
    clean, tags = tmp_path / "clean.srt", tmp_path / "tags.xml"
    argv = _replace_argv(files, [TrackPlan(0, "video", True), TrackPlan(
        1, "subtitle", True, False, SubtitleReplacement(clean, "eng", "English", True, False, tags_file=tags))])

    assert argv[argv.index(str(files[0])) + 1:] == [
        "--language", "0:eng", "--sub-charset", "0:UTF-8", "--track-name", "0:English",
        "--default-track", "0:yes", "--forced-track", "0:no", "--tags", f"0:{tags}", str(clean)]


def test_the_plan_hands_each_replaced_subtitle_its_tags_file(tmp_path):
    srt, tags = tmp_path / "new.srt", tmp_path / "tags.xml"
    plan = plan_from_identify(_identified(), {2: srt, 3: srt}, {2: tags})
    assert [t.replacement.tags_file if t.replacement else "-" for t in plan] == ["-", "-", tags, None]


# `mkvextract SRC tags -`, as mkvmerge 65 writes it: a BOM, one tag for the whole file, one per track
_TAGS_XML = """\ufeff<?xml version="1.0"?>
<!-- <!DOCTYPE Tags SYSTEM "matroskatags.dtd"> -->
<Tags>
  <Tag><Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>ENCODER</Name><String>Lavf</String></Simple></Tag>
  <Tag><Targets><TargetTypeValue>50</TargetTypeValue><TrackUID>111</TrackUID></Targets>
    <Simple><Name>BPS</Name><String>16</String></Simple>
    <Simple><Name>DURATION</Name><String>00:00:05.000000000</String></Simple>
    <Simple><Name>_STATISTICS_TAGS</Name><String>BPS DURATION</String></Simple></Tag>
  <Tag><Targets><TargetTypeValue>30</TargetTypeValue><TrackUID>222</TrackUID></Targets>
    <Simple><Name>SOURCE_ID</Name><String>abc</String><TagLanguageIETF>und</TagLanguageIETF></Simple>
    <Simple><Name>CUSTOM</Name><String>keep</String><Simple><Name>NESTED</Name><String>n</String></Simple></Simple>
    <Simple><Name>NUMBER_OF_FRAMES</Name><String>3</String></Simple></Tag>
  <Tag><Targets><TrackUID>222</TrackUID><TrackUID>333</TrackUID></Targets>
    <Simple><Name>SHARED</Name><String>yes</String></Simple></Tag>
</Tags>
"""


def _extracted(xml=_TAGS_XML, rc=0):
    return MagicMock(returncode=rc, stdout=xml.encode("utf-8"), stderr=b"")


def test_track_tags_are_read_by_track_uid_without_the_statistics_tags_or_the_uid_targets(tmp_path):
    with patch("media_stack.mux.subprocess.run", return_value=_extracted()) as run:
        tags = read_track_tags(tmp_path / "a.mkv")

    assert run.call_args.args[0] == ["mkvextract", str(tmp_path / "a.mkv"), "tags", "-"]
    assert sorted(tags) == [222, 333]          # track 111 has only mkvmerge's statistics, the file-level tag no track
    assert [(t.findtext("Targets/TargetTypeValue"), [x.findtext("Name") for x in t.findall("Simple")])
            for t in tags[222]] == [("30", ["SOURCE_ID", "CUSTOM"]), (None, ["SHARED"])]
    assert not [e for t in tags[222] + tags[333] for e in t.iter("TrackUID")]
    assert len(tags[333]) == 1                 # a tag that targets two tracks is listed under each


def test_a_file_with_no_tags_reads_as_none_and_unreadable_tags_fail(tmp_path):
    with patch("media_stack.mux.subprocess.run", return_value=_extracted("")):
        assert read_track_tags(tmp_path / "a.mkv") == {}
    for bad in (_extracted(rc=2), _extracted("<Tags><Tag>")):
        with patch("media_stack.mux.subprocess.run", return_value=bad):
            assert read_track_tags(tmp_path / "a.mkv") is None
    with patch("media_stack.mux.subprocess.run", side_effect=subprocess.TimeoutExpired("mkvextract", 1)):
        assert read_track_tags(tmp_path / "a.mkv") is None


_SHARED_TAGS_XML = """<?xml version="1.0"?>
<Tags>
  <Tag><Targets><TrackUID>111</TrackUID></Targets><Simple><Name>PLAIN</Name><String>a</String></Simple></Tag>
  <Tag><Targets><TrackUID>222</TrackUID><ChapterUID>9</ChapterUID></Targets>
    <Simple><Name>WITH_CHAPTER</Name><String>b</String></Simple></Tag>
  <Tag><Targets><TrackUID>333</TrackUID><TrackUID>334</TrackUID><EditionUID>8</EditionUID></Targets>
    <Simple><Name>WITH_EDITION</Name><String>c</String></Simple></Tag>
  <Tag><Targets><AttachmentUID>7</AttachmentUID><TrackUID>444</TrackUID></Targets>
    <Simple><Name>WITH_ATTACHMENT</Name><String>d</String></Simple></Tag>
  <Tag><Targets><ChapterUID>5</ChapterUID></Targets><Simple><Name>CHAPTER_ONLY</Name><String>e</String></Simple></Tag>
</Tags>
"""


def test_the_tracks_with_a_tag_that_also_targets_a_chapter_edition_or_attachment_are_found(tmp_path):
    with patch("media_stack.mux.subprocess.run", return_value=_extracted(_SHARED_TAGS_XML)) as run:
        assert shared_tag_track_uids(tmp_path / "a.mkv") == {222, 333, 334, 444}
    assert run.call_args.args[0] == ["mkvextract", str(tmp_path / "a.mkv"), "tags", "-"]
    with patch("media_stack.mux.subprocess.run", return_value=_extracted(_TAGS_XML)):
        assert shared_tag_track_uids(tmp_path / "a.mkv") == set()       # track-only and file-level tags
    with patch("media_stack.mux.subprocess.run", return_value=_extracted("")):
        assert shared_tag_track_uids(tmp_path / "a.mkv") == set()
    for bad in (_extracted(rc=2), _extracted("<Tags><Tag>")):
        with patch("media_stack.mux.subprocess.run", return_value=bad):
            assert shared_tag_track_uids(tmp_path / "a.mkv") is None


def test_written_track_tags_read_back_the_same_and_compare_by_content_not_grouping(tmp_path):
    with patch("media_stack.mux.subprocess.run", return_value=_extracted()):
        tags = read_track_tags(tmp_path / "a.mkv")
    write_tags_file(tags[222], tmp_path / "t.xml")
    back = ET.parse(tmp_path / "t.xml").getroot()

    assert back.tag == "Tags" and len(back.findall("Tag")) == 2
    assert not list(back.iter("TrackUID"))
    assert tag_signature(list(back.findall("Tag"))) == tag_signature(tags[222])
    regrouped = [ET.fromstring("<Tag><Simple><Name>SHARED</Name><String>yes</String></Simple>"
                               "<Simple><Name>CUSTOM</Name><String>keep</String>"
                               "<Simple><Name>NESTED</Name><String>n</String></Simple></Simple>"
                               "<Simple><Name>SOURCE_ID</Name><String>abc</String></Simple></Tag>")]
    assert tag_signature(regrouped) == tag_signature(tags[222])      # language elements are not compared
    assert tag_signature([]) == () != tag_signature(tags[222])
    assert tag_signature(regrouped[:0] + [ET.fromstring(
        "<Tag><Simple><Name>SHARED</Name><String>no</String></Simple></Tag>")]) != tag_signature(tags[333])


def test_a_webvtt_track_is_extracted_by_mkvextract_to_the_given_file(tmp_path):
    src, dst = tmp_path / "a.mkv", tmp_path / "t.vtt"
    src.write_bytes(b"x")

    def _run(cmd, **kw):
        assert cmd == ["mkvextract", str(src), "tracks", f"3:{dst}"] and kw["timeout"] > 0
        dst.write_text("WEBVTT\n")
        return MagicMock(returncode=0, stdout=b"", stderr=b"")

    with patch("media_stack.mux.subprocess.run", side_effect=_run):
        assert extract_webvtt(src, 3, dst) is True
    dst.unlink()
    with patch("media_stack.mux.subprocess.run", return_value=MagicMock(returncode=2, stdout=b"", stderr=b"")):
        assert extract_webvtt(src, 3, dst) is False
    with patch("media_stack.mux.subprocess.run", return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")):
        assert extract_webvtt(src, 3, dst) is False          # nothing was written
    with patch("media_stack.mux.subprocess.run", side_effect=subprocess.TimeoutExpired("mkvextract", 1)):
        assert extract_webvtt(src, 3, dst) is False


def test_remux_timeout_formula():
    # 30-min floor, then 1 s per 15 MB on top of 20 min.
    assert remux_timeout_s(0) == 1800
    assert remux_timeout_s(30 * 10**9) == 3200
    assert remux_timeout_s(70 * 10**9) == 5866


def test_both_remux_paths_use_the_shared_timeout(tmp_path):
    src = tmp_path / "src.mkv"
    with src.open("wb") as fh:
        fh.truncate(30 * 10**9)                        # sparse: 30 GB apparent size
    dst = tmp_path / "out.mkv"
    seen = []

    def fake_run(cmd, *a, **kw):
        seen.append(kw["timeout"])
        dst.write_bytes(b"x" * 2_000_000)
        return _ok_result()

    with patch("media_stack.mux.subprocess.run", side_effect=fake_run):
        mkvmerge_remux_simple(src, dst)
        remux(src, dst, [0], [1], None, None)
    assert seen == [remux_timeout_s(30 * 10**9)] * 2 == [3200, 3200]


def _simple_remux_ok(src, dst):
    try:
        mkvmerge_remux_simple(src, dst)
    except RuntimeError:
        return False
    return True


@pytest.mark.parametrize("call", [
    lambda src, dst: remux(src, dst, [0], [1], None, None)[0],
    lambda src, dst: add_dub_subtitle(src, dst, dst.parent / "dub.srt")[0],
    lambda src, dst: replace_subtitle_tracks(src, dst, [TrackPlan(0, "subtitle", True, False, SubtitleReplacement(
        dst.parent / "c.srt", "eng", None, True, False))])[0],
    _simple_remux_ok,
    lambda src, dst: identify(src) is not None,
    lambda src, dst: extract_webvtt(src, 3, dst),
], ids=["remux", "add_dub_subtitle", "replace_subtitle_tracks", "mkvmerge_remux_simple", "identify", "extract_webvtt"])
def test_a_signal_killed_mkvtoolnix_process_is_never_a_success(files, call):
    """subprocess reports a signal death as a negative returncode (-9 for SIGKILL): the output may be
    truncated (here `dst` is a full-size file, so only the returncode can tell), never a success."""
    src, dst = files
    killed = MagicMock(returncode=-9, stdout='{"tracks": []}', stderr="")
    with patch("media_stack.mux.subprocess.run", return_value=killed):
        assert call(src, dst) is False
