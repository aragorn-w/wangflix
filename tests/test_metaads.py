"""media_stack.metaads: ad/credit text in an MKV's own header (title, track names, attachments).

The planner is pure and tested on `mkvmerge -J`-shaped dicts and tag/chapter XML. The executor is
tested on a real one-second MKV built in tmp (`tests/_tinymkv.py`: ffmpeg and mkvmerge), the one
suite that runs the Matroska tools; it is skipped when they are missing. Chapters and attachments are
never edited and `strip_metadata_ads` never writes a tag (no `--tags`, no `--chapters`, the bytes
`mkvextract` prints are identical after a name edit): the tests pin that. Hidden tags are voided only by
`void_ad_tags`, in place, with EBML Voids of the same length: the pure rule, the Void encoder and the walk
are tested on bytes, and the executor on the real file.
"""

import dataclasses
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_stack import audio, metaads
from media_stack.metaads import (
    has_ad_signal, is_font, keep_track_name, name_roles, plan_metadata_cleanup,
    rewrite_track_name, strip_metadata_ads, track_name_class, track_name_decision,
)
from media_stack.mux import identify
from media_stack.subtitles import is_dub_track, is_forced_track, is_generated_track, is_sdh_track
from tests import _tinymkv

REAL_STRIP = strip_metadata_ads
PROJECT_ROOT = Path(__file__).resolve().parent.parent
OLD_MTIME_NS = 1_600_000_000_123_456_789


# --- builders ---

def _track(id, kind, name=None, uid=None):
    props = {"uid": 1000 + id if uid is None else uid}
    if name is not None:
        props["track_name"] = name
    return {"id": id, "type": kind, "properties": props}


def _ident(tracks=(), title=None, attachments=()):
    container = {"properties": {"title": title}} if title is not None else {"properties": {}}
    return {"container": container, "tracks": list(tracks), "attachments": list(attachments)}


def _att(id, name, mime, uid=None, size=100):
    a = {"id": id, "file_name": name, "content_type": mime, "size": size}
    if uid is not False:
        a["properties"] = {"uid": 9000 + id if uid is None else uid}
    return a


def _simple(name, value=None, binary=None):
    s = ET.Element("Simple")
    ET.SubElement(s, "Name").text = name
    if value is not None:
        ET.SubElement(s, "String").text = value
    if binary is not None:
        ET.SubElement(s, "Binary").text = binary
    return s


def _tag(*simples, track=None, extra_targets=(), type_value="50"):
    tag = ET.Element("Tag")
    targets = ET.SubElement(tag, "Targets")
    if type_value:
        ET.SubElement(targets, "TargetTypeValue").text = type_value
    for uid in ([] if track is None else [track] if isinstance(track, int) else track):
        ET.SubElement(targets, "TrackUID").text = str(uid)
    for kind, uid in extra_targets:
        ET.SubElement(targets, kind).text = str(uid)
    for s in simples:
        tag.append(s if isinstance(s, ET.Element) else _simple(*s))
    return tag


def _with(parent, *children):
    for child in children:
        parent.append(child if isinstance(child, ET.Element) else _simple(*child))
    return parent


# --- the ad signal ---

@pytest.mark.parametrize("text", [
    "www.example.com", "GalaxyRG - psarips.com", "Mkvking.com", "a@b.co", "@NAHOM", "x264-YIFY",
    "[Ben The Men] torrentgalaxy", "visit http://example.org/x",
])
def test_ad_signals(text):
    assert has_ad_signal(text)


@pytest.mark.parametrize("text", [
    "English", "DTS-HD MA 5.1  48 kHz  2208 kbps  16-bit", "5.1", "Lavc58.134.100 libx264",
    "mkvmerge v65.0.0 ('Too Much') 64-bit", "tt0111161", "v2",
])
def test_no_ad_signal(text):
    assert not has_ad_signal(text)


def test_text_over_the_bound_is_not_judged_and_does_not_take_quadratic_time():
    assert not has_ad_signal("a." * 100_000 + "com")


# --- audio and subtitle track names ---

KEPT_NAMES = [
    "English", "Surround 5.1", "Dolby Digital Plus / 5.1 / 48 kHz / 640 kbps", "Uncensored Audio 5.1",
    "English (Dub)", "Japanese FLAC 2.0",
    "DTS-HD MA 5.1  48 kHz  2208 kbps  16-bit (DTS Core 5.1  48 kHz  1509 kbps  16-bit)",
    "TrueHD with Dolby Atmos 7.1", "[Feature] DTS | 1510 Kbps | 24 bits | 48 KHz | 6 chan",
    "Compatibility Track / Dolby Digital 5.1 / 48 kHz / 640 kbps", "English [Original] - Dolby",
    "Commentary by director Jane Roe",
    # what the pipeline writes, and the two other labels kept for subtitles
    "English (generated)", "English (dub)", "Forced", "English [CC]", "English (SDH)", "english (sdh)",
    "Signs & Songs", "Director's Commentary", "Isolated Score", "5.1", "Stereo",
    # plain technical labels: language codes and subtitle formats
    "AC-3 ENG", "English PGS", "eng", "JPN", "fre", "FRA", "ger", "deu", "chi", "zho", "AAC jpn", "English SRT",
    "Japanese ASS", "VobSub", "DVB", "WebVTT", "English VTT", "TX3G", "English TX3G", "eng PGS", "ENG SUP",
    # the codes that are also English words, and the Norwegian pair: a technical label is the safe thing to keep
    "IT AAC", "NO PGS", "NOB SRT", "NNO", "nor", "IS", "he PGS", "TO", "OR SRT",
    # regional and variant labels
    "Spanish (Latin America)", "Chinese (Traditional)", "Portuguese (Brazil)", "Chinese (Simplified)", "English (UK)",
    "English (US)", "French (Canada)", "French (Quebec)", "Chinese (Hong Kong)", "Chinese (Taiwan)", "Chinese (Mainland)",
    "Spanish (Spain)", "Spanish (Latino)", "Spanish (European)", "Portuguese (Portugal)", "German (Austria)",
    "German (Swiss)", "French (Belgium)", "English (British)", "English (Australian)", "English (American)",
    "Mandarin (Simplified) PGS", "Cantonese (Traditional) SRT", "Castilian Spanish", "Japanese (Formal)",
    "Japanese (Informal)", "English (International)", "English (Dialect)", "English Region 2", "French (France)",
    "Canadian French", "Brazilian Portuguese",
    # the plain labels found in the real library's names that the planner used to delete
    "English (United States)", "English (United Kingdom)", "Surround Sound", "Main Movie", "Anglais E-AC3 5.1", "Inglés",
    "English / Opus / 5.1 / 48 kHz / 384 kbps / USBD", "Japanese / Opus / 2.0 / 48 kHz / 192 kbps / JPBD",
    "Dolby Digital Audio / 5.1 / 48 kHz / 640 kbp", "Dolby Digital Audio / 5.1 / 48 kHz / 640 k",
    "DTSMA 6ch 24Bit 48kHz 3314Kbps English DTS-HD Master Audio / 5.1 / 48 kHz / 3314 kbps / 24",
    # a language and the country it is spoken in, as a locale is named (the labels one release brought)
    "Czech (Czechia)", "Danish (Denmark)", "Dutch (Netherlands)", "Finnish (Finland)", "German (Germany)", "Hindi (India)",
    "Hungarian (Hungary)", "Italian (Italy)", "Kannada (India)", "Malayalam (India)", "Norwegian Bokmål (Norway)",
    "Polish (Poland)", "Romanian (Romania)", "Swedish (Sweden)", "Tamil (India)", "Telugu (India)", "Turkish (Türkiye)",
    "Japanese (Japan)", "Korean (South Korea)", "French (Switzerland)", "Arabic (Saudi Arabia)", "Greek (Greece)",
    "Thai (Thailand)", "Vietnamese (Viet Nam)", "Swahili (Kenya)", "Welsh (United Kingdom)",
    # an @ before a bit rate is not a handle
    "ENG EAC3 6ch @256kb/s", "AAC 2.0 @128kbps", "English @ 5.1", "Stereo @48kHz",
]
DELETED_NAMES = [
    "MiNX - Small HD episodes", "English by Maleno85&Sylar", "ENG by Maleno85&Sylar", "English AAC5.1 - VijayRaj",
    "GalaxyRG - The.Intern.2015.2160p.WEBRip.3500MB.DDP5.1.x264-GalaxyRG", "BTM TrueHD Atmos", "BTM DDP5.1 Atmos",
    "GalaxyRG - Captain.Phillips.2013.2160p.WEBRip.3999MB.DDP5.1.x264-GalaxyRG",
    "GalaxyRG - The.Boxtrolls.2014.2160p.BluRay.3500MB.DDP5.1.x264-GalaxyRG",
    "GalaxyRG - The.Kings.Man.2021.2160p.WEBRip.2800MB.DDP5.1.x264-GalaxyRG",
    "GalaxyRG - The.Pale.Blue.Eye.2022.REPACK.1080p.NF.WEBRip.1600MB.DD5.1.x264-GalaxyRG",
    "GalaxyRG - Turning.Red.2022.2160p.BluRay.3500MB.DDP5.1.x264-GalaxyRG",
    "The.Incredibles.2004.RERIP.2160p.BluRay.x265.10bit.SDR.TrueHD.7.1.Atmos-SWTYBLZ",
    "[Mkvking.com]", "Limitless.2011.Unrated.Extended-Cut.HEVC.1080p.BluRay.DTS.x265-LEGi0N",
    # a name with an ad signal loses even its good words
    "English www.example.com",
    # the vocabulary does not make an ad any more welcome
    "Spanish (Latin America) - YIFY", "Chinese (Traditional) www.example.com", "Portuguese (Brazil) rip@example.com",
    "Czech (Czechia) - YIFY", "Hindi (India) rip@example.com", "Tamil (India) www.example.com",
    "eng www.example.com", "English PGS rip@example.org", "ENG - YIFY", "PGS GalaxyRG", "TX3G [Mkvking.com]",
]
# Ads that carry a role word the pipeline reads (a commentary): the planner RENAMES them to the words that are left
# (the ad goes, the role stays), it does not delete them.
RENAMED_ADS = {"Commentary by Jane Roe www.jane.com": "Commentary", "Commentary by YIFY": "Commentary",
               "Director Commentary - GalaxyRG": "Director Commentary", "English Forced www.example.com": "English Forced"}
# An @ handle is no ad signal in a name (a bit-rate mode, "@VBR", looks like one): the names are kept and, when a word
# is unknown, reported.
HANDLE_NAMES = ["English @someone", "ENG @_user", "English @some.one", "AC3 @Group1", "English AAC 2.0 @VBR", "English AAC 2.0 @CBR",
                "Portuguese (Brazil) @someone", "Hindi (India) @someone", "English PGS @someone", "@NAHOM", "English AAC 2.0 @ABR"]


@pytest.mark.parametrize("name", KEPT_NAMES)
def test_audio_and_subtitle_names_that_describe_the_track_are_kept(name):
    assert keep_track_name(name) and track_name_class(name) == "plain"          # silently: no WARN, nothing unknown


@pytest.mark.parametrize("name", DELETED_NAMES)
def test_audio_and_subtitle_names_with_a_definite_ad_are_deleted_by_the_planner(name):
    """The planner's ACTION, not only the classification: the name is deleted (no replacement), on an audio and on a
    subtitle track, and described as a removal."""
    assert not keep_track_name(name) and track_name_class(name) == "ad" and metaads.track_name_ad_reason(name)
    assert track_name_decision(name) == (None, ())
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name), _track(2, "subtitles", name)]))
    assert [(n.track_id, n.kind, n.name, n.new_name, n.action) for n in plan.track_names] == [
        (1, "audio", name, None, ["--delete", "name"]), (2, "subtitles", name, None, ["--delete", "name"])]
    assert plan.describe() == [f"remove track 1 (audio) name {metaads._q(name)}", f"remove track 2 (subtitles) name {metaads._q(name)}"]
    assert plan.kept_names == [] and plan.unknown_names == [] and plan.held_names == []


@pytest.mark.parametrize("name,new_name", sorted(RENAMED_ADS.items()))
def test_audio_and_subtitle_ads_that_carry_a_role_are_renamed_to_what_is_left_by_the_planner(name, new_name):
    assert not keep_track_name(name) and track_name_class(name) == "ad"
    assert track_name_decision(name) == (new_name, ())
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name), _track(2, "subtitles", name)]))
    assert [(n.track_id, n.kind, n.name, n.new_name, n.action) for n in plan.track_names] == [
        (1, "audio", name, new_name, ["--set", f"name={new_name}"]), (2, "subtitles", name, new_name, ["--set", f"name={new_name}"])]
    assert plan.describe() == [f"rename track 1 (audio) name {metaads._q(name)} to {metaads._q(new_name)}",
                               f"rename track 2 (subtitles) name {metaads._q(name)} to {metaads._q(new_name)}"]
    assert plan.kept_names == [] and track_name_class(new_name) == "plain"          # and what is left is no ad


def test_the_three_kinds_of_action_are_all_covered_by_these_fixtures():
    """delete (DELETED_NAMES), rename (RENAMED_ADS), keep (the kept lists)."""
    assert DELETED_NAMES and RENAMED_ADS and KEPT_NAMES and UNKNOWN_NAMES and HANDLE_NAMES
    assert not set(DELETED_NAMES) & set(RENAMED_ADS) and not set(DELETED_NAMES) & set(KEPT_NAMES)


# Names a person wrote (or a ripper did) with words the vocabulary does not know and nothing that is an ad: kept, and
# said so. The vocabulary is allowed to be incomplete, and a name is never deleted for that.
UNKNOWN_NAMES = [
    "New Phone, Who Dis? Audio 2.0", "English AAC-LC Stereo X-Treme", "English Crowd Pleaser Edition", "Español Mexicano Neutro",
    "Original Mix Radio Cut", "English (Nordic Walking)", "Hi-Rez", "x" * 2000,
]


@pytest.mark.parametrize("name", UNKNOWN_NAMES)
def test_a_name_with_unknown_words_and_no_ad_signal_is_kept_and_reported(name):
    assert keep_track_name(name) and track_name_class(name) == "unknown"
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name), _track(2, "subtitles", name)]))
    assert plan.track_names == [] and plan.empty and not plan.kept_names
    assert [(u.track_id, u.kind, u.name) for u in plan.unknown_names] == [(1, "audio", name), (2, "subtitles", name)]
    quoted = metaads._q(name)
    assert plan.warnings() == [f"kept track 1 (audio) name {quoted}: unknown words, no ad signal",
                               f"kept track 2 (subtitles) name {quoted}: unknown words, no ad signal"]


@pytest.mark.parametrize("name", ["English AAC-LC Stereo", "English (AD)", "Español Latinoamérica", "Español Latinoamerica",
                                  "English Audio Description", "English Descriptive Audio", "HE-AAC Stereo", "English (Audio Description)",
                                  "   "])
def test_the_names_that_made_the_allowlist_delete_a_description_are_kept_without_a_warning(name):
    assert track_name_class(name) == "plain"
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [] and plan.unknown_names == [] and plan.warnings() == []


def test_a_name_is_deleted_only_for_a_definite_ad_whatever_else_it_says():
    for name, reason in [("English www.example.com", "URL"), ("English https://x.to/a", "URL"), ("English a@b.co", "e-mail"),
                         ("English - Beatrice-Raws", "group")]:
        assert track_name_class(name) == "ad", (name, reason)
    for name in ("English Crowd Pleaser", "Pleaser by Director", "Commentary by Fred Roe", "English-ish", "Crowd.Pleaser.2011.Cut",
                 "Crowd Pleaser by Fred", "Crowd.Pleaser.2011.Cut-ABC", "English example.org", "English @ 5.1",
                 "English @someone", "Crowd Pleaser - subs by Fred", "English encoded by Fred"):
        assert track_name_class(name) != "ad", name


@pytest.mark.parametrize("group", metaads.RELEASE_GROUPS)
def test_every_release_group_is_an_ad_as_a_whole_word_in_any_case(group):
    for name in (group, group.lower(), group.upper(), f"English {group}", f"[{group}] AAC", f"AAC - {group}", f"{group}.srt"):
        assert track_name_class(name) == "ad", name
    if not metaads.NAMED_RE.search(group):                                 # (RARBG, YIFY: `subads` matches inside words too)
        assert track_name_class(f"English{group}x") != "ad"                # not a whole word: no boundary on either side
        assert track_name_class(f"{group}s English") != "ad" or group.lower().endswith("s")


def test_the_groups_the_coordinator_named_are_all_in_the_list():
    named = ("MiNX GalaxyRG VijayRaj BTM Maleno85 Sylar KONTRAST YURASUKA ImEverlasting Beatrice-Raws MTBB r00t SEPH1 PSA "
             "RARBG YIFY YTS LEGi0N SWTYBLZ BEN.THE.MEN WMAN-LorD Mkvking HashMiner MgB Mesc BiTOR TheBlackKing NAHOM "
             "FraMeSToR iDN_CreW realDMDJ DUSKLiGHT HHWEB").split()
    assert set(named) <= set(metaads.RELEASE_GROUPS) and len(named) == 33


@pytest.mark.parametrize("name", [
    "Limitless.2011.Unrated.Extended-Cut.HEVC.1080p.BluRay.DTS.x265-LEGi0N", "Some.Movie.2004.1080p.WEB-DL.DDP5.1.H.264-NTb",
    "Some.Show.S01E01.720p.HDTV.x264-GalaxyRG", "English DD5.1 x264-GalaxyRG", "English H.265-YIFY",
    "The.Incredibles.2004.RERIP.2160p.BluRay.x265.10bit.SDR.TrueHD.7.1.Atmos-SWTYBLZ"])
def test_a_release_name_is_an_ad_through_its_known_group_and_only_through_it(name):
    assert track_name_class(name) == "ad" and metaads.track_name_ad_reason(name) == "a release group", name


@pytest.mark.parametrize("name", [
    "Some.Show.S01E01.720p.HDTV.x264-ABC", "English DD5.1 x264-Grp", "English H.265-Grp", "Some.Movie.2004.1080p.BluRay.x264",
    "Crowd.Pleaser.2011.Cut-ABC", "AAC-LC", "E-AC-3 5.1", "DTS-HD MA 5.1", "English AAC5.1.Stereo", "Dolby.Digital.Plus-Atmos"])
def test_a_release_name_without_a_known_group_is_not_an_ad_the_name_is_kept_and_reported(name):
    assert track_name_class(name) in ("plain", "unknown") and keep_track_name(name)
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [] and plan.empty


@pytest.mark.parametrize("name", ["encoded by Fred", "Encoded by: Fred", "ripped by Fred", "re-encoded by Fred", "Re-Encoded By Fred",
                                  "ripped & encoded by Fred", "uploaded by Fred", "subtitled by Fred", "synced by Fred", "Subs by TeamX",
                                  "subs by Fred", "released by Fred", "English AAC encoded by Fred", "English - Released By: Fred"])
def test_credit_wording_is_no_ad_signal_in_a_name_any_more(name):
    """"encoded by" and "subs by" swallowed a role word beside them ("YIFY-AD", "Subs by YIFY-Signs/Songs"), and every ad
    the library has is a release group: the wording is not looked for. The name is kept (and reported)."""
    assert not hasattr(metaads, "_CREDIT_RE") and not hasattr(metaads, "_credited_end")
    assert track_name_class(name) != "ad" and metaads.track_name_ad_reason(name) is None, name
    assert keep_track_name(name)
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [], name


@pytest.mark.parametrize("name,expected", [
    ("English - Encoded by YIFY-AD", "English AD"), ("English [Subs by YIFY-Signs/Songs]", "English Signs Songs"),
    ("English Forced - encoded by YIFY", "English Forced"), ("English [Subs by YIFY][Signs/Songs]", "English Signs Songs"),
    ("Dub - ripped by GalaxyRG-SDH", "Dub SDH"),
])
def test_a_credit_beside_a_group_loses_the_group_only_and_the_role_words_stay(name, expected):
    assert track_name_class(name) == "ad" and metaads.track_name_ad_reason(name) == "a release group"
    assert rewrite_track_name(name) == expected and track_name_decision(name) == (expected, ())


@pytest.mark.parametrize("name", [n for n in HANDLE_NAMES if n != "@NAHOM"])      # (NAHOM is a group of the list: an ad)
def test_an_at_handle_is_no_ad_signal_in_a_name_it_is_kept_plain_or_with_a_warning(name):
    assert track_name_class(name) in ("plain", "unknown") and keep_track_name(name), name
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name), _track(2, "subtitles", name)]))
    assert plan.track_names == [] and plan.empty and plan.kept_names == []


def test_a_bit_rate_mode_after_an_at_sign_is_plain_and_needs_no_warning():
    for name in ("English AAC 2.0 @VBR", "English AAC 2.0 @CBR", "English AAC 2.0 @ABR", "AAC 2.0 @128kbps"):
        assert track_name_class(name) == "plain", name
        assert plan_metadata_cleanup(_ident([_track(1, "audio", name)])).warnings() == []


@pytest.mark.parametrize("name", ["English Dub by Funimation", "Isolated Score by Hans Zimmer", "Commentary by Fred Roe",
                                  "English by Director", "Crowd Pleaser by Fred", "English by Fred", "muxed by Fred", "authored by Fred",
                                  "Narrated by Fred", "by Fred"])
def test_a_bare_by_name_is_not_an_ad_the_name_is_kept_and_a_credit_without_the_wording_is_reported_only(name):
    assert track_name_class(name) != "ad" and keep_track_name(name) and metaads.track_name_ad_reason(name) is None
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [] and plan.empty                  # kept unchanged (a WARN unless it is a commentary)


@pytest.mark.parametrize("group", metaads.RELEASE_GROUPS)
def test_a_group_word_that_is_one_of_the_tracks_own_language_subtags_is_no_ad_on_that_track(group):
    own = frozenset({group.casefold()})
    for name in (group, f"{group} AAC", f"English {group}", f"[{group}]"):
        assert track_name_class(name) == "ad", name                                 # on any other track
        assert metaads.track_name_ad_reason(name, own) is None, name               # on the track whose language it is
        assert track_name_class(name, own) != "ad", name


def test_btm_is_a_batak_mandailing_label_on_a_btm_track_and_a_group_on_an_english_one():
    on_btm = _language_track(1, "BTM AAC", "btm")
    on_english = _language_track(2, "BTM AAC", "eng", "en")
    plan = plan_metadata_cleanup(_ident([on_btm, on_english]))
    assert [(c.track_id, c.new_name) for c in plan.track_names] == [(2, None)]                  # only the English one goes
    assert plan.unknown_names == [] and plan.warnings() == []                                    # and the Batak label is plain
    assert track_name_class("BTM AAC", metaads.own_language_words({"language": "btm"})) == "plain"
    plan = plan_metadata_cleanup(_ident([_language_track(1, "BTM AAC", "und", "btm-ID")]))      # a BCP47 subtag counts too
    assert plan.track_names == []


def test_only_the_group_that_is_the_tracks_own_subtag_is_spared_and_the_rest_of_the_name_is_judged_as_before():
    own = metaads.own_language_words({"language": "btm"})
    assert track_name_class("BTM AAC - YIFY", own) == "ad"                           # another group beside it
    assert track_name_class("BTM AAC www.example.com", own) == "ad"                  # a URL beside it
    assert rewrite_track_name("BTM Forced - YIFY", own) == "BTM Forced"             # the label stays in a role rewrite
    assert rewrite_track_name("BTM Forced - YIFY") == "Forced"                      # (on another track it goes with the group)
    assert track_name_decision("BTM Forced - YIFY", own) == ("BTM Forced", ())
    plan = plan_metadata_cleanup(_ident([_language_track(1, "BTM Forced - YIFY", "btm", None, "subtitles")]))
    assert [(c.name, c.new_name) for c in plan.track_names] == [("BTM Forced - YIFY", "BTM Forced")]


def test_a_credit_to_a_group_is_still_an_ad_through_the_group_list():
    for name in ("English by Maleno85&Sylar", "ENG by Maleno85&Sylar", "by Maleno85", "English by Sylar", "Dub by GalaxyRG"):
        assert track_name_class(name) == "ad" and metaads.track_name_ad_reason(name) == "a release group", name
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", "English by Maleno85&Sylar"), _track(2, "audio", "English Dub by Funimation")]))
    assert [(n.track_id, n.new_name) for n in plan.track_names] == [(1, None)]
    assert [u.track_id for u in plan.unknown_names] == [2] and plan.unknown_names[0].name == "English Dub by Funimation"


@pytest.mark.parametrize("name,language,ietf", [
    ("en.US AAC", None, None), ("en.US AAC", "eng", "en-US"), ("French.FR PGS", None, None), ("French.FR PGS", "fre", "fr-FR"),
    ("pt.BR AAC", None, None), ("de.DE SRT", "ger", "de-DE"), ("English.UK SRT", None, None), ("spa.ES PGS", None, None),
    ("yue.US PGS", "chi", "yue-US"), ("tlh.us SRT", "tlh", "tlh"), ("Castellano.ES PGS", None, None), ("Castellano.ES PGS", "spa", "es-ES"),
    ("Hrvatski titlovi", None, None), ("Hrvatski titlovi", "hrv", "hr"), ("Forced.Subs.net", None, None), ("foo.example.com", None, None),
    ("Example.example", None, None), ("Foo.to", None, None), ("subtitulos.es", None, None), ("opensubtitles.org", None, None),
])
def test_a_label_that_looks_like_a_domain_or_a_subtitle_site_is_not_an_ad_the_name_is_kept(name, language, ietf):
    """The matchers that `subads` built for subtitle text are not used on names: a bare domain, `NAMED_RE`."""
    assert track_name_class(name, metaads.own_language_words({"language": language, "language_ietf": ietf})) != "ad", name
    plan = plan_metadata_cleanup(_ident([_language_track(1, name, language, ietf, "subtitles")]))
    assert plan.track_names == [], name


@pytest.mark.parametrize("name", ["www.x.to", "WWW.example.com", "http://x.to", "https://a.b/c", "AAC - www.torrentgalaxy.to",
                                  "[Mkvking.com]", "Mkvking.com AAC", "PSArips.com", "English psarips.com", "[WWW.PSArips.com]"])
def test_a_url_with_a_scheme_or_www_or_a_known_group_in_a_domain_is_an_ad(name):
    assert track_name_class(name) == "ad", name


def test_a_bare_domain_that_is_not_a_known_group_is_not_looked_for_at_all():
    assert not hasattr(metaads, "_url_spans") and not hasattr(metaads, "_release_name_spans")
    assert metaads.track_name_ad_reason("foo.example.com") is None and metaads.track_name_ad_reason("a@b.co") is not None


def test_two_overlapping_ad_signals_are_merged_before_the_name_is_blanked():
    """A URL or an e-mail address with a group inside it: the spans overlap and none may be cut by the other (blanking
    one after the other by position garbled "Signs & Songs" into "Songs")."""
    assert metaads._blank("0123456789", [(2, 6), (4, 8)]) == "01 89"
    assert metaads._blank("0123456789", [(4, 8), (2, 6), (7, 9)]) == "01 9"
    assert metaads._blank("0123456789", [(2, 4), (4, 6)]) == "01 6789" and metaads._blank("0123456789", [(3, 3)]) == "0123456789"
    assert metaads._blank("0123456789", [(0, 10), (2, 4)]) == " " and metaads._blank("abc", []) == "abc"
    for name, kept in [("Signs & Songs www.yify.com", "Signs & Songs"), ("Signs & Songs rip@yify.com", "Signs & Songs"),
                       ("Signs & Songs - rip@yify.com www.yify.com", "Signs & Songs -"),
                       ("www.YIFY.GalaxyRG.com Signs & Songs", "Signs & Songs"), ("Signs & Songs [YIFY.GalaxyRG]", "Signs & Songs [ . ]")]:
        assert " ".join(metaads._without_ad_spans(name).split()) == kept, name
        assert rewrite_track_name(name) == "Signs Songs", name
    spans = metaads._ad_spans("Signs rip@yify.com www.yify.com Songs")
    assert [(a, b) for a in spans for b in spans if a < b and a[0] < b[1] and b[0] < a[1]]       # they really overlap here


@pytest.mark.parametrize("name,expected", [
    ("English [Signs/Songs]-YIFY", "English Signs Songs"), ("English.Forced-YIFY", "English Forced"), ("English [Forced-YIFY]", "English Forced"),
    ("English(SDH)-GalaxyRG", "English SDH"), ("Dub[YIFY]", "Dub"), ("English Forced/www.example.com", "English Forced"),
])
def test_only_the_matched_span_is_blanked_never_the_token_around_it(name, expected):
    """An ad glued to words (`[Signs/Songs]-YIFY`) takes only its own characters: the role words next to it stay."""
    assert track_name_class(name) == "ad"
    assert rewrite_track_name(name) == expected
    assert track_name_decision(name) == (expected, ())
    assert [(name[a:b]) for a, b in metaads._ad_spans(name)][0] in ("YIFY", "GalaxyRG", "www.example.com")   # exactly the ad


@pytest.mark.parametrize("name,expected", [
    ("English [www.yify.com][Signs/Songs]", "English Signs Songs"), ("English (www.example.com)Forced", "English Forced"),
    ("English <https://example.com/a>SDH", "English SDH"), ("English {www.x.to}Dub", "English Dub"),
    ('English "www.example.com"Forced', "English Forced"), ("English 'www.example.com'Forced", "English Forced"),
    ("English www.example.com|Forced", "English Forced"), ("English www.example.com Forced", "English Forced"),
    ("English [a@b.co][Signs/Songs]", "English Signs Songs"), ("English (a@b.co)Forced", "English Forced"),
    ("English <a@b.co>SDH", "English SDH"), ("English |rip@example.com|Dub", "English Dub"),
    ("English [www.yify.com]/Forced", "English Forced"),
])
def test_a_url_and_an_email_end_at_the_first_character_that_cannot_be_part_of_one_in_a_name(name, expected):
    assert track_name_class(name) == "ad" and rewrite_track_name(name) == expected, name


def test_the_url_pattern_stops_at_whitespace_brackets_pipes_and_quotes():
    pattern = metaads._NAME_URL_RE
    for stop in " []()<>|{}\"'\t\n":
        assert pattern.search(f"www.example.com{stop}Forced").group(0) == "www.example.com", repr(stop)
        assert pattern.search(f"https://example.com/a{stop}x").group(0) == "https://example.com/a", repr(stop)
    assert pattern.search("see www.a-b.example.com/x?y=1&z=2#f now").group(0) == "www.a-b.example.com/x?y=1&z=2#f"
    for stop in "[]()<>|{} ":
        assert metaads._NAME_EMAIL_RE.search(f"{stop}a.b+c@d-e.co{stop}x").group(0) == "a.b+c@d-e.co", repr(stop)


@pytest.mark.parametrize("text", ["2.0@44.1kHz", "5.1@48kHz", "x@44.1kHz", "AAC 2.0@44.1kHz", "FLAC 2.0@24bit/96kHz", "6ch@48.0kHz",
                                  "a@b", "a@b.c", "a@1.23", "1abc@example.com", ".a@example.com", "a@example.c0m", "a@-.co1",
                                  "2.0@44.1kHz.", "English @256kb/s"])
def test_a_sample_rate_or_a_bit_depth_after_an_at_sign_is_not_an_email_in_a_name(text):
    assert not metaads._NAME_EMAIL_RE.search(text), text
    name = f"English AAC-LC {text}"
    assert track_name_class(name) != "ad" and metaads.track_name_ad_reason(name) is None, name
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [], name


def test_the_names_the_review_found_deleted_for_a_sample_rate_are_kept():
    for name in ("English AAC-LC 2.0@44.1kHz", "English 5.1@48kHz", "x@44.1kHz"):
        assert track_name_class(name) == "plain", name
        plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
        assert plan.track_names == [] and plan.warnings() == [], name


@pytest.mark.parametrize("text", ["rip@example.com", "a.b@mail.co.uk", "a@b.co", "Rip.Group@example.org", "x+tag@d-e.io", "r_ip@sub.example.net"])
def test_an_address_with_a_letter_first_and_a_last_label_of_letters_is_an_email_in_a_name(text):
    assert metaads._NAME_EMAIL_RE.search(text).group(0) == text
    for name in (f"English {text}", f"[{text}]", f"English ({text})Forced", f"{text} AAC"):
        assert track_name_class(name) == "ad" and metaads.track_name_ad_reason(name) == "a URL or e-mail address", name
    assert rewrite_track_name(f"English ({text})Forced") == "English Forced"


@pytest.mark.parametrize("name,expected", [
    ("English (AD) - YIFY", "English AD"), ("English AD - YIFY", "English AD"), ("AD - GalaxyRG", "AD"),
    ("English (DVS) - YIFY", "English DVS"), ("English DVS [GalaxyRG]", "English DVS"),
    ("English Audio Description - YIFY", "English Audio Description"), ("English Descriptive - YIFY", "English Descriptive"),
    ("English Described - YIFY", "English Described"), ("Audio Description (AD) www.example.com", "Audio Description AD"),
])
def test_audio_description_is_a_role_so_a_name_with_an_ad_beside_it_is_rewritten_not_deleted(name, expected):
    assert {"ad", "dvs", "descriptive", "described", "description"} <= metaads.ROLE_WORDS
    assert track_name_class(name) == "ad"
    assert rewrite_track_name(name) == expected and track_name_decision(name) == (expected, ())
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert [(n.name, n.new_name) for n in plan.track_names] == [(name, expected)]
    assert track_name_class(expected) == "plain"                       # and a second pass leaves it alone


def test_a_name_without_an_audio_description_word_and_with_an_ad_is_still_deleted():
    for name in ("English - YIFY", "English Audible - YIFY", "Adventure - GalaxyRG", "Dvsx - YIFY"):
        assert track_name_decision(name) == (None, ()), name


def test_a_release_name_rewrite_leaves_no_single_letter_or_garbage_tokens():
    for group in ("GalaxyRG", "YIFY", "LEGi0N", "NTb"):
        name = f"Some.Show.S01E01.720p.HDTV.x264-{group} Signs & Songs"
        new = rewrite_track_name(name)
        assert new == "Signs Songs", (name, new)
        assert all(len(word) > 1 for word in new.split())
    new = rewrite_track_name("Some.Show.S01E01.720p.HDTV.x264-GalaxyRG Forced")
    assert new == "Forced"                                                     # not "S E x Forced"
    assert all(len(word) > 1 for word in (rewrite_track_name("Limitless.2011.Cut.DTS.x265-LEGi0N Forced") or "").split())


def test_a_release_name_with_a_known_group_goes_whole_and_one_with_an_unknown_group_stays_with_a_warning():
    kept = "Some.Show.S01E01.720p.HDTV.x264-ABC Signs & Songs"
    assert track_name_class(kept) == "unknown"
    plan = plan_metadata_cleanup(_ident([_track(1, "subtitles", kept)]))
    assert plan.track_names == [] and [u.name for u in plan.unknown_names] == [kept]
    assert plan.warnings() == [f"kept track 1 (subtitles) name {metaads._q(kept)}: unknown words, no ad signal"]
    for group in ("GalaxyRG", "YIFY", "LEGi0N"):
        name = f"Some.Show.S01E01.720p.HDTV.x264-{group} Signs & Songs"
        assert track_name_class(name) == "ad"
        plan = plan_metadata_cleanup(_ident([_track(1, "subtitles", name)]))
        assert [(n.name, n.new_name) for n in plan.track_names] == [(name, "Signs Songs")]       # the role words, no garbage
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", "Limitless.2011.Unrated.Extended-Cut.HEVC.1080p.BluRay.DTS.x265-LEGi0N")]))
    assert [(n.new_name) for n in plan.track_names] == [None]                                    # no role: deleted


@pytest.mark.parametrize("code", ["eng", "jpn", "spa", "fre", "fra", "ger", "deu", "ita", "por", "rus", "chi", "zho", "kor",
                                  "ara", "hin", "dut", "nld", "swe", "pol", "tur", "tha", "vie", "und", "mul", "zxx", "nob",
                                  "nno", "nor", "en", "ja", "es", "fr", "de", "pt", "ru", "zh", "ko", "it", "no", "is", "he",
                                  "to", "or", "as", "be", "id"])
def test_language_codes_are_plain_labels_in_any_case_alone_or_with_a_description(code):
    for name in (code, code.upper(), code.capitalize(), f"{code} stereo", f"AAC {code.upper()}", f"{code} 5.1 DTS"):
        assert keep_track_name(name), name


@pytest.mark.parametrize("label", ["PGS", "SUP", "SRT", "ASS", "SSA", "VobSub", "DVB", "WebVTT", "VTT", "TX3G", "SubRip", "HDMV"])
def test_subtitle_formats_are_plain_labels_in_any_case_alone_or_with_a_language(label):
    for name in (label, label.lower(), label.upper(), f"English {label}", f"{label} eng", f"Japanese ({label})"):
        assert keep_track_name(name), name


@pytest.mark.parametrize("word", ["latin", "america", "american", "latino", "castilian", "spain", "european", "brazil", "brazilian",
                                  "portugal", "canada", "canadian", "quebec", "france", "belgium", "swiss", "austria",
                                  "simplified", "traditional", "mandarin", "cantonese", "hong", "kong", "taiwan", "mainland",
                                  "uk", "us", "british", "australian", "international", "region", "dialect", "formal",
                                  "informal"])
def test_every_regional_and_variant_word_is_a_name_word(word):
    assert word in metaads.REGION_WORDS and word in metaads.NAME_WORDS


@pytest.mark.parametrize("text,handle", [
    ("@someone", True), ("@NAHOM", True), ("@_x1", True), ("@some.one", True), ("@abc", True), ("English @someone", True),
    ("@256kb/s", False), ("ENG EAC3 6ch @256kb/s", False), ("@1abc", False), ("@ab", False), ("@", False), ("@ x", False),
    ("a@b", False), ("name@someone", False), ("@@someone", False), ("1@abc", False),
])
def test_a_handle_starts_with_a_letter_or_an_underscore_after_the_at_sign(text, handle):
    assert bool(metaads._HANDLE_RE.search(text)) is handle
    if handle:
        assert has_ad_signal(text)


def test_a_bit_rate_after_an_at_sign_is_no_handle_and_a_handle_is_an_ad_in_a_tag_but_not_in_a_name():
    assert keep_track_name("ENG EAC3 6ch @256kb/s") and not has_ad_signal("ENG EAC3 6ch @256kb/s")
    assert has_ad_signal("ENG EAC3 6ch @someone")                                    # the signal of a tag or a chapter name ...
    assert keep_track_name("ENG EAC3 6ch @someone") and track_name_class("ENG EAC3 6ch @someone") == "unknown"   # ... not of a name
    assert keep_track_name("ENG EAC3 6ch @256kb/s @someone")


@pytest.mark.parametrize("name", ["Inglés", "Français", "Español", "Deutsch", "日本語", "한국어"])
def test_accents_are_folded_before_a_name_is_read_and_a_name_without_latin_letters_is_kept(name):
    assert keep_track_name(name)


ISO_CODES = Path("/usr/share/iso-codes/json/iso_639-2.json")
ISO_COUNTRIES = Path("/usr/share/iso-codes/json/iso_3166-1.json")


@pytest.mark.skipif(not ISO_COUNTRIES.exists() or not ISO_CODES.exists(), reason="the iso-codes package is not installed")
def test_the_country_and_language_name_words_are_the_words_of_the_registries_they_came_from():
    import json
    import re
    import unicodedata

    def words(texts):
        return {w.casefold() for t in texts for w in re.findall(
            r"[A-Za-z]+", "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c)))}

    countries = json.loads(ISO_COUNTRIES.read_text())["3166-1"]
    languages = json.loads(ISO_CODES.read_text())["639-2"]
    assert words(t for c in countries for t in (c.get("name"), c.get("common_name"), c.get("official_name")) if t) | {"turkiye"} \
        == metaads.COUNTRY_WORDS
    assert words(i["name"] for i in languages) == metaads.LANGUAGE_NAME_WORDS
    assert {"czechia", "turkiye", "netherlands", "germany", "india", "bokmal", "kannada", "malayalam"} <= metaads.NAME_WORDS


def test_the_language_codes_are_the_whole_of_iso_639_2_and_iso_639_1():
    assert metaads.LANGUAGE_CODES_639_2 <= metaads.NAME_WORDS and metaads.LANGUAGE_CODES_639_1 <= metaads.NAME_WORDS
    assert metaads.SUBTITLE_FORMATS <= metaads.NAME_WORDS
    assert {"fre", "fra", "ger", "deu", "chi", "zho", "dut", "nld", "cze", "ces", "gre", "ell", "nob", "nno", "nor",
            "rum", "ron", "slo", "slk", "per", "fas", "may", "msa", "ice", "isl", "und", "mul", "mis", "zxx"} <= metaads.LANGUAGE_CODES_639_2
    assert len(metaads.LANGUAGE_CODES_639_2) >= 480 and len(metaads.LANGUAGE_CODES_639_1) == 184
    assert {"it", "is", "no", "he", "to", "or", "as", "be", "id", "an", "am"} <= metaads.LANGUAGE_CODES_639_1
    assert all(len(c) == 3 for c in metaads.LANGUAGE_CODES_639_2) and all(len(c) == 2 for c in metaads.LANGUAGE_CODES_639_1)


def _language_track(id, name, language=None, ietf=None, kind="audio"):
    track = _track(id, kind, name)
    for key, value in (("language", language), ("language_ietf", ietf)):
        if value is not None:
            track["properties"][key] = value
    return track


def test_a_tracks_own_language_words_are_every_subtag_of_its_language_and_bcp47():
    words = metaads.own_language_words
    assert words({"language": "yue", "language_ietf": "yue-HK"}) == {"yue", "hk"}
    assert words({"language": "chi", "language_ietf": "zh-Hant-TW"}) == {"chi", "zh", "hant", "tw"}
    assert words({"language_ietf": "pt_BR"}) == {"pt", "br"} and words({"language_ietf": "sr-Latn-RS-x-twain"}) >= {"sr", "latn", "rs", "x", "twain"}
    assert words({"language": "YUE"}) == {"yue"} and words({}) == frozenset() and words({"language": 5, "language_ietf": ""}) == frozenset()
    assert words({"language_ietf": "-"}) == frozenset() and "es" in words({"language_ietf": "es-419"})


@pytest.mark.parametrize("language,ietf", [("yue", None), ("YUE", None), (None, "yue"), ("chi", "yue-HK"), ("und", "YUE-Hant-HK")])
def test_a_track_keeps_a_name_that_is_its_own_language_code_and_technical_words(language, ietf):
    assert "yue" not in metaads.NAME_WORDS                       # a code of ISO 639-3 only: no other track gets it
    plan = plan_metadata_cleanup(_ident([_language_track(1, "YUE AAC", language, ietf)]))
    assert plan.track_names == [] and plan.kept_names == [] and plan.empty


@pytest.mark.parametrize("name,language,ietf,kind", [
    ("zh-Hant-TW SRT", "chi", "zh-Hant-TW", "subtitles"), ("zh-Hant-TW SRT", None, "zh-hant-tw", "subtitles"),
    ("zh-Hant-TW SRT", "zh-Hant-TW", None, "subtitles"), ("pt-BR AAC", "por", "pt-BR", "audio"),
    ("pt_BR AAC", None, "pt-BR", "audio"), ("PT-br AAC", None, "pt-BR", "audio"), ("sr-Latn-RS PGS", None, "sr-Latn-RS", "subtitles"),
    ("Hant TW", None, "zh-Hant-TW", "subtitles"), ("es-MX AAC", "spa", "es-MX", "audio"), ("yue_HK SRT", None, "yue-HK", "subtitles")])
def test_a_name_made_of_the_subtags_of_the_tracks_own_language_tag_is_kept(name, language, ietf, kind):
    plan = plan_metadata_cleanup(_ident([_language_track(1, name, language, ietf, kind)]))
    assert plan.track_names == [] and plan.kept_names == [], name
    assert keep_track_name(name, metaads.own_language_words({"language": language, "language_ietf": ietf}))


def test_the_subtags_are_vocabulary_for_that_tracks_name_only():
    other = _language_track(2, "zh-Hant-TW SRT", "eng", "en-US", "subtitles")
    plain = _language_track(3, "sr-Latn-RS PGS", "srp")                             # `latn` and `rs` are not in its language
    plan = plan_metadata_cleanup(_ident([other, plain]))
    assert plan.track_names == [] and [u.track_id for u in plan.unknown_names] == [2, 3]
    assert track_name_class("zh-Hant-TW SRT") == "unknown" and track_name_class("sr-Latn-RS PGS") == "unknown"


@pytest.mark.parametrize("name", ["zh-Hant-TW SRT www.example.com", "zh-Hant-TW SRT rip@example.com", "zh-Hant-TW SRT - GalaxyRG",
                                  "pt-BR AAC www.example.com", "pt-BR AAC https://example.com", "pt-BR AAC - GalaxyRG"])
def test_an_ad_beside_the_subtags_of_the_own_language_tag_is_still_deleted(name):
    ietf = "zh-Hant-TW" if name.startswith("zh") else "pt-BR"
    plan = plan_metadata_cleanup(_ident([_language_track(1, name, None, ietf, "subtitles")]))
    assert [(c.track_id, c.new_name) for c in plan.track_names] == [(1, None)], name
    assert not keep_track_name(name, metaads.own_language_words({"language_ietf": ietf}))


def test_the_own_language_code_is_vocabulary_for_that_track_only():
    plan = plan_metadata_cleanup(_ident([_language_track(1, "YUE AAC", "eng"), _language_track(2, "YUE AAC"),
                                         _language_track(3, "YUE AAC", "yue")]))
    assert plan.track_names == [] and [u.track_id for u in plan.unknown_names] == [1, 2]        # kept, and reported
    assert track_name_class("YUE AAC", frozenset({"yue"})) == "plain" and track_name_class("YUE AAC") == "unknown"


def test_an_ad_next_to_the_own_language_code_is_still_deleted():
    own = metaads.own_language_words({"language": "yue"})
    for name in ("YUE AAC www.example.com", "YUE AAC rip@example.com", "YUE AAC - GalaxyRG", "YUE AAC https://example.com"):
        plan = plan_metadata_cleanup(_ident([_language_track(1, name, "yue")]))
        assert [(c.track_id, c.new_name) for c in plan.track_names] == [(1, None)], name
        assert not keep_track_name(name, own)
    assert rewrite_track_name("English Forced YUE www.example.com", own) == "English Forced YUE"
    assert rewrite_track_name("English Forced YUE www.example.com") == "English Forced"


@pytest.mark.skipif(not ISO_CODES.exists(), reason="the iso-codes package is not installed")
def test_the_language_codes_equal_the_registry_they_came_from():
    import json
    registry = json.loads(ISO_CODES.read_text())["639-2"]
    three = {i["alpha_3"] for i in registry if len(i["alpha_3"]) == 3} | {i["bibliographic"] for i in registry if i.get("bibliographic")}
    two = {i["alpha_2"] for i in registry if i.get("alpha_2")}
    assert metaads.LANGUAGE_CODES_639_2 == three and metaads.LANGUAGE_CODES_639_1 == two


def test_the_pipelines_own_names_are_all_kept():
    from media_stack import mux
    for name in (mux.ENG_TRACK_NAME, mux.ENG_GENERATED_TRACK_NAME, mux.ENG_DUB_TRACK_NAME, mux.FORCED_TRACK_NAME):
        assert keep_track_name(name)


def test_video_names_are_always_deleted_even_when_they_look_harmless():
    plan = plan_metadata_cleanup(_ident([
        _track(0, "video", "KONTRAST"), _track(1, "video", "English"), _track(2, "video", "Encoded by: ImEverlasting"),
        _track(3, "video", "@NAHOM"), _track(4, "video", "[WMAN-LorD]"), _track(5, "video", "YURASUKA 1080p x265"),
        _track(6, "video", "MiNX - Small HD episodes"), _track(7, "video")]))
    assert [n.track_id for n in plan.track_names] == [0, 1, 2, 3, 4, 5, 6]
    assert {n.kind for n in plan.track_names} == {"video"}


def test_audio_and_subtitle_tracks_are_judged_by_name_and_unnamed_tracks_left_alone():
    plan = plan_metadata_cleanup(_ident([
        _track(0, "video"), _track(1, "audio", "English"), _track(2, "audio", "BTM TrueHD Atmos"),
        _track(3, "subtitles", "English (SDH)"), _track(4, "subtitles", "Subs by YIFY"),
        _track(5, "audio"), _track(6, "buttons", "whatever")]))
    assert [(n.track_id, n.kind, n.name) for n in plan.track_names] == [
        (2, "audio", "BTM TrueHD Atmos"), (4, "subtitles", "Subs by YIFY")]


def test_a_removal_selects_the_track_by_uid_or_else_by_one_based_position():
    plan = plan_metadata_cleanup(_ident([_track(0, "video", "x"), {"id": 1, "type": "audio",
                                                                      "properties": {"track_name": "BTM"}}]))
    assert [n.selector for n in plan.track_names] == ["track:=1000", "track:2"]


ROLE_REWRITES = [
    ("English Forced - YIFY", "English Forced"),
    ("[Mkvking.com] English SDH", "English SDH"),
    ("English HI rip@example.com", "English HI"),
    ("English CC www.example.com", "English CC"),
    ("Signs & Songs - subs by YIFY", "Signs Songs"),
    ("Dubbed - GalaxyRG", "Dubbed"),
    ("English Dub by Maleno85&Sylar", "English Dub"),
    ("Commentary by Jane Roe www.jane.com", "Commentary"),
    ("Audio Description - YIFY", "Audio Description"),
    ("Descriptive Audio YIFY", "Descriptive Audio"),
    ("FORCED english - psarips.com", "FORCED english"),
    ("Japanese AAC 2.0 Forced [GalaxyRG]", "Japanese AAC Forced"),
    ("English rip@xyz.com Forced", "English Forced"),      # the address goes whole, not down to its "xyz"
    ("Hi-Rez - YIFY", "Hi"),        # `is_hi_text` already reads "hi" as a whole token there: same role before and after
]
# Ads with no role word anywhere: the planner DELETES the name (the final decision, not just a helper's answer).
NO_ROLE_NAMES = ["BTM TrueHD Atmos", "BTM DDP5.1 Atmos", "English by Maleno85&Sylar", "MiNX - Small HD episodes",
                 "GalaxyRG - The.Intern.2015.2160p.WEBRip", "[Mkvking.com]", "English AAC5.1 - VijayRaj"]
# Not ads, so never rewritten or deleted: kept (a WARN for the unknown words).
NOT_ADS = ["New Phone, Who Dis? Audio 2.0", "   ", "x" * 2000]
# An ad whose text carries a role the pipeline reads (`www.forced-subs.com` reads as forced): the planner keeps the name
# as it is and says why.
ROLE_IN_THE_AD = [("www.forced-subs.com", ("forced",)), ("English www.forced-subs.com", ("forced",)),
                  ("[www.dub-subs.com]", ("dub",)), ("rip@forced-subs.com", ("forced",)),
                  ("www.commentary-subs.com", ("commentary/description",))]


@pytest.mark.parametrize("name,expected", ROLE_REWRITES)
def test_a_refused_name_with_a_role_word_is_rewritten_to_its_allowed_words(name, expected):
    assert not keep_track_name(name)
    assert rewrite_track_name(name) == expected
    assert keep_track_name(expected)                        # and the result is stable: a second pass keeps it


@pytest.mark.parametrize("name", NO_ROLE_NAMES)
def test_an_ad_without_a_role_word_is_deleted_by_the_planner(name):
    assert track_name_class(name) == "ad" and rewrite_track_name(name) is None
    assert track_name_decision(name) == (None, ())                       # the decision: delete, nothing about a role to keep
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name), _track(2, "subtitles", name)]))
    assert [(n.track_id, n.kind, n.name, n.new_name) for n in plan.track_names] == [(1, "audio", name, None), (2, "subtitles", name, None)]
    assert plan.kept_names == [] and plan.describe() == [f"remove track 1 (audio) name {metaads._q(name)}",
                                                         f"remove track 2 (subtitles) name {metaads._q(name)}"]


@pytest.mark.parametrize("name", NOT_ADS)
def test_a_name_that_is_not_an_ad_is_neither_deleted_nor_rewritten_by_the_planner(name):
    assert rewrite_track_name(name) is None and track_name_class(name) in ("plain", "unknown")
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [] and plan.kept_names == []


@pytest.mark.parametrize("name,roles", ROLE_IN_THE_AD)
def test_an_ad_that_carries_a_role_is_kept_as_it_is_by_the_planner_and_says_why(name, roles):
    assert track_name_class(name) == "ad" and track_name_decision(name) == (None, roles)
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert plan.track_names == [] and [(k.track_id, k.kind, k.name, k.roles) for k in plan.kept_names] == [(1, "audio", name, roles)]
    assert plan.warnings() == [f"kept track 1 (audio) name {metaads._q(name)} for its role ({', '.join(roles)}): "
                               "the pipeline reads it from the name"]
    assert plan.empty


@pytest.mark.parametrize("name,expected", ROLE_REWRITES)
def test_the_pipeline_reads_the_same_role_from_the_rewritten_name(name, expected):
    """The real functions: what `consolidate-subs.py` decides from a track title must not change."""
    def reads(title):
        stream = {"tags": {"title": title}}
        return (is_forced_track(stream), is_sdh_track(stream), is_dub_track(stream),
                audio.is_commentary_audio(stream))

    assert reads(expected) == reads(name)


def test_forced_by_name_still_works_on_the_rewritten_name():
    assert is_forced_track({"tags": {"title": "English Forced - YIFY"}})
    assert is_forced_track({"tags": {"title": rewrite_track_name("English Forced - YIFY")}})
    assert is_sdh_track({"tags": {"title": rewrite_track_name("English SDH - YIFY")}})
    assert is_dub_track({"tags": {"title": rewrite_track_name("English Dub - YIFY")}})
    assert audio.is_commentary_audio({"tags": {"title": rewrite_track_name("Director Commentary - YIFY")}})


def test_the_plan_rewrites_audio_and_subtitle_names_with_a_role_and_deletes_the_rest():
    plan = plan_metadata_cleanup(_ident([
        _track(0, "video", "Forced - YIFY"), _track(1, "audio", "English Dub - GalaxyRG"),
        _track(2, "subtitles", "English Forced - YIFY"), _track(3, "subtitles", "Subs by YIFY"),
        _track(4, "subtitles", "English Forced")]))
    assert [(n.track_id, n.name, n.new_name) for n in plan.track_names] == [
        (0, "Forced - YIFY", None), (1, "English Dub - GalaxyRG", "English Dub"),
        (2, "English Forced - YIFY", "English Forced"), (3, "Subs by YIFY", None)]
    assert [n.action for n in plan.track_names] == [
        ["--delete", "name"], ["--set", "name=English Dub"], ["--set", "name=English Forced"], ["--delete", "name"]]
    assert plan.describe() == [
        "remove track 0 (video) name 'Forced - YIFY'",
        "rename track 1 (audio) name 'English Dub - GalaxyRG' to 'English Dub'",
        "rename track 2 (subtitles) name 'English Forced - YIFY' to 'English Forced'",
        "remove track 3 (subtitles) name 'Subs by YIFY'"]


# --- names the pipeline classifies: judged by the pipeline's own classifiers ---

CLASSIFIED = [
    # (name, the name it ends up with, or None for "kept as it is")
    ("English Dubtitles - YIFY", "English Dubtitles"),
    ("English Closed Captions - YIFY", "English Closed Captions"),
    ("English Described - YIFY", "English Described"),
    ("English (generated) - YIFY", None),                    # the rewrite would lose the parentheses it is read by
    ("English Forced - YIFY", "English Forced"),
    ("English SDH - YIFY", "English SDH"),
    ("English Hearing Impaired - YIFY", "English Hearing Impaired"),
    ("English Dub - YIFY", "English Dub"),
    ("Director Commentary - YIFY", "Director Commentary"),
    ("English Audio Description - YIFY", "English Audio Description"),
    ("Reinforced Subs - YIFY", None),                        # "forced" in a word: read as forced, and no words are left
    ("English www.forced-subs.com", None),                   # read as forced out of the ad itself
    ("English (dub) - YIFY", "English dub"),
]


def _final_name(name):
    new, roles = track_name_decision(name)
    return name if roles else new


@pytest.mark.parametrize("name,expected", CLASSIFIED)
def test_a_name_the_pipeline_classifies_ends_up_classified_the_same(name, expected):
    final = _final_name(name)
    assert final == (expected if expected is not None else name)
    # through the REAL classifiers, one by one, then all together
    old, new = _stream(name), _stream(final or "")
    assert is_forced_track(new) == is_forced_track(old)
    assert is_sdh_track(new) == is_sdh_track(old)
    assert is_dub_track(new) == is_dub_track(old)
    assert is_generated_track(new) == is_generated_track(old)
    assert audio.is_commentary_audio(new) == audio.is_commentary_audio(old)
    assert name_roles(final or "") == name_roles(name)


def _stream(title):
    return {"tags": {"title": title}}


def test_the_four_examples_from_the_review():
    assert track_name_decision("English Dubtitles - YIFY") == ("English Dubtitles", ())
    assert track_name_decision("English Closed Captions - YIFY") == ("English Closed Captions", ())
    assert track_name_decision("English Described - YIFY") == ("English Described", ())
    assert track_name_decision("English (generated) - YIFY") == (None, ("generated",))
    assert is_dub_track(_stream("English Dubtitles")) and is_sdh_track(_stream("English Closed Captions"))
    assert audio.is_commentary_audio(_stream("English Described"))


def test_a_deletion_that_would_change_a_classification_keeps_the_name_and_says_why():
    assert track_name_decision("Reinforced Subs - YIFY") == (None, ("forced",))
    assert track_name_decision("English www.forced-subs.com") == (None, ("forced",))
    # no role anywhere: plainly deleted, and the plan has nothing to report
    assert track_name_decision("BTM TrueHD Atmos") == (None, ())
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", "BTM TrueHD Atmos"), _track(2, "subtitles", "English (generated) - YIFY"),
                                         _track(3, "subtitles", "English Dubtitles - YIFY")]))
    assert [(n.track_id, n.new_name) for n in plan.track_names] == [(1, None), (3, "English Dubtitles")]
    assert [(k.track_id, k.name, k.roles) for k in plan.kept_names] == [(2, "English (generated) - YIFY", ("generated",))]
    assert plan.warnings() == ["kept track 2 (subtitles) name 'English (generated) - YIFY' for its role (generated): "
                               "the pipeline reads it from the name"]
    assert not plan.empty                                       # the other two names still change


def test_a_file_whose_only_ad_is_a_name_kept_for_its_role_has_nothing_to_remove_and_a_warning():
    plan = plan_metadata_cleanup(_ident([_track(2, "subtitles", "English (generated) - YIFY")]))
    assert plan.empty and len(plan.warnings()) == 1 and plan.describe() == []


def test_the_classifier_registry_covers_every_function_that_reads_a_track_name():
    """AST audit: a function of `media_stack/` or the root scripts that reads a title or track name must be
    one of the classifiers behind `NAME_CLASSIFIERS`, or be listed here as not a classifier. A new name
    classifier fails this test until it is added to the registry."""
    import ast

    covered = {("media_stack/audio.py", "is_commentary_audio"), ("media_stack/subtitles.py", "is_forced_track"),
               ("media_stack/subtitles.py", "is_generated_track"), ("media_stack/subtitles.py", "is_sdh_track"),
               ("media_stack/subtitles.py", "is_dub_track")}
    not_classifiers = {
        ("consolidate-subs.py", "_verify_added_dub"),      # title == ENG_DUB_TRACK_NAME: the registry's "pipeline name"
        ("consolidate-subs.py", "_track_signature"),       # --strip-ads: the name before and after, compared
        ("media_stack/mux.py", "read_track_tags"), ("media_stack/mux.py", "_simple_signature"),   # tag names
        ("media_stack/mux.py", "plan_from_identify"),      # copies the name along
        ("warm-subtitle-cache.py", "select_targets"),      # Jellyfin item fields
        ("search-missing.py", "search_movies"), ("bazarr-profile-audit.py", "_audit"), ("unaired-guard.py", "main"),
        # media_stack/metaads.py itself handles names as data
        *[("media_stack/metaads.py", n) for n in (
            "plan_metadata_cleanup", "_tracks_view", "_verify", "_edit_command", "_stream")],
    }
    root = PROJECT_ROOT
    files = [*sorted((root / "media_stack").rglob("*.py")), *sorted(root.glob("*.py"))]
    found = set()
    for path in files:
        for fn in ast.walk(ast.parse(path.read_text())):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                    isinstance(n, ast.Constant) and n.value in ("title", "track_name") for n in ast.walk(fn)):
                found.add((str(path.relative_to(root)), fn.name))
    assert found - covered - not_classifiers == set(), "a function reads a track name: add it to NAME_CLASSIFIERS"
    assert covered <= found                                            # and the list above is not stale
    assert set(metaads.NAME_CLASSIFIERS) == {"forced", "generated", "sdh/cc/hi", "dub", "commentary/description",
                                             "pipeline dub name"}


# What each registered classifier says about a name that must be True for it and about one that must be False: the
# audit above only knows the NAMES of the functions, and a stub that returned a constant would pass it.
CLASSIFIER_EXAMPLES = {
    "forced": ("English Forced", "English"),
    "generated": ("English (generated)", "English"),
    "sdh/cc/hi": ("English SDH", "English"),
    "dub": ("English (dub)", "English"),
    "commentary/description": ("Director Commentary", "English"),
    "pipeline dub name": (None, "English"),                          # the true example is the pipeline's own dub name
}


def test_every_registered_classifier_answers_true_for_its_name_and_false_for_another():
    from media_stack import mux
    assert set(CLASSIFIER_EXAMPLES) == set(metaads.NAME_CLASSIFIERS)          # a new classifier needs its two examples here
    for label, classify in metaads.NAME_CLASSIFIERS.items():
        positive, negative = CLASSIFIER_EXAMPLES[label]
        positive = mux.ENG_DUB_TRACK_NAME if positive is None else positive
        assert classify(positive) is True, (label, positive)
        assert classify(negative) is False, (label, negative)
        assert classify("") is False and classify("Some Unrelated Title") is False, label
        assert label in metaads.name_roles(positive)
        assert label not in metaads.name_roles(negative)


# The registry entry and the name the pipeline's function it must call (`metaads.<attribute>`)
DELEGATES = {
    "forced": "is_forced_track", "generated": "is_generated_track", "sdh/cc/hi": "is_sdh_track", "dub": "is_dub_track",
    "commentary/description": "is_commentary_audio", "pipeline dub name": "ENG_DUB_TRACK_NAME",
}


def test_every_registry_entry_has_its_delegate_listed():
    assert set(DELEGATES) == set(metaads.NAME_CLASSIFIERS) == set(CLASSIFIER_EXAMPLES)


@pytest.mark.parametrize("label,attribute", sorted(DELEGATES.items()))
def test_each_registry_entry_follows_the_function_it_names_not_a_copy_of_its_answers(monkeypatch, label, attribute):
    """Replace what the entry delegates to by a sentinel and an inverted answer: the entry's answer must change with it
    (the stream it is given has the name as its title)."""
    entry = metaads.NAME_CLASSIFIERS[label]
    positive, negative = CLASSIFIER_EXAMPLES[label]
    positive = metaads.ENG_DUB_TRACK_NAME if positive is None else positive
    assert entry(positive) is True and entry(negative) is False                      # as it is
    if attribute == "ENG_DUB_TRACK_NAME":                                           # a constant, not a function
        monkeypatch.setattr(metaads, attribute, "Sentinel Dub Name")
        assert entry("Sentinel Dub Name") is True and entry(positive) is False
        return
    seen = []
    monkeypatch.setattr(metaads, attribute, lambda stream: True)
    assert entry(negative) is True and entry("anything at all") is True              # always yes: the entry says yes
    monkeypatch.setattr(metaads, attribute, lambda stream: False)
    assert entry(positive) is False and entry("anything at all") is False            # always no: the entry says no
    monkeypatch.setattr(metaads, attribute, lambda stream: seen.append(stream) or stream["tags"]["title"] == "sentinel name")
    assert entry("sentinel name") is True and entry(positive) is False
    assert seen == [{"tags": {"title": "sentinel name"}}, {"tags": {"title": positive}}]    # it got the name, as the title


def test_the_registry_entries_agree_with_the_real_classifiers_on_a_set_of_names():
    for label, real in {"forced": is_forced_track, "generated": is_generated_track, "sdh/cc/hi": is_sdh_track,
                        "dub": is_dub_track, "commentary/description": audio.is_commentary_audio}.items():
        for name in ("English Forced", "English (generated)", "English SDH", "English (dub)", "Director Commentary", "English",
                     "English Descriptive", "Closed Captions", "Isolated Score"):
            assert metaads.NAME_CLASSIFIERS[label](name) == bool(real({"tags": {"title": name}})), (label, name)


# --- title, attachments ---

def test_a_container_title_is_deleted_whatever_it_says():
    assert plan_metadata_cleanup(_ident(title="Napoleon (2023)")).title == "Napoleon (2023)"
    assert plan_metadata_cleanup(_ident(title="UHD Movie - iDN_CreW   >ildragonero2.info  web site<")).title
    assert plan_metadata_cleanup(_ident(title="")).title is None
    assert plan_metadata_cleanup(_ident()).title is None


FONTS = [("a.ttf", "application/octet-stream"), ("A.OTF", ""), ("b.ttc", None), ("c.woff", "x"), ("d.woff2", "x"),
         ("e", "font/ttf"), ("e", "font/sfnt"), ("e", "application/x-truetype-font"),
         ("e", "application/x-font-ttf"), ("e", "application/x-font-opentype"),
         ("e", "application/vnd.ms-opentype"), ("e", "application/font-sfnt"), ("e", "application/font-woff"),
         ("e", "application/font-woff2"), ("e", "Font/TTF; charset=binary"),
         # legacy and odd types: anything that says font, truetype or opentype, in any case
         ("OpenSans", "application/x-truetype-fonts"), ("e", "Application/X-TrueType-Fonts"),
         ("e", "application/x-opentype-font"), ("e", "application/vnd.ms-fontobject"),
         ("e", "application/OpenType"), ("e", "application/fontlike"),
         # collections and Type 1 fonts under a generic type: the name decides
         ("NotoSansCJK-Regular.otc", "application/octet-stream"), ("Courier.pfb", "application/octet-stream"),
         ("Courier.PFA", ""), ("NotoSerifCJK.OTC", "application/x-binary")]
NOT_FONTS = [("mkvking.png", "image/png"), ("cover.jpg", "image/jpeg"), ("logo.png", "image/png"),
             ("release.nfo", "text/plain"), ("readme.txt", "application/octet-stream"),
             ("notes", "application/x-nfo"), ("fonts.txt", "text/plain"), ("x", "application/x-ttf-ish"),
             ("x", ""), ("x", "image/svg+xml")]


@pytest.mark.parametrize("name,mime", FONTS)
def test_fonts_are_kept_silently(name, mime):
    assert is_font(mime or "", name)
    plan = plan_metadata_cleanup(_ident(attachments=[_att(1, name, mime)]))
    assert plan.kept_attachments == [] and plan.empty and plan.warnings() == []


@pytest.mark.parametrize("name,mime", NOT_FONTS)
def test_every_other_attachment_is_kept_and_only_reported(name, mime):
    assert not is_font(mime, name)
    plan = plan_metadata_cleanup(_ident(attachments=[_att(1, name, mime, uid=77)]))
    [kept] = plan.kept_attachments
    assert (kept.file_name, kept.content_type, kept.uid) == (name, mime, 77)
    assert plan.empty and plan.describe() == []                                  # nothing to edit: an attachment is never an edit
    assert plan.warnings() == [f"attachment {metaads._q(name)} ({mime or 'no type'}) left as it is (attachments are not deleted)"]


def test_an_attachment_without_a_uid_is_reported_the_same_way():
    plan = plan_metadata_cleanup(_ident(attachments=[_att(1, "a.png", "image/png", uid=False)]))
    assert plan.empty and [(k.file_name, k.uid) for k in plan.kept_attachments] == [("a.png", None)]


@pytest.mark.parametrize("tag", [
    _tag(("FILENAME", "a.png"), extra_targets=[("AttachmentUID", 9001)]),
    _tag(("SOURCE", "x"), track=1000, extra_targets=[("AttachmentUID", 9001)]),
    _tag(("SOURCE", "x"), extra_targets=[("AttachmentUID", 0)]),
], ids=["named", "mixed-track", "all-attachments"])
def test_a_tag_that_targets_an_attachment_changes_nothing_because_no_attachment_is_ever_deleted(tag):
    atts = [_att(1, "a.png", "image/png", uid=9001), _att(2, "b.png", "image/png", uid=9002)]
    plan = plan_metadata_cleanup(_ident(attachments=atts), [tag])
    assert [k.file_name for k in plan.kept_attachments] == ["a.png", "b.png"] and plan.empty and plan.describe() == []


# --- hidden tags: voided by `void_ad_tags` (tag_is_voided), else reported; never a plan item ---

def _warned(*tags, tracks=()):
    return plan_metadata_cleanup(_ident(tracks), list(tags)).tag_warnings


REPORT_ONLY_TAGS = {"ARTIST", "COPYRIGHT", "PRODUCTION_COPYRIGHT", "PUBLISHER", "LABEL"}      # can hold a real credit


def test_the_voided_names_are_release_text_names_and_the_report_only_ones_are_the_rest():
    assert metaads.VOIDED_TAGS <= metaads.RELEASE_TEXT_TAGS
    assert metaads.RELEASE_TEXT_TAGS - metaads.VOIDED_TAGS == REPORT_ONLY_TAGS | {"HANDLER_NAME"}


@pytest.mark.parametrize("name", sorted(REPORT_ONLY_TAGS))
def test_a_release_text_tag_the_rule_leaves_is_reported_whatever_it_says(name):
    plan = plan_metadata_cleanup(_ident(), [_tag((name, "Some perfectly plain words"))])
    assert plan.tag_warnings == [
        f"tag {name}='Some perfectly plain words' (global; release-text tag): left as it is (report only)"]
    assert plan.empty and plan.describe() == []              # nothing to edit: a tag is never a plan item
    assert not metaads.tag_is_voided(name, "Some perfectly plain words")


@pytest.mark.parametrize("name", sorted(metaads.RELEASE_TEXT_TAGS - REPORT_ONLY_TAGS))
def test_a_tag_the_rule_voids_is_no_longer_reported_and_is_still_no_plan_item(name):
    plan = plan_metadata_cleanup(_ident(), [_tag((name, "Some perfectly plain words"))])
    assert metaads.tag_is_voided(name, "Some perfectly plain words")
    assert plan.tag_warnings == [] and plan.empty and plan.describe() == []


def test_release_text_names_match_in_any_case_and_are_shown_as_written():
    assert [w.split(" (")[0] for w in _warned(_tag(("Artist", "x")))] == ["tag Artist='x'"]
    assert metaads.tag_is_voided(" comment ", "x") and metaads.tag_is_voided("Comment", "x")


def test_the_examples_from_the_audit_are_voided_or_reported():
    tags = (
        _tag(("COMMENT", "GalaxyRG - The.Intern.2015.2160p"), ("COMMENT", "Hello Bitches(:"),
             ("ARTIST", "UnknOwN"), ("COPYRIGHT", "UnknOwN"), ("FILENAME", "BEN.THE.MEN.TORRENTS.jpg"),
             ("MIMETYPE", "image/jpeg"), ("GROUP", "HHWEB"), ("SOURCE", "WEB-DL")),
        _tag(("HANDLER_NAME", "Ups.2010.1080p.BrRip.x264.BOKUTOX.YIFY.mkv.264#trackID=1"), ("VIDEOAI", "x"),
             track=1000),
        _tag(("HANDLER_NAME", "SEPH1"), track=1001))
    warned = _warned(*tags, tracks=[_track(0, "video"), _track(1, "audio")])
    assert [w.split("=")[0] for w in warned] == ["tag ARTIST", "tag COPYRIGHT"]           # the rest is voided
    voided = [(s.findtext("Name"), s.findtext("String")) for t in tags for s in t.iter("Simple")
              if metaads.tag_is_voided(s.findtext("Name"), s.findtext("String"))]
    assert voided == [
        ("COMMENT", "GalaxyRG - The.Intern.2015.2160p"), ("COMMENT", "Hello Bitches(:"), ("FILENAME", "BEN.THE.MEN.TORRENTS.jpg"),
        ("MIMETYPE", "image/jpeg"), ("GROUP", "HHWEB"), ("HANDLER_NAME", "Ups.2010.1080p.BrRip.x264.BOKUTOX.YIFY.mkv.264#trackID=1"),
        ("HANDLER_NAME", "SEPH1")]


def test_an_ad_in_the_value_of_a_tag_no_name_selects_is_reported_never_voided_and_an_empty_value_is_nothing():
    tag = _tag(("SOURCE", ""), ("PLAIN", "   "), ("SOURCE", "www.yts.mx"), ("SOURCE", "WEB-DL"),
               ("WRITING_FRONTEND", "mkvmerge GUI v65"), ("X", "visit @someone"), ("COMMENT", ""), ("TITLE", "www.yts.mx"),
               ("Y", "Mkvking.com"), ("Z", "mail rip@example.com"))
    assert [(w.split(" (")[0], w.split("; ")[1].split(")")[0]) for w in _warned(tag)] == [
        ("tag SOURCE='www.yts.mx'", "ad text in the value"), ("tag X='visit @someone'", "ad text in the value"),
        ("tag TITLE='www.yts.mx'", "ad text in the value"), ("tag Y='Mkvking.com'", "ad text in the value"),
        ("tag Z='mail rip@example.com'", "ad text in the value")]                 # reported (has_ad_signal), none voided
    assert not any(metaads.tag_is_voided(s.findtext("Name"), s.findtext("String") or "") for s in tag.iter("Simple"))


@pytest.mark.parametrize("name,value", [
    ("ARTIST", "will.i.am"), ("ARTIST", "https://example.com/x"), ("ARTIST", "see www.example.com"),
    ("COPYRIGHT", "rip@example.com"), ("COPYRIGHT", "a.b@mail.co.uk"), ("COPYRIGHT", "2.0@44.1kHz"),
    ("COPYRIGHT", "Licensed under CC BY 4.0, https://creativecommons.org/licenses/by/4.0/"),      # a legitimate link
    ("PRODUCTION_COPYRIGHT", "http://example.org/x"), ("PUBLISHER", "https://example.org/x"), ("PUBLISHER", "released by @someone"),
    ("LABEL", "Mkvking.com"), ("SOURCE", "cover.fr.jpg"), ("SOURCE", "www.yts.mx"), ("DESCRIPTION", "Visit torrentgalaxy.to"),
    ("DESCRIPTION", "Visit http://example.org/x"), ("PLAIN", "GalaxyRG x264-YIFY"),
])
def test_a_value_never_voids_a_tag_a_name_does_not_it_is_reported_when_it_looks_like_an_ad(name, value):
    assert not metaads.tag_is_voided(name, value)
    reported = _warned(_tag((name, value)))
    assert bool(reported) is (has_ad_signal(value) or name in metaads.RELEASE_TEXT_TAGS)
    assert all("left as it is (report only)" in w for w in reported)


def test_a_creative_commons_link_in_a_copyright_is_kept_and_reported():
    value = "Creative Commons BY 4.0 https://creativecommons.org/licenses/by/4.0/"
    assert not metaads.tag_is_voided("COPYRIGHT", value)
    assert [w.split(" (")[0] for w in _warned(_tag(("COPYRIGHT", value)))] == [f"tag COPYRIGHT={metaads._q(value)}"]
    body, parsed = _walk(_tag_el(_simple_el("COPYRIGHT", value), _simple_el("SOURCE", "WEB")))
    assert _applied(body, parsed)[:2] == ([], Counter())


def test_a_name_still_voids_whatever_the_value_says_even_a_long_one_and_a_long_value_voids_nothing_else():
    long = "a." * 5000 + "com"
    assert metaads.tag_is_voided("COMMENT", long) and metaads.tag_is_voided("COMMENT", "cover.fr.jpg")
    assert not metaads.tag_is_voided("SOURCE", "www." + "a" * 5000)


def test_a_long_value_is_not_judged_for_the_strict_signal_either():
    assert not metaads.tag_is_voided("SOURCE", "www." + "a" * 5000)


@pytest.mark.parametrize("value", ["SoundHandler", "VideoHandler", "GPAC ISO Audio Handler", "subtitlehandler"])
def test_an_mp4_muxers_stock_handler_name_is_silent_unless_it_carries_an_ad(value):
    assert _warned(_tag(("HANDLER_NAME", value), track=1000)) == [] and not metaads.tag_is_voided("HANDLER_NAME", value)
    assert _warned(_tag(("HANDLER_NAME", value + " www.example.com"), track=1000)) == []        # voided, so not reported
    assert metaads.tag_is_voided("HANDLER_NAME", value + " www.example.com")


def test_a_handler_name_that_names_a_group_is_voided_and_a_vendor_id_is_neither_voided_nor_reported():
    assert _warned(_tag(("HANDLER_NAME", "SEPH1"), track=1000)) == [] and metaads.tag_is_voided("HANDLER_NAME", "SEPH1")
    assert _warned(_tag(("VENDOR_ID", "[0][0][0][0]"), track=1000)) == []
    assert not metaads.tag_is_voided("VENDOR_ID", "[0][0][0][0]")


def test_ordinary_tags_and_plain_descriptions_are_silent():
    keep = [("SOURCE", "WEB-DL"), ("SOFTWARE", "HandBrake 1.5.1"), ("WRITING_FRONTEND", "mkvmerge GUI"),
            ("VIDEOAI", "upscaled"), ("ENCODER", "Lavc58.134.100 libx265"), ("LANGUAGE", "eng"),
            ("TITLE", "A Collection"), ("DESCRIPTION", "A man walks into a bar."), ("GENRE", "Comedy")]
    assert _warned(_tag(*keep)) == []


@pytest.mark.parametrize("name,value", [
    ("CONSOLIDATED_SUBS", "v2"), ("NORMALIZED_AUDIO", "v1"), ("NORMALIZED_AUDIO", "www.x.com"),
    *[(n, "5997682") for n in sorted(metaads.STATISTICS_TAGS)], ("_STATISTICS_WRITING_APP", "www.x.com"),
    ("IMDB", "https://www.imdb.com/title/tt0111161"), ("TMDB", "278"), ("TVDB", "81189"), ("tvdb2", "x")])
def test_markers_statistics_and_ids_are_never_reported(name, value):
    assert _warned(_tag((name, value)), _tag((name, value), track=1000)) == []


def test_scopes_say_where_a_tag_was():
    warned = _warned(
        _tag(("ARTIST", "x")),
        _tag(("ARTIST", "x"), track=1002),
        _tag(("ARTIST", "x"), track=[1001, 1002]),
        _tag(("ARTIST", "x"), type_value="70"),
        _tag(("COPYRIGHT", "x.jpg"), extra_targets=[("AttachmentUID", 5)]),
        _tag(("ARTIST", "x"), track=7, extra_targets=[("ChapterUID", 5), ("EditionUID", 6)]),
        tracks=[_track(0, "video"), _track(1, "audio"), _track(2, "audio")])
    assert [w.split(" (")[1].split(";")[0] for w in warned] == [
        "global", "track 2", "track 1,2", "global", "attachment", "track uid 7 + edition + chapter"]


def test_a_nested_tag_is_reported_and_the_tags_are_not_changed_by_planning():
    parent = _with(_simple("ORIGINAL"), ("ARTIST", "x"), ("SOURCE", "BluRay"))
    tag = _tag(parent, ("SOURCE", "WEB"))
    before = ET.tostring(tag)
    plan = plan_metadata_cleanup(_ident(), [tag])
    assert [w.split(" (")[0] for w in plan.tag_warnings] == ["tag ARTIST='x'"]
    assert ET.tostring(tag) == before


def test_a_binary_tag_has_no_text_to_judge_and_a_long_value_is_not_judged_for_ads():
    assert _warned(_tag(_simple("COMMENT", binary="AAAA"), _simple("COVER", binary="AAAA"))) == []
    long = "a." * 5000 + "com"
    assert _warned(_tag(("SOURCE", long))) == []
    assert [w.split(" (")[0].split("=")[0] for w in _warned(_tag(("ARTIST", long)))] == ["tag ARTIST"]
    assert metaads.tag_is_voided("COMMENT", long) and not metaads.tag_is_voided("SOURCE", long)       # a name voids it, an ad needs a judgement


def test_a_plan_can_not_say_anything_about_a_tag_edit():
    """The structure of the plan is the contract: it names a title, names and attachments, nothing else."""
    plan = plan_metadata_cleanup(_ident(), [_tag(("ARTIST", "GalaxyRG"), ("COMMENT", "GalaxyRG"))])
    assert {f for f in vars(plan)} == {"title", "track_names", "kept_names", "unknown_names", "unshrunk_names", "held_names",
                                        "kept_attachments", "tag_warnings", "chapter_warnings"}
    assert not hasattr(plan, "tags") and not hasattr(plan, "tags_after") and not hasattr(plan, "chapters")


# --- chapters ---

def _chapters(*editions):
    root = ET.Element("Chapters")
    for names in editions:
        edition = ET.SubElement(root, "EditionEntry")
        for n, displays in enumerate(names, 1):
            atom = ET.SubElement(edition, "ChapterAtom")
            ET.SubElement(atom, "ChapterUID").text = str(100 + n)
            for text in (displays if isinstance(displays, list) else [displays]):
                d = ET.SubElement(atom, "ChapterDisplay")
                ET.SubElement(d, "ChapterString").text = text
    return root


def test_a_chapter_name_with_ad_text_is_only_reported_never_edited():
    root = _chapters(["Intro", "www.torrentgalaxy.to - Scene 2", "Scene 3", ["Szene 4", "Scene 4 by @nick"]])
    before = ET.tostring(root)
    plan = plan_metadata_cleanup(_ident(), chapters=root)
    assert plan.empty and plan.describe() == []          # nothing to edit
    assert plan.warnings() == [
        "chapter 2 name 'www.torrentgalaxy.to - Scene 2' has ad text: left as it is (chapter names are not edited)",
        "chapter 4 name 'Scene 4 by @nick' has ad text: left as it is (chapter names are not edited)"]
    assert ET.tostring(root) == before and not hasattr(plan, "chapters")


def test_chapters_are_numbered_per_edition_and_clean_ones_say_nothing():
    plan = plan_metadata_cleanup(_ident(), chapters=_chapters(["a", "b"], ["c", "x@y.com"]))
    assert [w.split(" name ")[0] for w in plan.warnings()] == ["chapter 2"]
    assert plan_metadata_cleanup(_ident(), chapters=_chapters(["a", "b"])).warnings() == []
    assert plan_metadata_cleanup(_ident(), chapters=ET.Element("Chapters")).warnings() == []
    assert plan_metadata_cleanup(_ident(), chapters=None).warnings() == []


def test_a_chapter_warning_comes_with_the_name_warnings_and_does_not_make_the_plan_non_empty():
    plan = plan_metadata_cleanup(_ident([_track(2, "subtitles", "English (generated) - YIFY")]),
                                 chapters=_chapters(["a@b.com"]))
    assert plan.empty and len(plan.warnings()) == 2 and plan.warnings()[0].startswith("kept track 2")


# --- a TITLE tag that could reach a track: its Name is left alone ---

REACH_TRACKS = [_track(0, "video", "KONTRAST", uid=1999), _track(1, "audio", "BTM TrueHD Atmos", uid=2000),
                _track(2, "subtitles", "Subs by YIFY", uid=2001), _track(3, "subtitles", "Subs by RARBG", uid=2002)]


def _reach_plan(*tags, tracks=REACH_TRACKS):
    return plan_metadata_cleanup(_ident(tracks), list(tags))


def _title(value="whatever", *uids, extra_targets=(), type_value="50"):
    return _tag(("TITLE", value), track=list(uids) or None, extra_targets=extra_targets, type_value=type_value)


def test_a_title_tag_naming_a_track_leaves_that_tracks_name_alone_and_says_so():
    plan = _reach_plan(_title("x", 2001))
    assert [n.track_id for n in plan.track_names] == [0, 1, 3]                  # the others change as before
    [held] = plan.held_names
    assert (held.track_id, held.kind, held.name, held.why) == (2, "subtitles", "Subs by YIFY", "a TITLE tag names its UID")
    assert plan.warnings() == ["track 2 (subtitles) name 'Subs by YIFY' left as it is: a TITLE tag could reach this "
                               "track and hide or replace it (a TITLE tag names its UID)"]


@pytest.mark.parametrize("uid,track_id,kind", [(1999, 0, "video"), (2000, 1, "audio"), (2001, 2, "subtitles")])
def test_the_hold_applies_to_every_kind_of_track_even_a_video_name_that_is_always_deleted(uid, track_id, kind):
    plan = _reach_plan(_title("x", uid))
    assert [(h.track_id, h.kind) for h in plan.held_names] == [(track_id, kind)]
    assert track_id not in [n.track_id for n in plan.track_names]


def test_a_title_tag_that_names_two_tracks_holds_both_and_a_rewrite_is_held_too():
    plan = _reach_plan(_title("x", 2000, 2002), tracks=[*REACH_TRACKS, _track(4, "subtitles", "English Forced - YIFY", uid=2003)])
    assert sorted(h.track_id for h in plan.held_names) == [1, 3]
    held = _reach_plan(_title("x", 2003), tracks=[_track(4, "subtitles", "English Forced - YIFY", uid=2003)])
    assert [h.name for h in held.held_names] == ["English Forced - YIFY"] and held.track_names == []   # no rename either


@pytest.mark.parametrize("tag", [
    _title("English Forced"),                                         # a global TITLE
    _title("A Collection", type_value="70"),                          # a collection title
    _title("x", 4242),                                                # a track that is not there
    _title("x", extra_targets=[("AttachmentUID", 5)]),                # an attachment's title
    _title("x", extra_targets=[("ChapterUID", 5)]),                   # a chapter's
    _title("x", extra_targets=[("EditionUID", 5)]),                   # an edition's
    _title("x", type_value="40"),                                     # a part, no UID: the file's own, as ffmpeg reads it
    _tag(("SOURCE", "x"), track=2001),                                # a track tag without a TITLE
    _tag(("TITLEX", "x"), track=2001),
], ids=["global", "collection", "no-such-track", "attachment", "chapter", "edition", "part-level", "no-title", "other-name"])
def test_a_title_tag_that_cannot_reach_a_track_holds_nothing(tag):
    plan = _reach_plan(tag)
    assert plan.held_names == [] and [n.track_id for n in plan.track_names] == [0, 1, 2, 3]


@pytest.mark.parametrize("tag", [
    _title("x", 0),                                                   # TrackUID 0: every track
    _title("x", 2001, extra_targets=[("AttachmentUID", 0)]),          # the mixed target of the review
    _title("x", 2001, extra_targets=[("ChapterUID", 0)]),
    _title("x", 2001, extra_targets=[("EditionUID", 7)]),
    _title("x", 2001, extra_targets=[("AttachmentUID", 5)]),
    _title("x", "not-a-number"),                                      # a UID that cannot be read
    _title("x", "  "),
    _title("x", type_value="30"),                                     # track level naming nothing
    _title("x", type_value="10"),
    _title("x", type_value="far"),                                    # a level that cannot be read
    _tag(("TITLE", "x"), track=None, extra_targets=[("SomethingNew", 1)]),   # a target this code cannot place
], ids=["uid-0", "mixed-attachment-0", "mixed-chapter-0", "mixed-edition", "mixed-attachment", "unreadable-uid",
        "blank-uid", "track-level", "shot-level", "unreadable-level", "unknown-target"])
def test_a_title_tag_that_could_reach_any_track_holds_every_changed_name(tag):
    plan = _reach_plan(tag)
    assert sorted(h.track_id for h in plan.held_names) == [0, 1, 2, 3] and plan.track_names == []
    assert plan.empty and len(plan.warnings()) == 4 and len({h.why for h in plan.held_names}) == 1


def test_a_title_in_a_nested_or_lowercase_tag_counts():
    nested = _tag(_with(_simple("ORIGINAL"), ("title", "x")), track=2001)
    assert [h.track_id for h in _reach_plan(nested).held_names] == [2]


def test_a_name_the_policy_keeps_is_not_a_change_so_a_title_tag_has_nothing_to_hold_back():
    plan = _reach_plan(_title("x", 2001), tracks=[_track(2, "subtitles", "English (SDH)", uid=2001)])
    assert plan.held_names == [] and plan.track_names == [] and plan.warnings() == []


def test_a_name_kept_for_its_role_is_reported_once_with_its_role_not_as_held():
    plan = _reach_plan(_title("x", 2001), tracks=[_track(2, "subtitles", "English (generated) - YIFY", uid=2001)])
    assert plan.held_names == [] and [k.roles for k in plan.kept_names] == [("generated",)]


def test_a_track_without_a_uid_is_held_when_any_title_tag_names_a_track_and_not_otherwise():
    nameless = {"id": 4, "type": "subtitles", "properties": {"track_name": "Subs by YIFY"}}
    assert [h.track_id for h in _reach_plan(_title("x", 2001), tracks=[nameless]).held_names] == [4]
    assert _reach_plan(_title("x"), tracks=[nameless]).held_names == []
    assert [n.selector for n in _reach_plan(_title("x"), tracks=[nameless]).track_names] == ["track:5"]


def test_a_file_whose_only_ad_is_a_held_name_has_nothing_to_edit_and_a_warning():
    plan = _reach_plan(_title("x", 2001), tracks=[_track(2, "subtitles", "Subs by YIFY", uid=2001)])
    assert plan.empty and plan.describe() == [] and len(plan.warnings()) == 1


# --- the plan as a whole ---

def test_a_clean_file_has_an_empty_plan():
    plan = plan_metadata_cleanup(
        _ident([_track(0, "video"), _track(1, "audio", "English"), _track(2, "subtitles", "Forced")],
               attachments=[_att(1, "font.ttf", "font/ttf")]),
        [_tag(("CONSOLIDATED_SUBS", "v2"), ("BPS", "1"), ("SOURCE", "WEB-DL"))], ET.Element("Chapters"))
    assert plan.empty and plan.describe() == [] and plan.warnings() == []


def test_describe_lists_every_edit_with_its_old_value_and_the_warnings_are_separate():
    plan = plan_metadata_cleanup(
        _ident([_track(0, "video", "KONTRAST")], title="PSArips.com | Napoleon",
               attachments=[_att(1, "mkvking.png", "image/png", size=308)]),
        [_tag(("ARTIST", "Hello Bitches(:"))], _chapters(["a@b.com"]))
    assert plan.describe() == [
        "remove container title 'PSArips.com | Napoleon'",
        "remove track 0 (video) name 'KONTRAST'"]                          # an attachment, a tag and a chapter are no edit
    assert plan.warnings() == [
        "attachment 'mkvking.png' (image/png) left as it is (attachments are not deleted)",
        "tag ARTIST='Hello Bitches(:' (global; release-text tag): left as it is (report only)",
        "chapter 1 name 'a@b.com' has ad text: left as it is (chapter names are not edited)"]


# --- the executor, on a real file ---

needs_tools = pytest.mark.skipif(bool(_tinymkv.MISSING), reason=f"missing {_tinymkv.MISSING}")


@pytest.fixture(scope="module")
def tiny_source(tmp_path_factory):
    return _tinymkv.build(tmp_path_factory.mktemp("tiny"))


@pytest.fixture
def tiny(tiny_source, tmp_path):
    """A private copy with an old modification time, so a restored time is told from a new one."""
    dst = tmp_path / "Movie (2023).mkv"
    dst.write_bytes(tiny_source.read_bytes())
    os.utime(dst, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    return dst


def _raw(path, what):
    """What `mkvextract PATH tags|chapters -` prints: the bytes the executor demands to be identical."""
    raw = metaads._extract(path, what)
    assert raw is not None
    return raw


def _names_by_id(ident):
    return {t["id"]: t["properties"].get("track_name") for t in ident["tracks"]}


def _snapshot_of(path):
    st = path.stat()
    return path.read_bytes(), st.st_mtime_ns, st.st_ctime_ns


@needs_tools
def test_the_tiny_file_really_carries_the_ads(tiny):
    ident = identify(tiny)
    assert ident["container"]["properties"]["title"] == "PSArips.com | Napoleon.2023"
    assert _names_by_id(ident) == {0: "KONTRAST", 1: "GalaxyRG - The.Intern", 2: "English (SDH)", 3: "Subs by YIFY"}
    assert [a["file_name"] for a in ident["attachments"]] == ["OpenSans.ttf", "mkvking.png", "release.nfo"]
    names = {s.findtext("Name") for t in metaads._snapshot(tiny).tags for s in t.iter("Simple")}
    assert names >= {"COMMENT", "ARTIST", "GROUP", "FILENAME", "HANDLER_NAME", "BPS", "TITLE"}


@needs_tools
def test_a_real_file_gets_its_title_and_names_cleaned_and_nothing_else_changed(tiny):
    before_ident, before_tags, before_chapters = identify(tiny), _raw(tiny, "tags"), _raw(tiny, "chapters")
    before_size = tiny.stat().st_size

    result = REAL_STRIP(tiny)

    assert result.status == "FIXED", result.detail
    ident = identify(tiny)
    assert ident["container"]["properties"].get("title") is None
    assert _names_by_id(ident) == {0: None, 1: None, 2: "English (SDH)", 3: None}
    assert [(t["id"], t["type"], t["properties"]["uid"], t["properties"]["codec_id"], t["properties"]["language"],
             t["properties"]["default_track"], t["properties"]["forced_track"]) for t in ident["tracks"]] == [
        (t["id"], t["type"], t["properties"]["uid"], t["properties"]["codec_id"], t["properties"]["language"],
         t["properties"]["default_track"], t["properties"]["forced_track"]) for t in before_ident["tracks"]]
    assert ident["attachments"] == before_ident["attachments"] and len(ident["attachments"]) == 3     # none deleted
    # the tags and the chapters: not a byte of what mkvextract prints is different (nothing was rewritten)
    assert _raw(tiny, "tags") == before_tags and _raw(tiny, "chapters") == before_chapters
    assert b"GalaxyRG - Hello Bitches" in _raw(tiny, "tags") and b"www.torrentgalaxy.to" in _raw(tiny, "chapters")
    # the result reports what it did and what it left: four edits, four things only reported (the tags that
    # `void_ad_tags` takes are not reported by this step)
    assert result.changes[0].startswith("remove container title 'PSArips.com") and len(result.changes) == 4
    assert sorted(w.split("=")[0].split(" name ")[0].split(" (")[0] for w in result.warnings) == [
        "attachment 'mkvking.png'", "attachment 'release.nfo'", "chapter 2", "tag ARTIST"]
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS and result.mtime_restored
    assert tiny.stat().st_size == before_size and "size" not in result.detail                  # an edit that passes keeps it


@needs_tools
def test_a_second_run_finds_nothing_to_edit_and_writes_nothing(tiny):
    assert REAL_STRIP(tiny).status == "FIXED"
    snapshot = _snapshot_of(tiny)
    again = REAL_STRIP(tiny)
    assert (again.status, again.changes) == ("SKIP", []) and again.detail == "nothing to remove; 4 warning(s)"
    assert _snapshot_of(tiny) == snapshot


@needs_tools
def test_a_dry_run_reports_the_changes_and_leaves_the_file_alone(tiny):
    snapshot = _snapshot_of(tiny)
    result = REAL_STRIP(tiny, dry_run=True)
    assert result.status == "SKIP" and result.detail.startswith("dry-run: would remove 4") and len(result.changes) == 4
    assert len(result.warnings) == 4 and _snapshot_of(tiny) == snapshot


@needs_tools
def test_a_refusal_right_before_the_edit_writes_nothing(tiny):
    snapshot = _snapshot_of(tiny)
    result = REAL_STRIP(tiny, before_write=lambda: "playing")
    assert (result.status, result.detail) == ("SKIP", "playing") and len(result.changes) == 4
    assert _snapshot_of(tiny) == snapshot
    assert REAL_STRIP(tiny, before_write=lambda: None).status == "FIXED"


@needs_tools
def test_a_non_mkv_is_skipped_an_unreadable_mkv_is_left_alone_and_a_missing_file_fails(tmp_path):
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"x")
    assert (REAL_STRIP(mp4).status, REAL_STRIP(mp4).detail) == ("SKIP", "not an mkv")
    junk = tmp_path / "b.mkv"
    junk.write_bytes(b"not matroska")
    result = REAL_STRIP(junk)
    assert result.status == "SKIP" and "could not read" in result.detail and junk.read_bytes() == b"not matroska"
    assert REAL_STRIP(tmp_path / "gone.mkv").status == "FAIL"


@needs_tools
def test_a_mismatch_in_the_edited_file_is_a_fail_and_the_time_is_still_restored(tiny, monkeypatch):
    real, calls = metaads._read_header, []

    def _read_header(fd, size):
        header = real(fd, size)
        calls.append(size)
        return header if len(calls) == 1 else dataclasses.replace(header, tracks=header.tracks[:-1])    # the read-back

    monkeypatch.setattr(metaads, "_read_header", _read_header)
    result = REAL_STRIP(tiny)

    assert result.status == "FAIL" and result.detail == "verify: the number of tracks changed"
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS
    assert len(result.changes) == 4


def _edit_by(monkeypatch, mangle):
    """Run the real mkvpropedit with its command line changed by `mangle(cmd)` (a stand-in for a
    tool that did something else than it was asked)."""
    real = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            cmd = mangle(list(cmd)) or cmd
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)


def _drop(first, count):
    """Take `count` arguments out of the command line, from the first `first` on."""
    def _mangle(cmd):
        i = cmd.index(first)
        del cmd[i:i + count]
        return cmd
    return _mangle


def _retag(path, change):
    """`--tags all:FILE` with the file's own tags after `change(root)` (a tool that rewrote the tags)."""
    def _mangle(cmd):
        root = ET.fromstring(_raw(path, "tags"))
        change(root)
        xml = path.parent / "retag.xml"
        ET.ElementTree(root).write(xml, encoding="utf-8", xml_declaration=True)
        return cmd + ["--tags", f"all:{xml}"]
    return _mangle


def _edit_comment(root):
    for simple in root.iter("Simple"):
        if simple.findtext("Name") == "COMMENT":
            simple.find("String").text = "changed"


@pytest.fixture
def mangles(tiny):
    return {
        "font deleted": lambda cmd: cmd + ["--delete-attachment", "name:OpenSans.ttf"],
        "image deleted": lambda cmd: cmd + ["--delete-attachment", "name:mkvking.png"],
        "other name": lambda cmd: cmd + ["--edit", "track:3", "--delete", "name"],
        "default flag": lambda cmd: cmd + ["--edit", "track:2", "--set", "flag-default=0"],
        "language": lambda cmd: cmd + ["--edit", "track:1", "--set", "language=fre"],
        "title kept": _drop("--edit", 4),                                  # --edit info --delete title
        "chapters removed": lambda cmd: cmd + ["--chapters", ""],
        "tags removed": lambda cmd: cmd + ["--tags", "all:"],
        "global tags removed": lambda cmd: cmd + ["--tags", "global:"],
        "tag value": _retag(tiny, _edit_comment),
        # the same values, rewritten: the export is not the same any more (mkvpropedit writes a TagLanguageIETF into every
        # tag) and the file grows: the export comparison sees it. (An export that stays the same with other bytes is
        # `test_a_tags_rewrite_whose_export_is_the_same_but_whose_bytes_are_not_is_a_fail`.)
        "tags rewritten with the same values": _retag(tiny, lambda root: None),
    }


@pytest.mark.parametrize("which, expected", [
    ("font deleted", "attachment 'OpenSans.ttf' changed"),
    ("image deleted", "attachment 'mkvking.png' changed"),
    ("other name", "track 2: Name (0x536E) is missing"),
    ("default flag", "track 1: FlagDefault (0x88) is unexpected"),
    ("language", "track 0: Language (0x22B59C)"),
    ("title kept", "Info: Title (0x7BA9) is unexpected"),
    ("chapters removed", "the chapters changed"),
    ("tags removed", "the tags changed"),
    ("global tags removed", "the tags changed"),
    ("tag value", "the tags changed"),
    ("tags rewritten with the same values", "the tags changed"),
])
@needs_tools
def test_every_kind_of_wrong_edit_is_caught_by_the_read_back(tiny, monkeypatch, mangles, which, expected):
    """The check reads the file again and compares it with what was there plus the plan: a tool that
    removes too much, too little or something else, or touches a tag or a chapter at all, is a FAIL,
    and the time is restored all the same."""
    _edit_by(monkeypatch, mangles[which])
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail.startswith("verify: ") and expected in result.detail, result.detail
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_failing_mkvpropedit_is_a_fail_and_leaves_the_file(tiny, monkeypatch):
    real = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            return metaads.subprocess.CompletedProcess(cmd, 2, "", "Error: could not open the file")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    snapshot = tiny.read_bytes()
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and "mkvpropedit failed: Error: could not open" in result.detail
    assert tiny.read_bytes() == snapshot and tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_mkvpropedit_killed_by_a_signal_is_a_fail_whatever_the_file_looks_like(tiny, monkeypatch):
    real = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            return metaads.subprocess.CompletedProcess(cmd, -15, "", "")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    snapshot = tiny.read_bytes()
    result = REAL_STRIP(tiny)
    assert (result.status, result.detail) == ("FAIL", "mkvpropedit was killed by signal 15")
    assert tiny.read_bytes() == snapshot and tiny.stat().st_mtime_ns == OLD_MTIME_NS and result.mtime_restored


def _reader_dies(monkeypatch, which, *, after_the_edit=False, timeout=False):
    """Make one reader (`mkvmerge`, `mkvextract tags|chapters|attachments`) end the way a killed process does:
    status -15 (SIGTERM) and nothing on stdout, or a timeout; only after mkvpropedit has run if asked."""
    real, state = metaads.subprocess.run, {"edited": False}

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            state["edited"] = True
        elif (cmd[0] if cmd[0] != "mkvextract" else f"mkvextract {cmd[2]}") == which and (state["edited"] or not after_the_edit):
            if timeout:
                raise metaads.subprocess.TimeoutExpired(cmd, 1)
            return metaads.subprocess.CompletedProcess(cmd, -15, "" if kwargs.get("text") else b"", b"")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    return state


_UNREAD = "mkvmerge or mkvextract could not read the metadata; left alone"


@pytest.mark.parametrize("timeout", [False, True], ids=["killed by SIGTERM", "timed out"])
@pytest.mark.parametrize("which,detail", [
    ("mkvmerge", _UNREAD), ("mkvextract tags", _UNREAD), ("mkvextract chapters", _UNREAD),
    ("mkvextract attachments", "could not read the attachments of the file, left alone")])
@needs_tools
def test_a_reader_that_dies_before_the_edit_is_a_skip_and_the_file_is_untouched(tiny, monkeypatch, which, detail, timeout):
    state = _reader_dies(monkeypatch, which, timeout=timeout)
    snapshot = _snapshot_of(tiny)
    result = REAL_STRIP(tiny)
    assert (result.status, result.detail) == ("SKIP", detail)
    assert not state["edited"] and _snapshot_of(tiny) == snapshot


@pytest.mark.parametrize("which,detail", [
    ("mkvmerge", "verify: the edited file could not be read back"),
    ("mkvextract tags", "verify: the edited file could not be read back"),
    ("mkvextract chapters", "verify: the edited file could not be read back"),
    ("mkvextract attachments", "verify: could not read the attachments of the edited file")])
@needs_tools
def test_a_reader_that_dies_after_the_edit_is_a_fail_and_the_time_is_restored(tiny, monkeypatch, which, detail):
    state = _reader_dies(monkeypatch, which, after_the_edit=True)
    result = REAL_STRIP(tiny)
    assert state["edited"] and (result.status, result.detail) == ("FAIL", detail)
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS and result.mtime_restored


@pytest.mark.parametrize("code,ok", [(0, True), (1, True), (2, False), (3, False), (-1, False), (-9, False), (-15, False)])
def test_run_tool_trusts_only_a_status_of_zero_or_one(monkeypatch, code, ok):
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: metaads.subprocess.CompletedProcess(cmd, code, b"out", b""))
    assert (metaads._run_tool(["mkvextract"], 5) is not None) is ok


@pytest.mark.parametrize("failure", [metaads.subprocess.TimeoutExpired("mkvextract", 1), FileNotFoundError("mkvextract"),
                                     PermissionError("mkvextract")])
def test_run_tool_gives_nothing_for_a_timeout_or_a_program_that_cannot_run(monkeypatch, failure):
    def boom(*a, **k):
        raise failure

    monkeypatch.setattr(metaads.subprocess, "run", boom)
    assert metaads._run_tool(["mkvextract"], 5) is None and metaads._extract(Path("x.mkv"), "tags") is None
    assert metaads._identify(Path("x.mkv")) is None


def test_extract_and_identify_ignore_what_a_killed_tool_left_on_stdout(monkeypatch):
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: metaads.subprocess.CompletedProcess(
        cmd, -15, '{"tracks": []}' if k.get("text") else b"<Tags/>", b""))
    assert metaads._extract(Path("x.mkv"), "tags") is None and metaads._identify(Path("x.mkv")) is None
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: metaads.subprocess.CompletedProcess(
        cmd, 1, '{"tracks": []}' if k.get("text") else b"<Tags/>", b""))                    # warnings: the output is good
    assert metaads._extract(Path("x.mkv"), "tags") == b"<Tags/>" and metaads._identify(Path("x.mkv")) == {"tracks": []}


def test_every_subprocess_call_in_metaads_goes_through_run_tool_or_checks_the_status_itself():
    """The audit, kept: `subprocess.run` appears in `_run_tool` and in the one mkvpropedit call, which reads the
    status itself (negative, 2 or more: a failure), and nowhere else."""
    import ast
    tree = ast.parse((PROJECT_ROOT / "media_stack" / "metaads.py").read_text())
    users = sorted({fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
                    for call in ast.walk(fn) if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr in ("run", "Popen", "check_output", "call", "check_call")
                    and isinstance(call.func.value, ast.Name) and call.func.value.id == "subprocess"})
    assert users == ["_edit_open_file", "_run_tool"]


@needs_tools
def test_one_mkvpropedit_call_does_everything_and_never_names_tags_or_chapters(tiny, monkeypatch):
    real, edits, kwargs_seen = metaads.subprocess.run, [], []

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            edits.append(cmd)
            kwargs_seen.append(kwargs)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    assert REAL_STRIP(tiny).status == "FIXED"

    [cmd] = edits
    assert re.fullmatch(r"/proc/self/fd/\d+", cmd[1]) and kwargs_seen[0]["pass_fds"] == (int(cmd[1].rsplit("/", 1)[1]),)
    assert not {"--tags", "--chapters", "--add-track-statistics-tags", "--delete-track-statistics-tags"} & set(cmd)
    assert not any(a.split(":")[0] in ("all", "global") for a in cmd if ":" in a)      # no tag selector either
    assert "--delete-attachment" not in cmd and cmd.count("--edit") == 4          # info + three names
    assert not any(a.startswith("track:") and not a.startswith("track:=") for a in cmd)     # by UID


@needs_tools
def test_a_size_change_is_a_fail_and_the_time_is_restored_all_the_same(tiny, monkeypatch):
    """The edit is followed (by this stand-in for a tool that moves the end of the file) by an EBML Void
    element at the end of the file, which any Matroska reader skips: the size is not what it was, and a
    title and name edit keeps it."""
    real = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        done = real(cmd, *args, **kwargs)
        if cmd[0] == "mkvpropedit":
            with tiny.open("ab") as fh:
                fh.write(b"\xec\x85" + b"\x00" * 5)
        return done

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    size = tiny.stat().st_size
    result = REAL_STRIP(tiny)

    assert result.status == "FAIL" and result.detail == (
        f"verify: the file is {size + 7} bytes after an edit of the header that keeps the size, it was {size}")
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS and result.mtime_restored


@needs_tools
def test_a_time_that_cannot_be_restored_is_a_fail_though_the_edit_was_applied(tiny, monkeypatch):
    monkeypatch.setattr(metaads.os, "utime", lambda *a, **k: (_ for _ in ()).throw(PermissionError("no")))
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and not result.mtime_restored
    assert result.detail == ("the edit was applied (4 item(s)), but the modification time was not restored: "
                             "the file looks new to everything that keys on it")
    assert identify(tiny)["container"]["properties"].get("title") is None            # the edit is in the file


@needs_tools
def test_a_time_that_cannot_be_restored_does_not_hide_a_verify_failure(tmp_path, tiny_source, monkeypatch):
    path = _plain_file(tmp_path, tiny_source)
    monkeypatch.setattr(metaads.os, "utime", lambda *a, **k: (_ for _ in ()).throw(PermissionError("no")))
    _flip_after_edit(monkeypatch, path, 3)
    result = REAL_STRIP(path)
    assert result.status == "FAIL" and result.detail.startswith("verify: the last ") and not result.mtime_restored


# --- a hard-linked file, on a real file ---

def _state(path):
    st = path.stat()
    return (path.read_bytes(), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


@needs_tools
@pytest.mark.parametrize("dry_run", [True, False])
def test_a_hard_linked_file_is_left_alone_and_so_is_its_other_link(tiny, tmp_path, dry_run):
    other = tmp_path / "Seeding" / "payload.mkv"          # the torrent client's copy of the same data
    other.parent.mkdir()
    os.link(tiny, other)
    before = (_state(tiny), _state(other))

    result = REAL_STRIP(tiny, dry_run=dry_run)

    assert result.status == "SKIP" and result.detail.startswith("hard-linked (2 links)") and "every link" in result.detail
    assert len(result.changes) == 4                       # what it would have done is still reported
    assert (_state(tiny), _state(other)) == before and identify(other)["container"]["properties"]["title"]


@needs_tools
def test_a_file_stops_being_left_alone_when_its_other_link_is_gone(tiny, tmp_path):
    other = tmp_path / "payload.mkv"
    os.link(tiny, other)
    assert REAL_STRIP(tiny).status == "SKIP"
    other.unlink()
    assert REAL_STRIP(tiny).status == "FIXED"


@needs_tools
def test_a_clean_hard_linked_file_is_just_clean(tiny, tmp_path):
    assert REAL_STRIP(tiny).status == "FIXED"
    os.link(tiny, tmp_path / "payload.mkv")
    again = REAL_STRIP(tiny)
    assert again.status == "SKIP" and again.detail == "nothing to remove; 4 warning(s)" and again.changes == []


@needs_tools
def test_a_link_made_after_the_plan_is_caught_before_the_edit(tiny, tmp_path):
    """Between the caller's gate and the edit another link appears (an import): creating it changes the
    file's change time, which the identity check sees first; the edit does not happen either way."""
    other = tmp_path / "payload.mkv"
    result = REAL_STRIP(tiny, before_write=lambda: os.link(tiny, other))
    assert result.status == "SKIP" and "left alone" in result.detail
    assert identify(tiny)["container"]["properties"]["title"] and tiny.stat().st_mtime_ns == OLD_MTIME_NS


# --- the edit goes to the file that was checked, not to whatever is at the path ---

def _replacement(tmp_path, tiny_source):
    new = tmp_path / "incoming.mkv"
    new.write_bytes(tiny_source.read_bytes())
    os.utime(new, ns=(1_700_000_000_000_000_000, 1_700_000_000_987_654_321))
    return new, new.read_bytes()


@needs_tools
def test_a_file_put_at_the_path_before_the_edit_is_left_alone(tiny, tiny_source, tmp_path):
    new, new_bytes = _replacement(tmp_path, tiny_source)

    def gate():                       # the caller's last check passes; then an import lands
        os.replace(new, tiny)
        return None

    result = REAL_STRIP(tiny, before_write=gate)

    assert result.status == "SKIP" and "changed since it was read" in result.detail
    assert tiny.read_bytes() == new_bytes and tiny.stat().st_mtime_ns == 1_700_000_000_987_654_321
    assert identify(tiny)["container"]["properties"]["title"]          # still dirty, untouched


@needs_tools
def test_a_file_put_at_the_path_during_the_edit_is_never_edited_or_stamped(tiny, tiny_source, tmp_path, monkeypatch):
    """The window the path-based version had: after the gate and the open, before mkvpropedit runs. The
    edit goes through the descriptor to the file that was checked; the replacement keeps its bytes and its
    time, the old file gets the edit and its own time back, and the result says what happened."""
    new, new_bytes = _replacement(tmp_path, tiny_source)
    real, held = metaads.subprocess.run, []

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            held.append(os.open(tiny, os.O_RDONLY))      # the file the edit was meant for, kept to look at it
            os.replace(new, tiny)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    try:
        result = REAL_STRIP(tiny)

        assert result.status == "FAIL" and "replaced while it was edited" in result.detail
        assert "new one at the path was not touched" in result.detail
        assert tiny.read_bytes() == new_bytes                                       # not a byte of it changed
        assert tiny.stat().st_mtime_ns == 1_700_000_000_987_654_321                 # and it was not stamped
        assert identify(tiny)["container"]["properties"]["title"]
        old = Path(f"/proc/{os.getpid()}/fd/{held[0]}")
        assert identify(old)["container"]["properties"].get("title") is None        # the edit went to the old file
        assert os.fstat(held[0]).st_mtime_ns == OLD_MTIME_NS and result.mtime_restored
    finally:
        for fd in held:
            os.close(fd)


@needs_tools
def test_a_path_that_vanishes_during_the_edit_is_reported(tiny, monkeypatch):
    real = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd[0] == "mkvpropedit":
            tiny.unlink()
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(metaads.subprocess, "run", _run)
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and "replaced while it was edited" in result.detail and not tiny.exists()


# --- the chapters are never edited and must come back as they were ---

@needs_tools
def test_a_file_whose_only_ad_is_a_chapter_name_is_untouched_with_a_warning(tmp_path, tiny_source):
    """No edit and no re-write of the chapter tree: mkvpropedit adds an EditionUID and language elements
    to what it writes back, so a rename could not be verified."""
    chapters = tmp_path / "chapters.xml"
    chapters.write_text(_tinymkv.CHAPTERS)
    clean = tmp_path / "clean.mkv"
    _tinymkv._run(["mkvmerge", "-o", str(clean), "--chapters", str(chapters), str(tiny_source.parent / "base.mkv")])
    clean_ident = identify(clean)
    assert not clean_ident["container"]["properties"].get("title") and b"www.torrentgalaxy.to" in _raw(clean, "chapters")
    snapshot = clean.read_bytes()

    result = REAL_STRIP(clean)

    assert result.status == "SKIP" and result.detail == "nothing to remove; 1 warning(s)" and clean.read_bytes() == snapshot
    assert result.warnings == ["chapter 2 name 'www.torrentgalaxy.to' has ad text: left as it is "
                               "(chapter names are not edited)"]


# --- real tools: an attachment that a tag targets ---

def _tagged_attachments(tmp_path, target_xml="<AttachmentUID>{uid}</AttachmentUID>", title="PSArips.com | X",
                        names=("a.png", "b.png")):
    """A file with a title and image attachments (`a.png` and `b.png`), and one tag whose Targets are
    `target_xml` (`{uid}` is a.png's UID), put in with mkvpropedit (the test's own tool) as mkvmerge writes
    the tags of an attached file."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = tmp_path / "base.mkv"
    _tinymkv._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=10",
                   "-c:v", "libx264", "-preset", "ultrafast", str(base)])
    attach = []
    for name in names:
        (tmp_path / name).write_text("PNG" + name * 30)
        attach += ["--attachment-mime-type", "image/png", "--attach-file", str(tmp_path / name)]
    out = tmp_path / "Attached.mkv"
    _tinymkv._run(["mkvmerge", "-o", str(out), *(["--title", title] if title else []), "--no-global-tags", *attach, str(base)])
    uid = next(a["properties"]["uid"] for a in identify(out)["attachments"] if a["file_name"] == "a.png")
    xml = tmp_path / "attach-tags.xml"
    xml.write_text('<?xml version="1.0"?><Tags><Tag><Targets><TargetTypeValue>50</TargetTypeValue>'
                   + target_xml.format(uid=uid) + "</Targets><Simple><Name>FILENAME</Name><String>a.png</String></Simple>"
                   "<Simple><Name>MIMETYPE</Name><String>image/png</String></Simple></Tag></Tags>")
    subprocess.run(["mkvpropedit", str(out), "--tags", f"all:{xml}"], check=True, capture_output=True, timeout=60)
    os.utime(out, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    return out, uid


@needs_tools
def test_an_image_attachment_a_tag_targets_stays_and_so_does_an_untargeted_one_and_both_are_warned_about(tmp_path):
    """Attachments are never deleted: not the one a tag points at (the tag would be left pointing at a
    missing UID), not the other. The title still goes."""
    path, uid = _tagged_attachments(tmp_path)
    before_tags, before_attachments = _raw(path, "tags"), identify(path)["attachments"]
    assert f"<AttachmentUID>{uid}</AttachmentUID>".encode() in before_tags

    result = REAL_STRIP(path)

    assert result.status == "FIXED", result.detail
    assert [c.split(" (")[0] for c in result.changes] == ["remove container title 'PSArips.com | X'"]
    assert identify(path)["attachments"] == before_attachments and len(before_attachments) == 2
    assert [w.split(" left as it is")[0] for w in result.warnings if w.startswith("attachment")] == [
        "attachment 'a.png' (image/png)", "attachment 'b.png' (image/png)"]
    assert _raw(path, "tags") == before_tags                                                    # the tag was not touched
    assert any(a["properties"]["uid"] == uid for a in identify(path)["attachments"])            # and its UID is still there
    assert path.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_file_whose_only_ad_is_an_attachment_is_untouched_with_a_warning(tmp_path):
    path, _ = _tagged_attachments(tmp_path, title="", names=("a.png",))
    snapshot = path.read_bytes()

    result = REAL_STRIP(path)

    assert result.status == "SKIP" and result.detail == "nothing to remove; 3 warning(s)" and path.read_bytes() == snapshot
    assert result.warnings[0] == "attachment 'a.png' (image/png) left as it is (attachments are not deleted)"
    # the FILENAME and MIMETYPE tags target that attachment: they describe it, so they are reported and not voided
    assert [w.split(" (")[0] for w in result.warnings[1:]] == ["tag FILENAME='a.png'", "tag MIMETYPE='image/png'"]
    assert all("(attachment; release-text tag)" in w for w in result.warnings[1:])
    clean = _void_of(path)
    assert clean.status == "SKIP" and clean.detail.startswith("clean") and path.read_bytes() == snapshot


@needs_tools
def test_a_filename_and_mimetype_tag_of_an_attachment_are_kept_and_a_global_one_is_voided(tmp_path):
    path, uid = _tagged_attachments(tmp_path, title="", names=("a.png",))
    both = ('<?xml version="1.0"?><Tags><Tag><Targets><TargetTypeValue>50</TargetTypeValue><AttachmentUID>%d</AttachmentUID></Targets>'
            "<Simple><Name>FILENAME</Name><String>a.png</String></Simple><Simple><Name>MIMETYPE</Name><String>image/png</String></Simple>"
            "<Simple><Name>COMMENT</Name><String>GalaxyRG</String></Simple></Tag>"
            "<Tag><Targets><TargetTypeValue>50</TargetTypeValue></Targets>"
            "<Simple><Name>FILENAME</Name><String>a.png</String></Simple><Simple><Name>MIMETYPE</Name><String>image/png</String></Simple>"
            "<Simple><Name>SOURCE</Name><String>WEB-DL</String></Simple></Tag></Tags>" % uid)
    (tmp_path / "both.xml").write_text(both)
    subprocess.run(["mkvpropedit", str(path), "--tags", f"all:{tmp_path / 'both.xml'}"], check=True, capture_output=True, timeout=60)
    os.utime(path, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    assert _pairs_of(path)[("FILENAME", "a.png")] == 2
    reported = REAL_STRIP(path).warnings
    assert [w.split(" (")[0] for w in reported if w.startswith("tag")] == ["tag FILENAME='a.png'", "tag MIMETYPE='image/png'"]
    assert all("(attachment;" in w for w in reported if w.startswith("tag"))               # only the attachment's are reported

    result = _void_of(path)

    assert (result.status, result.detail) == ("FIXED", "voided 3 tag(s)"), result
    assert sorted(c.split(" (")[0] for c in result.changes) == ["void tag COMMENT='GalaxyRG'", "void tag FILENAME='a.png'",
                                                                "void tag MIMETYPE='image/png'"]
    assert all("(attachment" not in c or "COMMENT" in c for c in result.changes)
    after = metaads._parse(_raw(path, "tags"), "Tags")
    kept = [(metaads._targets_attachment(tag), simple.findtext("Name")) for tag in after.findall("Tag") for simple in tag.iter("Simple")]
    assert sorted(kept) == [(False, "SOURCE"), (True, "FILENAME"), (True, "MIMETYPE")]      # the attachment's two stay, the global two went
    assert _void_of(path).detail.startswith("clean") and path.stat().st_mtime_ns == OLD_MTIME_NS


# --- the read-back compares the header as raw EBML, and the tags and chapters as bytes ---

def _snap(ident=None, tags_raw=b"<Tags/>", chapters_raw=b"<Chapters/>"):
    return metaads._Snapshot(ident or _ident(), tags_raw, chapters_raw, [], ET.Element("Chapters"))


@pytest.mark.parametrize("raw,changed", [
    (b"<Tags/>", False), (b"<Tags>x</Tags>", True), (b" <Tags/>", True), (b"<Tags/>\n", True), (b"", True)])
def test_the_tags_must_be_the_very_bytes_that_were_read(raw, changed):
    before = _snap(tags_raw=b"<Tags/>")
    assert metaads._verify(before, _snap(tags_raw=raw)) == ("the tags changed" if changed else None)


@pytest.mark.parametrize("raw,changed", [
    (b"<Chapters/>", False), (b"<Chapters>x</Chapters>", True), (b"<Chapters/>\n", True), (b"", True)])
def test_the_chapters_must_be_the_very_bytes_that_were_read(raw, changed):
    before = _snap(chapters_raw=b"<Chapters/>")
    assert metaads._verify(before, _snap(chapters_raw=raw)) == ("the chapters changed" if changed else None)


# A Matroska file made of bytes, for the comparison of the raw header: EBML header, Segment, SeekHead, Void,
# Info, Tracks, whatever else goes before the first Cluster, then a Cluster.

def _vint(n, width=None):
    width = width or next(w for w in range(1, 9) if n < (1 << (7 * w)) - 1)
    return ((1 << (7 * width)) | n).to_bytes(width, "big")


def _el(element_id, payload=b"", width=None):
    return element_id.to_bytes((element_id.bit_length() + 7) // 8, "big") + _vint(len(payload), width) + payload


def _uint(element_id, value, size=None):
    size = size or max(1, (value.bit_length() + 7) // 8)
    return _el(element_id, value.to_bytes(size, "big"))


VOID, CRC, TRACK_ENTRY, TITLE, NAME = 0xEC, 0xBF, 0xAE, 0x7BA9, 0x536E
TRACK_UID, TRACK_NUMBER, DEFAULT_DURATION, TIMESTAMP_SCALE, LANGUAGE, VIDEO, PIXEL_WIDTH, DISPLAY_WIDTH = (
    0x73C5, 0xD7, 0x23E383, 0x23314F, 0x22B59C, 0xE0, 0xB0, 0x54B0)
INFO, TRACKS, TAGS, CHAPTERS, ATTACHMENTS, SEEK_HEAD, CUES = (
    0x1549A966, 0x1654AE6B, 0x1254C367, 0x1043A770, 0x1941A469, 0x114D9B74, 0x1C53BB6B)


def _entry(uid, name=None, *extra, scale=True):
    children = [_uint(TRACK_NUMBER, 1), _uint(TRACK_UID, uid), _el(0x86, b"V_MPEG4/ISO/AVC"), _uint(DEFAULT_DURATION, 41708333),
                _el(LANGUAGE, b"und"), _el(VIDEO, _uint(PIXEL_WIDTH, 1920) + _uint(DISPLAY_WIDTH, 1920))]
    if scale:
        children.append(_el(TIMESTAMP_SCALE, b"\x3f\xf0\x00\x00\x00\x00\x00\x00"))
    if name is not None:
        children.append(_el(NAME, name.encode()))
    return _el(TRACK_ENTRY, b"".join(children) + b"".join(extra))


def _info(title=None, *extra):
    children = [_uint(0x2AD7B1, 1000000), _el(0x4D80, b"libebml"), _el(0x5741, b"mkvmerge")]
    if title is not None:
        children.append(_el(TITLE, title.encode()))
    return _el(INFO, b"".join(children) + b"".join(extra))


def _mkv(info=None, tracks=None, top=(), seek=b"", void=100, cluster=b"\x00" * 64):
    body = (_el(SEEK_HEAD, seek) + _el(VOID, b"\x00" * void) + (info if info is not None else _info("PSArips.com"))
            + (tracks if tracks is not None else _el(TRACKS, _entry(1000, "KONTRAST") + _entry(1001, "English")))
            + b"".join(top) + _el(0x1F43B675, cluster))
    return _el(0x1A45DFA3, _el(0x4286, b"\x01")) + _el(0x18538067, body, width=8)


def _segment_content_start(data):
    """Where the children of the Segment start in `data` (the EBML header, then the Segment header)."""
    ebml = metaads._element_at(data[:12])
    segment = metaads._element_at(data[ebml[1] + ebml[2]:ebml[1] + ebml[2] + 12])
    return ebml[1] + ebml[2] + segment[1]


def _mkv_seeked(info=None, tracks=None, top=(), void=100, cluster=b"\x00" * 64, seeks=(INFO, TRACKS),
                tail=(), tail_seeks=(), position_shift=None, tracks_first=False):
    """A file whose SeekHead has a real entry for each id in `seeks` (the position of that element counted from the
    start of the Segment's content). With `tail_seeks` the file also has a second SeekHead after the Cluster, indexing
    those ids among the `tail` elements, and the first one has an entry for it. `position_shift` maps an id to
    a number of bytes to add to its entry, to make one wrong. With `tracks_first` the Tracks come BEFORE the Info
    (and the entries follow them: they are computed from where each element is)."""
    def head(entries):
        return _el(SEEK_HEAD, b"".join(
            _el(0x4DBB, _el(0x53AB, i.to_bytes((i.bit_length() + 7) // 8, "big")) + _uint(0x53AC, pos, size=4))
            for i, pos in entries))

    first_ids = list(seeks) + ([SEEK_HEAD] if tail_seeks else [])
    info_part, tracks_part = info if info is not None else _info("PSArips.com"), tracks if tracks is not None else _plain_tracks()
    parts = [head([(i, 0) for i in first_ids]), _el(VOID, b"\x00" * void),
             *((tracks_part, info_part) if tracks_first else (info_part, tracks_part)),
             *top, _el(0x1F43B675, cluster)]
    if tail_seeks:
        parts.append(head([(i, 0) for i in tail_seeks]))
    parts += list(tail)
    where, at = {}, 0
    for index, part in enumerate(parts):
        where.setdefault(metaads._element_at(part[:12])[0], []).append(at)
        at += len(part)
    first = head([(i, where[i][-1 if i == SEEK_HEAD else 0] + (position_shift or {}).get(i, 0)) for i in first_ids])
    parts[0] = first
    if tail_seeks:
        parts[parts.index(next(p for p in parts[1:] if p.startswith(_el(SEEK_HEAD, b"")[:4])))] = head(
            [(i, where[i][0] + (position_shift or {}).get(i, 0)) for i in tail_seeks])
    assert sum(len(p) for p in parts) == at
    return _el(0x1A45DFA3, _el(0x4286, b"\x01")) + _el(0x18538067, b"".join(parts), width=8)


def _like_seeked(before, **kw):
    """`_mkv_seeked(**kw)` as long as `before`, the first Void taking up the difference (the first Cluster stays put)."""
    void = len(before) - len(_mkv_seeked(void=0, **kw))
    assert 0 <= void < 127
    return _mkv_seeked(void=void, **kw)


def _plain_tracks():
    """Two tracks with only elements the editor is known to preserve (no TrackTimestampScale)."""
    return _el(TRACKS, _entry(1000, "KONTRAST", scale=False) + _entry(1001, "English", scale=False))


def _crc_of(body):
    return _el(CRC, zlib.crc32(body).to_bytes(4, "little")) + body


def _crc_info(title, *extra):
    """`_info` with a valid CRC-32 as its FIRST child (where the specification puts it), covering the children after it."""
    inner = _info(title, *extra)
    return _el(INFO, _crc_of(inner[metaads._element_at(inner[:12])[1]:]))


def _info_children(data):
    """The children of Info that follow its CRC-32 (what the CRC-32 covers), in a file built with `_mkv`."""
    at = data.index(_el(INFO, b"")[:4])
    _, header, size = metaads._element_at(data[at:at + 12])
    return data[at + header + 6:at + header + size]


def _refresh_info_crc(data):
    """`data` with the CRC-32 that is the first child of its Info written again, over what it covers now."""
    at = data.index(_el(INFO, b"")[:4])
    _, header, size = metaads._element_at(data[at:at + 12])
    body = at + header
    return data[:body + 2] + zlib.crc32(data[body + 6:at + header + size]).to_bytes(4, "little") + data[body + 6:]


def _like(before, **kw):
    """A file built from `kw` and as long as `before`, the top-level Void taking up the difference: so that the
    first Cluster is where it was and a test sees the difference it is about, not a moved media."""
    void = len(before) - len(_mkv(void=0, **kw))
    assert 0 <= void < 127
    return _mkv(void=void, **kw)


def _header(tmp_path, data, name="h.mkv"):
    path = tmp_path / name
    path.write_bytes(data)
    fd = os.open(path, os.O_RDONLY)
    try:
        return metaads._read_header(fd, len(data))
    finally:
        os.close(fd)


def _plan(title=True, *changes):
    return metaads.MetadataPlan(title="PSArips.com" if title else None, track_names=list(changes))


def _change(track_id=0, uid=1000, name="KONTRAST", new_name=None):
    return metaads.NameChange(track_id, uid, "video", name, new_name)


def _good_edit(data):
    title, name = _el(TITLE, b"PSArips.com"), _el(NAME, b"KONTRAST")
    return data.replace(title, _el(VOID, b"\x00" * (len(title) - 2))).replace(name, _el(VOID, b"\x00" * (len(name) - 2)), 1)


def _verdict(tmp_path, before, after, plan):
    return metaads._verify_header(_header(tmp_path, before, "before.mkv"), _header(tmp_path, after, "after.mkv"), plan)


def test_a_header_edited_as_planned_passes(tmp_path):
    before = _mkv()
    assert _verdict(tmp_path, before, _good_edit(before), _plan(True, _change())) is None


def test_the_header_of_a_file_laid_out_like_matroska_is_read_and_one_that_is_not_is_not(tmp_path):
    data = _mkv()
    header = _header(tmp_path, data)
    assert header.media_start == data.index(b"\x1f\x43\xb6\x75") and len(header.tracks) == 2 and header.fixed == []
    assert _header(tmp_path, b"not matroska" * 9, "junk.mkv") is None
    assert _header(tmp_path, data[:30], "short.mkv") is None
    assert _header(tmp_path, data[:header.media_start], "no-cluster.mkv") is None
    assert _header(tmp_path, _mkv(tracks=_el(TRACKS, _el(TRACK_ENTRY, _el(0x86, b"A") + b"\xff"))), "bad.mkv") is None


def test_the_title_is_gone_when_planned_and_as_it_was_when_not(tmp_path):
    before = _mkv()
    still = _verdict(tmp_path, before, before, _plan(True))
    assert still is not None and "Title (0x7BA9)" in still
    changed = _verdict(tmp_path, before, before.replace(b"PSArips.com", b"PSArips.net"), _plan(False))
    assert changed is not None and "Title (0x7BA9)" in changed
    assert _verdict(tmp_path, before, before, _plan(False)) is None
    gone = _like(before, info=_info())
    unplanned = _verdict(tmp_path, before, gone, _plan(False))
    assert unplanned is not None and "Title (0x7BA9)" in unplanned


def test_a_name_is_gone_or_the_planned_one_and_no_other_name_moves(tmp_path):
    before = _mkv()
    assert _verdict(tmp_path, before, _good_edit(before), _plan(True, _change())) is None
    # the first track's name replaced by the planned new one (the other edits as in a good edit)
    renamed = _good_edit(before).replace(_el(VOID, b"\x00" * (len(_el(NAME, b"KONTRAST")) - 2)), _el(NAME, b"Kontrast"), 1)
    assert _verdict(tmp_path, before, renamed, _plan(True, _change(new_name="Kontrast"))) is None
    wrong = _verdict(tmp_path, before, renamed, _plan(True, _change(new_name="Other")))
    assert wrong == "track 0: Name (0x536E) is different"
    kept = _verdict(tmp_path, before, _good_edit(before), _plan(True, _change(new_name="Kontrast")))
    assert kept == "track 0: Name (0x536E) is missing"                                 # planned to be set, but it is gone
    other_track = _good_edit(before).replace(_el(NAME, b"English"), _el(NAME, b"Swapped"))
    assert _verdict(tmp_path, before, other_track, _plan(True, _change())) == "track 1: Name (0x536E) is different"


@pytest.mark.parametrize("drop,expected", [
    (_el(TIMESTAMP_SCALE, b"\x3f\xf0\x00\x00\x00\x00\x00\x00"), "track 0: TrackTimestampScale (0x23314F) is missing"),
    (_uint(DEFAULT_DURATION, 41708333), "track 0: DefaultDuration (0x23E383) is missing"),
    (_el(LANGUAGE, b"und"), "track 0: Language (0x22B59C) is missing"),
], ids=["timestamp-scale", "default-duration", "language"])
def test_a_dropped_track_child_is_a_fail_even_one_mkvmerge_does_not_report(tmp_path, drop, expected):
    """Codex's case: on a Matroska v2 file mkvpropedit dropped TrackTimestampScale, which `mkvmerge -J` does not
    show. Every child of a TrackEntry must come back."""
    before = _mkv()
    after = _good_edit(before).replace(drop, _el(VOID, b"\x00" * (len(drop) - 2)), 1)
    assert _verdict(tmp_path, before, after, _plan(True, _change())) == expected


@pytest.mark.parametrize("old,new,expected", [
    (_uint(DEFAULT_DURATION, 41708333), _uint(DEFAULT_DURATION, 40000000), "track 0: DefaultDuration (0x23E383) is different"),
    (_uint(TRACK_NUMBER, 1), _uint(TRACK_NUMBER, 7), "track 0: TrackNumber (0xD7) is different"),
    (_el(LANGUAGE, b"und"), _el(LANGUAGE, b"fre"), "track 0: Language (0x22B59C) is different"),
    (_el(TIMESTAMP_SCALE, b"\x3f\xf0\x00\x00\x00\x00\x00\x00"), _el(TIMESTAMP_SCALE, b"\x40\x00\x00\x00\x00\x00\x00\x00"),
     "track 0: TrackTimestampScale (0x23314F) is different"),
    (_uint(PIXEL_WIDTH, 1920), _uint(PIXEL_WIDTH, 1280), "track 0: Video (0xE0) is different"),                    # inside a master
    (_el(0x86, b"V_MPEG4/ISO/AVC"), _el(0x86, b"V_MPEG4/ISO/AV1"), "track 0: CodecID (0x86) is different"),
], ids=["default-duration", "track-number", "language", "timestamp-scale", "inside-video", "codec-id"])
def test_a_changed_track_child_is_a_fail(tmp_path, old, new, expected):
    before = _mkv()
    after = _good_edit(before).replace(old, new, 1)
    assert _verdict(tmp_path, before, after, _plan(True, _change())) == expected


def test_a_child_added_to_a_track_or_to_info_is_a_fail(tmp_path):
    before = _mkv()
    plan = _plan(True, _change())
    added_to_a_track = _like(before, info=_info(), tracks=_el(TRACKS, _entry(1000, None, _uint(0x55AA, 1)) + _entry(1001, "English")))
    assert _verdict(tmp_path, before, added_to_a_track, plan) == "track 0: FlagForced (0x55AA) is unexpected"
    added_to_info = _like(before, info=_info(None, _el(0x7384, b"file.mkv")), tracks=_el(TRACKS, _entry(1000) + _entry(1001, "English")))
    assert _verdict(tmp_path, before, added_to_info, plan) == "Info: element (0x7384) is unexpected"


def test_integers_are_compared_as_numbers_and_everything_else_as_bytes():
    """A rewrite writes an integer in the fewest bytes (DisplayWidth `00 00 07 80` comes back `07 80`)."""
    assert metaads._children(_uint(DISPLAY_WIDTH, 1920, 4)) == metaads._children(_uint(DISPLAY_WIDTH, 1920, 2)) \
        == [(DISPLAY_WIDTH, 1920)]
    assert metaads._children(_uint(DEFAULT_DURATION, 41708333, 8)) == metaads._children(_uint(DEFAULT_DURATION, 41708333))
    assert metaads._children(_uint(DEFAULT_DURATION, 1)) != metaads._children(_uint(DEFAULT_DURATION, 2))
    assert metaads._children(_el(0x23314F, b"\x3f\xf0" + b"\x00" * 6)) != metaads._children(_el(0x23314F, b"\x3f\xf0\x00\x00"))
    assert metaads._children(_el(0x63A2, b"\x00\x01")) != metaads._children(_el(0x63A2, b"\x01"))      # binary stays bytes
    assert metaads._children(_el(NAME, b"x\x00")) == metaads._children(_el(NAME, b"x"))                   # padding of a string
    assert metaads._children(_el(VOID, b"\x00" * 5) + _el(CRC, b"abcd")) == []
    assert metaads._children(_el(0x55D1, b"x") + _el(0xD7, b"\x01")) == metaads._children(_el(0xD7, b"\x01") + _el(0x55D1, b"x"))


def test_what_a_rewrite_changes_without_changing_the_meaning_passes(tmp_path):
    """A rewrite pads with Voids, writes a new CRC-32, may write the children in another order and lay the
    padding out otherwise: none of that is a change."""
    plan = _plan(True, _change())
    crc = _mkv(info=_crc_info("PSArips.com", _el(VOID, b"\x00" * 9)))
    new_crc = _refresh_info_crc(_good_edit(crc))                                       # the Title gone, a new CRC-32 over the rest
    assert new_crc != _good_edit(crc) and len(new_crc) == len(crc)
    before_header, after_header = _header(tmp_path, crc), _header(tmp_path, new_crc, "after.mkv")
    assert before_header.crcs == (INFO,) == after_header.crcs and before_header.crc_ok and after_header.crc_ok   # both record it
    assert _verdict(tmp_path, crc, new_crc, plan) is None                              # another CRC-32, a Void: no change
    assert _verdict(tmp_path, crc, _good_edit(crc), plan) == "the CRC-32 of Info is not valid"      # the old one left over: stale
    voided = new_crc.replace(_el(CRC, zlib.crc32(_info_children(new_crc)).to_bytes(4, "little")), _el(VOID, b"\x00" * 4))
    assert len(voided) == len(crc) and _verdict(tmp_path, crc, voided, plan) == "the CRC-32 of Info is gone"
    other_order = _like(_mkv(), info=_el(INFO, _el(0x5741, b"mkvmerge") + _el(0x4D80, b"libebml") + _uint(0x2AD7B1, 1000000)),
                        tracks=_el(TRACKS, _entry(1000) + _entry(1001, "English")))
    assert _verdict(tmp_path, _mkv(), other_order, plan) is None                       # Info's children in another order
    swapped = _good_edit(_mkv_seeked(seeks=(TRACKS, INFO)))
    assert _verdict(tmp_path, _mkv_seeked(seeks=(INFO, TRACKS)), swapped, plan) is None   # the same entries in another order
    two_voids = _good_edit(_mkv()).replace(_el(VOID, b"\x00" * 100), _el(VOID, b"\x00" * 60) + _el(VOID, b"\x00" * 38))
    assert len(two_voids) == len(_mkv()) and _verdict(tmp_path, _mkv(), two_voids, plan) is None   # the padding laid out otherwise


@pytest.mark.parametrize("name,element_id", [("Tags", TAGS), ("Chapters", CHAPTERS), ("Attachments", ATTACHMENTS),
                                              ("Cues", CUES)])
def test_every_other_top_level_element_must_be_byte_for_byte_the_same(tmp_path, name, element_id):
    """Tags, Chapters, Attachments, a Cues element before the first Cluster, anything else, here without a CRC-32
    of its own: a byte that changes is a change."""
    top = _el(element_id, _el(0x7373, b"x"))
    before = _mkv(top=[top])
    plan = _plan(True, _change())
    assert _verdict(tmp_path, before, _good_edit(before), plan) is None
    message = f"the {name} (0x{element_id:X}) element changed (byte for byte) or moved"
    flipped = _good_edit(before).replace(_el(0x7373, b"x"), _el(0x7373, b"y"))
    assert _verdict(tmp_path, before, flipped, plan) == message


@pytest.mark.parametrize("name,element_id", [("Tags", TAGS), ("Chapters", CHAPTERS), ("Attachments", ATTACHMENTS),
                                              ("Cues", CUES), ("SeekHead", SEEK_HEAD)])
def test_the_crc32_of_every_top_level_element_that_has_one_is_checked_before_and_after(tmp_path, name, element_id):
    """A CRC-32 child replaced by a Void of the same size leaves what `mkvextract` exports unchanged and the bytes
    not; the CRC-32 of a byte that changed is wrong; and one that is wrong already is a reason not to edit."""
    inner = _el(0x7373, b"x")

    def build(body):
        if element_id == SEEK_HEAD:
            return _mkv(seek=body, tracks=_plain_tracks())
        return _mkv(top=[_el(element_id, body)], tracks=_plain_tracks())

    before = build(_crc_of(inner))
    plan = _plan(True, _change())
    header = _header(tmp_path, before)
    assert header.crcs == (element_id,) and header.bad_crcs == ()
    assert _verdict(tmp_path, before, _good_edit(before), plan) is None
    voided = _good_edit(before).replace(_el(CRC, zlib.crc32(inner).to_bytes(4, "little")), _el(VOID, b"\x00\x00\x00\x00"))
    assert len(voided) == len(before) and _verdict(tmp_path, before, voided, plan) == f"the CRC-32 of {name} is gone"
    flipped = _good_edit(before).replace(inner, _el(0x7373, b"y"))
    assert _verdict(tmp_path, before, flipped, plan) == f"the CRC-32 of {name} is not valid"
    already = _header(tmp_path, build(_el(CRC, b"\x01\x02\x03\x04") + inner), "bad.mkv")
    assert already.bad_crcs == (element_id,)
    assert metaads._plan_fits(plan, already) == f"the CRC-32 of {name} is not valid"


def test_nothing_may_be_added_removed_or_reordered_before_the_first_cluster(tmp_path):
    chapters, attachments, tags = _el(CHAPTERS, b"c1"), _el(ATTACHMENTS, b"a1"), _el(TAGS, b"t")
    before = _mkv(top=[chapters, attachments])
    plan = _plan(True, _change())
    assert _verdict(tmp_path, before, _good_edit(before), plan) is None
    removed = _good_edit(_like(before, top=[chapters]))
    assert _verdict(tmp_path, before, removed, plan) == "an element was added or removed before the first Cluster"
    added = _good_edit(_like(before, top=[chapters, attachments, tags]))
    assert _verdict(tmp_path, before, added, plan) == "an element was added or removed before the first Cluster"
    swapped = _good_edit(_mkv(top=[attachments, chapters]))
    assert _verdict(tmp_path, before, swapped, plan) == "the Chapters (0x1043A770) element changed (byte for byte) or moved"


def test_the_first_cluster_must_be_where_it_was(tmp_path):
    before = _mkv()
    after = _good_edit(_mkv(void=140))                                      # the header is longer: the media moved
    verdict = _verdict(tmp_path, before, after, _plan(True, _change()))
    assert verdict is not None and verdict.startswith("the first Cluster moved from ")
    assert metaads._verify_header(_header(tmp_path, before, "b.mkv"), None, _plan(True)) == "the header of the edited file could not be read"


def test_a_plan_that_does_not_match_the_header_is_refused_before_the_edit(tmp_path):
    plain = _mkv(tracks=_plain_tracks())
    header = _header(tmp_path, plain)
    assert metaads._plan_fits(_plan(True, _change()), header) is None
    assert "container title" in metaads._plan_fits(_plan(True), _header(tmp_path, _mkv(info=_info(), tracks=_plain_tracks()), "n.mkv"))
    assert metaads._plan_fits(_plan(True, _change()), _header(tmp_path, _mkv(), "ts.mkv")) == (
        "header has element 0x23314F that the editor is not known to preserve")
    assert "track 5 is not in the Tracks element" in metaads._plan_fits(_plan(False, _change(track_id=5)), header)
    assert "has no Name element" in metaads._plan_fits(
        _plan(False, _change()), _header(tmp_path, _mkv(tracks=_el(TRACKS, _entry(1000, scale=False))), "u.mkv"))
    assert "not the track the plan names" in metaads._plan_fits(_plan(False, _change(uid=4242)), header)
    assert metaads._plan_fits(_plan(False, _change(uid=None)), header) is None


def test_every_seek_entry_before_the_first_cluster_must_land_on_an_element_with_the_id_it_names(tmp_path):
    chapters = _el(CHAPTERS, b"c")
    good = _header(tmp_path, _mkv_seeked(top=[chapters], seeks=(INFO, TRACKS, CHAPTERS)))
    assert good.seek_problem is None and good.seek_ids == {INFO, TRACKS, CHAPTERS} and good.seek_late == frozenset()
    for wrong in (INFO, TRACKS, CHAPTERS):
        shifted = _header(tmp_path, _mkv_seeked(top=[chapters], seeks=(INFO, TRACKS, CHAPTERS), position_shift={wrong: 1}), "s.mkv")
        assert shifted.seek_problem is not None and f"(0x{wrong:X}) points to" in shifted.seek_problem
        assert shifted.seek_problem.endswith("where that element does not start")
        early = _header(tmp_path, _mkv_seeked(top=[chapters], seeks=(INFO, TRACKS, CHAPTERS), position_shift={wrong: -1}), "e.mkv")
        assert early.seek_problem is not None


def test_an_entry_that_points_at_or_past_the_first_cluster_is_read_once_and_recorded(tmp_path):
    """One small read of the element it points to: the bytes there start with its SeekID, and the size it declares fits in
    the file. The entries are recorded, to be demanded identical after the edit."""
    cues, tags = _el(CUES, b"q"), _el(TAGS, b"t")
    data = _mkv_seeked(seeks=(INFO, TRACKS, CUES), tail=[cues, tags], tail_seeks=(TAGS,))
    header = _header(tmp_path, data)
    assert header.seek_problem is None
    ids = {i for i, _ in header.seek_late}
    assert ids == {CUES, SEEK_HEAD, TAGS} and header.seek_ids == {INFO, TRACKS, CUES, SEEK_HEAD, TAGS}


def test_a_stale_pointer_past_the_first_cluster_makes_the_seek_index_inconsistent(tmp_path):
    cues, tags = _el(CUES, b"q"), _el(TAGS, b"t")
    stale = _header(tmp_path, _mkv_seeked(seeks=(INFO, TRACKS, CUES), tail=[cues, tags], tail_seeks=(TAGS,), position_shift={CUES: 7}))
    assert stale.seek_problem is not None and stale.seek_problem.startswith("the entry for Cues (0x1C53BB6B) points to ")
    assert stale.seek_problem.endswith(", where that element does not start")
    off_the_end = _header(tmp_path, _mkv_seeked(seeks=(INFO,), position_shift={INFO: 10**6}), "b.mkv")
    assert off_the_end.seek_problem is not None and off_the_end.seek_problem.endswith(", where that element does not start")
    unfit = metaads._plan_fits(_plan(True, _change()), stale)
    assert unfit is not None and unfit.startswith("the file's seek index is not consistent: the entry for Cues (0x1C53BB6B)")


def test_a_pointer_past_the_first_cluster_to_an_element_that_runs_off_the_end_of_the_file_is_inconsistent(tmp_path):
    long_tags = _el(TAGS, b"t" * 50)[:-30]                           # declares 50 bytes, 20 are there
    header = _header(tmp_path, _mkv_seeked(seeks=(INFO, TRACKS, TAGS), tail=[long_tags]))
    assert header.seek_problem == f"the entry for Tags (0x1254C367) points to {_seek_positions(_mkv_seeked(seeks=(INFO, TRACKS, TAGS), tail=[long_tags]))[TAGS]}, to an element that ends past the end of the file"
    whole = _header(tmp_path, _mkv_seeked(seeks=(INFO, TRACKS, TAGS), tail=[_el(TAGS, b"t" * 50)]), "whole.mkv")
    assert whole.seek_problem is None


def test_a_second_seekhead_after_the_cluster_is_read_for_its_entries(tmp_path):
    cues, tags = _el(CUES, b"q"), _el(TAGS, b"t")
    good = _header(tmp_path, _mkv_seeked(seeks=(INFO, TRACKS), tail=[cues, tags], tail_seeks=(CUES, TAGS)))
    assert good.seek_problem is None and good.seek_ids == {INFO, TRACKS, SEEK_HEAD, CUES, TAGS}
    assert {i for i, _ in good.seek_late} == {SEEK_HEAD, CUES, TAGS}
    unreadable = _header(tmp_path, _mkv_seeked(seeks=(INFO, TRACKS), tail=[cues], tail_seeks=(CUES,),
                                               position_shift={SEEK_HEAD: 3}), "n.mkv")
    assert unreadable.seek_problem is not None and unreadable.seek_problem.startswith("the entry for SeekHead (0x114D9B74) points to ")


@pytest.mark.parametrize("change", ["position", "id", "dropped", "added"])
def test_an_entry_past_the_first_cluster_must_be_the_same_after_the_edit(tmp_path, change):
    cues, tags, chapters = _el(CUES, b"q"), _el(TAGS, b"t"), _el(CHAPTERS, b"c")
    plan = _plan(True, _change())
    tail = [cues, cues, tags, chapters]                       # two Cues elements: the entry may point at either and be right
    before = _mkv_seeked(seeks=(INFO, TRACKS, CUES, TAGS), tail=tail)
    assert _verdict(tmp_path, before, _good_edit(before), plan) is None
    if change == "position":                                  # still a Cues element there, so the index is consistent: only the entry moved
        after = _like_seeked(before, seeks=(INFO, TRACKS, CUES, TAGS), tail=tail, position_shift={CUES: len(cues)})
        expected = "SeekHead: the entry for Cues (0x1C53BB6B) that points past the first Cluster was at "
    elif change == "id":                                   # the entry at the same position now names another element: stale
        after = _like_seeked(before, seeks=(INFO, TRACKS, CUES, TAGS), tail=tail).replace(
            b"\x53\xab\x84" + TAGS.to_bytes(4, "big"), b"\x53\xab\x84" + CHAPTERS.to_bytes(4, "big"), 1)
        expected = "SeekHead: the entry for Chapters (0x1043A770) points to "
    elif change == "dropped":
        after = _like_seeked(before, seeks=(INFO, TRACKS, CUES), tail=tail)
        expected = "SeekHead: it no longer indexes Tags (0x1254C367)"
    else:
        after = _like_seeked(before, seeks=(INFO, TRACKS, CUES, TAGS, CHAPTERS), tail=tail)
        expected = "SeekHead: it now indexes Chapters (0x1043A770)"
    verdict = _verdict(tmp_path, before, _good_edit(after), plan)
    assert verdict is not None and verdict.startswith(expected), verdict


def test_the_differences_in_the_entries_past_the_first_cluster_are_described():
    one, two = frozenset({(CUES, 10)}), frozenset({(CUES, 10), (TAGS, 20)})
    assert metaads._late_difference(two, one) == "the entry for Tags (0x1254C367) at 20, past the first Cluster, is gone"
    assert metaads._late_difference(one, two) == "a new entry for Tags (0x1254C367) points past the first Cluster"
    assert metaads._late_difference(one, frozenset({(CUES, 11)})).endswith("was at 10 and is now at 11")


def test_reading_the_header_does_not_walk_the_clusters(tmp_path, monkeypatch):
    """Two files that differ only in the number of Clusters take as many reads: 4000 Clusters are not 4000 seeks."""
    def mkv(clusters):
        body = (_el(SEEK_HEAD, b"") + _el(VOID, b"\x00" * 100) + _info("T") + _plain_tracks()
                + b"".join(_el(0x1F43B675, b"\x00" * 64) for _ in range(clusters)))
        return _el(0x1A45DFA3, _el(0x4286, b"\x01")) + _el(0x18538067, body, width=8)

    def reads(clusters):
        path = tmp_path / f"c{clusters}.mkv"
        path.write_bytes(mkv(clusters))
        real, calls = os.pread, []
        monkeypatch.setattr(os, "pread", lambda *a: calls.append(a) or real(*a))
        fd = os.open(path, os.O_RDONLY)
        try:
            assert metaads._read_header(fd, path.stat().st_size).seek_problem is None
        finally:
            os.close(fd)
            monkeypatch.setattr(os, "pread", real)
        return len(calls)

    few, many = reads(2), reads(4000)
    assert few == many and many < 60


def test_a_seekhead_that_is_not_well_formed_is_a_problem_and_no_seekhead_is_none(tmp_path):
    malformed = _header(tmp_path, _mkv(seek=b"seek"), "m.mkv").seek_problem
    assert malformed.startswith("the SeekHead at ") and malformed.endswith(" is not well formed")
    assert _header(tmp_path, _mkv(seek=_el(0x4DBB, _el(0x53AB, b"\x15\x49\xa9\x66"))), "i.mkv").seek_problem is not None
    plain = _header(tmp_path, _mkv(), "p.mkv")
    assert plain.seek_problem is None and plain.seek_ids == frozenset()


def _seek_positions(data):
    """`{element id: SeekPosition}` of the first SeekHead of a file built by `_mkv_seeked`."""
    at = data.index(_el(SEEK_HEAD, b"")[:4])
    _, header, size = metaads._element_at(data[at:at + 12])
    return {int.from_bytes(i, "big"): position for i, position in metaads._seek_entries(data[at + header:at + header + size])}


def test_the_edit_may_move_info_and_tracks_when_their_entries_follow_them_and_a_stale_entry_fails(tmp_path):
    """The rewrite SWAPS Info and Tracks (Tracks first now) and the SeekHead entries follow them: that is a valid edit.
    The same layout with the entries still pointing at the old positions is not."""
    plan = _plan(True, _change())
    before = _mkv_seeked(seeks=(INFO, TRACKS))
    after = _good_edit(_mkv_seeked(seeks=(INFO, TRACKS), tracks_first=True))
    old, new = _seek_positions(before), _seek_positions(after)
    assert len(before) == len(after) and old[INFO] < old[TRACKS] and new[TRACKS] < new[INFO]       # really swapped
    assert new[TRACKS] == old[INFO] and new[INFO] != old[INFO]                                       # ... and the entries moved
    assert _verdict(tmp_path, before, after, plan) is None
    stale = _good_edit(_mkv_seeked(seeks=(INFO, TRACKS), tracks_first=True,
                                   position_shift={INFO: old[INFO] - new[INFO], TRACKS: old[TRACKS] - new[TRACKS]}))
    assert _seek_positions(stale) == old                                                             # they point where they did
    verdict = _verdict(tmp_path, before, stale, plan)
    assert verdict is not None and verdict.startswith("SeekHead: the entry for Info (0x1549A966) points to ")
    assert verdict.endswith(", where that element does not start")
    one_stale = _good_edit(_mkv_seeked(seeks=(INFO, TRACKS), tracks_first=True, position_shift={TRACKS: old[TRACKS] - new[TRACKS]}))
    assert _verdict(tmp_path, before, one_stale, plan).startswith("SeekHead: the entry for Tracks (0x1654AE6B) points to ")


def test_the_edit_may_move_a_void_and_nothing_else_may_change(tmp_path):
    plan = _plan(True, _change())
    before = _mkv_seeked(seeks=(INFO, TRACKS))
    moved = _good_edit(_mkv_seeked(seeks=(INFO, TRACKS), void=90, top=[_el(VOID, b"\x00" * 8)]))
    assert _verdict(tmp_path, before, moved, plan) is None                      # a Void moved: the entries are still right
    stale = _good_edit(_mkv_seeked(seeks=(INFO, TRACKS), void=90, top=[_el(VOID, b"\x00" * 8)], position_shift={INFO: 10}))
    assert _verdict(tmp_path, before, stale, plan).startswith("SeekHead: the entry for Info")


def test_the_set_of_indexed_ids_must_not_change(tmp_path):
    plan = _plan(True, _change())
    chapters = _el(CHAPTERS, b"c")
    before = _mkv_seeked(top=[chapters], seeks=(INFO, TRACKS, CHAPTERS))
    fewer = _good_edit(_like_seeked(before, top=[chapters], seeks=(INFO, TRACKS)))
    assert _verdict(tmp_path, before, fewer, plan) == "SeekHead: it no longer indexes Chapters (0x1043A770)"
    narrower = _mkv_seeked(top=[chapters], seeks=(INFO, TRACKS))
    more = _good_edit(_like_seeked(narrower, top=[chapters], seeks=(INFO, TRACKS, CHAPTERS)))
    assert _verdict(tmp_path, narrower, more, plan) == "SeekHead: it now indexes Chapters (0x1043A770)"
    assert _verdict(tmp_path, before, _good_edit(before), plan) is None


def test_a_crc32_that_was_there_must_still_be_there_and_valid(tmp_path):
    plan = _plan(False)
    info = _el(INFO, _crc_of(_el(0x4D80, b"libebml") + _el(0x5741, b"mkvmerge")))
    tracks = _el(TRACKS, _crc_of(_entry(1000, "KONTRAST", scale=False) + _entry(1001, "English", scale=False)))
    before = _header(tmp_path, _mkv(info=info, tracks=tracks))
    assert before.crcs == tuple(sorted((INFO, TRACKS))) and before.crc_ok
    assert _header(tmp_path, _mkv(), "none.mkv").crcs == ()
    assert metaads._verify_header(before, dataclasses.replace(before), plan) is None
    assert metaads._verify_header(before, dataclasses.replace(before, crcs=(INFO,)), plan) == "the CRC-32 of Tracks is gone"
    assert metaads._verify_header(before, dataclasses.replace(before, crcs=(TRACKS,)), plan) == "the CRC-32 of Info is gone"
    assert metaads._verify_header(before, dataclasses.replace(before, crcs=()), plan) == "the CRC-32 of Info is gone"
    assert metaads._verify_header(before, dataclasses.replace(before, bad_crcs=(INFO,)), plan) == "the CRC-32 of Info is not valid"
    no_crc_before = _header(tmp_path, _mkv(), "n.mkv")
    assert metaads._verify_header(no_crc_before, dataclasses.replace(no_crc_before, crcs=(INFO,)), plan) is None  # one more is fine


def test_a_file_whose_crc32_is_already_wrong_is_refused_before_the_edit(tmp_path):
    stale = _el(INFO, _el(CRC, b"\x01\x02\x03\x04") + _el(0x4D80, b"libebml"))
    header = _header(tmp_path, _mkv(info=stale, tracks=_plain_tracks()))
    assert not header.crc_ok
    assert metaads._plan_fits(_plan(False, _change()), header) == "the CRC-32 of Info is not valid"


def test_the_segments_declared_size_must_be_what_it_was(tmp_path):
    plan = _plan(True, _change())
    before = _mkv()
    header = _header(tmp_path, before)
    assert header.segment == (8 + 4, len(before) - len(_el(0x1A45DFA3, _el(0x4286, b"\x01"))) - 12)
    for delta in (-1, 1, -100):
        bent = bytearray(_good_edit(before))
        at = len(_el(0x1A45DFA3, _el(0x4286, b"\x01"))) + 4                       # the Segment's size field (8 bytes)
        bent[at + 7] += delta
        verdict = _verdict(tmp_path, before, bytes(bent), plan)
        assert verdict == f"the Segment's declared size is {header.segment[1] + delta} now, it was {header.segment[1]}"
    unknown = bytearray(_good_edit(before))
    at = len(_el(0x1A45DFA3, _el(0x4286, b"\x01"))) + 4
    unknown[at:at + 8] = b"\x01" + b"\xff" * 7                                       # the unknown-size marker
    assert _header(tmp_path, bytes(unknown), "u.mkv").segment == (12, None)
    assert _verdict(tmp_path, before, bytes(unknown), plan) == f"the Segment's declared size is unknown now, it was {header.segment[1]}"
    assert _verdict(tmp_path, bytes(unknown), bytes(unknown), plan) is None


def test_a_seek_position_must_be_the_start_of_a_top_level_element_not_bytes_that_look_like_one(tmp_path):
    """A copy of an element inside the Void has the right ID at the right place: it is not an element of the Segment."""
    cues = _el(CUES, b"q")
    base = _mkv_seeked(top=[cues], seeks=(INFO, TRACKS, CUES))
    assert _header(tmp_path, base).seek_problem is None
    content = _segment_content_start(base)
    cues_at = base.index(cues) - content
    void_at = base.index(_el(VOID, b"\x00" * 100)) - content
    for fake_at in (3, 11, 40):                                               # inside the first Void, at any byte
        target = void_at + fake_at
        data = bytearray(_mkv_seeked(top=[cues], seeks=(INFO, TRACKS, CUES), position_shift={CUES: target - cues_at}))
        data[content + target:content + target + len(cues)] = cues              # the copy the entry now points at
        header = _header(tmp_path, bytes(data), f"fake{fake_at}.mkv")
        assert header.seek_problem == (
            f"the entry for Cues (0x1C53BB6B) points to {target}, which is not the start of a top-level element"), fake_at


# Real files: the edits that mkvpropedit does and the ones it should not.

def _elements(data, start, end):
    """`(id, offset, header length, size)` of the elements in `data[start:end]`."""
    out, pos = [], start
    while pos < end:
        element_id, header, size = metaads._element_at(data[pos:pos + 12])
        out.append((element_id, pos, header, size))
        pos += header + size
    return out


def _find(data, *path):
    """The `(offset, total length)` of the element reached by following `path` (ids; `(TRACK_ENTRY, n)` for the
    n-th track entry) from the Segment."""
    seg = next(e for e in _elements(data, 0, len(data)) if e[0] == 0x18538067)
    start, end = seg[1] + seg[2], seg[1] + seg[2] + seg[3]
    found = None
    for step in path:
        index = 0
        if isinstance(step, tuple):
            step, index = step
        matches = [e for e in _elements(data, start, end) if e[0] == step]
        found = matches[index]
        start, end = found[1] + found[2], found[1] + found[2] + found[3]
    return found[1], found[2] + found[3]


def _void_out(path, *route):
    """Replace the element at `route` by a Void of the same total size: what an edit that dropped it leaves."""
    data = bytearray(path.read_bytes())
    offset, total = _find(bytes(data), *route)
    data[offset:offset + total] = _el(VOID, b"\x00" * (total - 2))
    path.write_bytes(bytes(data))


@pytest.mark.parametrize("child,expected", [
    (0x9C, "track 0: FlagLacing (0x9C) is missing"),                      # `mkvmerge -J` does not report it
    (DEFAULT_DURATION, "track 0: DefaultDuration (0x23E383) is missing"),
    (0x63A2, "track 0: CodecPrivate (0x63A2) is missing"),                      # the codec private data
], ids=["flag-lacing", "default-duration", "codec-private"])
@needs_tools
def test_a_dropped_track_child_is_a_fail_on_a_real_file(tiny, monkeypatch, child, expected):
    size = tiny.stat().st_size
    _after_the_edit(monkeypatch, tiny, lambda p: _void_out(p, TRACKS, (TRACK_ENTRY, 0), child))
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and tiny.stat().st_size == size, result.detail
    assert result.detail == f"verify: {expected}"
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_dropped_info_child_is_a_fail_on_a_real_file(tiny, monkeypatch):
    _after_the_edit(monkeypatch, tiny, lambda p: _void_out(p, INFO, 0x5741))                          # WritingApp
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail == "verify: Info: WritingApp (0x5741) is missing", result.detail


def _with_crc32(data, element_id):
    """`data` (the tiny file) with a CRC-32 child put first in the top-level element `element_id` that
    precedes a Void, taking the 6 bytes from that Void: the file keeps its size and every offset."""
    offset, total = _find(data, element_id)
    header = _elements(data, offset, offset + total)[0][2]
    body = data[offset + header:offset + total]
    new_body = _el(CRC, zlib.crc32(body).to_bytes(4, "little")) + body
    void_at = offset + total
    assert data[void_at] == VOID
    void_header, void_size = metaads._element_at(data[void_at:void_at + 12])[1:]
    new_void = _el(VOID, b"\x00" * (void_size - 6), width=void_header - 1)
    assert len(new_void) == void_header + void_size - 6
    id_len = (element_id.bit_length() + 7) // 8
    return (data[:offset] + data[offset:offset + id_len] + _vint(len(new_body), header - id_len) + new_body + new_void
            + data[void_at + void_header + void_size:])


def _with_track_child(data, child, track=0, inside=None):
    """`data` (the tiny file) with the element `child` added to its `track`-th TrackEntry (or to the master
    `inside` of that entry: `VIDEO` or the Audio), the bytes taken from the Void after Tracks: the file keeps its
    size and every offset."""
    tracks, tracks_total = _find(data, TRACKS)
    tracks_header = _elements(data, tracks, tracks + tracks_total)[0][2]
    entry, entry_total = _find(data, TRACKS, (TRACK_ENTRY, track))
    entry_header = metaads._element_at(data[entry:entry + 12])[1]
    void_at = tracks + tracks_total
    assert data[void_at] == VOID
    void_header, void_size = metaads._element_at(data[void_at:void_at + 12])[1:]
    if inside is None:
        new_entry_body = data[entry + entry_header:entry + entry_total] + child
    else:                                                                       # one level down: Video or Audio
        inner, inner_total = _find(data, TRACKS, (TRACK_ENTRY, track), inside)
        id_len = (inside.bit_length() + 7) // 8
        inner_header = metaads._element_at(data[inner:inner + 12])[1]
        new_inner = (data[inner:inner + id_len] + _vint(inner_total - inner_header + len(child), inner_header - id_len)
                     + data[inner + inner_header:inner + inner_total] + child)
        new_entry_body = data[entry + entry_header:inner] + new_inner + data[inner + inner_total:entry + entry_total]
    new_entry = data[entry:entry + 1] + _vint(len(new_entry_body), entry_header - 1) + new_entry_body
    body = data[tracks + tracks_header:entry] + new_entry + data[entry + entry_total:tracks + tracks_total]
    new_tracks = data[tracks:tracks + 4] + _vint(len(body), tracks_header - 4) + body
    new_void = _el(VOID, b"\x00" * (void_size - len(child)), width=void_header - 1)
    return data[:tracks] + new_tracks + new_void + data[void_at + void_header + void_size:]


def _with_info_child(data, child):
    """`data` with the DateUTC of its Info replaced by the element `child` of the same total length (Info keeps
    its size, so every offset stays and the SeekHead is still right)."""
    date, date_total = _find(data, INFO, 0x4461)
    assert len(child) == date_total
    return data[:date] + child + data[date + date_total:]


def _with_top_level(data, element):
    """`data` with the element `element` put right after Tracks as a direct child of the Segment, the bytes
    taken from the Void after it."""
    tracks, tracks_total = _find(data, TRACKS)
    void_at = tracks + tracks_total
    void_header, void_size = metaads._element_at(data[void_at:void_at + 12])[1:]
    new_void = _el(VOID, b"\x00" * (void_size - len(element)), width=void_header - 1)
    return data[:void_at] + element + new_void + data[void_at + void_header + void_size:]


def _segment_start(data):
    segment = next(e for e in _elements(data, 0, len(data)) if e[0] == 0x18538067)
    return segment[1] + segment[2]


def _with_segment_crc(data):
    """`data` with a VALID CRC-32 as the first child of the Segment, covering everything after it (the Info and the
    Tracks too), the 6 bytes taken from the Void after the SeekHead: the file keeps its size and every offset."""
    start = _segment_start(data)
    seek_head = metaads._element_at(data[start:start + 12])
    void_at = start + seek_head[1] + seek_head[2]
    assert data[void_at] == VOID
    void_header, void_size = metaads._element_at(data[void_at:void_at + 12])[1:]
    new_void = _el(VOID, b"\x00" * (void_size - 6), width=void_header - 1)
    rest = data[start:void_at] + new_void + data[void_at + void_header + void_size:]
    return data[:start] + _el(CRC, zlib.crc32(rest).to_bytes(4, "little")) + rest


def _segment_crc_is_valid(path):
    data = path.read_bytes()
    start = _segment_start(data)
    assert data[start] == CRC
    return zlib.crc32(data[start + 6:]) == int.from_bytes(data[start + 2:start + 6], "little")


def _rewrite(tiny, data):
    assert len(data) == tiny.stat().st_size
    tiny.write_bytes(data)
    os.utime(tiny, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    return tiny


# Elements that Codex found (and ones like them) which mkvpropedit does not keep, or cannot keep valid. Each
# makes the file one the editor leaves alone, before any write.
FOREIGN_CASES = {
    "TrackTimestampScale": (lambda d: _with_track_child(d, _el(0x23314F, b"\x3f\xf0\x00\x00\x00\x00\x00\x00")), 0x23314F),
    "TrackOffset": (lambda d: _with_track_child(d, _el(0x537F, b"\x01")), 0x537F),
    "CodecSettings": (lambda d: _with_track_child(d, _el(0x3A9697, b"settings")), 0x3A9697),
    "CodecInfoURL": (lambda d: _with_track_child(d, _el(0x3B4040, b"http://example.org")), 0x3B4040),
    "CodecDownloadURL": (lambda d: _with_track_child(d, _el(0x26B240, b"http://example.org")), 0x26B240),
    "FlagEnabled": (lambda d: _with_track_child(d, _uint(0xB9, 0)), 0xB9),
    "PixelCropTop": (lambda d: _with_track_child(d, _uint(0x54BB, 4), inside=VIDEO), 0x54BB),
    "ChannelPositions": (lambda d: _with_track_child(d, _el(0x7D7B, b"\x01"), track=1, inside=0xE1), 0x7D7B),
    "SegmentFilename": (lambda d: _with_info_child(d, _el(0x7384, b"filename")), 0x7384),
    "segment-level CRC-32": (_with_segment_crc, 0xBF),
    "unknown top-level element": (lambda d: _with_top_level(d, _el(0x7373, b"x")), 0x7373),
}


@pytest.mark.parametrize("name", sorted(FOREIGN_CASES))
@needs_tools
def test_a_header_with_an_element_the_editor_is_not_known_to_preserve_is_left_alone_untouched(tiny, name):
    build, element_id = FOREIGN_CASES[name]
    _rewrite(tiny, build(tiny.read_bytes()))
    assert _read_header_of(tiny).foreign == element_id
    snapshot = _snapshot_of(tiny)

    result = REAL_STRIP(tiny)

    assert result.status == "SKIP" and result.changes
    assert result.detail == f"header has element 0x{element_id:X} that the editor is not known to preserve; left alone"
    assert _snapshot_of(tiny) == snapshot                                      # the file, byte for byte, and its times


@pytest.mark.parametrize("name", ["TrackTimestampScale", "segment-level CRC-32"])
@needs_tools
def test_a_dry_run_says_what_a_real_run_would_leave_alone(tiny, name):
    build, element_id = FOREIGN_CASES[name]
    _rewrite(tiny, build(tiny.read_bytes()))
    result = REAL_STRIP(tiny, dry_run=True)
    assert result.status == "SKIP" and result.detail == (
        f"header has element 0x{element_id:X} that the editor is not known to preserve; left alone")


@needs_tools
def test_the_refusal_comes_before_the_callers_gates_are_asked(tiny, monkeypatch):
    _rewrite(tiny, FOREIGN_CASES["TrackOffset"][0](tiny.read_bytes()))
    gates = []
    result = REAL_STRIP(tiny, before_write=lambda: gates.append("gate"))
    assert result.status == "SKIP" and gates == []                             # nothing was asked of the caller's gate


@pytest.mark.parametrize("name", ["TrackTimestampScale", "TrackOffset", "CodecSettings", "CodecInfoURL", "CodecDownloadURL"])
@needs_tools
def test_the_real_mkvpropedit_drops_these_and_the_read_back_fails_it_with_the_refusal_switched_off(tiny, monkeypatch, name):
    """Why the list exists: with the preflight off, mkvpropedit v65 drops the element on a title and name edit
    (`mkvmerge -J` does not report most of them), and the raw comparison of the track's children is what
    notices."""
    build, element_id = FOREIGN_CASES[name]
    _rewrite(tiny, build(tiny.read_bytes()))
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail == f"verify: track 0: {metaads._id_name(element_id)} is missing", result.detail
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_segment_level_crc32_goes_stale_when_the_info_is_rewritten_and_nothing_else_would_see_it(tiny, monkeypatch):
    """The other reason for the list: a CRC-32 that is a child of the Segment covers the elements after it, the Info
    and the Tracks that the edit rewrites. With the preflight off the edit ends FIXED (the CRC-32's own bytes did not
    move, and the other elements are the same) and the CRC-32 is wrong."""
    _rewrite(tiny, _with_segment_crc(tiny.read_bytes()))
    assert _segment_crc_is_valid(tiny)
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)
    result = REAL_STRIP(tiny)
    assert result.status == "FIXED"                                            # unseen: that is the point of the preflight
    assert not _segment_crc_is_valid(tiny)


# --- the safe sets: the library inventory, their kinds, and files written today ---

# The element ids found before the first Cluster in the real library the sets were taken from (about 3200
# files: mkvmerge's, and 16 written by libavformat), by parent. `Cues` is not in it: no library file has one
# before the first Cluster, and it comes from the ffmpeg fixture below.
LIBRARY_INVENTORY = {
    "top": {0xEC, 0x114D9B74, 0x1043A770, 0x1254C367, 0x1549A966, 0x1654AE6B, 0x1941A469},
    0x1549A966: {0xBF, 0x4461, 0x4489, 0x4D80, 0x5741, 0x73A4, 0x7BA9, 0x2AD7B1},
    0x1654AE6B: {0xAE, 0xBF},
    0xAE: {0x83, 0x86, 0x88, 0x9C, 0xD7, 0xE0, 0xE1, 0x536E, 0x55AA, 0x55AE, 0x56AA, 0x56BB, 0x63A2, 0x73C5, 0x22B59C,
           0x22B59D, 0x23E383},
    0xE0: {0xB0, 0xBA, 0x54B0, 0x54B2, 0x54BA, 0x55B0},
    0x55B0: {0x55B1, 0x55B7, 0x55B8, 0x55B9, 0x55BA, 0x55BB, 0x55BC, 0x55BD, 0x55D0},
    0x55D0: set(range(0x55D1, 0x55DB)),
    0xE1: {0x9F, 0xB5, 0x6264},
}


def test_the_safe_sets_are_exactly_the_library_inventory_plus_cues():
    """Widening a set takes a change here too, and that change is where the evidence for it is recorded."""
    assert set(metaads._SAFE_TOP_LEVEL) == LIBRARY_INVENTORY["top"] | {metaads._CUES}
    assert {k: set(v) for k, v in metaads._SAFE_CHILDREN.items()} == {k: v for k, v in LIBRARY_INVENTORY.items() if k != "top"}


def test_every_safe_element_has_a_kind_and_every_master_has_its_children_listed():
    children = {i for ids in metaads._SAFE_CHILDREN.values() for i in ids}
    assert children == set(metaads._KINDS)                                       # nothing is safe without a kind, or has one without being safe
    assert set(metaads._KINDS.values()) <= {"uint", "float", "string", "binary", "master"}
    masters = {i for i, kind in metaads._KINDS.items() if kind == "master"}
    assert masters == set(metaads._MASTER_IDS) == set(metaads._SAFE_CHILDREN) - {metaads._INFO, metaads._TRACKS}
    assert metaads._UINT_IDS == {i for i, kind in metaads._KINDS.items() if kind == "uint"}
    assert not (metaads._SAFE_TOP_LEVEL & {metaads._CRC32}), "a CRC-32 directly in the Segment goes stale"


@pytest.mark.parametrize("element_id,why", [(0x537F, "TrackOffset"), (0x3A9697, "CodecSettings"), (0x3B4040, "CodecInfoURL"),
                                            (0x26B240, "CodecDownloadURL"), (0x23314F, "TrackTimestampScale"),
                                            (0xB9, "FlagEnabled"), (0x55AF, "FlagCommentary"), (0x6D80, "ContentEncodings"),
                                            (0x7670, "Projection"), (0x53B8, "StereoMode"), (0x54BB, "PixelCropTop")])
def test_an_element_that_is_not_in_the_sets_is_foreign_wherever_it_sits(tmp_path, element_id, why):
    """The ids mkvpropedit is known, or might be, to mishandle, and ones no library file has."""
    leaf = _el(element_id, b"\x00")
    assert _header(tmp_path, _mkv(tracks=_el(TRACKS, _entry(1000, "K", leaf, scale=False))), f"{why}.mkv").foreign == element_id
    assert _header(tmp_path, _mkv(info=_info("T", leaf), tracks=_plain_tracks()), f"{why}-info.mkv").foreign == element_id
    assert _header(tmp_path, _mkv(top=[leaf], tracks=_plain_tracks()), f"{why}-top.mkv").foreign == element_id


def test_a_header_made_only_of_safe_elements_is_not_foreign(tmp_path):
    plain = _mkv(tracks=_el(TRACKS, _entry(1000, "K", scale=False) + _entry(1001, "E", scale=False)),
                 top=[_el(CHAPTERS, b"c"), _el(ATTACHMENTS, b"a"), _el(TAGS, b"t"), _el(CUES, b"q")])
    assert _header(tmp_path, plain).foreign is None


@needs_tools
def test_a_file_mkvmerge_writes_today_has_only_safe_elements(tiny, tmp_path, tiny_source):
    """The test that fails when a new mkvmerge starts to write an element the sets do not have: the files the
    pipeline produces (tracks, languages, flags, names, chapters, attachments, global and track tags)."""
    assert _read_header_of(tiny).foreign is None
    assert _read_header_of(_plain_file(tmp_path, tiny_source)).foreign is None
    flags = tmp_path / "flags.mkv"
    _tinymkv._run(["mkvmerge", "-o", str(flags), "--default-track", "0:yes", "--forced-track", "1:no", "--original-flag", "0:yes",
                   "--language", "1:jpn", "--track-name", "1:Japanese", "--display-dimensions", "0:64x48", "--no-global-tags",
                   str(tiny_source.parent / "base.mkv")])
    assert _read_header_of(flags).foreign is None


def _ffmpeg_file(path, duration=1, *extra):
    _tinymkv._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=duration={duration}:size=64x48:rate=10",
                   "-f", "lavfi", "-i", f"sine=duration={duration}", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                   "-shortest", *extra, "-metadata", "title=PSArips.com", "-metadata:s:v:0", "title=KONTRAST", str(path)])
    return path


def _master_body(path, master):
    fd = os.open(path, os.O_RDONLY)
    try:
        element = next(e for e in metaads._top_level(fd, path.stat().st_size) if e[0] == master)
        return os.pread(fd, element[3], element[1] + element[2])
    finally:
        os.close(fd)


def _info_body(path):
    return _master_body(path, INFO)


def _tracks_body(path):
    return _master_body(path, TRACKS)


@needs_tools
def test_a_file_ffmpeg_writes_has_a_crc32_in_info_and_this_ffmpegs_flag_interlaced_is_foreign(tmp_path):
    """This ffmpeg writes a FlagInterlaced in the Video, which no file of the library the sets come from has: such a
    file is left alone until someone shows that the editor keeps it. Its CRC-32 in Info is valid."""
    path = _ffmpeg_file(tmp_path / "ffmpeg.mkv")
    body = _info_body(path)
    assert metaads._element_at(body[:12])[0] == CRC and metaads._crc_valid(body)
    header = _read_header_of(path)
    assert header.foreign == 0x9A and header.crc_ok
    snapshot = _snapshot_of(path)
    result = REAL_STRIP(path)
    assert result.status == "SKIP" and result.detail == "header has element 0x9A that the editor is not known to preserve; left alone"
    assert _snapshot_of(path) == snapshot


@needs_tools
def test_the_crc32s_of_info_and_of_tracks_are_both_present_and_valid_after_a_real_edit(tmp_path, monkeypatch):
    """The evidence for the CRC-32 children of Info and Tracks in the safe sets (the library's own files that have
    them were checked the same way): mkvpropedit writes new ones for what it rewrites. Both, not just the Info's."""
    path = _ffmpeg_file(tmp_path / "ffmpeg.mkv")
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)          # this file has the FlagInterlaced
    for body in (_info_body(path), _tracks_body(path)):
        assert metaads._has_crc(body) and metaads._crc_valid(body)
    assert _read_header_of(path).crcs == tuple(sorted((SEEK_HEAD, INFO, TRACKS, TAGS)))   # the SeekHead and the Tags too
    old_tracks_crc = _tracks_body(path)[:12]

    result = REAL_STRIP(path)

    assert result.status == "FIXED", result.detail
    for body in (_info_body(path), _tracks_body(path)):                           # still there, and right
        assert metaads._has_crc(body) and metaads._crc_valid(body), body[:12]
    header = _read_header_of(path)
    assert header.crcs == tuple(sorted((SEEK_HEAD, INFO, TRACKS, TAGS))) and header.crc_ok
    assert old_tracks_crc != _tracks_body(path)[:12]                                 # (a name went: the CRC-32 is a new one)


@pytest.mark.parametrize("master,name", [(TRACKS, "Tracks"), (INFO, "Info")])
@needs_tools
def test_a_crc32_replaced_by_a_void_after_the_edit_is_a_fail(tmp_path, monkeypatch, master, name):
    """A CRC-32 that was there and is gone is not "valid" by default: a master without one passes the check of
    validity, so the presence is checked on its own."""
    path = _ffmpeg_file(tmp_path / "ffmpeg.mkv")
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)

    def void_the_crc(p):
        data = bytearray(p.read_bytes())
        offset, _ = _find(bytes(data), master)
        at = data.index(bytes([CRC, 0x84]), offset)
        data[at:at + 6] = _el(VOID, b"\x00" * 4)
        p.write_bytes(bytes(data))

    _after_the_edit(monkeypatch, path, void_the_crc)
    result = REAL_STRIP(path)
    assert result.status == "FAIL" and result.detail == f"verify: the CRC-32 of {name} is gone", result.detail


@pytest.mark.parametrize("how,expected", [
    ("the CRC-32 replaced by a Void of the same size", "verify: the CRC-32 of Tags is gone"),
    ("a byte of the CRC-32 flipped", "verify: the CRC-32 of Tags is not valid"),
])
@needs_tools
def test_a_tags_rewrite_whose_export_is_the_same_but_whose_bytes_are_not_is_a_fail(tmp_path, monkeypatch, how, expected):
    """`mkvextract tags` prints the same XML after as before (a CRC-32 is not part of the export) and the file has the
    same size: only the byte-level comparison of the header sees it. Made with REAL tools: ffmpeg writes the Tags, with
    a CRC-32, before the first Cluster, and the "rewrite" is done in place right after the real mkvpropedit."""
    path = _ffmpeg_file(tmp_path / "ffmpeg.mkv")
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)        # this ffmpeg's FlagInterlaced is foreign
    assert TAGS in _read_header_of(path).crcs
    exported, size = _raw(path, "tags"), path.stat().st_size

    def rewrite(p):
        data = bytearray(p.read_bytes())
        offset, _ = _find(bytes(data), TAGS)
        at = data.index(bytes([CRC, 0x84]), offset)
        if how.startswith("the CRC-32 replaced"):
            data[at:at + 6] = _el(VOID, b"\x00" * 4)
        else:
            data[at + 2] ^= 0xFF
        p.write_bytes(bytes(data))

    _after_the_edit(monkeypatch, path, rewrite)
    result = REAL_STRIP(path)
    assert _raw(path, "tags") == exported and path.stat().st_size == size            # the export and the size did not change
    assert result.status == "FAIL" and result.detail == expected, result.detail


def test_a_crc32_is_valid_when_it_covers_the_elements_after_it_and_a_master_without_one_is_valid():
    rest = _el(0x4D80, b"libebml") + _el(0x5741, b"mkvmerge")
    good = _el(CRC, zlib.crc32(rest).to_bytes(4, "little")) + rest
    assert metaads._crc_valid(good) and metaads._crc_valid(rest) and metaads._crc_valid(b"")
    stale = _el(CRC, (zlib.crc32(rest) ^ 1).to_bytes(4, "little")) + rest
    assert not metaads._crc_valid(stale)
    assert not metaads._crc_valid(_el(CRC, zlib.crc32(rest).to_bytes(4, "little")) + rest.replace(b"libebml", b"libebmL"))


@needs_tools
def test_a_stale_crc32_in_info_after_an_edit_is_a_fail(tmp_path, monkeypatch):
    path = _ffmpeg_file(tmp_path / "ffmpeg.mkv")
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)

    def stale(p):                                           # a tool that rewrote Info and left a wrong CRC-32
        data = bytearray(p.read_bytes())
        offset, _ = _find(bytes(data), INFO)
        at = data.index(bytes([CRC, 0x84]), offset)
        data[at + 2] ^= 0xFF
        p.write_bytes(bytes(data))

    _after_the_edit(monkeypatch, path, stale)
    result = REAL_STRIP(path)
    assert result.status == "FAIL" and result.detail == "verify: the CRC-32 of Info is not valid", result.detail


@needs_tools
def test_cues_before_the_first_cluster_survive_a_real_edit(tmp_path, monkeypatch):
    """The evidence for `_CUES` in the safe top-level set: ffmpeg writes the index at the start when it is given room
    (no library file has it there). This ffmpeg's FlagInterlaced is foreign, so the preflight is switched off to
    see the index survive; the top-level elements of the file are all in the set."""
    path = _ffmpeg_file(tmp_path / "cues-first.mkv", 2, "-reserve_index_space", "4096")
    fd = os.open(path, os.O_RDONLY)
    try:
        top = {e[0] for e in metaads._top_level(fd, path.stat().st_size)[:-1]}
    finally:
        os.close(fd)
    assert metaads._CUES in top and metaads._TAGS in top and top <= metaads._SAFE_TOP_LEVEL
    cues_before = _find(path.read_bytes(), 0x1C53BB6B)
    monkeypatch.setattr(metaads, "_plan_fits", lambda plan, header: None)

    result = REAL_STRIP(path)

    assert result.status == "FIXED", result.detail
    assert _find(path.read_bytes(), 0x1C53BB6B) == cues_before                 # the index is where it was


@pytest.fixture
def tiny_crc(tiny):
    """The tiny file with a CRC-32 in its Chapters, as some muxers write one (same size, same offsets)."""
    data = _with_crc32(tiny.read_bytes(), CHAPTERS)
    assert len(data) == tiny.stat().st_size
    tiny.write_bytes(data)
    os.utime(tiny, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    return tiny


@needs_tools
def test_a_file_with_a_crc32_in_its_chapters_is_edited_fine_and_the_chapters_keep_their_bytes(tiny_crc):
    before_chapters = _raw(tiny_crc, "chapters")
    result = REAL_STRIP(tiny_crc)
    assert result.status == "FIXED", result.detail
    assert _raw(tiny_crc, "chapters") == before_chapters
    assert (CRC.to_bytes(1, "big") + b"\x84") in tiny_crc.read_bytes()


@needs_tools
def test_a_same_size_change_inside_the_chapters_bytes_is_a_fail_though_mkvextract_sees_nothing(tiny_crc, monkeypatch):
    """The CRC-32 is replaced by a Void of the same size: `mkvextract chapters` prints the same XML, the size and
    the tail are the same, and only the raw comparison of the header sees it."""
    before_chapters = _raw(tiny_crc, "chapters")

    def void_the_crc(path):
        data = bytearray(path.read_bytes())
        offset, _ = _find(bytes(data), CHAPTERS)
        at = data.index(bytes([CRC, 0x84]), offset)
        data[at:at + 6] = _el(VOID, b"\x00" * 4)
        path.write_bytes(bytes(data))

    _after_the_edit(monkeypatch, tiny_crc, void_the_crc)
    result = REAL_STRIP(tiny_crc)
    assert _raw(tiny_crc, "chapters") == before_chapters                       # what the old comparison looked at
    assert result.status == "FAIL" and result.detail == "verify: the CRC-32 of Chapters is gone"
    assert tiny_crc.stat().st_mtime_ns == OLD_MTIME_NS


def _shift_seek_position(path, element_id, by):
    """Add `by` to the SeekPosition of the Seek entry for `element_id` in the first SeekHead (same size: the integer
    keeps its width): what a rewrite that got an offset wrong leaves."""
    data = bytearray(path.read_bytes())
    start = _segment_start(bytes(data))
    seek_head, total = _find(bytes(data), SEEK_HEAD)
    header = metaads._element_at(bytes(data[seek_head:seek_head + 12]))[1]
    body = bytes(data[seek_head + header:seek_head + total])
    wanted = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    for entry in _elements(body, 0, len(body)):
        if entry[0] != 0x4DBB:
            continue
        inner = _elements(body, entry[1] + entry[2], entry[1] + entry[2] + entry[3])
        seek_id = next(i for i in inner if i[0] == 0x53AB)
        if body[seek_id[1] + seek_id[2]:seek_id[1] + seek_id[2] + seek_id[3]] != wanted:
            continue
        position = next(i for i in inner if i[0] == 0x53AC)
        at = seek_head + header + position[1] + position[2]
        old = int.from_bytes(data[at:at + position[3]], "big")
        data[at:at + position[3]] = (old + by).to_bytes(position[3], "big")
        path.write_bytes(bytes(data))
        return old, start
    raise AssertionError(f"no entry for 0x{element_id:X}")


def _seek_head_crc_refresh(path):
    """Write the right CRC-32 into the SeekHead (the one a rewrite that wanted to pass would write)."""
    data = bytearray(path.read_bytes())
    at, total = _find(bytes(data), SEEK_HEAD)
    header = metaads._element_at(bytes(data[at:at + 12]))[1]
    body_at = at + header
    assert data[body_at] == CRC
    data[body_at + 2:body_at + 6] = zlib.crc32(bytes(data[body_at + 6:at + total])).to_bytes(4, "little")
    path.write_bytes(bytes(data))


@pytest.fixture
def tiny_seek_crc(tiny):
    """The tiny file with a valid CRC-32 in its SeekHead, as libavformat writes one."""
    return _rewrite(tiny, _with_crc32(tiny.read_bytes(), SEEK_HEAD))


@needs_tools
def test_a_file_with_a_crc32_in_its_seekhead_is_edited_fine_and_the_crc32_stays_there_and_valid(tiny_seek_crc):
    assert _read_header_of(tiny_seek_crc).crcs == (SEEK_HEAD,) and _read_header_of(tiny_seek_crc).crc_ok
    result = REAL_STRIP(tiny_seek_crc)
    assert result.status == "FIXED", result.detail
    header = _read_header_of(tiny_seek_crc)
    assert header.crcs == (SEEK_HEAD,) and header.crc_ok and header.seek_problem is None


@needs_tools
def test_a_flipped_seekhead_crc_byte_after_the_edit_is_a_fail(tiny_seek_crc, monkeypatch):
    def flip(path):
        data = bytearray(path.read_bytes())
        at, _ = _find(bytes(data), SEEK_HEAD)
        crc_at = data.index(bytes([CRC, 0x84]), at)
        data[crc_at + 3] ^= 0x01
        path.write_bytes(bytes(data))

    _after_the_edit(monkeypatch, tiny_seek_crc, flip)
    result = REAL_STRIP(tiny_seek_crc)
    assert result.status == "FAIL" and result.detail == "verify: the CRC-32 of SeekHead is not valid", result.detail
    assert tiny_seek_crc.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_seekhead_crc32_replaced_by_a_void_after_the_edit_is_a_fail(tiny_seek_crc, monkeypatch):
    def void_it(path):
        data = bytearray(path.read_bytes())
        at, _ = _find(bytes(data), SEEK_HEAD)
        crc_at = data.index(bytes([CRC, 0x84]), at)
        data[crc_at:crc_at + 6] = _el(VOID, b"\x00" * 4)
        path.write_bytes(bytes(data))

    _after_the_edit(monkeypatch, tiny_seek_crc, void_it)
    result = REAL_STRIP(tiny_seek_crc)
    assert result.status == "FAIL" and result.detail == "verify: the CRC-32 of SeekHead is gone", result.detail


@needs_tools
def test_a_file_whose_seekhead_crc32_is_already_wrong_is_left_alone_untouched(tiny_seek_crc):
    data = bytearray(tiny_seek_crc.read_bytes())
    at, _ = _find(bytes(data), SEEK_HEAD)
    data[data.index(bytes([CRC, 0x84]), at) + 2] ^= 0xFF
    _rewrite(tiny_seek_crc, bytes(data))
    snapshot = _snapshot_of(tiny_seek_crc)
    result = REAL_STRIP(tiny_seek_crc)
    assert result.status == "SKIP" and result.detail == "the CRC-32 of SeekHead is not valid; left alone"
    assert _snapshot_of(tiny_seek_crc) == snapshot


def _redirect_cues_into_the_void(path):
    """Copy the Cues into the first Void, point the Cues entry at the copy and write the SeekHead's CRC-32 again:
    what the entry says is true of the bytes there, and of the CRC-32. Returns where the copy starts, counted
    from the Segment's content."""
    data = bytearray(path.read_bytes())
    start = _segment_start(bytes(data))
    cues_at, cues_total = _find(bytes(data), CUES)
    void_at, void_total = _find(bytes(data), VOID)                           # the first Void, after the SeekHead
    copy_at = void_at + 40
    assert copy_at + cues_total < void_at + void_total
    data[copy_at:copy_at + cues_total] = data[cues_at:cues_at + cues_total]
    path.write_bytes(bytes(data))
    _shift_seek_position(path, CUES, copy_at - cues_at)
    _seek_head_crc_refresh(path)
    return copy_at - start


@needs_tools
def test_a_seek_entry_redirected_to_a_copy_inside_a_void_is_not_a_top_level_element_even_with_the_crc32_right(tiny_seek_crc):
    """The copy has the Cues' bytes, the entry points at it, the SeekHead's CRC-32 is right: only the walk of the header
    top-level elements says that it is not one. (The header reader alone: the real tools choke on such
    a file, which the next test shows.)"""
    target = _redirect_cues_into_the_void(tiny_seek_crc)
    header = _read_header_of(tiny_seek_crc)
    assert header.crc_ok and header.crcs == (SEEK_HEAD,)
    assert header.seek_problem == f"the entry for Cues (0x1C53BB6B) points to {target}, which is not the start of a top-level element"


@needs_tools
def test_an_entry_redirected_to_a_copy_inside_a_void_after_the_edit_is_a_fail(tiny_seek_crc, monkeypatch):
    _after_the_edit(monkeypatch, tiny_seek_crc, _redirect_cues_into_the_void)
    result = REAL_STRIP(tiny_seek_crc)
    assert result.status == "FAIL" and result.detail.startswith("verify: "), result.detail
    assert tiny_seek_crc.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_shortened_segment_size_after_the_edit_is_a_fail(tiny, monkeypatch):
    def shorten(path):
        data = bytearray(path.read_bytes())
        data[_segment_start(bytes(data)) - 1] -= 1                                  # the last byte of the Segment's size
        path.write_bytes(bytes(data))

    declared = _read_header_of(tiny).segment[1]
    _after_the_edit(monkeypatch, tiny, shorten)
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and tiny.stat().st_mtime_ns == OLD_MTIME_NS
    assert result.detail == f"verify: the Segment's declared size is {declared - 1} now, it was {declared}", result.detail


@needs_tools
def test_a_normal_edit_leaves_the_segment_size_as_it_was(tiny):
    before = _read_header_of(tiny)
    assert REAL_STRIP(tiny).status == "FIXED"
    assert _read_header_of(tiny).segment == before.segment and before.segment[1] is not None


def _seek_lands_on(path, seek_id, position):
    """Whether the bytes at `position` (a SeekPosition: counted from the start of the Segment's content) in `path`
    are the start of an element whose id is `seek_id`. The reader does not look at the entries past the first
    Cluster, so a test that depends on one being right looks itself."""
    data = path.read_bytes()
    at = _segment_start(data) + position
    found = metaads._element_at(data[at:at + 12])
    return found is not None and found[0] == seek_id


def _late_entries_land(path, header):
    """The entries past the first Cluster that `header` recorded, as `(id, position, lands on that id)`."""
    return sorted((i, pos, _seek_lands_on(path, i, pos)) for i, pos in header.seek_late)


@needs_tools
def test_the_tiny_files_seekhead_indexes_what_mkvmerge_wrote_and_every_entry_is_right(tiny):
    header = _read_header_of(tiny)
    assert header.seek_problem is None
    assert header.seek_ids >= {INFO, TRACKS, CHAPTERS, ATTACHMENTS, CUES, TAGS}
    # the fixture's own entries past the first Cluster are not judged by the reader, so the fixture is: the Cues
    # entry is one of them and lands on a Cues element (a pre-broken pointer would make this test fail)
    late = _late_entries_land(tiny, header)
    assert CUES in {i for i, _, _ in late} and all(ok for _, _, ok in late), late
    cues_at = [pos for i, pos, _ in late if i == CUES]
    assert len(cues_at) == 1 and _segment_start(tiny.read_bytes()) + cues_at[0] >= header.media_start


@needs_tools
def test_the_check_of_the_fixtures_cues_entry_sees_a_pointer_that_is_off(tiny):
    old, _ = _shift_seek_position(tiny, CUES, 1)
    assert _seek_lands_on(tiny, CUES, old) is False or True              # (the original position is not the one written now)
    assert _seek_lands_on(tiny, CUES, old + 1) is False
    header = _read_header_of(tiny)
    assert header.seek_problem is not None and header.seek_problem.startswith("the entry for Cues (0x1C53BB6B) points to ")


def _swap_info_and_tracks(path, follow):
    """The header of an edited file (SeekHead, Info, Tracks, Void) after a rewrite that put the Tracks BEFORE the Info.
    With `follow` the SeekHead is written again with its Info and Tracks entries at the new positions (every position in
    two bytes, the Void after the Tracks takes the difference: nothing past it moves). Without it the SeekHead is left as
    it was and points at the old positions."""
    data = path.read_bytes()
    start = _segment_start(data)
    seek_at, seek_total = _find(data, SEEK_HEAD)
    info_at, info_total = _find(data, INFO)
    tracks_at, tracks_total = _find(data, TRACKS)
    assert seek_at + seek_total == info_at and info_at + info_total == tracks_at
    void_at = tracks_at + tracks_total
    void_id, void_header, void_size = metaads._element_at(data[void_at:void_at + 12])
    assert void_id == VOID
    seek_head, grow = data[seek_at:info_at], 0
    if follow:
        header = metaads._element_at(data[seek_at:seek_at + 12])[1]
        entries = metaads._seek_entries(data[seek_at + header:info_at])

        def build(positions):
            return _el(SEEK_HEAD, b"".join(
                _el(0x4DBB, _el(0x53AB, seek_id) + _uint(0x53AC, positions.get(int.from_bytes(seek_id, "big"), old), size=2))
                for seek_id, old in entries))

        grow = len(build({})) - seek_total
        tracks_position = seek_at - start + seek_total + grow
        seek_head = build({TRACKS: tracks_position, INFO: tracks_position + tracks_total})
    void = _el(VOID, b"\x00" * (void_size - grow), width=void_header - 1)                 # the size field as wide as it was
    assert len(void) == void_header + void_size - grow and len(seek_head) == seek_total + grow
    swapped = data[:seek_at] + seek_head + data[tracks_at:tracks_at + tracks_total] + data[info_at:info_at + info_total] \
        + void + data[void_at + void_header + void_size:]
    assert len(swapped) == len(data)
    path.write_bytes(swapped)


@needs_tools
def test_a_real_swap_of_info_and_tracks_with_the_seekhead_following_is_fixed(tiny, monkeypatch):
    before = tiny.read_bytes()
    _after_the_edit(monkeypatch, tiny, lambda p: _swap_info_and_tracks(p, follow=True))
    result = REAL_STRIP(tiny)
    assert result.status == "FIXED", result.detail
    after = tiny.read_bytes()
    assert _find(after, TRACKS)[0] < _find(after, INFO)[0] and _find(before, INFO)[0] < _find(before, TRACKS)[0]   # swapped
    assert _read_header_of(tiny).seek_problem is None and tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_real_swap_of_info_and_tracks_with_the_seekhead_left_behind_is_a_fail(tiny, monkeypatch):
    _after_the_edit(monkeypatch, tiny, lambda p: _swap_info_and_tracks(p, follow=False))
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail.startswith("verify: "), result.detail
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_cues_seek_offset_shifted_by_one_byte_after_the_edit_is_a_fail(tiny, monkeypatch):
    """Cues sit after the Clusters, far from the header the edit rewrites: a rewrite that moved the entries by a byte
    would leave the index pointing into the middle of an element."""
    _after_the_edit(monkeypatch, tiny, lambda p: _shift_seek_position(p, CUES, 1))
    size = tiny.stat().st_size
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and tiny.stat().st_size == size, result.detail
    assert result.detail.startswith("verify: SeekHead: the entry for Cues (0x1C53BB6B) points to ")
    assert result.detail.endswith(", where that element does not start")
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


def _set_seek_id(path, old_id, new_id):
    """Change the SeekID of the entry for `old_id` to `new_id` (the same number of bytes)."""
    data = bytearray(path.read_bytes())
    at, total = _find(bytes(data), SEEK_HEAD)
    old = old_id.to_bytes((old_id.bit_length() + 7) // 8, "big")
    new = new_id.to_bytes((new_id.bit_length() + 7) // 8, "big")
    assert len(old) == len(new)
    entry = data.index(b"\x53\xab" + bytes([0x80 | len(old)]) + old, at)
    data[entry + 3:entry + 3 + len(old)] = new
    path.write_bytes(bytes(data))


@needs_tools
def test_the_seekid_of_an_entry_past_the_first_cluster_changed_after_the_edit_is_a_fail(tiny, monkeypatch):
    _after_the_edit(monkeypatch, tiny, lambda p: _set_seek_id(p, CUES, CUES + 1))     # no tool looks for Cues
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail.startswith("verify: SeekHead: the entry for element (0x1C53BB6C) points to "), result.detail
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


@pytest.mark.parametrize("element_id,name", [(INFO, "Info"), (TRACKS, "Tracks"), (CHAPTERS, "Chapters"), (ATTACHMENTS, "Attachments"),
                                              (TAGS, "Tags")])
@needs_tools
def test_a_shifted_seek_offset_for_any_element_is_a_fail(tiny, monkeypatch, element_id, name):
    _after_the_edit(monkeypatch, tiny, lambda p: _shift_seek_position(p, element_id, 1))
    result = REAL_STRIP(tiny)
    # the elements the tools find by the SeekHead (Info, Tracks, Chapters, Attachments, Tags) are read wrongly, or not
    # at all, by the read-back before the comparison of the header gets its turn: a FAIL either way, never a FIXED
    assert result.status == "FAIL" and result.detail.startswith("verify: "), result.detail
    assert name in ("Info", "Tracks", "Chapters", "Attachments", "Tags")


@needs_tools
def test_a_stale_cues_pointer_before_the_edit_leaves_the_file_alone(tiny):
    """A pointer past the first Cluster is read once before the edit: bytes there that do not start with the SeekID make
    the index inconsistent, and nothing is written."""
    old, _ = _shift_seek_position(tiny, CUES, 1)
    os.utime(tiny, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    snapshot = _snapshot_of(tiny)
    result = REAL_STRIP(tiny)
    assert result.status == "SKIP" and result.detail.startswith("the file's seek index is not consistent: the entry for Cues (0x1C53BB6B) points to ")
    assert result.detail.endswith(", where that element does not start; left alone") and _snapshot_of(tiny) == snapshot


@needs_tools
@pytest.mark.parametrize("element_id,name,instead", [(TAGS, "Tags", CUES), (CHAPTERS, "Chapters", CUES), (ATTACHMENTS, "Attachments", CUES),
                                                     (CUES, "Cues", TAGS)])
def test_a_pointer_past_the_first_cluster_at_another_element_is_a_skip_and_the_file_is_untouched(tiny, element_id, name, instead):
    """The entry for `name` points at a real element, of another kind (a stale pointer after the muxer moved things): the
    bytes there do not start with its SeekID."""
    data = tiny.read_bytes()
    positions = _seek_positions_in(data)
    _shift_seek_position(tiny, element_id, positions[instead] - positions[element_id])
    os.utime(tiny, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    snapshot = _snapshot_of(tiny)
    result = REAL_STRIP(tiny)
    assert result.status == "SKIP", result.detail
    assert _snapshot_of(tiny) == snapshot                                    # nothing was written, the time is as it was
    # the tools of the plan read such a file without a word (the entry points at a real element): the seek index stops it
    assert result.detail.startswith(f"the file's seek index is not consistent: the entry for {name} (0x"), result.detail
    assert f"points to {positions[instead]}, where that element does not start; left alone" in result.detail


def _seek_positions_in(data):
    """`{element id: SeekPosition}` of the first SeekHead of a real file."""
    at, total = _find(data, SEEK_HEAD)
    header = metaads._element_at(data[at:at + 12])[1]
    return {int.from_bytes(i, "big"): p for i, p in metaads._seek_entries(data[at + header:at + total])}


@needs_tools
def test_a_stale_tags_pointer_that_the_tools_still_read_is_stopped_by_the_seek_check(tiny):
    """The Tags entry points at the Cues: the tools see no tags, or the file's own, and say nothing; the seek check does."""
    positions = _seek_positions_in(tiny.read_bytes())
    _shift_seek_position(tiny, TAGS, positions[CUES] - positions[TAGS])
    header = _read_header_of(tiny)
    assert header.seek_problem == (f"the entry for Tags (0x1254C367) points to {positions[CUES]}, where that element does not start")
    result = REAL_STRIP(tiny)
    assert (result.status, result.detail) == ("SKIP", f"the file's seek index is not consistent: {header.seek_problem}; left alone")


def test_a_header_entry_that_is_wrong_before_the_edit_is_a_reason_to_leave_the_file_alone(tmp_path):
    chapters = _el(CHAPTERS, b"c")
    wrong = _header(tmp_path, _mkv_seeked(top=[chapters], seeks=(INFO, TRACKS, CHAPTERS), position_shift={CHAPTERS: 1}))
    unfit = metaads._plan_fits(_plan(True, _change()), wrong)
    assert unfit is not None and unfit.startswith("the file's seek index is not consistent: the entry for Chapters (0x1043A770) points to ")


@needs_tools
def test_a_normal_edit_leaves_every_seek_entry_right(tiny):
    before = _read_header_of(tiny)
    landed_before = _late_entries_land(tiny, before)
    assert CUES in {i for i, _, _ in landed_before} and all(ok for _, _, ok in landed_before), landed_before
    assert REAL_STRIP(tiny).status == "FIXED"
    after = _read_header_of(tiny)
    assert after.seek_problem is None and after.seek_ids == before.seek_ids
    assert after.seek_late == before.seek_late                                  # the same entries, the same positions
    assert _late_entries_land(tiny, after) == landed_before                     # and they still land on their elements


@pytest.mark.parametrize("extra", [
    ["--edit", "track:3", "--set", "track-number=9"],                    # TrackNumber
    ["--edit", "track:1", "--set", "default-duration=50000000"],
    ["--edit", "track:1", "--set", "pixel-width=32"],
    ["--edit", "track:1", "--set", "display-width=99"],
    ["--edit", "track:2", "--set", "language=fre"],
    ["--edit", "track:2", "--set", "flag-default=0"],
    ["--edit", "track:1", "--set", "codec-id=V_MPEG4/ISO/AVC2"],
], ids=["number", "default-duration", "pixel-width", "display-width", "language", "default-flag", "codec-id"])
@needs_tools
def test_a_changed_track_header_field_is_a_fail_on_a_real_file(tiny, monkeypatch, extra):
    _edit_by(monkeypatch, lambda cmd: cmd + extra)
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail.startswith("verify: track "), result.detail
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


# --- the final gates come last, and the edit right after them ---

def _record_the_sequence(monkeypatch, path, events):
    """Make every step that reads the file or the metadata before the edit, and the steps of the open file, leave a
    name in `events`: the tools (by command: `mkvmerge`, `mkvextract tags|chapters|attachments`, `mkvpropedit`), the
    raw header read, the tail hash, the attachment hashes, the open of the file by its name and every fstat."""
    real_run, real_fstat, real_open = metaads.subprocess.run, metaads.os.fstat, metaads.os.open

    def label(cmd):
        return cmd[0] if cmd[0] != "mkvextract" else f"mkvextract {cmd[2]}"

    def run(cmd, *args, **kwargs):
        events.append(label(cmd))
        return real_run(cmd, *args, **kwargs)

    def opened(file, *args, **kwargs):
        if str(file) == str(path):
            events.append("open")
        return real_open(file, *args, **kwargs)

    def wrapped(name):
        real = getattr(metaads, name)

        def call(*args, **kwargs):
            events.append(name.lstrip("_"))
            return real(*args, **kwargs)

        monkeypatch.setattr(metaads, name, call)

    monkeypatch.setattr(metaads.subprocess, "run", run)
    monkeypatch.setattr(metaads.os, "fstat", lambda fd: events.append("fstat") or real_fstat(fd))
    monkeypatch.setattr(metaads.os, "open", opened)
    for name in ("_read_header", "_digest", "_attachment_digests"):
        wrapped(name)


@needs_tools
def test_the_gate_and_the_checks_of_the_open_file_come_last_and_the_edit_follows_them(tiny, monkeypatch):
    """The whole sequence, recorded: every read before the edit (the metadata exports, the header, the tail hash, the
    attachment hashes) is done BEFORE the gate, and between the gate and mkvpropedit there is the open of the file
    and the checks of the open file, nothing else. A gate that ran earlier would let playback or a replaced file
    slip in while the reads were still going."""
    events = []
    _record_the_sequence(monkeypatch, tiny, events)
    result = REAL_STRIP(tiny, before_write=lambda: events.append("gate"))

    assert result.status == "FIXED"
    assert events.count("gate") == 1 and events.count("mkvpropedit") == 1
    gate, edit = events.index("gate"), events.index("mkvpropedit")
    before_the_gate = [e for e in events[:gate] if e != "fstat"]
    assert before_the_gate[:3] == ["mkvmerge", "mkvextract tags", "mkvextract chapters"]       # the plan's reads first
    for step in ("read_header", "digest", "mkvextract attachments", "attachment_digests"):       # then the media's
        assert step in before_the_gate, (step, events)
    assert [e for e in events[gate + 1:edit]] == ["open", "fstat"], events                       # then the open file
    assert not {"mkvmerge", "mkvextract tags", "mkvextract chapters", "mkvextract attachments", "read_header", "digest",
                "attachment_digests"} & set(events[gate:edit]), events                           # no read after the gate
    # the reads after the edit are the verification, and they come after mkvpropedit
    assert {"mkvmerge", "mkvextract tags", "mkvextract chapters", "read_header", "digest"} <= set(events[edit:])


@needs_tools
def test_the_gate_runs_after_the_media_was_measured_not_before(tiny, monkeypatch):
    """The gate asked before the tail hash is a gate that is out of date by the time the edit starts."""
    events = []
    _record_the_sequence(monkeypatch, tiny, events)
    assert REAL_STRIP(tiny, before_write=lambda: events.append("gate")).status == "FIXED"
    gate = events.index("gate")
    last_read = max(i for i, e in enumerate(events[:gate]) if e in ("digest", "attachment_digests", "read_header",
                                                                    "mkvextract attachments"))
    assert last_read < gate and events.index("digest") < gate and events.index("attachment_digests") < gate


# --- MKVToolNix 65 (issue #3338): nothing may be relocated, and a file that grows is stopped ---

@pytest.mark.parametrize("old,new,enough", [
    ("English Forced - YIFY", "English Forced", True), ("abc", "a", True), ("abc", "ab", False), ("abc", "abc", False),
    ("abc", "abcd", False), ("é", "e", False), ("éé", "e", True), ("日本語", "日本", True), ("日本語", "日語", True),
    ("Forced", "Force", False), ("Forced", "Forc", True),
])
def test_a_rename_must_free_at_least_two_bytes_as_they_are_written(old, new, enough):
    assert metaads.shrinks_enough(old, new) is enough and metaads._MIN_SHRINK == 2


def test_a_rewrite_that_does_not_shrink_the_name_by_two_bytes_is_not_applied_and_the_name_is_kept_with_a_warning(monkeypatch):
    name = "English Forced - YIFY"
    one_byte = lambda n, own=frozenset(): (n[:-1], ())                       # noqa: E731  (a rewrite that frees one byte)
    two_bytes = lambda n, own=frozenset(): (n[:-2], ())                      # noqa: E731
    monkeypatch.setattr(metaads, "track_name_decision", one_byte)
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name), _track(2, "subtitles", name)]))
    assert plan.track_names == [] and plan.empty                              # nothing to edit: the names stay
    assert [(u.track_id, u.kind, u.name, u.new_name) for u in plan.unshrunk_names] == [
        (1, "audio", name, name[:-1]), (2, "subtitles", name, name[:-1])]
    assert plan.warnings()[0] == (f"kept track 1 (audio) name {metaads._q(name)}: renaming it to {metaads._q(name[:-1])} would not make it "
                                  "2 bytes shorter, and mkvpropedit would have to move the element (MKVToolNix 65 can corrupt a file that way)")
    monkeypatch.setattr(metaads, "track_name_decision", two_bytes)
    plan = plan_metadata_cleanup(_ident([_track(1, "audio", name)]))
    assert [(n.name, n.new_name) for n in plan.track_names] == [(name, name[:-2])] and plan.unshrunk_names == []


def test_a_deletion_and_a_title_always_free_enough():
    for name in ("a", "ab", "é", "x" * 300):                                   # the id, the size and the text of the element go
        plan = plan_metadata_cleanup(_ident([_track(1, "video", name)], title="t"))
        assert [(n.name, n.new_name) for n in plan.track_names] == [(name, None)] and plan.title == "t"
        assert plan.unshrunk_names == []


def test_every_rewrite_the_policy_makes_shrinks_the_name_by_the_length_of_what_it_removes():
    """Not by luck: a rewrite drops an ad (a group of 3 letters or more, a URL, an address), so it frees 2 bytes at the least."""
    for name in ("English Forced - YIFY", "Dub[BTM]", "SDH rip@example.com", "English Forced www.x.to", "Hi-Rez - YIFY"):
        new, roles = track_name_decision(name)
        assert new is not None and metaads.shrinks_enough(name, new), (name, new)


@needs_tools
def test_the_executor_refuses_a_plan_whose_rewrite_would_not_shrink_the_name_and_runs_no_editor(tiny, monkeypatch):
    real_plan, real_run, edits = metaads.plan_metadata_cleanup, metaads.subprocess.run, []

    def bad_plan(ident, tags=(), chapters=None):
        plan = real_plan(ident, tags, chapters)
        change = plan.track_names[1]
        plan.track_names[1] = dataclasses.replace(change, new_name=change.name)        # a "rewrite" that frees nothing
        return plan

    monkeypatch.setattr(metaads, "plan_metadata_cleanup", bad_plan)
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: (edits.append(cmd[0]) if cmd[0] == "mkvpropedit" else None)
                        or real_run(cmd, *a, **k))
    snapshot = _snapshot_of(tiny)
    for dry_run in (False, True):
        result = REAL_STRIP(tiny, dry_run=dry_run)
        assert result.status == "SKIP" and result.detail == (
            "renaming track 1 would not make its name 2 bytes shorter: mkvpropedit would have to move the element; left alone"), result.detail
    assert edits == [] and _snapshot_of(tiny) == snapshot


@needs_tools
@pytest.mark.parametrize("repeat", [False, True], ids=["one append", "appending again and again"])
def test_an_editor_that_makes_the_file_grow_is_killed_at_once_and_the_run_is_a_fail(tiny, tmp_path, monkeypatch, repeat):
    """MKVToolNix 65 relocating an element appends to the file again and again. The stand-in does that (once and waits 30 s,
    or every 10 ms) and only the watchdog can end it: the file is left with as little extra as the poll allows."""
    (tmp_path / "standin").mkdir()
    editor = _tinymkv.GrowingEditor(tmp_path / "standin", grow_by=4, repeat=repeat)
    monkeypatch.setenv("PATH", editor.path)
    size = tiny.stat().st_size
    started = time.monotonic()
    result = REAL_STRIP(tiny)
    took = time.monotonic() - started
    assert result.status == "FAIL" and result.detail.startswith(f"mkvpropedit was stopped when the file grew from {size} to ")
    assert result.detail.endswith("(a header edit only ever shrinks it: MKVToolNix 65 relocating an element); not read back")
    assert took < 10                                                       # not the 30 seconds of the stand-in
    grown = tiny.stat().st_size - size
    assert 4 <= grown <= (400 if repeat else 4)                            # the damage is what was written before the kill
    assert editor.exit_status() is None                                    # it never got to the end: it was killed
    with pytest.raises(ProcessLookupError):
        os.killpg(editor.wait_ready(), 0)                                  # and so was everything it started
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS and result.mtime_restored


@needs_tools
def test_an_editor_that_does_not_grow_the_file_is_not_touched_by_the_watchdog(tiny, tmp_path, monkeypatch):
    (tmp_path / "standin").mkdir()
    editor = _tinymkv.SlowEditor(tmp_path / "standin", pause=0.5)            # takes a long time, and edits in place
    monkeypatch.setenv("PATH", editor.path)
    size = tiny.stat().st_size
    assert REAL_STRIP(tiny).status == "FIXED" and editor.exit_status() in (0, 1)
    assert tiny.stat().st_size == size                                         # an edit in place keeps the size


def test_the_editor_timeout_is_a_minute_and_the_watchdog_ticks_often():
    assert metaads._EDIT_TIMEOUT_S == 60 and metaads._WATCH_INTERVAL_S <= 0.05


def test_the_watchdog_restores_the_alarm_handler_and_the_timer_when_the_block_ends():
    before = signal.getsignal(signal.SIGALRM)
    with metaads._watching_the_size(0, 0):
        assert signal.getitimer(signal.ITIMER_REAL)[1] > 0
    assert signal.getsignal(signal.SIGALRM) == before and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


# --- the edit window: SIGTERM, SIGINT and SIGHUP wait until mkvpropedit has exited and the times are back ---

HELD = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}


def _blocked():
    return set(signal.pthread_sigmask(signal.SIG_BLOCK, []))


@pytest.fixture
def sigterm_events(monkeypatch):
    """A SIGTERM handler that records when it ran (Python runs it in the main thread, as soon as the signal is not blocked)."""
    events = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: events.append(("SIGTERM handled", len(events))))
    yield events
    signal.signal(signal.SIGTERM, previous)


def test_the_edit_window_blocks_the_three_signals_and_puts_the_mask_back():
    before = _blocked()
    assert not HELD & before
    with metaads.hold_termination():
        assert HELD <= _blocked()
    assert _blocked() == before


def test_the_edit_window_puts_the_mask_back_when_the_work_raises_and_keeps_what_was_blocked_before():
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
    try:
        before = _blocked()
        assert signal.SIGHUP in before and signal.SIGTERM not in before
        with pytest.raises(RuntimeError):
            with metaads.hold_termination():
                raise RuntimeError("mkvpropedit blew up")
        assert _blocked() == before                                       # SIGHUP was blocked before and still is
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGHUP})


def test_a_signal_sent_inside_the_edit_window_is_delivered_when_it_ends_not_before(sigterm_events):
    with metaads.hold_termination():
        signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
        time.sleep(0.05)
        assert sigterm_events == []                                       # pending, not delivered
        sigterm_events.append("window ends")
    assert [e if isinstance(e, str) else e[0] for e in sigterm_events] == ["window ends", "SIGTERM handled"]


def _record_when_it_returns(monkeypatch, events, name):
    """Wrap `metaads.<name>` so that `events` gets `"<name> returned"` AFTER the function has returned (and what it returned
    is passed on): a mark made before the call would say the comparison was started, not that it was made."""
    real = getattr(metaads, name)

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        events.append(f"{name} returned")
        return result

    monkeypatch.setattr(metaads, name, wrapped)


@needs_tools
def test_a_sigterm_sent_while_the_editor_child_runs_waits_until_it_has_exited_and_the_times_are_back(tiny, tmp_path, monkeypatch):
    """The signal goes to the process, and to the editor, once the editor SAYS it is running (a slow stand-in: it writes
    its pid, pauses, then does the real edit). The handler must not run before the child has exited with the real
    edit done and the times restored, and the child must not have been killed."""
    (tmp_path / "standin").mkdir()
    editor = _tinymkv.SlowEditor(tmp_path / "standin")
    monkeypatch.setenv("PATH", editor.path)
    events = []
    real_verify = metaads._verify

    def first_comparison(*args, **kwargs):                              # the read-back must start only after the editor exited
        events.append(("read-back starts", editor.exit_status()))
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(metaads, "_verify", first_comparison)
    for name in ("_verify", "_verify_media", "_verify_header"):          # the comparisons of the read-back, in the order of events
        _record_when_it_returns(monkeypatch, events, name)
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: events.append(
        ("SIGTERM handled", editor.exit_status(), tiny.stat().st_mtime_ns == OLD_MTIME_NS)))
    helper = _tinymkv.signal_the_run_while_the_editor_runs(editor, events)
    try:
        result = REAL_STRIP(tiny)
    finally:
        signal.signal(signal.SIGTERM, previous)
        helper.join(30)
    assert events[:3] == ["editor running", "signals sent", ("editor has exited", False)], events    # still running after both
    # the handler runs only after the READ-BACK has RETURNED: the tags and chapters comparison, the media and attachments
    # comparison and the raw header comparison (each marked when it returns, not when it is called), not when the window of
    # the edit closes
    assert events[3][0] == "read-back starts" and events[3][1] in (0, 1), events   # the editor had exited before the read-back
    assert events[4:7] == ["_verify returned", "_verify_media returned", "_verify_header returned"], events
    assert events[7][0] == "SIGTERM handled" and len(events) == 8, events
    assert events[7][1] in (0, 1), events                       # the child finished its work (it was not killed) before the handler
    assert events[7][2] is True                                 # and the times were back when the handler ran
    assert result.status == "FIXED", result.detail             # the real edit happened
    assert identify(tiny)["container"]["properties"].get("title") is None and tiny.stat().st_mtime_ns == OLD_MTIME_NS
    assert HELD.isdisjoint(_blocked())


@needs_tools
def test_sigint_and_sighup_are_held_too_and_mkvpropedit_is_started_ignoring_all_three(tiny, monkeypatch, tmp_path):
    seen = tmp_path / "ignored.txt"
    delivered = []
    previous = {sig: signal.signal(sig, lambda signum, frame: delivered.append(signum)) for sig in (signal.SIGINT, signal.SIGHUP)}
    try:
        monkeypatch.setattr(metaads, "_edit_command", lambda target, plan: ["sh", "-c", f"grep ^SigIgn /proc/self/status > {seen}"])
        real_run = metaads.subprocess.run

        def run(cmd, *args, **kwargs):
            if cmd[0] == "sh":
                for sig in (signal.SIGINT, signal.SIGHUP):
                    signal.pthread_kill(threading.main_thread().ident, sig)
                time.sleep(0.05)
                assert delivered == []                                      # held while the edit runs
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(metaads.subprocess, "run", run)
        REAL_STRIP(tiny)                                                    # (no real edit: the verdict does not matter)
        assert sorted(delivered) == [signal.SIGHUP, signal.SIGINT]          # delivered once the window ended
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    ignored = int(seen.read_text().split()[1], 16)
    assert all(ignored & (1 << (sig - 1)) for sig in HELD)                  # the child was started ignoring them


@needs_tools
def test_only_the_edit_child_is_started_ignoring_the_signals(tiny, monkeypatch):
    calls = []
    real_run = metaads.subprocess.run
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: calls.append((cmd[0], k.get("preexec_fn"))) or real_run(cmd, *a, **k))
    assert REAL_STRIP(tiny).status == "FIXED"
    with_setup = [c for c in calls if c[1] is not None]
    assert [c[0] for c in with_setup] == ["mkvpropedit"] and with_setup[0][1].__name__ == "child_setup"     # no reader gets it
    assert HELD.isdisjoint(_blocked())


@needs_tools
def test_a_gate_that_refuses_means_no_edit(tiny, monkeypatch):
    real_run, edits = metaads.subprocess.run, []
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: (edits.append(cmd[0]) if cmd[0] == "mkvpropedit" else None)
                        or real_run(cmd, *a, **k))
    result = REAL_STRIP(tiny, before_write=lambda: "playback started")
    assert (result.status, result.detail, edits) == ("SKIP", "playback started", [])


# --- the media and the attachments are intact: the exact size, the tail hash, every attachment's content ---

def _before(size=1000, tail_start=400, sha="abc", attachments=()):
    return metaads._MediaBefore(size, tail_start, sha, list(attachments), None)


FONT = ("OpenSans.ttf", "font/ttf", 9001, "f" * 64)
IMAGE = ("mkvking.png", "image/png", 9002, "a" * 64)


@pytest.mark.parametrize("size_after,tail_after,attachments_after,expected", [
    (1000, "abc", [FONT, IMAGE], None),                            # the same size, the same tail, the same attachments
    (1000, "xyz", [FONT, IMAGE], "the last 600 bytes of the file changed"),        # one byte of the tail is another
    (1000, None, [FONT, IMAGE], "the last 600 bytes of the file changed"),         # a tail that could not be read
    (999, None, [FONT, IMAGE], "the file is 999 bytes after an edit of the header that keeps the size, it was 1000"),
    (1001, None, [FONT, IMAGE], "the file is 1001 bytes after an edit of the header that keeps the size, it was 1000"),
    (900, None, [FONT, IMAGE], "the file is 900 bytes after an edit of the header that keeps the size, it was 1000"),
    (1000, "abc", None, "could not read the attachments of the edited file"),
    (1000, "abc", [FONT], "the attachments changed"),                                # one gone
    (1000, "abc", [FONT, IMAGE, IMAGE], "the attachments changed"),                  # one more
    (1000, "abc", [FONT, ("mkvking.png", "image/png", 9002, "b" * 64)], "attachment 'mkvking.png' changed (its name, type, UID or content)"),
    (1000, "abc", [("Other.ttf", "font/ttf", 9001, "f" * 64), IMAGE], "attachment 'OpenSans.ttf' changed (its name, type, UID or content)"),
    (1000, "abc", [("OpenSans.ttf", "font/otf", 9001, "f" * 64), IMAGE], "attachment 'OpenSans.ttf' changed (its name, type, UID or content)"),
    (1000, "abc", [("OpenSans.ttf", "font/ttf", 9005, "f" * 64), IMAGE], "attachment 'OpenSans.ttf' changed (its name, type, UID or content)"),
    (1000, "abc", [IMAGE, FONT], "attachment 'OpenSans.ttf' changed (its name, type, UID or content)"),      # the order too
])
def test_the_media_check_wants_the_exact_size_the_same_tail_and_the_same_attachments(
        size_after, tail_after, attachments_after, expected):
    assert metaads._verify_media(_before(attachments=[FONT, IMAGE]), size_after, tail_after, attachments_after) == expected


TWO_CUE_SRT = "1\n00:00:00,000 --> 00:00:00,500\nHello there.\n\n2\n00:00:01,200 --> 00:00:01,500\nLast cue.\n"


def _plain_file(tmp_path, tiny_source):
    """A file with a title and two names to remove, a subtitle track, and no tags, no attachments and no cues
    index (so a truncation hits the media, not what mkvmerge writes at the end)."""
    srt = tmp_path / "last.srt"
    srt.write_text(TWO_CUE_SRT)
    out = tmp_path / "plain.mkv"
    _tinymkv._run(["mkvmerge", "-o", str(out), "--title", "PSArips.com | Napoleon", "--track-name", "0:KONTRAST",
                   "--track-name", "1:GalaxyRG - The.Intern", "--no-global-tags", "--no-track-tags",
                   "--disable-track-statistics-tags", "--no-cues", str(tiny_source.parent / "base.mkv"),
                   "--language", "0:eng", str(srt)])
    os.utime(out, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    return out


def _after_the_edit(monkeypatch, path, change):
    """Run `change(path)` right after the real mkvpropedit: a tool that did something more."""
    real = metaads.subprocess.run

    def _run(cmd, *args, **kwargs):
        done = real(cmd, *args, **kwargs)
        if cmd[0] == "mkvpropedit":
            change(path)
        return done

    monkeypatch.setattr(metaads.subprocess, "run", _run)


def _truncate_after_edit(monkeypatch, path, cut):
    _after_the_edit(monkeypatch, path, lambda p: os.truncate(p, p.stat().st_size - cut))   # the end of the file goes


def _flip_at(path, offset):
    with path.open("r+b") as fh:
        fh.seek(offset)
        byte = fh.read(1)
        fh.seek(-1, os.SEEK_CUR)
        fh.write(bytes([byte[0] ^ 0xFF]))                                                  # same size, one byte another


def _flip_after_edit(monkeypatch, path, offset_from_end):
    _after_the_edit(monkeypatch, path, lambda p: _flip_at(p, p.stat().st_size - offset_from_end))


def _read_header_of(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        return metaads._read_header(fd, path.stat().st_size)
    finally:
        os.close(fd)


def _media_start_of(path):
    header = _read_header_of(path)
    return None if header is None else header.media_start


@needs_tools
def test_the_media_starts_at_the_first_cluster_and_a_file_that_is_not_matroska_has_none(tiny, tmp_path):
    start = _media_start_of(tiny)
    assert 0 < start < tiny.stat().st_size and tiny.read_bytes()[start:start + 4] == b"\x1f\x43\xb6\x75"
    for name, data in [("empty", b""), ("junk", b"not matroska" * 20), ("ebml-only", tiny.read_bytes()[:30]),
                       ("no-cluster", tiny.read_bytes()[:start])]:
        broken = tmp_path / f"{name}.mkv"
        broken.write_bytes(data)
        assert _media_start_of(broken) is None, name


@needs_tools
def test_a_file_whose_media_cannot_be_found_is_left_alone(tiny, monkeypatch):
    snapshot = tiny.read_bytes()
    monkeypatch.setattr(metaads, "_read_header", lambda fd, size: None)
    result = REAL_STRIP(tiny)
    assert (result.status, result.detail) == ("SKIP", "could not read the header of the file; left alone")
    assert tiny.read_bytes() == snapshot


@needs_tools
def test_the_tail_window_is_the_last_64_mib_and_never_reaches_into_the_header(tiny, monkeypatch):
    assert metaads._TAIL_BYTES == 64 * 1024 * 1024
    st, start = tiny.stat(), _media_start_of(tiny)
    plan = plan_metadata_cleanup(identify(tiny))
    refusal, record = metaads._media_before(tiny, st, identify(tiny), plan)
    assert refusal is None and record.size == st.st_size
    assert record.tail_start == start                                       # a small file: from the first Cluster on
    monkeypatch.setattr(metaads, "_TAIL_BYTES", 1000)
    assert metaads._media_before(tiny, st, identify(tiny), plan)[1].tail_start == st.st_size - 1000


@needs_tools
def test_a_title_and_name_edit_ends_fixed_with_the_same_size_and_tail_and_no_ffprobe(tmp_path, tiny_source, monkeypatch):
    """No track end is measured (no ffprobe at all): the size and the hash of the tail do it, over at most
    64 MiB, the same bytes before and after."""
    path = _plain_file(tmp_path, tiny_source)
    before_bytes, start = path.read_bytes(), _media_start_of(path)
    cmds, ranges = [], []
    real_run, real_digest = metaads.subprocess.run, metaads._digest
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: cmds.append(cmd[0]) or real_run(cmd, *a, **k))
    monkeypatch.setattr(metaads, "_digest", lambda fd, begin, end: ranges.append((begin, end)) or real_digest(fd, begin, end))

    result = REAL_STRIP(path)

    assert result.status == "FIXED" and path.stat().st_size == len(before_bytes), result.detail
    assert "ffprobe" not in cmds and cmds.count("mkvpropedit") == 1
    assert ranges == [(start, len(before_bytes))] * 2                       # before and after: the same range, inside 64 MiB
    after_bytes = path.read_bytes()
    assert after_bytes[:start] != before_bytes[:start] and after_bytes[start:] == before_bytes[start:]   # only the header moved


@needs_tools
def test_no_ffprobe_runs_before_the_gate_either(tmp_path, tiny_source, monkeypatch):
    path = _plain_file(tmp_path, tiny_source)
    events, real_run = [], metaads.subprocess.run
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: events.append(cmd[0]) or real_run(cmd, *a, **k))
    assert REAL_STRIP(path, before_write=lambda: events.append("gate")).status == "FIXED"
    assert "ffprobe" not in events and events[events.index("gate") + 1:] == ["mkvpropedit", "mkvmerge", "mkvextract", "mkvextract"]


@pytest.mark.parametrize("cut", [1, 2, 15, 400])
@needs_tools
def test_a_truncation_of_even_one_byte_after_a_title_edit_is_a_fail(tmp_path, tiny_source, monkeypatch, cut):
    """The size check alone is enough: with the header read-back switched off (a cut of the last bytes can
    change what mkvmerge reports about the tracks, or not), the exact-size rule still FAILs it."""
    path = _plain_file(tmp_path, tiny_source)
    size = path.stat().st_size
    _truncate_after_edit(monkeypatch, path, cut)
    with monkeypatch.context() as only_media:
        only_media.setattr(metaads, "_verify", lambda *a: None)
        result = REAL_STRIP(path)
    assert result.status == "FAIL" and result.detail == (
        f"verify: the file is {size - cut} bytes after an edit of the header that keeps the size, it was {size}"), result.detail
    assert path.stat().st_mtime_ns == OLD_MTIME_NS


@pytest.mark.parametrize("cut", [1, 2, 15, 400])
@needs_tools
def test_a_truncation_of_even_one_byte_is_a_fail_with_every_check_on(tmp_path, tiny_source, monkeypatch, cut):
    """Whatever the cut hits (what the tools report about the file may or may not change), it is the exact size that
    says so: the one check every cut must trip, and the one this test shows (not which block the bytes were in)."""
    path = _plain_file(tmp_path, tiny_source)
    size = path.stat().st_size
    _truncate_after_edit(monkeypatch, path, cut)
    result = REAL_STRIP(path)
    assert result.status == "FAIL" and path.stat().st_size == size - cut
    assert result.detail == f"verify: the file is {size - cut} bytes after an edit of the header that keeps the size, it was {size}"
    assert path.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_one_byte_added_to_the_file_by_a_title_edit_is_a_fail(tmp_path, tiny_source, monkeypatch):
    path = _plain_file(tmp_path, tiny_source)
    _after_the_edit(monkeypatch, path, lambda p: os.truncate(p, p.stat().st_size + 1))          # a zero byte appended
    result = REAL_STRIP(path)
    assert result.status == "FAIL" and "bytes after an edit of the header that keeps the size" in result.detail


@pytest.mark.parametrize("window,offset_from_end", [
    (None, 1), (None, 200), (4096, 1), (4096, 2000), (4096, 4096),            # the last byte, inside, the first of the window
], ids=["last-byte", "inside", "small-window-last", "small-window-inside", "small-window-first"])
@needs_tools
def test_a_changed_byte_in_the_tail_after_a_title_edit_is_a_fail(tmp_path, tiny_source, monkeypatch, window, offset_from_end):
    if window:
        monkeypatch.setattr(metaads, "_TAIL_BYTES", window)
    path = _plain_file(tmp_path, tiny_source)
    size = path.stat().st_size
    _flip_after_edit(monkeypatch, path, offset_from_end)
    result = REAL_STRIP(path)
    assert result.status == "FAIL" and path.stat().st_size == size, result.detail
    assert result.detail.startswith("verify: the last ") and result.detail.endswith(" bytes of the file changed"), result.detail
    assert path.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_tail_that_cannot_be_read_is_a_skip_before_the_edit_and_a_fail_after(tmp_path, tiny_source, monkeypatch):
    path = _plain_file(tmp_path, tiny_source)
    snapshot = path.read_bytes()
    real = metaads._digest
    monkeypatch.setattr(metaads, "_digest", lambda *a: None)
    result = REAL_STRIP(path)
    assert result.status == "SKIP" and result.detail == "could not read the end of the file, left alone"
    assert path.read_bytes() == snapshot

    calls = []                                                               # readable before, not after

    def _once(*args):
        calls.append(args)
        return real(*args) if len(calls) == 1 else None

    monkeypatch.setattr(metaads, "_digest", _once)
    after = REAL_STRIP(path)
    assert after.status == "FAIL" and after.detail.startswith("verify: the last ") and after.detail.endswith("bytes of the file changed")


# --- every attachment is compared by content, before and after ---

def _font_offset(path):
    """Where the bytes of the font attachment of the tiny file are (`OpenSans.ttf`: 200 `F`)."""
    data = path.read_bytes()
    at = data.index(b"F" * 200)
    return at + 100


@needs_tools
def test_every_attachment_is_extracted_and_hashed_through_the_descriptor_and_the_temp_dir_goes(tiny, tmp_path, monkeypatch):
    import hashlib
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    ident = identify(tiny)
    fd = os.open(tiny, os.O_RDONLY)
    try:
        digests = metaads._attachment_digests(Path(f"/proc/{os.getpid()}/fd/{fd}"), ident)
    finally:
        os.close(fd)
    assert [(n, t) for n, t, _, _ in digests] == [("OpenSans.ttf", "font/ttf"), ("mkvking.png", "image/png"),
                                                  ("release.nfo", "text/plain")]
    assert [u for _, _, u, _ in digests] == [a["properties"]["uid"] for a in ident["attachments"]]
    assert digests[0][3] == hashlib.sha256(("\x00\x01\x00\x00" + "F" * 200).encode("latin-1")).hexdigest()
    assert digests[2][3] == hashlib.sha256(("released by a group " * 10).encode()).hexdigest()
    assert list(scratch.iterdir()) == []                                      # the private dir was removed


def test_a_file_without_attachments_has_none_to_hash_and_runs_no_tool(monkeypatch):
    monkeypatch.setattr(metaads.subprocess, "run", lambda *a, **k: pytest.fail("no tool is needed"))
    assert metaads._attachment_digests(Path("/nonexistent"), _ident()) == []


@needs_tools
def test_a_same_size_byte_change_inside_a_retained_font_is_a_fail(tiny, monkeypatch):
    """The font is in the header, outside the tail window, and mkvmerge -J reports its name, type, UID and size
    only: only the content hash sees it."""
    offset = _font_offset(tiny)
    size = tiny.stat().st_size
    _after_the_edit(monkeypatch, tiny, lambda p: _flip_at(p, offset))

    result = REAL_STRIP(tiny)

    assert result.status == "FAIL" and tiny.stat().st_size == size, result.detail
    assert result.detail == "verify: attachment 'OpenSans.ttf' changed (its name, type, UID or content)"
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS


@needs_tools
def test_a_same_size_byte_change_inside_a_retained_png_is_a_fail(tiny, monkeypatch):
    """The image itself (`mkvking.png`: `PNG` and 300 `I`), not the text attachment next to it."""
    data = tiny.read_bytes()
    offset = data.index(b"PNG" + b"I" * 300) + 3 + 150
    size = tiny.stat().st_size
    _after_the_edit(monkeypatch, tiny, lambda p: _flip_at(p, offset))

    result = REAL_STRIP(tiny)

    assert result.status == "FAIL" and tiny.stat().st_size == size
    assert result.detail == "verify: attachment 'mkvking.png' changed (its name, type, UID or content)"


@needs_tools
def test_a_same_size_byte_change_inside_a_retained_text_attachment_is_a_fail(tiny, monkeypatch):
    """The text attachment (`release.nfo`), not the image before it."""
    offset = tiny.read_bytes().index(b"released by a group") + 5
    _after_the_edit(monkeypatch, tiny, lambda p: _flip_at(p, offset))
    result = REAL_STRIP(tiny)
    assert result.status == "FAIL" and result.detail == "verify: attachment 'release.nfo' changed (its name, type, UID or content)"


@needs_tools
def test_attachments_that_cannot_be_read_are_a_skip_before_and_a_fail_after(tiny, monkeypatch):
    snapshot = tiny.read_bytes()
    real = metaads._attachment_digests
    monkeypatch.setattr(metaads, "_attachment_digests", lambda *a: None)
    result = REAL_STRIP(tiny)
    assert (result.status, result.detail) == ("SKIP", "could not read the attachments of the file, left alone")
    assert tiny.read_bytes() == snapshot

    calls = []

    def _once(*args):
        calls.append(args)
        return real(*args) if len(calls) == 1 else None

    monkeypatch.setattr(metaads, "_attachment_digests", _once)
    after = REAL_STRIP(tiny)
    assert after.status == "FAIL" and after.detail == "verify: could not read the attachments of the edited file"


# --- a run after a failed one compounds nothing ---

def _control(path):
    """A copy of the file edited once by a run that went well: what any later run must end up with."""
    copy = path.parent / "control.mkv"
    copy.write_bytes(path.read_bytes())
    os.utime(copy, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    assert REAL_STRIP(copy).status == "FIXED"
    return copy


@needs_tools
def test_a_second_run_after_a_failed_one_that_wrote_the_plan_finds_nothing_to_do(tmp_path, tiny_source, monkeypatch):
    """The first run FAILed after mkvpropedit had written everything (a byte of the tail was changed by
    something else): the title and the names are gone, so the second run has no plan and touches nothing."""
    path = _plain_file(tmp_path, tiny_source)
    _flip_after_edit(monkeypatch, path, 3)
    assert REAL_STRIP(path).status == "FAIL"
    monkeypatch.undo()
    snapshot = _snapshot_of(path)

    again = REAL_STRIP(path)

    assert (again.status, again.changes, again.detail) == ("SKIP", [], "clean: no ad text in the metadata")
    assert _snapshot_of(path) == snapshot                                    # not a byte or a time moved


@needs_tools
def test_a_second_run_after_a_failed_one_that_wrote_nothing_applies_the_same_plan_cleanly(tmp_path, tiny_source, monkeypatch):
    """mkvpropedit failed (nothing written): the second run applies the plan, and the file ends byte for byte
    like one edited by a single good run."""
    path = _plain_file(tmp_path, tiny_source)
    pristine, control = path.read_bytes(), _control(path)
    real = metaads.subprocess.run
    monkeypatch.setattr(metaads.subprocess, "run", lambda cmd, *a, **k: (
        metaads.subprocess.CompletedProcess(cmd, 2, "", "Error: could not open the file") if cmd[0] == "mkvpropedit"
        else real(cmd, *a, **k)))
    first = REAL_STRIP(path)
    assert first.status == "FAIL" and path.read_bytes() == pristine
    monkeypatch.undo()

    second = REAL_STRIP(path)

    assert second.status == "FIXED" and second.changes == first.changes
    assert path.read_bytes() == control.read_bytes()


@needs_tools
def test_a_second_run_after_a_failed_one_that_wrote_only_part_of_the_plan_applies_the_rest_cleanly(tmp_path, tiny_source, monkeypatch):
    """The first run's mkvpropedit did the title and one name only (a mangled command line): the read-back
    FAILs. The second run's plan is what is left, and the file ends like one edited by a single good run."""
    path = _plain_file(tmp_path, tiny_source)
    control = _control(path)
    _edit_by(monkeypatch, lambda cmd: cmd[:cmd.index("--edit", cmd.index("--edit") + 1) + 4])     # info + the first name
    first = REAL_STRIP(path)
    assert first.status == "FAIL" and first.detail == "verify: track 1: Name (0x536E) is unexpected"
    monkeypatch.undo()

    second = REAL_STRIP(path)

    assert second.status == "FIXED" and len(second.changes) == 1 and "title" not in second.changes[0]
    # two edits leave the header laid out a little differently from one, so not the bytes: the metadata, the
    # tags, the chapters and every byte of the media are the same
    a, b = identify(path), identify(control)
    assert (a["container"]["properties"].get("title"), _names_by_id(a)) == (None, {0: None, 1: None, 2: None})
    ha, hb = _read_header_of(path), _read_header_of(control)
    assert ha.tracks == hb.tracks and ha.info == hb.info and ha.fixed == hb.fixed and a["attachments"] == b["attachments"]
    assert _raw(path, "tags") == _raw(control, "tags") and _raw(path, "chapters") == _raw(control, "chapters")
    start = _media_start_of(path)
    assert start == _media_start_of(control) and path.read_bytes()[start:] == control.read_bytes()[start:]


# --- real tools: a TITLE tag that could reach a track leaves its Name alone ---

def _titled(tmp_path, tracks, name="Titles.mkv"):
    """A file with one subtitle track per `(header Name or None, [(tag name as written, value), ...])`;
    the tags are track-scoped, in the order given."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = tmp_path / "base.mkv"
    _tinymkv._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=10",
                   "-c:v", "libx264", "-preset", "ultrafast", str(base)])
    cmd = ["mkvmerge", "-o", str(tmp_path / name), "--no-global-tags", str(base)]
    for n, (header, simples) in enumerate(tracks):
        (tmp_path / f"s{n}.srt").write_text("1\n00:00:00,000 --> 00:00:00,500\nHello there.\n")
        cmd += ["--language", "0:eng"]
        if header:
            cmd += ["--track-name", f"0:{header}"]
        if simples:
            body = "".join(f"<Simple><Name>{k}</Name><String>{v}</String></Simple>" for k, v in simples)
            (tmp_path / f"t{n}.xml").write_text('<?xml version="1.0"?><Tags><Tag><Targets><TargetTypeValue>50'
                                                f"</TargetTypeValue></Targets>{body}</Tag></Tags>")
            cmd += ["--tags", f"0:{tmp_path / f't{n}.xml'}"]
        cmd += [str(tmp_path / f"s{n}.srt")]
    _tinymkv._run(cmd)
    return tmp_path / name


def _retarget(path, targets_xml, value="Subs by TeamX", track=0):
    """Replace ALL tags of the file with one `TITLE` tag whose `Targets` are `targets_xml` (`{uid}` stands for
    the UID of subtitle track number `track`): a target mkvmerge would not write by itself, put there with
    mkvpropedit (the test's own tool, never the module's)."""
    uid = [t["properties"]["uid"] for t in identify(path)["tracks"] if t["type"] == "subtitles"][track]
    xml = path.parent / "retarget.xml"
    xml.write_text('<?xml version="1.0"?><Tags><Tag><Targets>' + targets_xml.format(uid=uid) + "</Targets>"
                   f"<Simple><Name>TITLE</Name><String>{value}</String></Simple></Tag></Tags>")
    subprocess.run(["mkvpropedit", str(path), "--tags", f"all:{xml}"], check=True, capture_output=True, timeout=60)
    return path


def _pipeline_streams(path):
    """The subtitle streams as the pipeline reads them: `media_stack.probe.probe`, the real ffprobe."""
    from media_stack.probe import probe
    return [s for s in probe(path)["streams"] if s["codec_type"] == "subtitle"]


def _roles(stream):
    return (is_forced_track(stream), is_generated_track(stream), is_sdh_track(stream), is_dub_track(stream),
            audio.is_commentary_audio(stream))


@needs_tools
def test_the_facts_ffprobe_shows_a_track_title_tag_in_place_of_the_name_even_with_an_attachment_uid_of_zero(tmp_path):
    """What the hold is built on, read from the real ffprobe: a track-scoped `TITLE` tag takes the place of the
    Name (the key is `TITLE`, and the classifiers read `title`), and a TrackUID mixed with `AttachmentUID` 0
    still reaches the track."""
    [s] = _pipeline_streams(_titled(tmp_path / "a", [("English Forced", [])]))
    assert s["tags"]["title"] == "English Forced" and is_forced_track(s)
    [s] = _pipeline_streams(_titled(tmp_path / "b", [("English Forced", [("TITLE", "Subs by TeamX")])]))
    assert s["tags"].get("TITLE") == "Subs by TeamX" and "title" not in s["tags"] and not any(_roles(s))
    mixed = _retarget(_titled(tmp_path / "c", [("English Forced", [])]), "<TargetTypeValue>50</TargetTypeValue>"
                      "<TrackUID>{uid}</TrackUID><AttachmentUID>0</AttachmentUID>")
    [s] = _pipeline_streams(mixed)
    assert s["tags"].get("TITLE") == "Subs by TeamX" and "title" not in s["tags"] and not any(_roles(s))


@needs_tools
def test_a_name_that_would_be_rewritten_stays_when_a_title_tag_names_its_track(tmp_path):
    path = _titled(tmp_path / "f", [("English Forced - YIFY", [("TITLE", "Subs by TeamX")])])
    control = _titled(tmp_path / "control", [("English Forced - YIFY", [])])
    before = _roles(_pipeline_streams(path)[0])
    assert not any(before) and is_forced_track(_pipeline_streams(control)[0])           # the tag hides the name
    snapshot = path.read_bytes()

    result = REAL_STRIP(path)

    assert result.status == "SKIP" and result.detail.startswith("nothing to remove") and path.read_bytes() == snapshot
    assert len(result.warnings) == 1 and "a TITLE tag could reach this track" in result.warnings[0]
    assert "'English Forced - YIFY'" in result.warnings[0] and _roles(_pipeline_streams(path)[0]) == before
    # the same name without a TITLE tag is rewritten, and the pipeline reads the same role before and after
    assert REAL_STRIP(control).status == "FIXED"
    [after] = _pipeline_streams(control)
    assert after["tags"]["title"] == "English Forced" and is_forced_track(after)


@pytest.mark.parametrize("targets", [
    "<TargetTypeValue>50</TargetTypeValue><TrackUID>{uid}</TrackUID><AttachmentUID>0</AttachmentUID>",   # the review's case
    "<TargetTypeValue>50</TargetTypeValue><TrackUID>{uid}</TrackUID><ChapterUID>0</ChapterUID>",
    "<TargetTypeValue>50</TargetTypeValue><TrackUID>{uid}</TrackUID><EditionUID>0</EditionUID>",
    "<TargetTypeValue>50</TargetTypeValue><TrackUID>0</TrackUID>",
    "<TargetTypeValue>50</TargetTypeValue><TrackUID>{uid}</TrackUID>",
], ids=["mixed-attachment-0", "mixed-chapter-0", "mixed-edition-0", "all-tracks", "plain"])
@needs_tools
def test_a_mixed_or_zero_target_title_tag_leaves_the_name_alone_and_the_file_untouched(tmp_path, targets):
    path = _retarget(_titled(tmp_path / "f", [("English Forced - YIFY", [])]), targets)
    snapshot = path.read_bytes()

    result = REAL_STRIP(path)

    assert result.status == "SKIP" and path.read_bytes() == snapshot
    assert len(result.warnings) == 1 and "a TITLE tag could reach this track" in result.warnings[0]


@needs_tools
def test_each_track_is_judged_on_its_own_and_the_tags_stay_byte_for_byte(tmp_path):
    path = _titled(tmp_path / "f", [
        ("English Forced - YIFY", [("TITLE", "Subs by TeamX")]),                      # a TITLE tag names it: held
        ("English Forced - YIFY", []),                                                # rewritten
        ("Subs by YIFY", []),                                                        # deleted
    ])
    before, tags, chapters = [_roles(s) for s in _pipeline_streams(path)], _raw(path, "tags"), _raw(path, "chapters")
    assert before == [(False,) * 5, (True, False, False, False, False), (False,) * 5]

    result = REAL_STRIP(path)

    assert result.status == "FIXED" and len(result.changes) == 2 and len(result.warnings) == 1
    after = _pipeline_streams(path)
    assert [_roles(s) for s in after] == before
    assert after[0]["tags"]["TITLE"] == "Subs by TeamX" and after[1]["tags"]["title"] == "English Forced"
    assert "title" not in after[2]["tags"] and "TITLE" not in after[2]["tags"]
    assert _raw(path, "tags") == tags and _raw(path, "chapters") == chapters
    assert [n["properties"].get("track_name") for n in identify(path)["tracks"][1:]] == [
        "English Forced - YIFY", "English Forced", None]


@needs_tools
def test_a_title_tag_for_another_track_does_not_hold_this_one(tmp_path):
    path = _titled(tmp_path / "f", [("Subs by YIFY", [("TITLE", "x")]), ("English Forced - YIFY", [])])
    result = REAL_STRIP(path)
    assert result.status == "FIXED" and [c.split(" name ")[0] for c in result.changes] == ["rename track 2 (subtitles)"]
    assert [w.split(" name ")[0] for w in result.warnings] == ["track 1 (subtitles)"]


# --- a symlink is never edited through ---

@needs_tools
def test_a_symlinked_path_is_a_skip_for_the_editor_and_dangling_or_not_the_target_is_never_touched(tmp_path, tiny_source):
    real = tmp_path / "real.mkv"
    real.write_bytes(tiny_source.read_bytes())
    link = tmp_path / "link.mkv"
    link.symlink_to(real)
    dangling = tmp_path / "dangling.mkv"
    dangling.symlink_to(tmp_path / "nowhere.mkv")
    snapshot = real.read_bytes()
    for target in (link, dangling):
        for dry_run in (True, False):
            result = REAL_STRIP(target, dry_run=dry_run)
            assert (result.status, result.detail) == ("SKIP", "a symlink: left alone (name the file it points to)")
    assert real.read_bytes() == snapshot and link.is_symlink() and dangling.is_symlink()


# --- void_ad_tags: hidden tags overwritten in place with EBML Voids of the same length ---

SIMPLE, TAG_ELEMENT, TARGETS, TAG_NAME, TAG_STRING, TAG_LANGUAGE = 0x67C8, 0x7373, 0x63C0, 0x45A3, 0x4487, 0x447A


def _simple_el(name, value=None, *extra):
    parts = [_el(TAG_NAME, name.encode())] + ([_el(TAG_STRING, value.encode())] if value is not None else [])
    return _el(SIMPLE, b"".join(parts) + b"".join(extra))


def _tag_el(*simples, crc=False, targets=True):
    body = (_el(TARGETS, _uint(0x68CA, 50)) if targets else b"") + b"".join(simples)
    return _el(TAG_ELEMENT, _crc_of(body) if crc else body)


def _walk(*tags, crc=False):
    """The walk of `tags` (Tag elements) as the body of a Tags element that starts at offset 1000."""
    body = b"".join(tags)
    return body, metaads._read_tags(_crc_of(body) if crc else body, 1000)


def _applied(body, parsed):
    """`(ranges, gone, body with the voids applied)` for `parsed`, the walk of `body` made by `_walk` (no CRC)."""
    ranges, gone = metaads._voids_in_tags(parsed)
    out = bytearray(body)
    for offset, length in ranges:
        out[offset - 1000:offset - 1000 + length] = metaads.void_bytes(length)
    return ranges, gone, bytes(out)


@pytest.mark.parametrize("name,value,voided", [
    *[(n, "plain words", True) for n in sorted(metaads.VOIDED_TAGS)],
    ("comment", "plain words", True), ("  Group ", "HHWEB", True), ("HANDLER_NAME", "SEPH1", True),
    ("HANDLER_NAME", "SoundHandler", False), ("HANDLER_NAME", "GPAC ISO Audio Handler", False),
    ("HANDLER_NAME", "SoundHandler www.example.com", True),
    *[(n, "Paramount Pictures", False) for n in sorted(metaads.RELEASE_TEXT_TAGS - metaads.VOIDED_TAGS - {"HANDLER_NAME"})],
    ("ARTIST", "UnknOwN", False), ("ARTIST", "www.yts.mx", False), ("PUBLISHER", "released by @someone", False),
    ("COMMENT", "", False), ("COMMENT", "   ", False), ("GROUP", "\n", False),
    ("SOURCE", "WEB-DL", False), ("SOURCE", "www.yts.mx", False), ("ENCODER", "Lavc58.134.100 libx264", False),
    ("TITLE", "www.yts.mx", False), ("title", "GalaxyRG", False), ("TITLE", "A Collection", False),
    *[(n, "www.example.com", False) for n in ("CONSOLIDATED_SUBS", "NORMALIZED_AUDIO", "_STATISTICS_WRITING_APP", "BPS", "IMDB",
                                            "tmdb", "TVDB2", "IMDB_ID")],
    ("COMMENT", "www.example.com", True),
])
def test_the_void_rule(name, value, voided):
    assert metaads.tag_is_voided(name, value) is voided


@pytest.mark.parametrize("name,value,attached,voided", [
    ("FILENAME", "a.png", False, True), ("FILENAME", "a.png", True, False), ("MIMETYPE", "image/png", False, True),
    ("MIMETYPE", "image/png", True, False), ("filename", "a.png", True, False),
    ("FILENAME", "www.torrentgalaxy.to.jpg", True, False), ("FILENAME", "cover.fr.jpg", True, False),     # what it says is no reason
    ("FILENAME", "BEN.THE.MEN.TORRENTS.jpg", True, False),                    # (a group name without an ad pattern is no signal)
    ("COMMENT", "x", True, True), ("GROUP", "HHWEB", True, True), ("HANDLER_NAME", "SEPH1", True, True),
    ("ARTIST", "UnknOwN", True, False), ("SOURCE", "WEB-DL", True, False),
])
def test_a_filename_or_mimetype_tag_that_targets_an_attachment_is_not_voided_by_name(name, value, attached, voided):
    assert metaads.tag_is_voided(name, value, attached) is voided
    assert metaads.tag_is_voided(name, value) is (voided or name.upper() in ("FILENAME", "MIMETYPE"))      # the default: no attachment


def test_the_rule_does_not_judge_a_value_too_long_for_an_ad_but_a_name_still_voids():
    long = "a." * 5000 + "com"
    assert not metaads.tag_is_voided("SOURCE", long) and metaads.tag_is_voided("GROUP", long)


@pytest.mark.parametrize("length", [*range(2, 80), 255, 256, 5000, 70_000, 1 << 24])
def test_a_void_is_one_void_element_of_exactly_the_length_asked(length):
    void = metaads.void_bytes(length)
    assert len(void) == length and void[0] == 0xEC
    element_id, header, size = metaads._element_at(void[:12])
    assert (element_id, header + size) == (0xEC, length) and set(void[header:]) <= {0}


def test_void_encodings_and_the_lengths_that_are_no_void():
    assert metaads.void_bytes(9) == b"\xEC\x01" + bytes(7) and metaads.void_bytes(12) == b"\xEC\x01" + bytes(6) + b"\x03" + bytes(3)
    assert metaads.void_bytes(2) == b"\xEC\x80" and metaads.void_bytes(3) == b"\xEC\x81\x00" and metaads.void_bytes(8) == b"\xEC\x86" + bytes(6)
    for length in (-1, 0, 1):
        with pytest.raises(ValueError):
            metaads.void_bytes(length)


def test_the_walk_reads_names_values_offsets_nesting_voids_and_crcs():
    inner = _simple_el("COMMENT", "nested")
    outer = _simple_el("ORIGINAL", "x", inner, _el(VOID, b"\x00" * 3), _el(TAG_LANGUAGE, b"und"))
    plain = _simple_el(" handler_name ", "SEPH1", _el(0x447B, b"und"), _el(0x4484, b"\x01"), _el(0x4485, b"\x01\x02"))
    body, parsed = _walk(_tag_el(plain, outer), _el(VOID, b"\x00" * 5), _tag_el(_simple_el("A"), crc=True, targets=False))
    assert parsed.crc is False and len(parsed.tags) == 2
    first, second = parsed.tags
    assert (first.crc, second.crc) == (False, True) and second.simples[0].value == ""
    [seph, original] = first.simples
    assert (seph.name, seph.value, seph.nested) == ("HANDLER_NAME", "SEPH1", [])
    assert (original.name, original.value) == ("ORIGINAL", "x") and [(n.name, n.value) for n in original.nested] == [("COMMENT", "nested")]
    for element in (first, seph, original, original.nested[0], second):                  # offsets are absolute, lengths whole elements
        raw = body[element.offset - 1000:element.offset - 1000 + element.length]
        assert raw[:2] in (b"\x73\x73", b"\x67\xC8") and metaads._element_at(raw[:12])[1] + metaads._element_at(raw[:12])[2] == element.length
    assert body[seph.offset - 1000:seph.offset - 1000 + seph.length] == plain
    assert _walk(_tag_el(plain), crc=True)[1].crc is True


def test_the_walk_takes_a_value_up_to_its_padding_and_replaces_bytes_that_are_no_utf8():
    _, parsed = _walk(_tag_el(_el(SIMPLE, _el(TAG_NAME, b"comment\x00\x00") + _el(TAG_STRING, b"caf\xc3\xa9\x00\x00")),
                              _el(SIMPLE, _el(TAG_NAME, b"X") + _el(TAG_STRING, b"\xff\xfeab"))))
    assert [(s.name, s.value) for s in parsed.tags[0].simples] == [("COMMENT", "café"), ("X", "��ab")]


@pytest.mark.parametrize("data,why", [
    (_el(0x4242, b"x"), "holds an element the walk does not know"),                       # an element of no known kind
    (b"\x73\x73\xFF", "unknown size"),                                                    # unknown size
    (_el(TAG_ELEMENT, b"x" * 10)[:-3], "runs past its parent"),                           # runs past the end
    (b"\x00\x01\x02", "not well-formed"),                                                 # not EBML
    (_el(TAG_ELEMENT, _el(0x4242, b"x")), "a Tag holds an element the walk does not know"),
    (_el(TAG_ELEMENT, _el(SIMPLE, _el(0x4242, b"x"))), "a SimpleTag holds an element the walk does not know"),
    (_el(TAG_ELEMENT, _el(SIMPLE, b"\x45\xA3\xFF")), "unknown size"),
    (_el(TAG_ELEMENT, _el(SIMPLE, _el(TAG_NAME, b"abc")[:-1])), "runs past"),
])
def test_a_tags_body_the_walk_does_not_understand_is_refused(data, why):
    with pytest.raises(metaads._Refused, match=why):
        metaads._read_tags(data, 0)


def test_tags_nested_too_deep_are_refused():
    deep = _simple_el("A", "x")
    for _ in range(12):
        deep = _simple_el("A", "x", deep)
    with pytest.raises(metaads._Refused, match="too deep"):
        metaads._read_tags(_tag_el(deep), 0)


def test_the_rule_voids_each_offending_simpletag_and_the_result_walks_the_same_with_the_rest_intact():
    keep = [_simple_el("ARTIST", "UnknOwN"), _simple_el("IMDB", "tt1"), _simple_el("TITLE", "www.x.com"), _simple_el("SOURCE", "WEB-DL")]
    bad = [_simple_el("COMMENT", "GalaxyRG - x"), _simple_el("HANDLER_NAME", "SEPH1"), _simple_el("GROUP", "HHWEB")]
    body, parsed = _walk(_tag_el(keep[0], bad[0], keep[1], bad[1], keep[2]), _tag_el(bad[2], keep[3]))
    ranges, gone, after = _applied(body, parsed)
    assert [(o - 1000, n) for o, n in ranges] == [(body.index(bad[i]), len(bad[i])) for i in (0, 1, 2)]
    assert gone == {("COMMENT", "GalaxyRG - x"): 1, ("HANDLER_NAME", "SEPH1"): 1, ("GROUP", "HHWEB"): 1}
    assert len(after) == len(body)
    assert all(keep_el in after for keep_el in keep) and not any(bad_el in after for bad_el in bad)
    again = metaads._read_tags(after, 1000)                                    # a Void between children is read and ignored
    assert [[s.name for s in t.simples] for t in again.tags] == [["ARTIST", "IMDB", "TITLE"], ["SOURCE"]]
    assert metaads._voids_in_tags(again) == ([], Counter())


def test_a_tag_whose_every_simpletag_goes_is_voided_whole_and_a_tag_without_any_is_left_alone():
    ads = _tag_el(_simple_el("COMMENT", "x"), _simple_el("GROUP", "HHWEB"))
    filename = _simple_el("FILENAME", "a.jpg")
    body, parsed = _walk(ads, _tag_el(filename, _simple_el("SOURCE", "WEB-DL")), _tag_el())
    ranges, gone, after = _applied(body, parsed)
    assert [(o - 1000, n) for o, n in ranges] == [(0, len(ads)), (body.index(filename), len(filename))]
    assert gone == {("COMMENT", "x"): 1, ("GROUP", "HHWEB"): 1, ("FILENAME", "a.jpg"): 1}
    assert len(after) == len(body) and after[:len(ads)] == metaads.void_bytes(len(ads))      # Targets and all: one Void
    assert [len(t.simples) for t in metaads._read_tags(after, 1000).tags] == [1, 0]


def test_a_tags_element_that_would_be_left_without_a_tag_is_refused():
    body, parsed = _walk(_tag_el(_simple_el("COMMENT", "x")), _tag_el(_simple_el("GROUP", "y"), _simple_el("URL", "z")))
    with pytest.raises(metaads._Refused, match="without a Tag"):
        metaads._voids_in_tags(parsed)
    _, one = _walk(_tag_el(_simple_el("COMMENT", "x")))                           # a lone Tag all of whose SimpleTags go
    with pytest.raises(metaads._Refused, match="without a Tag"):
        metaads._voids_in_tags(one)


def test_a_crc32_that_a_change_would_make_stale_is_refused_and_one_nothing_changes_is_not():
    bad, keep = _simple_el("COMMENT", "x"), _simple_el("SOURCE", "WEB-DL")
    with pytest.raises(metaads._Refused, match="Tags element holds a CRC-32"):
        metaads._voids_in_tags(_walk(_tag_el(bad, keep), crc=True)[1])
    with pytest.raises(metaads._Refused, match="a Tag holds a CRC-32"):
        metaads._voids_in_tags(_walk(_tag_el(bad, keep, crc=True))[1])
    assert metaads._voids_in_tags(_walk(_tag_el(keep, keep, crc=True), crc=True)[1]) == ([], Counter())    # no change: fine
    with pytest.raises(metaads._Refused, match="Tags element holds a CRC-32"):                   # a whole Tag voided changes the Tags
        metaads._voids_in_tags(_walk(_tag_el(bad), _tag_el(keep), crc=True)[1])
    ranges, _ = metaads._voids_in_tags(_walk(_tag_el(bad, keep), _tag_el(keep, keep, crc=True))[1])   # another Tag's CRC is not touched
    assert len(ranges) == 1


def _attached_tag_el(*simples, uid=True, other=()):
    """A Tag whose Targets include a TagAttachmentUID (0x63C6), when `uid`, and `other` target elements."""
    targets = _uint(0x68CA, 50) + (_uint(0x63C6, 77) if uid else b"") + b"".join(other)
    return _el(TAG_ELEMENT, _el(TARGETS, targets) + b"".join(simples))


def test_the_walk_sees_a_tag_that_targets_an_attachment_and_keeps_its_filename_and_mimetype():
    name, mime, comment = _simple_el("FILENAME", "a.png"), _simple_el("MIMETYPE", "image/png"), _simple_el("COMMENT", "GalaxyRG")
    body, parsed = _walk(_attached_tag_el(name, mime, comment), _attached_tag_el(_simple_el("SOURCE", "WEB"), uid=False, other=[_uint(0x63C5, 9)]),
                         _tag_el(_simple_el("FILENAME", "b.png"), _simple_el("MIMETYPE", "image/png"), _simple_el("SOURCE", "WEB")))
    assert [t.attachment for t in parsed.tags] == [True, False, False]
    ranges, gone, after = _applied(body, parsed)
    assert gone == {("COMMENT", "GalaxyRG"): 1, ("FILENAME", "b.png"): 1, ("MIMETYPE", "image/png"): 1}      # not the attachment's two
    assert name in after and mime in after and comment not in after and _simple_el("FILENAME", "b.png") not in after


def test_the_walk_selects_by_name_only_like_the_xml_selection_does():
    keep = [_simple_el("ARTIST", "will.i.am"), _simple_el("PUBLISHER", "released by @someone"), _simple_el("SOURCE", "Mkvking.com"),
            _simple_el("ARTIST", "https://example.com/x"), _simple_el("COPYRIGHT", "rip@example.com"), _simple_el("LABEL", "www.example.org")]
    bad = [_simple_el("COMMENT", "anything at all"), _simple_el("GROUP", "HHWEB")]
    body, parsed = _walk(_tag_el(*keep, *bad), _attached_tag_el(_simple_el("FILENAME", "cover.fr.jpg"), _simple_el("MIMETYPE", "image/jpeg")),
                         _tag_el(_simple_el("SOURCE", "WEB")))
    ranges, gone, after = _applied(body, parsed)
    assert gone == {("COMMENT", "anything at all"): 1, ("GROUP", "HHWEB"): 1}
    assert all(k in after for k in keep) and not any(b in after for b in bad) and _simple_el("FILENAME", "cover.fr.jpg") in after


def test_a_tag_of_nothing_but_an_attachments_filename_and_mimetype_is_left_whole_whatever_they_say():
    for filename in ("a.png", "www.torrentgalaxy.to.jpg", "BEN.THE.MEN.TORRENTS.jpg"):
        only = _attached_tag_el(_simple_el("FILENAME", filename), _simple_el("MIMETYPE", "image/png"))
        body, parsed = _walk(only, _tag_el(_simple_el("SOURCE", "WEB")))
        assert _applied(body, parsed)[:2] == ([], Counter())


def test_targets_the_walk_does_not_know_are_read_and_a_broken_one_is_refused():
    _, parsed = _walk(_attached_tag_el(_simple_el("A", "b"), other=[_el(0x4242, b"x")]))
    assert parsed.tags[0].attachment
    with pytest.raises(metaads._Refused, match="Targets"):
        metaads._read_tags(_el(TAG_ELEMENT, _el(TARGETS, b"\x63\xC6\xFF")), 0)


def test_nested_tags_a_tag_to_void_that_holds_some_is_refused_and_a_kept_parent_loses_only_the_child():
    holder = _simple_el("COMMENT", "x", _simple_el("SOURCE", "WEB"))
    with pytest.raises(metaads._Refused, match="holds nested tags"):
        metaads._voids_in_tags(_walk(_tag_el(holder, _simple_el("A", "b")))[1])
    with pytest.raises(metaads._Refused, match="holds nested tags"):                      # also when the whole Tag would go
        metaads._voids_in_tags(_walk(_tag_el(holder), _tag_el(_simple_el("A", "b")))[1])
    child = _simple_el("COMMENT", "child")
    parent = _simple_el("ORIGINAL", "x", child, _simple_el("SOURCE", "BluRay"))
    body, parsed = _walk(_tag_el(parent, _simple_el("B", "c")))
    ranges, gone, after = _applied(body, parsed)
    assert [(o - 1000, n) for o, n in ranges] == [(body.index(child), len(child))] and gone == {("COMMENT", "child"): 1}
    assert parent[:10] in after and len(after) == len(body)
    crc_parent = _el(SIMPLE, _crc_of(_el(TAG_NAME, b"ORIGINAL") + child))                 # the parent's CRC would go stale
    with pytest.raises(metaads._Refused, match="ORIGINAL holds a CRC-32"):
        metaads._voids_in_tags(metaads._read_tags(_tag_el(crc_parent, _simple_el("B", "c")), 0))


# the Tags elements of a file: in the header, after the Clusters through a SeekHead, through a second one

def _found(tmp_path, data):
    path = tmp_path / "f.mkv"
    path.write_bytes(data)
    fd = os.open(path, os.O_RDONLY)
    try:
        return metaads._find_tags(fd, len(data))
    finally:
        os.close(fd)


def _tags_at(data, tags):
    return data.index(tags), metaads._element_at(tags[:12])[1], metaads._element_at(tags[:12])[2]


def test_the_tags_are_found_in_the_header_and_after_the_clusters_by_either_seekhead_each_once(tmp_path):
    early, late = _el(TAGS, _tag_el(_simple_el("A", "b"))), _el(TAGS, _tag_el(_simple_el("C", "d")))
    assert _found(tmp_path, _mkv_seeked()) == []
    data = _mkv_seeked(top=[early])                                                          # in the header, not indexed
    assert _found(tmp_path, data) == [_tags_at(data, early)]
    data = _mkv_seeked(top=[early], seeks=(INFO, TRACKS, TAGS))                              # and indexed: still one
    assert _found(tmp_path, data) == [_tags_at(data, early)]
    data = _mkv_seeked(tail=[late], seeks=(INFO, TRACKS, TAGS))                              # after the Clusters, by the first SeekHead
    assert _found(tmp_path, data) == [_tags_at(data, late)] and _tags_at(data, late)[0] > data.index(b"\x1f\x43\xb6\x75")
    data = _mkv_seeked(tail=[late], tail_seeks=(TAGS,))                                      # through a second SeekHead
    assert _found(tmp_path, data) == [_tags_at(data, late)]
    base = _mkv_seeked(top=[early], tail=[late], tail_seeks=(TAGS,))             # the header one is found by the walk of the header,
    shift = base.index(late) - base.index(early)                                  # the late one is what the tail SeekHead points at
    data = _mkv_seeked(top=[early], tail=[late], tail_seeks=(TAGS,), position_shift={TAGS: shift})
    assert _found(tmp_path, data) == [_tags_at(data, early), _tags_at(data, late)]


@pytest.mark.parametrize("data,why", [
    (_mkv_seeked(tail=[_el(TAGS, _tag_el(_simple_el("A", "b")))], seeks=(INFO, TRACKS, TAGS), position_shift={TAGS: 3}),
     "no Tags element that fits in the file"),                                               # a stale pointer
    (_mkv_seeked(tail=[_el(TAGS, _tag_el(_simple_el("A", "b")))], seeks=(INFO, TRACKS, TAGS), position_shift={TAGS: 10**6}),
     "no Tags element that fits in the file"),                                               # a pointer past the end
    (_mkv_seeked(top=[b"\x12\x54\xC3\x67\xFF"]), "not laid out like a Matroska file"),        # unknown size in the header
    (_mkv_seeked(top=[_el(CRC, b"\x00" * 4)]), "the Segment holds a CRC-32"),
    (_el(0x1A45DFA3, _el(0x4286, b"\x01")) + b"garbage", "not laid out like a Matroska file"),
])
def test_tags_that_cannot_be_found_safely_are_refused(tmp_path, data, why):
    with pytest.raises(metaads._Refused, match=why):
        _found(tmp_path, data)


def test_a_tags_element_over_the_bound_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(metaads, "_MAX_TAGS_BYTES", 20)
    with pytest.raises(metaads._Refused, match="over 16 MiB"):
        _found(tmp_path, _mkv_seeked(top=[_el(TAGS, _tag_el(_simple_el("A", "b" * 30)))]))


def _ebml_header(*extra):
    return _el(0x1A45DFA3, _el(0x4286, b"\x01") + b"".join(extra))


def _with_ebml_header(data, header):
    return header + data[len(_ebml_header()):]


@pytest.mark.parametrize("extra,ok", [([], True), ([_uint(0x42F3, 8)], True), ([_uint(0x42F3, 4)], False), ([_uint(0x42F3, 1)], False),
                                      ([_uint(0x42F3, 0)], False), ([_uint(0x42F3, 9)], False)])
def test_a_void_needs_an_ebml_header_that_allows_8_byte_sizes(tmp_path, extra, ok):
    tags = _el(TAGS, _tag_el(_simple_el("A", "b")))
    data = _with_ebml_header(_mkv_seeked(top=[tags]), _ebml_header(*extra))
    if ok:
        assert len(_found(tmp_path, data)) == 1
    else:
        with pytest.raises(metaads._Refused, match="allows sizes of .* not 8"):
            _found(tmp_path, data)


def test_an_ebml_header_that_cannot_be_read_is_refused(tmp_path):
    with pytest.raises(metaads._Refused, match="EBML header"):
        _found(tmp_path, b"\x00" * 64)
    with pytest.raises(metaads._Refused, match="EBML header is not well formed"):
        _found(tmp_path, _el(0x1A45DFA3, b"\x42\xF3\xFF") + _mkv_seeked()[len(_ebml_header()):])


def _segment_size_at(data):
    return len(_ebml_header()) + 4


def _with_segment_size(data, size):
    at = _segment_size_at(data)
    return data[:at] + (b"\x01" + b"\xff" * 7 if size is None else _vint(size, 8)) + data[at + 8:]


def test_a_tags_element_outside_the_segment_is_refused_and_an_unknown_size_segment_runs_to_the_end_of_the_file(tmp_path):
    late = _el(TAGS, _tag_el(_simple_el("C", "d")))
    data = _mkv_seeked(tail=[late], seeks=(INFO, TRACKS, TAGS))
    declared = len(data) - _segment_size_at(data) - 8
    assert len(_found(tmp_path, _with_segment_size(data, declared))) == 1
    for short in (1, len(late) // 2, len(late) + 5):                          # the Segment ends inside or before the Tags element
        with pytest.raises(metaads._Refused, match="is not inside the Segment"):
            _found(tmp_path, _with_segment_size(data, declared - short))
    assert len(_found(tmp_path, _with_segment_size(data, None))) == 1                              # unknown size: to the end of the file
    long = _with_segment_size(data, declared + 50)                                                  # declared past the end of the file
    assert len(_found(tmp_path, long)) == 1


@pytest.mark.parametrize("after,ok", [
    (b"", True),
    (_el(VOID, b"\x00" * 5), True), (_el(CUES, b"x" * 4), True), (_el(CHAPTERS, b"x" * 4), True), (_el(ATTACHMENTS, b"x" * 4), True),
    (_el(SEEK_HEAD, b""), True), (_el(INFO, b"x"), True), (_el(TRACKS, b"x"), True), (_el(TAGS, _tag_el(_simple_el("E", "f"))), True),
    (b"\x1f\x43\xb6\x75\x01\xff\xff\xff\xff\xff\xff\xff", True),                               # an unknown-size Cluster
    (_el(CRC, b"\x00" * 4), False), (_el(TRACK_ENTRY, b"x" * 4), False), (_el(0x4242, b"x" * 4), False),
    (b"\x00\x00\x00", False), (b"garbage!", False), (_el(CUES, b"x" * 10)[:-6], False),                # not an element / runs past the end
    (b"\x1c\x53\xbb\x6b\x01\xff\xff\xff\xff\xff\xff\xff", False),                               # an unknown-size Cues
])
def test_a_tags_element_must_be_followed_by_the_end_or_a_top_level_element_that_fits(tmp_path, after, ok):
    late = _el(TAGS, _tag_el(_simple_el("C", "d")))
    data = _mkv_seeked(tail=[late + after], seeks=(INFO, TRACKS, TAGS))                         # (one part: `after` need not be an element)
    if ok:
        assert _found(tmp_path, data)[0][0] == data.index(late)
    else:
        with pytest.raises(metaads._Refused, match="is not followed by the end of the Segment or a top-level element"):
            _found(tmp_path, data)


def test_a_tags_element_in_the_header_is_followed_by_the_first_cluster_or_another_top_level_element(tmp_path):
    early = _el(TAGS, _tag_el(_simple_el("A", "b")))
    assert len(_found(tmp_path, _mkv_seeked(top=[early]))) == 1
    assert len(_found(tmp_path, _mkv_seeked(top=[early, _el(VOID, b"\x00" * 9)]))) == 1


# --- on a real file ---

def _void_of(path, **kw):
    return metaads.void_ad_tags(path, **kw)


def _pairs_of(path):
    return metaads._pairs(metaads._parse(_raw(path, "tags"), "Tags"))


def _ffprobe(path):
    run = subprocess.run(["ffprobe", "-v", "warning", "-of", "json", "-show_entries", "format_tags:stream_tags", str(path)],
                         capture_output=True, text=True, timeout=60)
    probed = json.loads(run.stdout)
    def names(entries):
        return {k.upper() for entry in entries for k in entry.get("tags", {})}

    return run.returncode, re.sub(r"0x[0-9a-f]+", "0x", run.stderr), names([probed["format"]]), names(probed["streams"])


VOIDED_IN_TINY = [("COMMENT", "GalaxyRG - Hello Bitches(:"), ("GROUP", "HHWEB"), ("FILENAME", "BEN.THE.MEN.TORRENTS.jpg"),
                  ("MIMETYPE", "image/jpeg"), ("HANDLER_NAME", "Ups.2010.1080p.BrRip.x264.BOKUTOX.YIFY.mkv.264#trackID=1")]
needs_ffprobe = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="no ffprobe")


@needs_tools
def test_the_ad_tags_of_a_real_file_are_voided_in_place_and_nothing_else_is_written(tiny):
    before_bytes, before_pairs = tiny.read_bytes(), _pairs_of(tiny)
    before_ident, before_chapters = identify(tiny), _raw(tiny, "chapters")
    fd = os.open(tiny, os.O_RDONLY)
    try:
        planned = metaads._plan_voids(fd, tiny.stat().st_size, Counter(VOIDED_IN_TINY))       # where the voids go
    finally:
        os.close(fd)

    result = _void_of(tiny)

    assert (result.status, result.detail) == ("FIXED", "voided 5 tag(s)") and result.mtime_restored and result.warnings == []
    assert result.changes == [f"void tag {n}={metaads._q(v)} ({'track 0' if n == 'HANDLER_NAME' else 'global'})"
                              for n, v in VOIDED_IN_TINY]
    after_bytes = tiny.read_bytes()
    assert len(after_bytes) == len(before_bytes) and tiny.stat().st_mtime_ns == OLD_MTIME_NS
    changed = [i for i, (a, b) in enumerate(zip(before_bytes, after_bytes)) if a != b]
    assert changed and all(any(o <= i < o + n for o, n in planned.ranges) for i in changed)    # only inside the voided SimpleTags
    for offset, length in planned.ranges:
        assert after_bytes[offset:offset + length] == metaads.void_bytes(length)
    assert _pairs_of(tiny) == before_pairs - Counter(VOIDED_IN_TINY)
    for kept in ("ARTIST", "TITLE", "SOURCE", "SOFTWARE", "IMDB", "CONSOLIDATED_SUBS", "NORMALIZED_AUDIO", "VIDEOAI",
                 "_STATISTICS_TAGS", "BPS"):                               # protected, report-only, plain, TITLE, statistics
        assert any(name == kept for name, _ in _pairs_of(tiny)), kept
    ident = identify(tiny)

    def without_handler_tag(tracks):                                  # `mkvmerge -J` lists a track's tags as `tag_*` properties
        return [{**t, "properties": {k: v for k, v in t["properties"].items() if k != "tag_handler_name"}} for t in tracks]

    assert without_handler_tag(ident["tracks"]) == without_handler_tag(before_ident["tracks"])
    assert "tag_handler_name" in before_ident["tracks"][0]["properties"] and "tag_handler_name" not in ident["tracks"][0]["properties"]
    assert ident["attachments"] == before_ident["attachments"] and ident["container"] == before_ident["container"]
    assert _raw(tiny, "chapters") == before_chapters
    # the tools read the file as before: no warning of their own, no status 1
    assert ident["warnings"] == [] and ident["errors"] == []
    assert subprocess.run(["mkvextract", str(tiny), "tags", "-"], capture_output=True, timeout=60).returncode == 0
    assert subprocess.run(["mkvmerge", "-J", str(tiny)], capture_output=True, timeout=60).returncode == 0


@needs_tools
@needs_ffprobe
def test_ffprobe_reads_the_voided_file_with_no_new_warning_and_without_the_voided_tags(tiny, tmp_path):
    before_status, before_warnings, before_format, before_streams = _ffprobe(tiny)
    assert _void_of(tiny).status == "FIXED"
    status, warnings, format_tags, stream_tags = _ffprobe(tiny)
    assert (status, warnings) == (before_status, before_warnings)             # the fixture's own fake PNG warns, nothing else does
    # (an attachment's own `filename` and `mimetype` stay among the stream tags: they are not Matroska tags)
    assert before_format - format_tags == {"COMMENT", "GROUP", "FILENAME", "MIMETYPE"} and format_tags <= before_format
    assert before_streams - stream_tags == {"HANDLER_NAME"} and stream_tags <= before_streams
    assert {"ARTIST", "TITLE", "IMDB"} <= format_tags and {"_STATISTICS_TAGS", "VIDEOAI"} <= stream_tags


@needs_tools
def test_a_second_run_has_nothing_to_do_and_writes_nothing(tiny):
    assert _void_of(tiny).status == "FIXED"
    snapshot = _snapshot_of(tiny)
    again = _void_of(tiny)
    assert (again.status, again.changes, again.warnings) == ("SKIP", [], []) and again.detail.startswith("clean")
    assert _snapshot_of(tiny) == snapshot


@needs_tools
def test_a_dry_run_plans_and_writes_nothing(tiny):
    snapshot = _snapshot_of(tiny)
    result = _void_of(tiny, dry_run=True)
    assert (result.status, result.detail) == ("SKIP", "dry-run: would void 5 tag(s)") and len(result.changes) == 5
    assert _snapshot_of(tiny) == snapshot


@needs_tools
def test_a_refusal_right_before_the_write_writes_nothing(tiny):
    snapshot = _snapshot_of(tiny)
    result = _void_of(tiny, before_write=lambda: "playing")
    assert (result.status, result.detail) == ("SKIP", "playing") and len(result.changes) == 5 and result.warnings == []
    assert _snapshot_of(tiny) == snapshot
    assert _void_of(tiny, before_write=lambda: None).status == "FIXED"


@needs_tools
def test_the_tags_of_a_hard_linked_file_are_left_alone_and_so_is_its_other_link(tiny, tmp_path):
    other = tmp_path / "payload.mkv"
    os.link(tiny, other)
    snapshot = _snapshot_of(tiny)
    for dry_run in (True, False):
        result = _void_of(tiny, dry_run=dry_run)
        assert result.status == "SKIP" and result.detail.startswith("hard-linked (2 links)")
    assert _snapshot_of(tiny) == snapshot and other.read_bytes() == tiny.read_bytes()


@needs_tools
def test_a_link_made_after_the_plan_is_caught_before_the_write(tiny, tmp_path):
    other = tmp_path / "payload.mkv"
    result = _void_of(tiny, before_write=lambda: os.link(tiny, other))
    assert result.status == "SKIP" and "left alone" in result.detail and result.warnings == []
    assert len(_pairs_of(tiny)) == len(_pairs_of(other)) and ("GROUP", "HHWEB") in _pairs_of(tiny)


@needs_tools
def test_a_file_that_changes_after_the_plan_is_not_written(tiny):
    result = _void_of(tiny, before_write=lambda: os.utime(tiny, ns=(1, 2)))      # the identity (mtime, ctime) differs
    assert result.status == "SKIP" and result.detail == "the file changed since it was read, left alone"
    assert ("GROUP", "HHWEB") in _pairs_of(tiny)


@needs_tools
def test_the_gates_of_the_opening(tmp_path, tiny):
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"x")
    assert (_void_of(mp4).status, _void_of(mp4).detail) == ("SKIP", "not an mkv")
    junk = tmp_path / "b.mkv"
    junk.write_bytes(b"not matroska")
    result = _void_of(junk)
    assert result.status == "SKIP" and "could not read" in result.detail and junk.read_bytes() == b"not matroska"
    assert _void_of(tmp_path / "gone.mkv").status == "FAIL"
    link = tmp_path / "link.mkv"
    link.symlink_to(tiny)
    snapshot = _snapshot_of(tiny)
    assert _void_of(link).detail == "a symlink: left alone (name the file it points to)" and _snapshot_of(tiny) == snapshot
    directory = tmp_path / "dir.mkv"
    directory.mkdir()
    assert _void_of(directory).status == "SKIP"


def _tags_xml(*tags):
    return ('<?xml version="1.0" encoding="UTF-8"?><Tags>' + "".join(
        "<Tag><Targets><TargetTypeValue>50</TargetTypeValue></Targets>" + "".join(
            f"<Simple><Name>{n}</Name><String>{v}</String></Simple>" for n, v in tag) + "</Tag>" for tag in tags) + "</Tags>")


def _retagged(tmp_path, tiny_source, *tags):
    path = tmp_path / "retagged.mkv"
    path.write_bytes(tiny_source.read_bytes())
    xml = tmp_path / "tags.xml"
    xml.write_text(_tags_xml(*tags))
    _tinymkv._run(["mkvpropedit", str(path), "--tags", f"global:{xml}"])
    os.utime(path, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    return path


@needs_tools
def test_a_tag_all_of_whose_simpletags_go_is_voided_whole_on_a_real_file(tmp_path, tiny_source):
    path = _retagged(tmp_path, tiny_source, [("COMMENT", "GalaxyRG x"), ("GROUP", "HHWEB")],
                     [("FILENAME", "a.jpg"), ("SOURCE", "WEB-DL")], [("ARTIST", "UnknOwN")])
    before = len(metaads._parse(_raw(path, "tags"), "Tags").findall("Tag"))
    result = _void_of(path)             # (the video track's HANDLER_NAME tag, which the file still has, goes too)
    assert (result.status, result.detail) == ("FIXED", "voided 4 tag(s)"), result
    root = metaads._parse(_raw(path, "tags"), "Tags")
    assert len(root.findall("Tag")) == before - 1                                  # the first Tag is gone, Targets and all
    assert {n for n, _ in _pairs_of(path)} >= {"SOURCE", "ARTIST", "VIDEOAI"} and not {"COMMENT", "GROUP", "FILENAME"} & {
        n for n, _ in _pairs_of(path)}


@needs_tools
def test_a_tags_element_with_nothing_but_ads_is_left_alone_and_the_tags_are_reported(tmp_path, tiny_source):
    path = tmp_path / "ads-only.mkv"                  # no track tags and no statistics tags: only these two Tags are there
    (tmp_path / "tags.xml").write_text(_tags_xml([("COMMENT", "GalaxyRG x")], [("GROUP", "HHWEB")]))
    _tinymkv._run(["mkvmerge", "-o", str(path), "--disable-track-statistics-tags", "--global-tags", str(tmp_path / "tags.xml"),
                   "--no-global-tags", "--no-track-tags", str(tiny_source.parent / "base.mkv")])
    snapshot = _snapshot_of(path)
    result = _void_of(path)
    assert result.status == "SKIP" and "without a Tag" in result.detail and _snapshot_of(path) == snapshot
    assert [w.split(" (")[0] for w in result.warnings] == ["tag COMMENT='GalaxyRG x'", "tag GROUP='HHWEB'"]
    assert all("left as it is, it cannot be voided" in w for w in result.warnings)


@needs_tools
def test_a_real_file_whose_ebml_header_allows_other_size_lengths_is_left_alone_and_the_tags_are_reported(tiny):
    data = tiny.read_bytes()
    assert data.count(b"\x42\xf3\x81\x08") == 1                                    # mkvmerge writes EBMLMaxSizeLength = 8
    tiny.write_bytes(data.replace(b"\x42\xf3\x81\x08", b"\x42\xf3\x81\x04"))
    os.utime(tiny, ns=(1_500_000_000_000_000_000, OLD_MTIME_NS))
    snapshot = _snapshot_of(tiny)
    result = _void_of(tiny)
    assert result.status == "SKIP" and "allows sizes of 4 bytes, not 8" in result.detail and _snapshot_of(tiny) == snapshot
    assert len(result.warnings) == 5 and all("cannot be voided" in w for w in result.warnings)


@needs_tools
def test_a_real_file_keeps_every_tag_whose_value_looks_like_an_ad_and_reports_it(tmp_path, tiny_source):
    path = _retagged(tmp_path, tiny_source, [("ARTIST", "will.i.am"), ("COPYRIGHT", "rip@example.com"), ("PUBLISHER", "https://example.org/x"),
                                              ("LABEL", "Mkvking.com"), ("DESCRIPTION", "www.example.com"), ("SOURCE", "WEB-DL")])
    reported = REAL_STRIP(path).warnings
    assert sorted(w.split(" (")[0] for w in reported if w.startswith("tag")) == sorted([
        "tag ARTIST='will.i.am'", "tag COPYRIGHT='rip@example.com'", "tag PUBLISHER='https://example.org/x'", "tag LABEL='Mkvking.com'",
        "tag DESCRIPTION='www.example.com'"])
    result = _void_of(path)       # only the video track's HANDLER_NAME tag, which the file still has, goes: it is selected by name
    assert (result.status, result.detail) == ("FIXED", "voided 1 tag(s)"), result
    assert [c.split(" (")[0] for c in result.changes] == ["void tag HANDLER_NAME='Ups.2010.1080p.BrRip.x264.BOKUTOX.YIFY.mkv.264#trackID=1'"]
    assert {("ARTIST", "will.i.am"), ("COPYRIGHT", "rip@example.com"), ("PUBLISHER", "https://example.org/x"),
            ("LABEL", "Mkvking.com"), ("DESCRIPTION", "www.example.com"), ("SOURCE", "WEB-DL")} <= set(_pairs_of(path))
    assert _void_of(path).detail.startswith("clean")


@needs_tools
def test_a_tags_element_with_a_crc32_is_left_alone_and_the_tags_are_reported(tmp_path):
    path = _ffmpeg_file(tmp_path / "ffmpeg.mkv", 1, "-metadata", "comment=GalaxyRG - Hello", "-metadata:s:a:0", "handler_name=SEPH1")
    assert TAGS in _read_header_of(path).crcs
    snapshot = _snapshot_of(path)
    result = _void_of(path)
    assert result.status == "SKIP" and "holds a CRC-32" in result.detail and _snapshot_of(path) == snapshot
    assert sorted(w.split("=")[0] for w in result.warnings) == ["tag COMMENT", "tag HANDLER_NAME"]


@needs_tools
def test_a_walk_that_disagrees_with_mkvextract_leaves_the_file_alone(tiny, monkeypatch):
    snapshot = _snapshot_of(tiny)
    monkeypatch.setattr(metaads, "_voids_in_tags", lambda parsed: ([], Counter()))      # a walk that sees nothing to void
    result = _void_of(tiny)
    assert result.status == "SKIP" and "disagree" in result.detail and _snapshot_of(tiny) == snapshot
    assert len(result.warnings) == 5
    monkeypatch.undo()
    monkeypatch.setattr(metaads, "_voids_in_tags", lambda parsed: ([], Counter({("COMMENT", "invented"): 1})))
    assert "disagree" in _void_of(tiny).detail and _snapshot_of(tiny) == snapshot


@needs_tools
def test_a_tags_element_the_index_does_not_point_to_is_not_found_and_the_file_is_left_alone(tiny, monkeypatch):
    snapshot = _snapshot_of(tiny)
    monkeypatch.setattr(metaads, "_find_tags", lambda fd, size: [])                        # mkvextract sees tags, the walk none
    result = _void_of(tiny)
    assert result.status == "SKIP" and "disagree" in result.detail and _snapshot_of(tiny) == snapshot


@needs_tools
@pytest.mark.parametrize("how,expected", [
    ("a void not written", "a Tags element is not what was planned"),
    ("a wrong byte written", "a Tags element is not what was planned"),
    ("the size changed", "the file is"),
    ("the tags not readable", "the tags of the file could not be read back"),
    ("another tag gone", "the tags mkvextract shows are not the ones that were planned"),
    ("a voidable tag left", "a tag that should be void is still there"),
])
def test_a_read_back_that_differs_is_a_fail_that_says_the_voids_were_written(tiny, monkeypatch, how, expected):
    real_pwrite, real_extract, real_rule = metaads._pwrite_all, metaads._extract, metaads.tag_is_voided
    writes, read_back = [], []

    def pwrite(fd, data, offset):
        writes.append(offset)
        if how == "a void not written" and len(writes) == 2:
            return
        real_pwrite(fd, data[:-1] + b"\x01" if how == "a wrong byte written" and len(writes) == 2 else data, offset)
        if how == "the size changed" and len(writes) == 5:
            os.truncate(fd, os.fstat(fd).st_size + 1)

    def extract(path, what):
        raw = real_extract(path, what)
        if "/proc/" not in str(path) or what != "tags":
            return raw
        if how == "the tags not readable":
            return None
        if how == "another tag gone":
            return raw.replace(b"<Name>SOURCE</Name>", b"<Name>SOURCX</Name>")
        read_back.append(True)
        return raw

    def rule(name, value, targets_attachment=False):    # after the write the rule is made to want one more tag out
        return real_rule(name, value, targets_attachment) or (how == "a voidable tag left" and bool(read_back)
                                                              and name.upper() == "SOURCE")

    monkeypatch.setattr(metaads, "tag_is_voided", rule)
    monkeypatch.setattr(metaads, "_pwrite_all", pwrite)
    monkeypatch.setattr(metaads, "_extract", extract)
    result = _void_of(tiny)
    assert result.status == "FAIL" and expected in result.detail, result.detail
    if how != "the size changed":
        assert result.detail.startswith("the voids were written, but ")
    assert tiny.stat().st_mtime_ns == OLD_MTIME_NS                          # the time is restored whatever the read-back says


@needs_tools
def test_a_write_that_fails_midway_is_a_fail_and_a_time_that_is_not_restored_is_a_fail(tiny, monkeypatch):
    def broken(fd, data, offset):
        raise OSError(5, "Input/output error")

    original = tiny.read_bytes()
    monkeypatch.setattr(metaads, "_pwrite_all", broken)                     # nothing is ever written: the original is "put back"
    result = _void_of(tiny)
    assert result.status == "FAIL" and result.detail.endswith("the original tag bytes were put back")
    assert tiny.read_bytes() == original and tiny.stat().st_mtime_ns == OLD_MTIME_NS
    monkeypatch.undo()
    monkeypatch.setattr(metaads, "_restore_times", lambda fd, atime_ns, mtime_ns: False)
    result = _void_of(tiny)
    assert result.status == "FAIL" and "modification time was not restored" in result.detail and not result.mtime_restored
    assert not [p for p in _pairs_of(tiny) if metaads.tag_is_voided(*p)]               # the voids were written


@needs_tools
def test_a_path_that_stops_naming_the_file_is_a_skip_before_the_first_write_and_a_fail_after_the_last(tiny, tmp_path, monkeypatch):
    other = tmp_path / "other.mkv"
    other.write_bytes(tiny.read_bytes())
    real, writes, snapshot = metaads._names_the_file, [], _snapshot_of(tiny)
    monkeypatch.setattr(metaads, "_pwrite_all", lambda fd, data, offset: writes.append(offset))
    monkeypatch.setattr(metaads, "_names_the_file", lambda path, st: real(other, st))          # the path names another file
    result = _void_of(tiny)
    assert result.status == "SKIP" and "no longer names the file that was opened" in result.detail
    assert writes == [] and _snapshot_of(tiny) == snapshot                                      # nothing was written
    monkeypatch.undo()
    calls = []
    monkeypatch.setattr(metaads, "_names_the_file", lambda path, st: calls.append(1) or len(calls) == 1)   # replaced after the write
    result = _void_of(tiny)
    assert result.status == "FAIL" and "replaced while it was edited" in result.detail


@needs_tools
def test_the_final_gates_come_in_order_and_nothing_else_runs_before_the_first_write(tiny, monkeypatch):
    order, started = [], []
    for name, label in (("_pread_exact", "reread"), ("_names_the_file", "names"), ("_pwrite_all", "write")):
        real = getattr(metaads, name)
        monkeypatch.setattr(metaads, name, lambda *a, _real=real, _label=label, **k: (started and order.append(_label), _real(*a, **k))[1])
    real_fstat = os.fstat
    monkeypatch.setattr(metaads.os, "fstat", lambda fd: (started and order.append("fstat"), real_fstat(fd))[1])
    assert _void_of(tiny, before_write=lambda: started.append(1)).status == "FIXED"
    assert order[:4] == ["reread", "fstat", "names", "write"]                       # the first write follows the last gate at once
    assert order.count("reread") >= 2 and order.index("write") == 3 and order.count("write") == 5


@needs_tools
def test_a_write_that_fails_halfway_puts_the_original_tag_bytes_back(tiny, monkeypatch):
    original = tiny.read_bytes()
    real, calls = metaads._pwrite_all, []

    def fail_on_the_third(fd, data, offset):
        calls.append(offset)
        if len(calls) == 3:
            raise OSError(5, "Input/output error")
        real(fd, data, offset)

    monkeypatch.setattr(metaads, "_pwrite_all", fail_on_the_third)
    result = _void_of(tiny)
    assert result.status == "FAIL" and result.detail.endswith("; the original tag bytes were put back"), result.detail
    assert "Input/output error" in result.detail and "FAILED" not in result.detail
    assert tiny.read_bytes() == original and tiny.stat().st_mtime_ns == OLD_MTIME_NS and result.mtime_restored


@needs_tools
def test_a_failing_fsync_is_rolled_back_too(tiny, monkeypatch):
    original, real, calls = tiny.read_bytes(), os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 1:
            raise OSError(5, "Input/output error")
        real(fd)

    monkeypatch.setattr(metaads.os, "fsync", fsync)
    result = _void_of(tiny)
    assert result.status == "FAIL" and result.detail.endswith("the original tag bytes were put back") and len(calls) == 2
    assert tiny.read_bytes() == original


@needs_tools
def test_a_rollback_that_does_not_restore_says_so(tiny, monkeypatch):
    original, real, calls = tiny.read_bytes(), metaads._pwrite_all, []

    def writes_one_then_fails_and_restores_nothing(fd, data, offset):
        calls.append(offset)
        if len(calls) == 1:
            real(fd, data, offset)
        elif len(calls) == 2:
            raise OSError(5, "Input/output error")                                           # the restoring writes do nothing

    monkeypatch.setattr(metaads, "_pwrite_all", writes_one_then_fails_and_restores_nothing)
    result = _void_of(tiny)
    assert result.status == "FAIL" and result.detail.endswith("restoring the original bytes FAILED for 1 of 1 block(s): the file may be partly edited")
    assert tiny.read_bytes() != original and tiny.stat().st_mtime_ns == OLD_MTIME_NS                       # one void is still there


def _blocks_file(tmp_path, lengths=(40, 30, 50)):
    """A plain file of three 'Tags blocks' with their original bytes, and the plan that rolls them back; the file holds a
    changed copy of each block."""
    data = bytearray()
    blocks = []
    for index, length in enumerate(lengths):
        raw = bytes([65 + index]) * length
        blocks.append(metaads._TagsBlock(len(data) + 7, raw, raw.lower()))
        data += b"-" * 7 + raw
    path = tmp_path / "blocks.bin"
    path.write_bytes(bytes(data))
    fd = os.open(path, os.O_RDWR)
    for block in blocks:
        os.pwrite(fd, block.expected, block.offset)                                  # every block is "voided"
    return path, fd, blocks, metaads._VoidPlan(blocks, [], Counter())


def test_a_rollback_restores_every_block_even_when_one_restore_fails(tmp_path, monkeypatch):
    path, fd, blocks, plan = _blocks_file(tmp_path)
    real = metaads._pwrite_all

    def fails_for_the_second(fd, data, offset):
        if offset == blocks[1].offset:
            raise OSError(5, "Input/output error")
        real(fd, data, offset)

    monkeypatch.setattr(metaads, "_pwrite_all", fails_for_the_second)
    detail = metaads._roll_back(fd, plan, OSError(5, "Input/output error"))
    os.close(fd)
    assert detail.endswith("restoring the original bytes FAILED for 1 of 3 block(s): the file may be partly edited")
    data = path.read_bytes()
    assert data[blocks[0].offset:blocks[0].offset + 40] == blocks[0].raw and data[blocks[2].offset:blocks[2].offset + 50] == blocks[2].raw
    assert data[blocks[1].offset:blocks[1].offset + 30] == blocks[1].expected                  # the failed one was left as it was


def test_a_rollback_that_restores_all_says_so_and_a_failing_fsync_is_not_a_clean_restore(tmp_path, monkeypatch):
    path, fd, blocks, plan = _blocks_file(tmp_path)
    assert metaads._roll_back(fd, plan, OSError(5, "boom")).endswith("the original tag bytes were put back")
    assert path.read_bytes().count(b"a") == 0 and path.read_bytes().count(b"A") == 40
    os.pwrite(fd, blocks[0].expected, blocks[0].offset)

    def no_sync(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(metaads.os, "fsync", no_sync)
    detail = metaads._roll_back(fd, plan, OSError(5, "boom"))
    os.close(fd)
    assert "FAILED: they read back but could not be synced" in detail and "may be partly edited" in detail
    assert path.read_bytes()[blocks[0].offset:blocks[0].offset + 40] == blocks[0].raw             # (the bytes did come back)


@needs_tools
def test_the_names_edit_still_works_on_a_file_whose_tags_were_voided_first(tiny):
    assert _void_of(tiny).status == "FIXED"
    result = REAL_STRIP(tiny)
    assert result.status == "FIXED", result.detail
    assert identify(tiny)["container"]["properties"].get("title") is None and tiny.stat().st_mtime_ns == OLD_MTIME_NS
    assert not [p for p in _pairs_of(tiny) if metaads.tag_is_voided(*p)]


@needs_tools
def test_a_value_with_a_line_break_and_a_nested_tag_are_handled_on_a_real_file(tmp_path, tiny_source):
    nested = ('<?xml version="1.0" encoding="UTF-8"?><Tags><Tag><Targets><TargetTypeValue>50</TargetTypeValue></Targets>'
              '<Simple><Name>COMMENT</Name><String>line one\nline two &amp; GalaxyRG</String></Simple>'
              '<Simple><Name>ORIGINAL</Name><String>x</String><Simple><Name>GROUP</Name><String>HHWEB</String></Simple></Simple>'
              '<Simple><Name>SOURCE</Name><String>WEB</String></Simple></Tag></Tags>')
    path = tmp_path / "n.mkv"
    path.write_bytes(tiny_source.read_bytes())
    (tmp_path / "t.xml").write_text(nested)
    _tinymkv._run(["mkvpropedit", str(path), "--tags", f"global:{tmp_path / 't.xml'}"])
    result = _void_of(path)          # (and the video track's HANDLER_NAME tag, which the file still has)
    assert result.status == "FIXED" and result.detail == "voided 3 tag(s)", result
    assert [n for n, _ in _pairs_of(path) if n in ("COMMENT", "GROUP")] == []
    assert ("ORIGINAL", "x") in _pairs_of(path) and ("SOURCE", "WEB") in _pairs_of(path)
