"""Tests for media_stack.subads: the ad/credit filter for subtitle cues.

The mix is deliberate: every credit shape the rules drop, and (just as important) every line
of dialogue that looks like one and must come back untouched. Review regressions stay here.
"""

import sys
import time
from pathlib import Path

import pytest
import srt

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_stack.subads import (
    MAX_CUE_CHARS, CuePos, clean_cue, clean_track, strip_ad_cues, strip_ad_events, strip_ad_vtt,
)

MID = CuePos(200, 500)
EDGE_FIRST = CuePos(0, 500)
EDGE_LAST = CuePos(499, 500)


# --- whole cues that are credits ---

@pytest.mark.parametrize("text", [
    "Sync & corrections by nickone\nwww.addic7ed.com",
    "<i> sync & correction by nicktwo\n~ addic7ed.com ~ </i>",
    "- Synced and corrected by SubNickMT -\n- www.addic7ed.com -",
    "<b>- Synced and corrected by SubNickMT -\n- www.addic7ed.com -</b>",
    "Sync by nickthree / Corrected by nickfour\nwww.addic7ed.com",
    "Resync WEB-DL nickfive\nwww.addic7ed.com",
    "Fixed & Synced by nicksix. Enjoy The Flick",
    "Corrected & synched by nickseven. Enjoy!",
    "*Show title*\nSync corrections  by  nickeight",
    "Improved by <b>NICK</b>\nResynced by <b>NICK</b>\nEnjoy the movie(s) / show(s)",
    "Corrected & synched\nby Nicknine. Enjoy!",
    "-=http://sfile.ydy.com=-\nsync:abc",
    "Sync &amp; corrections by nickone\nwww.addic7ed.com",        # the entity WebVTT requires
    "Corrected &amp; synched\nby Nicknine. Enjoy!",
    "Cleaned &amp; corrected by Jo",
])
def test_sync_credits_are_dropped(text):
    assert clean_cue(text, MID) is None


@pytest.mark.parametrize("text", [
    "Captioning made possible by\nComedy Central",
    "Captioned by\nSoundwriters™",
    "Captioning sponsored by\n20th CENTURY FOX TELEVISION,\nFox broadcasting company",
    "Captioned by Media Access\nGroup at WGBH access.wgbh.org",
    "Subtitles by\nSDl Media Group",
    "Subtitle translation by:\nJane Roe",
])
def test_captioning_credits_are_dropped_including_wrapped_lines(text):
    assert clean_cue(text, MID) is None


@pytest.mark.parametrize("text", [
    "www.tvsubtitles.net", "Downloaded from RARBG", "Some.uploader.torrents",
    ">>>>examplenick<<<<<\nwww.opensubtitles.org", "welcome to www.1000fr.com",
    "- =www. Ydy. com/bbs=- Proudly\nPresents", "Subtitle | www.movieddl.me",
    "Provided by explosiveskull\nhttps://twitter.com/example",
    "<i>- OCR'd by nickten -</i>", "{\\an8}Ripped By someuser",
])
def test_promo_sites_and_uploader_nicks_are_dropped(text):
    assert clean_cue(text, MID) is None


@pytest.mark.parametrize("text, pos", [
    ("http://example.com/", EDGE_LAST),
    ("jane.doe89@example.com", EDGE_FIRST),
    ("Creator: J.D. Roe (facebook.com/J.D.Roe)", EDGE_LAST),
])
def test_generic_contacts_are_dropped_at_the_edges(text, pos):
    assert clean_cue(text, pos) is None


@pytest.mark.parametrize("text", ["http://example.com/", "jane.doe89@example.com"])
def test_generic_contacts_stay_in_the_middle_of_a_track_and_without_a_position(text):
    assert clean_cue(text, MID) == text
    assert clean_cue(text, None) == text


# --- a credit cut off the end of dialogue ---

@pytest.mark.parametrize("src, want", [
    ("Jane, can you walk us through\nwhat happened <b>Ripped By someuser</b>",
     "Jane, can you walk us through\nwhat happened"),
    ("<i>- This party is so crazy!</i>\n- Ripped By someuser", "<i>- This party is so crazy!</i>"),
    ("♪ It's Show Time ♪\nRipped By someuser", "♪ It's Show Time ♪"),
    ("- Damn.\n- Oh, God... <b>Ripped By someuser</b>", "- Damn.\n- Oh, God..."),
])
def test_a_credit_tail_is_cut_and_the_dialogue_kept(src, want):
    assert clean_cue(src, MID) == want


def test_a_cue_left_with_only_music_notes_is_dropped():
    assert clean_cue("♪\n♪ <b>Ripped By someuser</b>", MID) is None


def test_handle_and_email_after_a_title_are_cut_at_the_edge():
    assert clean_cue('2x01 - "Full Disclosure"\n@SubUser | \\subuser073@example.com',
                     EDGE_FIRST) == '2x01 - "Full Disclosure"'


def test_a_position_override_moves_to_the_surviving_line():
    assert clean_cue("{\\an8}Ripped By someuser\nHello there.", MID) == "{\\an8}Hello there."


def test_crlf_is_preserved():
    assert clean_cue("Hello.\r\nRipped By someuser", MID) == "Hello."
    assert clean_cue("A\r\nB\r\nRipped By someuser", MID) == "A\r\nB"


CAPS_RIPPED = [
    ("RIPPED BY XYZ", None),
    ("- RIPPED BY XYZ", None),
    ("<b>RIPPED BY XYZ</b>", None),
    ("{\\an8}RIPPED BY XYZ", None),
    ("WHAT HAPPENED RIPPED BY XYZ", "WHAT HAPPENED"),
    ("WHAT HAPPENED <b>RIPPED BY XYZ</b>", "WHAT HAPPENED"),
    ("WHAT HAPPENED\nRIPPED BY XYZ", "WHAT HAPPENED"),
    ("WHAT HAPPENED\n<i>RIPPED BY XYZ</i>", "WHAT HAPPENED"),
    ("WHAT HAPPENED\r\nRIPPED BY XYZ", "WHAT HAPPENED"),
]


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
@pytest.mark.parametrize("src, want", CAPS_RIPPED)
def test_an_all_caps_ripper_credit_is_cut_at_the_edge(src, want, pos):
    assert clean_cue(src, pos) == want


@pytest.mark.parametrize("src", [src for src, _ in CAPS_RIPPED])
def test_an_all_caps_ripper_credit_stays_mid_track_and_without_a_position(src):
    assert clean_cue(src, MID) == src
    assert clean_cue(src, None) == src


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST, MID], ids=["first", "last", "mid"])
@pytest.mark.parametrize("text", [
    "HE GOT RIPPED BY A BEAR", "RIPPED BY THE WOLVES", "RIPPED BY HIS OWN", "HE GOT RIPPED BY WOLVES.",
    "RIPPED BY WOLVES!", "Ripped by bears.", "He got ripped by wolves",
])
def test_all_caps_dialogue_with_an_article_or_punctuation_is_kept_even_at_the_edge(text, pos):
    assert clean_cue(text, pos) == text


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
@pytest.mark.parametrize("text", [
    "DID HE GET RIPPED BY WOLVES\nON HIS WAY HOME?",
    "HE GOT\nRIPPED BY WOLVES\nON HIS WAY HOME?",
    "HE GOT\nRIPPED BY WOLVES\nON HIS WAY",
    "- WHO GOT RIPPED BY WOLVES\n- HE DID",
    "RIPPED BY WOLVES\nOR BY BEARS?",
    "{\\an8}RIPPED BY XYZ\nWHAT HAPPENED",
    "DID HE GET RIPPED BY WOLVES\n?",
])
def test_an_all_caps_ripper_line_that_does_not_end_the_cue_is_kept_at_the_edge(text, pos):
    assert clean_cue(text, pos) == text


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
def test_an_all_caps_ripper_line_is_not_cut_from_a_cue_another_rule_has_already_cut(pos):
    assert clean_cue("HE GOT RIPPED BY WOLVES Ripped By someuser", pos) == "HE GOT RIPPED BY WOLVES"


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
def test_the_all_caps_cut_does_not_run_the_other_rules_again_on_what_is_left(pos):
    """A line 'Sync by ...' is a credit only when it is short; after the cut it is short, but the
    cue was judged before the cut, as dialogue."""
    text = "SYNC BY GPS BEFORE YOU HEAD OUT THIS MORNING"
    assert clean_cue(f"{text} RIPPED BY XYZ", pos) == text


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST, MID], ids=["first", "last", "mid"])
def test_a_known_nick_in_a_spoken_all_caps_sentence_is_kept(pos):
    """The normal rules judged it as spoken; the caps pass does not cut a line that names a nick."""
    assert clean_cue("I THINK HE GOT RIPPED BY ANOXMOUS", pos) == "I THINK HE GOT RIPPED BY ANOXMOUS"


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST, MID], ids=["first", "last", "mid"])
@pytest.mark.parametrize("text", [
    "RIPPED BY ANOXMOUS", "WHAT HAPPENED RIPPED BY ANOXMOUS", "BLURAY RIPPED BY ANOXMOUS\nX264",
    "RIPPED BY ANOXMOUS\nPLEASE SEED", "BLURAY RIPPED BY EXPLOSIVESKULL\nX264",
    "RIPPED BY EXPLOSIVESKULL\nPLEASE SEED",
])
def test_a_known_nick_in_an_all_caps_ripper_credit_is_dropped_whole_as_before_the_caps_rule(text, pos):
    """The label path wins over the caps tail: the credit and the lines under it go."""
    assert clean_cue(text, pos) is None


ARTICLES_AND_POSSESSIVES = ["THE", "A", "AN", "MY", "HIS", "HER", "OUR", "THEIR", "THIS", "THAT", "THESE",
                            "THOSE", "YOUR", "ITS", "SOME", "ANY", "NO"]


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
@pytest.mark.parametrize("art", ARTICLES_AND_POSSESSIVES)
def test_each_article_or_possessive_after_an_all_caps_ripped_by_is_no_nick(art, pos):
    """One token after BY, which the nick pattern takes: only the lookahead keeps these, and each
    word of it is exercised."""
    assert clean_cue(f"I GOT RIPPED BY {art}", pos) == f"I GOT RIPPED BY {art}"
    assert clean_cue(f"RIPPED BY {art}", pos) == f"RIPPED BY {art}"


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
def test_the_same_all_caps_line_with_a_nick_after_by_is_cut(pos):
    assert clean_cue("I GOT RIPPED BY XYZ", pos) == "I GOT"


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
@pytest.mark.parametrize("text", [
    "My sleeve got RIPPED BY accident", "HE SAID it got RIPPED BY WOLVES", "RIPPED BY xyz",
])
def test_a_line_with_lowercase_letters_is_not_all_caps_and_is_kept_at_the_edge(text, pos):
    assert clean_cue(text, pos) == text


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
def test_a_titlecase_letter_does_not_make_a_line_all_caps(pos):
    text = "I SAW \u01c5URO GET RIPPED BY WOLVES"
    assert clean_cue(text, pos) == text
    assert clean_cue("I SAW \u01c4URO GET RIPPED BY WOLVES", pos) == "I SAW \u01c4URO GET"


@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
@pytest.mark.parametrize("rest", [
    "ripper@example.com", "- alex@example.com", "<v Alice>alex@example.com</v>", "<i><v Alice>alex@example.com</v></i>",
    "alex@example.com&nbsp;",
])
def test_only_the_all_caps_credit_is_cut_and_a_contact_line_next_to_it_is_left(rest, pos):
    assert clean_cue(f"{rest}\nRIPPED BY XYZ", pos) == rest


def test_shouted_dialogue_without_punctuation_loses_its_end_at_the_edge_only():
    """The accepted cost of the edge-only all-caps rule (see the module doc)."""
    assert clean_cue("HE GOT RIPPED BY WOLVES", EDGE_LAST) == "HE GOT"
    assert clean_cue("HE GOT RIPPED BY WOLVES", MID) == "HE GOT RIPPED BY WOLVES"


def test_the_title_case_ripper_credit_keeps_its_own_rule_at_the_edge():
    assert clean_cue("Ripped By someuser", EDGE_LAST) is None
    assert clean_cue("WHAT HAPPENED Ripped By someuser", EDGE_FIRST) == "WHAT HAPPENED"


# --- dialogue that must survive ---

@pytest.mark.parametrize("text", [
    "He got ripped by a bear.", "Hey, nothing that can't be\nfixed by staring at a lake.",
    "We're out of sync by a mile.", "Created by God.", "Provided by Princess Leia",
    "by who?", "Example.com.", "www.example.org.", "- Of course.\n- Example.net.",
    "Packaging@example.com...", "Downloaded from the cloud, boss.", "Rock &amp; roll corrections by hand",
    "Correction: our one mission now", "Enjoy the movie.",
    '"Welcome to\nexample-movie.com --',
])
def test_dialogue_comes_back_as_the_same_object_even_at_the_edge(text):
    assert clean_cue(text, EDGE_LAST) is text


def test_a_speaker_dash_line_after_a_credit_is_kept():
    assert clean_cue("Captioned by X\n- Hello there.", MID) == "- Hello there."


@pytest.mark.parametrize("text", [
    "Set the clock to\nsync by GPS.", "My shirt was\nripped by accident",
    "Translated by the interpreter, she said no.", "I'm a VIP member.",
])
def test_wrapped_or_spoken_phrases_survive(text):
    assert clean_cue(text, MID) == text


def test_a_label_does_not_take_unrelated_dialogue():
    assert clean_cue("The leak was\nfixed by Sam\nSubtitles by Jo", MID) == "The leak was\nfixed by Sam"
    assert clean_cue("Captioned by Jo\nWe have to go.", MID) == "We have to go."
    assert clean_cue("Captioned by Jo\n- By who?", MID) == "- By who?"


@pytest.mark.parametrize("text", [
    "The files are on The Pirate Bay.",
    "I found all of them on\nThe Pirate Bay.",                 # one sentence wrapped over two lines
    "I found all of them on\nThe Pirate Bay",
    "- Where did you get it?\n- I got it from RARBG, like everybody does.",
    "This is WGBH Boston, the home of public television.",
    "He asked me to sync and corrected the whole thing myself",
])
def test_a_named_site_inside_a_spoken_sentence_is_a_mention_not_a_credit(text):
    assert clean_cue(text, MID) is text
    assert clean_cue(text, EDGE_FIRST) is text


@pytest.mark.parametrize("text", [
    "Downloaded from RARBG", "Media Access Group at WGBH", "Welcome to The Pirate Bay",
    "Captioned by\nMedia Access Group at WGBH", "Subtitles created by\nRoundabout entertainment inc.",
    "By Nick\nSync & corrections February 2017",
])
def test_the_spoken_guard_does_not_save_credits(text):
    assert clean_cue(text, MID) is None


@pytest.mark.parametrize("text", [
    "Created and Encoded by Nick of www.YIFY-TORRENTS.com. The Best 720p/1080p/3d movies with the smallest size.",
    "Created and Encoded by --  Nick -- of  www.YIFY-TORRENTS.com. The Best 720p/1080p/3d movies on the internet.",
    "Support us and become VIP member to remove all ads from www.OpenSubtitles.org",
    "Please rate this subtitle at www.osdb.link/abc123 so that other users can choose the best one",
])
@pytest.mark.parametrize("pos", [MID, EDGE_FIRST, EDGE_LAST], ids=["mid", "first", "last"])
def test_a_promo_or_credit_sentence_that_names_a_site_is_dropped_at_any_position(text, pos):
    """A sentence is not spoken just for being long: the promo wording of an advertisement or a
    credit lifts the guard, in the middle of a track as well as at its edges."""
    assert clean_cue(text, pos) is None


@pytest.mark.parametrize("pos", [MID, EDGE_FIRST, EDGE_LAST], ids=["mid", "first", "last"])
def test_a_wrapped_promo_sentence_loses_the_line_that_names_the_site(pos):
    out = clean_cue("Support us and become VIP member\nto remove all ads from www.OpenSubtitles.org", pos)
    assert out is None or "OpenSubtitles" not in out


@pytest.mark.parametrize("text", [
    "Support us and become VIP member\nto remove all ads from www.OpenSubtitles.org",
    "Support us and become VIP member to remove\nall ads from www.OpenSubtitles.org",
])
@pytest.mark.parametrize("pos", [MID, EDGE_FIRST, EDGE_LAST], ids=["mid", "first", "last"])
def test_the_wrapped_opensubtitles_promo_is_removed_whole_including_its_first_line(text, pos):
    assert clean_cue(text, pos) is None


@pytest.mark.parametrize("text", ["Support us.", "- Support us.\n- We will.", "Support us and become VIP member"])
@pytest.mark.parametrize("pos", [MID, EDGE_FIRST, EDGE_LAST], ids=["mid", "first", "last"])
def test_support_us_wording_without_a_labelled_line_beside_it_is_dialogue(text, pos):
    """The first line of that promo is a weak credit: it goes only beside the line that names the site."""
    assert clean_cue(text, pos) is text


@pytest.mark.parametrize("text", [
    "We used to watch it on thepiratebay.org.",
    "Email me at support@opensubtitles.org.",
    "- Can you send it to support@opensubtitles.org?",
    "He said to go to www.rarbg.to and look for it.",
    "You can find the whole season at www.rarbg.to if you hurry.",
    "I found all of them on\nwww.thepiratebay.org, believe me.",
])
@pytest.mark.parametrize("pos", [MID, EDGE_FIRST, EDGE_LAST], ids=["mid", "first", "last"])
def test_a_spoken_sentence_with_a_named_address_is_dialogue_at_any_position(text, pos):
    """An address inside a sentence is evidence of nothing: a character who says one keeps the line, at
    the edges of the track too. Only promo or credit wording (above) makes it a credit."""
    assert clean_cue(text, pos) is text


@pytest.mark.parametrize("text", [
    "Can you send it to support@opensubtitles.org?",
    "Is it www.opensubtitles.org or yify.com?",
    "- Where is it?\n- On RARBG?",
    "Torrentgalaxy.to?",
])
@pytest.mark.parametrize("pos", [MID, EDGE_FIRST, EDGE_LAST])
def test_a_question_that_names_a_site_or_an_address_is_dialogue_at_any_position(text, pos):
    """Credits never ask."""
    assert clean_cue(text, pos) is text


def test_a_credit_line_after_dialogue_is_still_cut_even_when_the_dialogue_is_a_sentence():
    assert clean_cue("Hello, how are you today my friend.\nDownloaded from RARBG", MID) == \
        "Hello, how are you today my friend."


@pytest.mark.parametrize("text, pos", [
    ("- jane@example.com", EDGE_LAST), ("Enjoy the show!\nexample.com", EDGE_LAST),
    ("Tell him: @alice / alice@example.com", CuePos(3, 7)),
])
def test_edge_contacts_are_conservative(text, pos):
    assert clean_cue(text, pos) == text


def test_an_angle_bracketed_address_alone_at_the_edge_is_dropped():
    assert clean_cue("<jane@example.com>", EDGE_LAST) is None


# --- a ripper's language label ("-- English --") as a whole first/last cue ---

LANGUAGE_LABELS = [
    "-- English --", "== ENGLISH ==", "~~ Español ~~", "-- Português --", "==English==", "## Deutsch ##",
    "-- 日本語 --",
    "-- English --\n-- Español --", "-- English --\n",
]
LANGUAGE_DIALOGUE = [
    "English", "English.", "English?", "Do you speak English?", "[English]", "[in English]",
    "(speaking Spanish)", "English, please.", "- English", "English -", "- English -", "*ENGLISH*",
    "# Deutsch #", "Español", "-- Klingon --", "-- English --.", "-- English and French --",
    "-- English, please --", "[-- English --]",
    # the "subtitles" shapes are not labels: they are dialogue or a speaker line
    "English Subtitles", "English subtitles.", "-- English subs --", "- French subtitles",
    "English subtitles\nare available in the settings.",
    # a label beside any other text is left alone
    "Last line of dialogue.\n-- English --", "-- English --\nFirst line of dialogue.", "Hello.\nEnglish, please.",
    # a qualifier or any other word makes it no label
    "-- English SDH --", "-- English (laughs) --", "-- English (not French) --", "-- English (US) --",
    "==English Forced==", "-- Português (Brazil) --", "-- English CC --",
    # braces are visible text in WebVTT, though `_plain` strips them for ASS: a braces-only line is other text
    "-- English --\n{What did she say?}", "-- English -- {What did she say?}", "{What did she say?} -- English --",
    # no markup is removed: "{...}" is visible text in WebVTT and "<i>" is in ASS, and a cue does not say which it is
    "<i>-- English --</i>", '<font color="#ffffff"><i>-- English --</i></font>', "<c.yellow>-- English --</c>",
    "<b>-- English --</b>\n<i>-- Español --</i>",
    "-- English -- {\\server\\share}", "-- English {\\i1}--", "-- English --{\\an8}", "{\\server\\share} -- English --",
    "{\\an8}-- English --", "{\\an8}<i>-- English --</i>", "<i>{\\an8}-- English --</i>", "{\\an8}{\\pos(10,20)}-- English --",
    "{\\an8}{What did she say?}-- English --",
]


@pytest.mark.parametrize("text", LANGUAGE_LABELS)
@pytest.mark.parametrize("pos", [EDGE_FIRST, EDGE_LAST], ids=["first", "last"])
def test_a_cue_of_decorated_language_labels_only_is_dropped_at_the_edges(text, pos):
    assert clean_cue(text, pos) is None


@pytest.mark.parametrize("text", LANGUAGE_LABELS)
@pytest.mark.parametrize("pos", [None, MID], ids=["no-position", "mid-track"])
def test_a_language_label_stays_in_the_middle_of_a_track_and_without_a_position(text, pos):
    assert clean_cue(text, pos) == text


@pytest.mark.parametrize("text", LANGUAGE_DIALOGUE)
@pytest.mark.parametrize("pos", [None, MID, EDGE_FIRST, EDGE_LAST], ids=["no-position", "mid-track", "first", "last"])
def test_anything_but_a_whole_cue_of_labels_is_kept_everywhere(text, pos):
    assert clean_cue(text, pos) == text


def test_a_label_beats_a_tail():
    assert clean_cue("Sync by Jo / Ripped By Kay", MID) is None
    assert clean_cue("Hello.\nRipped By jo.smith", MID) == "Hello."
    assert clean_cue("Ripped by bears.", MID) == "Ripped by bears."


def test_markup_stays_well_formed():
    assert clean_cue("<i>Hello.\nSubtitles by Jo</i>", MID) == "<i>Hello.</i>"
    assert clean_cue("Hi <b>{\\an8}Ripped By Jo</b>", MID) == "Hi"
    assert clean_cue("{\\an8}Captioned by Jo\n{\\i1}- Hello.{\\i0}", MID) == "{\\an8}{\\i1}- Hello.{\\i0}"


def test_no_exponential_backtracking():
    t0 = time.perf_counter()
    clean_cue("sync " * 3000 + "now", MID)
    clean_cue("ocr " + "a " * 3000 + "now", MID)
    assert time.perf_counter() - t0 < 1.0


def test_a_cue_with_tens_of_thousands_of_lines_is_linear():
    """Every line a title card: the "may start a credit" test never short-circuits."""
    t0 = time.perf_counter()
    clean_cue("*Show title*\n" * 20000, MID)
    assert time.perf_counter() - t0 < 2.5


def test_pathological_inputs_are_fast():
    bad = ["sync " + "correct" * 22 + "!", " " * 3000 + "Hi", "-" * 5000, "a " * 5000, "sync & " * 2000,
           "Captioned by " * 500, "<i>" * 2000, "{\\an8}" * 2000, ">" * 3000 + "x", "ocr " + "by " * 3000,
           "fixed & " * 2000 + "by", "www." + "a." * 3000 + "com"]
    t0 = time.perf_counter()
    for t in bad:
        for pos in (MID, EDGE_FIRST):
            clean_cue(t, pos)
    assert time.perf_counter() - t0 < 2.0


def test_a_chevron_nick_alone_is_a_credit_but_chevron_dialogue_is_not():
    assert clean_cue(">>>>examplenick<<<<<", MID) is None
    assert clean_cue(">> Hello there <<", MID) == ">> Hello there <<"


@pytest.mark.parametrize("text", [
    "Resync your watch.", "My shirt was\nRipped by accident", "Created by God.\n- Visit example.com.",
])
def test_dialogue_that_looks_like_a_credit_survives_at_the_edge(text):
    assert clean_cue(text, EDGE_FIRST) == text


def test_a_spoken_handle_and_address_survive_but_a_named_nick_tail_is_cut():
    assert clean_cue("Tell him: @alice / alice@example.com", EDGE_FIRST) == "Tell him: @alice / alice@example.com"
    assert clean_cue("Hi Ripped By explosiveskull", MID) == "Hi"


def test_a_continuation_stops_at_the_first_speaker_or_sentence():
    assert clean_cue("Captioned by Jo\n- We have\nto go", MID) == "- We have\nto go"
    assert clean_cue("Fixed by my brother\nSubtitles by Jo", MID) == "Fixed by my brother"


def test_a_tag_lookalike_and_nested_markup():
    assert clean_cue("<b@example.com>", EDGE_LAST) is None
    assert clean_cue("<i><b>Hi.\nSubtitles by Jo</b></i>", MID) == "<i><b>Hi.</b></i>"
    assert clean_cue("<i>{\\an8}Subtitles by Jo</i>\n- Hi.", MID) == "{\\an8}- Hi."


# --- rules that need the neighbouring cue ---

def test_a_sponsor_block_after_a_broadcast_credit_is_dropped():
    cues = [(0, 1, "Hello."),
            (1, 2, "Captioning sponsored by\n20th CENTURY FOX TELEVISION"),
            (2, 3, "Brought to you by the\nVOLKSWAGEN Sign Then Drive\nevent, where you can"),
            (3, 4, "drive away in any new\n2012 VW for practically\njust your signature."),
            (4, 5, "See you later.")]
    assert [c[2] for c in clean_track(cues)] == ["Hello.", "See you later."]


def test_a_sponsor_ad_phrase_far_from_the_credit_is_dialogue():
    """Broadcast captions run back to back; the same words minutes later are a scene."""
    cues = [(0, 1, "Hello."), (1, 2, "Captioning sponsored by Acme"),
            (300, 302, "He drives a Volkswagen Jetta."), (303, 304, "Brought to you by love."), (305, 306, "Bye.")]
    assert [c[2] for c in clean_track(cues)] == [
        "Hello.", "He drives a Volkswagen Jetta.", "Brought to you by love.", "Bye."]


def test_a_sponsor_block_stops_at_the_first_gap_and_at_a_question():
    cues = [(0, 1, "Captioning sponsored by Acme"), (1, 2, "Brought to you by the Volkswagen Sign Then Drive event"),
            (30, 31, "where you can drive away in any new VW"), (31, 32, "Brought to you by whom?")]
    assert [c[2] for c in clean_track(cues)] == ["where you can drive away in any new VW", "Brought to you by whom?"]
    cues = [(0, 1, "Captioning sponsored by Acme"), (1, 2, "Did a Volkswagen Jetta brought to you by Acme end up here?")]
    assert len(clean_track(cues)) == 1


def test_a_bare_contact_that_answers_a_question_is_dialogue():
    # the answer is the 5th of 6 cues: inside the last EDGE cues, where a bare contact is dropped
    body = [(i * 10.0, i * 10 + 1.0, f"Line {i}.") for i in range(3)]
    ask = [(30.0, 31.0, "Where should I send it?"), (32.0, 33.0, "alice@example.com")]
    tail = [(40.0, 41.0, "Thanks.")]
    assert CuePos(4, 6).at_edge
    assert [c[2] for c in clean_track(body + ask + tail)][3:5] == [t for _, _, t in ask]
    ask_colon = [(30.0, 31.0, "My e-mail is:"), (32.0, 33.0, "http://example.com/mail")]
    assert "http://example.com/mail" in [c[2] for c in clean_track(body + ask_colon + tail)]


@pytest.mark.parametrize("answer", ["support@opensubtitles.org", "www.opensubtitles.org", "<yify-torrents.com>"])
@pytest.mark.parametrize("n_tail", [1, 6])
def test_a_named_bare_contact_that_answers_a_question_is_dialogue_at_the_edge_and_mid_track(answer, n_tail):
    body = [(i * 10.0, i * 10 + 1.0, f"Line {i}.") for i in range(3)]
    ask = [(30.0, 31.0, "Where should I send it?"), (32.0, 33.0, answer)]
    tail = [(40.0 + i * 10, 41.0 + i * 10, f"Tail {i}.") for i in range(n_tail)]
    out = [c[2] for c in clean_track(body + ask + tail)]
    assert out[3:5] == ["Where should I send it?", answer]


def test_a_named_bare_contact_without_a_question_before_it_is_still_dropped():
    cues = [(0.0, 1.0, "Hello."), (1.0, 2.0, "Fine."), (3.0, 4.0, "www.opensubtitles.org"), (5.0, 6.0, "Bye.")]
    assert [c[2] for c in clean_track(cues)] == ["Hello.", "Fine.", "Bye."]
    far = [(0.0, 1.0, "Where is it?"), (20.0, 21.0, "www.opensubtitles.org"), (22.0, 23.0, "Bye.")]
    assert [c[2] for c in clean_track(far)] == ["Where is it?", "Bye."]


def test_a_bare_contact_without_a_question_before_it_is_still_dropped_at_the_edge():
    cues = [(0.0, 1.0, "Hello."), (1.0, 2.0, "Fine."), (3.0, 4.0, "http://example.com/"), (5.0, 6.0, "Bye.")]
    assert [c[2] for c in clean_track(cues)] == ["Hello.", "Fine.", "Bye."]
    # the question is too far back, or is itself an ad, or the contact shares a cue with a label
    far = [(0.0, 1.0, "Where should I send it?"), (20.0, 21.0, "alice@example.com"), (22.0, 23.0, "Bye.")]
    assert [c[2] for c in clean_track(far)] == ["Where should I send it?", "Bye."]
    label = [(0.0, 1.0, "Hello."), (1.0, 2.0, "Where?"), (2.0, 3.0, "Subtitles by Nick\nhttp://example.com/")]
    assert [c[2] for c in clean_track(label)][:2] == ["Hello.", "Where?"] and len(clean_track(label)) == 2


def test_a_name_list_with_the_timing_of_a_dropped_credit_is_dropped():
    cues = [(0, 5, "Hi."), (10, 15, "Translation\nSubtitle Timing\nSubtitle Editing"),
            (10, 15, "Jane Roe\nJohn Doe\nAlex Poe"), (20, 25, "Bye.")]
    assert [c[2] for c in clean_track(cues)] == ["Hi.", "Bye."]


def test_a_role_run_in_separate_cues_is_dropped():
    cues = [(0, 1, "Intro."), (5, 6, "Translation    Jane Roe"),
            (6, 7, "Subtitle Timing    John Doe"),
            (7, 8, "Quality Check\nSam Poe"), (30, 31, "Translation matters.")]
    assert [c[2] for c in clean_track(cues)] == ["Intro.", "Translation matters."]


def test_track_rules_need_credit_shaped_cues():
    cues = [(0, 1, "Run!"), (0, 1, "Subtitles by Jo")]
    assert [c[2] for c in clean_track(cues)] == ["Run!"]
    cues = [(0, 1, "Quality check\nAll clear."), (10, 11, "Translation\nWe need it now."),
            (20, 21, "Captioned by Jo")]
    assert len(clean_track(cues)) == 2
    cues = [(0, 1, "Captioning sponsored by Acme"), (1, 2, "I need your signature.")]
    assert [c[2] for c in clean_track(cues)] == ["I need your signature."]
    cues = [(0, 1, "- Hello.\nCaptioning sponsored by Fox"), (1, 2, "Brought to you by Acme"), (2, 3, "Bye.")]
    assert [c[2] for c in clean_track(cues)] == ["- Hello.", "Bye."]


def test_a_long_role_run_is_linear():
    cues = [(float(i), i + 0.9, "Translation") for i in range(3000)] + [(3000.0, 3001.0, "Subtitle Timing    Jo")]
    t0 = time.perf_counter()
    clean_track(cues)
    assert time.perf_counter() - t0 < 2.0


@pytest.mark.parametrize("token", ["x" * 20000, "a." * 10000, "-" * 20000])
def test_a_huge_token_beside_an_edge_credit_label_stays_linear(token):
    """The contact check after a weak credit label ran an unanchored URL search per start."""
    text = "Creator: " + token
    t0 = time.perf_counter()
    assert clean_cue(text, EDGE_FIRST) is text
    assert time.perf_counter() - t0 < 1.0


def test_a_junk_cue_is_left_alone_and_cannot_stall_the_filter():
    """Real cues stay under 400 characters; deeply nested markup and unclosed braces are quadratic."""
    assert MAX_CUE_CHARS > 2 * 398      # headroom over the longest real cue surveyed
    nested = "<i>" * 6000 + "x" + "</i>" * 6000
    braces = "{\\an8" * 2000
    t0 = time.perf_counter()
    assert clean_track([(0, 1, nested + "\nCaptioned by Jo"), (1, 2, braces + " Hello.")]) == [
        (0, 1, nested + "\nCaptioned by Jo"), (1, 2, braces + " Hello.")]
    assert time.perf_counter() - t0 < 1.0

    long_cue = "X" * (MAX_CUE_CHARS + 1)       # name-shaped and timed like the credit: a credit run, if short
    cues = [(0, 1, "Subtitles by Jo"), (0, 1, long_cue), (2, 3, "Hello.")]
    assert [c[2] for c in clean_track(cues)] == [long_cue, "Hello."]
    assert [c[2] for c in clean_track([(0, 1, "Subtitles by Jo"), (0, 1, "X" * 20), (2, 3, "Hello.")])] == ["Hello."]


def test_a_text_with_a_junk_line_is_not_even_parsed():
    """The SRT parser backtracks quadratically on a long digit run after a blank line."""
    junk = "1\n00:00:01,000 --> 00:00:02,000\nSubtitles by Jo\n\n" + "1" * 50000 + "x\n"
    t0 = time.perf_counter()
    out, removed = strip_ad_cues(junk)
    assert out is junk and removed == [] and time.perf_counter() - t0 < 1.0


def test_a_webvtt_with_a_junk_line_is_returned_unchanged_without_scanning_its_markup():
    """Unmatched braces make the markup scan quadratic: 200 KB of them held the per-file lock for ~19 s."""
    ad = "00:00:03.000 --> 00:00:04.000\nSync & corrections by nickone\nwww.addic7ed.com\n"
    vtt = f"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n{'{' * 200_000}\n\n{ad}\n00:00:05.000 --> 00:00:06.000\nHello.\n"
    t0 = time.perf_counter()
    out, removed = strip_ad_vtt(vtt)
    assert out is vtt and removed == [] and time.perf_counter() - t0 < 1.0
    # CRLF line endings do not hide it
    crlf = vtt.replace("\n", "\r\n")
    assert strip_ad_vtt(crlf) == (crlf, [])


def test_an_address_in_a_weak_credit_line_is_still_found_token_by_token():
    for line in ("Creator: Jo Doe (facebook.com/Jo.Doe)", "Creator: Jo Doe jo@example.com", "Creator: Jo @jodoe99"):
        assert clean_cue(line, EDGE_FIRST) is None, line
        assert clean_cue(line, MID) == line, line


def test_track_rules_are_conservative():
    assert [c[2] for c in clean_track([(0, 1, "Subtitles by Jo"), (0, 1, "- Run")])] == ["- Run"]
    cues = [(0, 1, "Subtitles by Jo"), (1, 2, "Quality check\nAll clear")]
    assert [c[2] for c in clean_track(cues)] == ["Quality check\nAll clear"]
    cues = [(0, 1, "Captioning sponsored by Acme"), (1, 2, "I drive a Volkswagen.")]
    assert [c[2] for c in clean_track(cues)] == ["I drive a Volkswagen."]
    cues = [(0, 1, "Captioning sponsored by Acme"), (1, 2, "Brought to you by Acme"),
            (2, 3, "I need your signature.")]
    assert [c[2] for c in clean_track(cues)] == ["I need your signature."]


# --- strip_ad_cues: the SRT level ---

def _srt(*cues):
    """An SRT of `(start_s, end_s, text)` cues."""
    return "\n".join(f"{i}\n00:00:{int(s):02d},000 --> 00:00:{int(e):02d},000\n{t}\n"
                     for i, (s, e, t) in enumerate(cues, 1))


def _texts(text):
    return [sub.content for sub in srt.parse(text)]


def _body(n):
    """`n` dialogue cues, none near a credit."""
    return [(i, i + 1, f"Line number {i}.") for i in range(n)]


@pytest.mark.parametrize("sentence", [
    "Email me at support@opensubtitles.org.",
    "We used to watch it on thepiratebay.org.",
])
def test_a_spoken_address_in_the_first_and_last_cues_of_a_track_is_kept(sentence):
    """The generic edge rules drop a bare contact; an address inside a sentence is dialogue."""
    text = _srt((0, 1, sentence), *_body(10)[1:], (11, 12, sentence))
    assert strip_ad_cues(text) == (text, [])


@pytest.mark.parametrize("at", [0, 10, 19], ids=["first", "mid", "last"])
@pytest.mark.parametrize("sentence", [
    "You can see it was uploaded by my brother to RARBG.",
    "You can see it was\nuploaded by my brother to RARBG.",     # wrapped so that the line starts with the verb
])
def test_uploaded_by_inside_a_spoken_sentence_does_not_lift_the_guard_but_a_credit_that_starts_with_it_does(at, sentence):
    credit = "Created and Encoded by --Bokutox-- of YIFY"
    cues = _body(20)
    cues[at] = (at, at + 1, sentence)
    text = _srt(*cues)
    assert strip_ad_cues(text) == (text, [])

    cues[at] = (at, at + 1, credit)
    out, removed = strip_ad_cues(_srt(*cues))
    assert len(_texts(out)) == 19 and credit not in _texts(out) and len(removed) == 1


def test_an_srt_without_ads_comes_back_as_the_same_string():
    text = _srt(*_body(10))
    out, removed = strip_ad_cues(text)
    assert out is text and removed == []


@pytest.mark.parametrize("text", [
    "1\r\n00:00:01,000 --> 00:00:02,000\r\nHello.\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\nBye.\r\n",
    "1\n00:00:01,000 --> 00:00:02,000\nHello.",                       # no final newline
    "\n\n1\n00:00:01,000 --> 00:00:02,000\nHello.\n\n\n\n2\n00:00:03,000 --> 00:00:04,000\nBye.\n\n",
    "",
    "not an srt at all",
], ids=["crlf", "no-final-newline", "odd-blank-lines", "empty", "unparseable"])
def test_input_that_changes_nothing_is_never_recomposed(text):
    out, removed = strip_ad_cues(text)
    assert out is text and removed == []


def test_credit_cues_are_dropped_the_rest_renumbered_and_the_removals_reported():
    text = _srt((0, 1, "Sync & corrections by nickone\nwww.addic7ed.com"), *_body(8)[1:],
                (8, 9, "Captioned by Jo"))
    out, removed = strip_ad_cues(text)

    subs = list(srt.parse(out))
    assert [sub.index for sub in subs] == list(range(1, 8))
    assert _texts(out) == [f"Line number {i}." for i in range(1, 8)]
    assert len(removed) == 3
    assert removed[0].startswith("Sync & corrections by nickone [credit:") and "addic7ed" in removed[1]
    assert removed[2] == "Captioned by Jo [credit:captioning]"


def test_a_tail_is_cut_and_only_the_cut_text_is_reported():
    text = _srt((0, 1, "Hello there."), (1, 2, "What happened <b>Ripped By someuser</b>"), *_body(8)[2:])
    out, removed = strip_ad_cues(text)

    assert _texts(out)[1] == "What happened"
    assert removed == ["Ripped By someuser [tail:ripped_by]"]


def test_an_all_caps_ripper_credit_is_reported_from_the_edge_cues_but_not_from_the_middle():
    last = _srt(*_body(10), (10, 11, "RIPPED BY XYZ"))
    out, removed = strip_ad_cues(last)
    assert _texts(out) == [f"Line number {i}." for i in range(10)]
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]

    first = _srt((0, 1, "WHAT HAPPENED RIPPED BY XYZ"), *_body(12)[1:])
    out, removed = strip_ad_cues(first)
    assert _texts(out)[0] == "WHAT HAPPENED"
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]

    mid = _srt(*_body(5), (5, 6, "RIPPED BY XYZ"), (6, 7, "WHAT HAPPENED RIPPED BY XYZ"), *_body(13)[7:])
    assert strip_ad_cues(mid) == (mid, [])


@pytest.mark.parametrize("order", ["credit first", "credit last"])
def test_a_cue_dropped_by_the_all_caps_ripper_tail_does_not_seed_a_name_list_run(order):
    pair = [(10, 11, "RIPPED BY XYZ"), (10, 11, "GET OUT, NOW")]
    text = _srt(*_body(10), *(pair if order == "credit first" else pair[::-1]))
    out, removed = strip_ad_cues(text)

    assert _texts(out) == [f"Line number {i}." for i in range(10)] + ["GET OUT, NOW"]
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]


@pytest.mark.parametrize("order", ["credit first", "credit last"])
def test_a_contact_beside_an_all_caps_credit_is_left_and_a_same_timed_cue_is_kept(order):
    """The caps cut is applied last and removes only the credit: the contact line stays, as it did
    before the rule, and the cue next to it is never judged as a credit run."""
    pair = [(0, 1, "ripper@example.com\nRIPPED BY XYZ"), (0, 1, "GET OUT, NOW")]
    out, removed = strip_ad_cues(_srt(*(pair if order == "credit first" else pair[::-1]), *_body(12)[2:]))

    kept = ["ripper@example.com", "GET OUT, NOW"]
    assert _texts(out) == (kept if order == "credit first" else kept[::-1]) + [
        f"Line number {i}." for i in range(2, 12)]
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]


def test_at_track_level_the_all_caps_pass_skips_a_cut_cue_and_does_not_rejudge_the_rest():
    cut = _srt(*_body(10), (10, 11, "HE GOT RIPPED BY WOLVES Ripped By someuser"))
    out, removed = strip_ad_cues(cut)
    assert _texts(out)[-1] == "HE GOT RIPPED BY WOLVES"
    assert removed == ["Ripped By someuser [tail:ripped_by]"]

    text = "SYNC BY GPS BEFORE YOU HEAD OUT THIS MORNING"
    out, removed = strip_ad_cues(_srt(*_body(10), (10, 11, f"{text} RIPPED BY XYZ")))
    assert _texts(out)[-1] == text
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]


def test_an_all_caps_credit_cue_still_joins_the_credit_run_of_a_same_timed_credit():
    """The credit run sees the cue as it was written: it is dropped as a run member, exactly as
    without the all-caps rule, and JANE ROE goes with it."""
    out, removed = strip_ad_cues(_srt((0, 1, "Subtitles by"), (0, 1, "JANE ROE\nRIPPED BY XYZ"), *_body(12)[2:]))

    assert _texts(out) == [f"Line number {i}." for i in range(2, 12)]
    assert removed == ["Subtitles by [credit:subtitles_by]", "JANE ROE RIPPED BY XYZ [track:credit_run]"]


def test_the_title_case_ripper_credit_at_the_edge_keeps_its_own_label():
    text = _srt(*_body(10), (10, 11, "What happened Ripped By someuser"))
    out, removed = strip_ad_cues(text)
    assert _texts(out)[-1] == "What happened"
    assert removed == ["Ripped By someuser [tail:ripped_by]"]


def test_timing_text_and_every_other_cue_survive_the_recompose():
    text = _srt((0, 1, "Subtitles by Jo"), (3, 5, "<i>Keep me.</i>"), (7, 9, "- Two\n- lines"), *_body(14)[10:])
    out, _ = strip_ad_cues(text)

    kept = list(srt.parse(out))
    assert [(s.start.total_seconds(), s.end.total_seconds()) for s in kept[:2]] == [(3, 5), (7, 9)]
    assert [s.content for s in kept[:2]] == ["<i>Keep me.</i>", "- Two\n- lines"]


def test_a_contact_cue_goes_at_the_edge_but_the_same_cue_mid_track_stays():
    edge = _srt((0, 1, "jane.doe89@example.com"), *_body(12)[1:])
    mid = _srt(*_body(6), (6, 7, "jane.doe89@example.com"), *_body(12)[7:])

    assert "jane.doe89" not in strip_ad_cues(edge)[0]
    assert strip_ad_cues(mid)[0] is mid


def test_a_language_label_as_the_final_cue_is_removed_and_reported_but_stays_mid_track():
    last = _srt(*_body(10), (10, 11, "-- English --"))
    out, removed = strip_ad_cues(last)
    assert _texts(out) == [f"Line number {i}." for i in range(10)]
    assert removed == ["-- English -- [edge:language_label]"]

    mid = _srt(*_body(5), (5, 6, "-- English --"), *_body(13)[6:])
    assert strip_ad_cues(mid) == (mid, [])


@pytest.mark.parametrize("label_first", [True, False], ids=["label-first", "label-last"])
@pytest.mark.parametrize("at_end", [True, False], ids=["last-cues", "first-cues"])
def test_a_dropped_language_label_seeds_no_credit_run_and_a_same_timed_spoken_cue_survives(label_first, at_end):
    pair = [(100.0, 101.0, "-- English --"), (100.0, 101.0, "English")] if at_end else \
        [(0.0, 1.0, "-- English --"), (0.0, 1.0, "English")]
    if not label_first:
        pair.reverse()
    body = [(10.0 + i, 11.0 + i, f"Line number {i}.") for i in range(8)]
    out = [c[2] for c in clean_track(body + pair if at_end else pair + body)]
    texts = [c[2] for c in body]
    assert out == (texts + ["English"] if at_end else ["English"] + texts)


def test_a_label_in_a_cue_with_a_question_leaves_the_cue_and_the_answer_to_it_alone():
    # the cue holds other text, so it is no label cue: it comes back as it is, and the bare
    # address after it still answers its question
    body = [(i * 10.0, i * 10 + 1.0, f"Line {i}.") for i in range(3)]
    ask = [(30.0, 31.0, "-- English --\nWhere should I send it?"), (32.0, 33.0, "alice@example.com")]
    tail = [(40.0, 41.0, "Thanks.")]
    assert CuePos(3, 6).at_edge and CuePos(4, 6).at_edge
    cues = body + ask + tail
    assert clean_track(cues) == cues


def test_dropping_a_label_cue_never_changes_what_the_next_cue_sees():
    body = [(i * 10.0, i * 10 + 1.0, f"Line {i}.") for i in range(4)]
    label = [(40.0, 41.0, "-- English --")]
    ask = [(42.0, 43.0, "Where should I send it?"), (44.0, 45.0, "alice@example.com")]
    assert CuePos(4, 7).at_edge
    assert [c[2] for c in clean_track(body + label + ask)] == [c[2] for c in body + ask]


def test_a_label_cue_between_a_question_and_a_bare_address_leaves_the_address_judged_as_before():
    # Pinned from the code before the label rule (loaded from git HEAD): it kept the question and
    # the label cue and dropped the address, which no longer follows the question. The label rule
    # drops the label cue and nothing else, so the address is still judged against the label cue
    # (not the question) and is dropped as a bare contact.
    body = [(i * 10, i * 10 + 1, f"Line {i}.") for i in range(4)]
    cues = body + [(40, 41, "Where should I send it?"), (42, 43, "-- English --"), (44, 45, "alice@example.com")]
    assert all(CuePos(i, 7).at_edge for i in (4, 5, 6))
    before = ["Line 0.", "Line 1.", "Line 2.", "Line 3.", "Where should I send it?", "-- English --"]
    assert [c[2] for c in clean_track([(float(a), float(b), t) for a, b, t in cues])] == before[:-1]

    out, removed = strip_ad_cues(_srt(*cues))
    assert _texts(out) == before[:-2] + ["Where should I send it?"]
    assert removed == ["-- English -- [edge:language_label]", "alice@example.com [edge:bare_contact]"]


def test_the_neighbour_rules_work_on_parsed_timings():
    text = _srt((0, 1, "Hello."), (1, 2, "Captioning sponsored by\n20th CENTURY FOX TELEVISION"),
                (2, 3, "Brought to you by the\nVOLKSWAGEN Sign Then Drive\nevent, where you can"),
                (3, 4, "drive away in any new\n2012 VW for practically\njust your signature."),
                (4, 5, "See you later."), *_body(12)[5:])
    out, removed = strip_ad_cues(text)

    assert _texts(out)[:2] == ["Hello.", "See you later."]
    assert len(removed) == 4 and all(r.endswith("[track:sponsor_ad]") for r in removed[2:])


def test_a_track_left_with_only_zero_length_cues_is_left_as_it_is():
    """`srt.compose` skips cues that start when they end: the track would come out with none."""
    text = _srt((0, 1, "Subtitles by Jo"), (5, 5, "Zero length."))
    out, removed = strip_ad_cues(text)
    assert out is text and removed == []

    out, removed = strip_ad_cues(_srt((0, 1, "Subtitles by Jo"), (5, 5, "Zero length."), (7, 8, "Visible.")))
    assert _texts(out) == ["Visible."] and len(removed) == 1


def test_a_track_made_only_of_ads_is_left_as_it_is():
    text = _srt((0, 1, "Subtitles by Jo"), (1, 2, "www.addic7ed.com"))
    out, removed = strip_ad_cues(text)
    assert out is text and removed == []


# --- strip_ad_events: the ASS/SSA level ---

_ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 640

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour
Style: Default,Arial,20,&H00FFFFFF

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _ass(*events, head=_ASS_HEAD, nl="\n"):
    """An ASS file from `(start, end, text)` events (or a ready `Dialogue:`/`Comment:` line)."""
    lines = [e if isinstance(e, str) else f"Dialogue: 0,0:00:{e[0]:02d}.00,0:00:{e[1]:02d}.50,Default,,0,0,0,,{e[2]}"
             for e in events]
    return head.replace("\n", nl) + nl.join(lines) + nl


def _dialogue_texts(text):
    return [ln.split(",", 9)[9] for ln in text.splitlines() if ln.startswith("Dialogue:")]


def _ass_body(n):
    return [(i + 10, i + 11, f"Line number {i}.") for i in range(n)]


def test_an_ass_file_without_ads_comes_back_as_the_same_string():
    text = _ass(*_ass_body(8))
    out, removed = strip_ad_events(text)
    assert out is text and removed == []


def test_an_ad_event_is_dropped_and_every_other_byte_of_the_file_is_kept():
    ad = (1, 2, "{\\an8}Sync & corrections by nickone\\Nwww.addic7ed.com")
    body = _ass_body(8)
    text = _ass(ad, *body, "Comment: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,note, with commas")
    out, removed = strip_ad_events(text)

    assert out == _ass(*body, "Comment: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,note, with commas")
    assert len(removed) == 2 and removed[0].startswith("Sync & corrections by nickone [credit:")


def test_an_event_that_starts_with_a_drawing_and_goes_on_with_dialogue_is_never_lost():
    """Converting to SRT drops such an event whole; the native filter never rewrites it."""
    mixed = "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\p1}m 0 0 l 50 0 50 50 0 50{\\p0}Hello there, friend."
    text = _ass((1, 2, "Sync & corrections by nickone\\Nwww.addic7ed.com"), mixed, *_ass_body(8))
    out, _ = strip_ad_events(text)

    assert mixed in out.splitlines() and "addic7ed" not in out
    assert _dialogue_texts(out)[0].startswith("{\\p1}m 0 0") and len(_dialogue_texts(out)) == 9


def test_a_credit_tail_is_cut_from_an_event_and_its_break_is_written_back_as_N():
    text = _ass((1, 2, "Hello there.\\NWhat happened Ripped By someuser"), *_ass_body(8))
    out, removed = strip_ad_events(text)

    assert _dialogue_texts(out)[0] == "Hello there.\\NWhat happened"
    assert removed == ["Ripped By someuser [tail:ripped_by]"]


def test_an_all_caps_credit_is_cut_from_an_event_and_a_contact_beside_it_is_left():
    text = _ass((1, 2, "WHAT HAPPENED\\NRIPPED BY XYZ"), *_ass_body(8))
    out, removed = strip_ad_events(text)
    assert _dialogue_texts(out)[0] == "WHAT HAPPENED"
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]

    text = _ass((1, 2, "ripper@example.com\\NRIPPED BY XYZ"), (1, 2, "GET OUT, NOW"), *_ass_body(8))
    out, removed = strip_ad_events(text)
    assert _dialogue_texts(out) == ["ripper@example.com", "GET OUT, NOW"] + [f"Line number {i}." for i in range(8)]
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]

    text = _ass((1, 2, "Subtitles by"), (1, 2, "JANE ROE\\NRIPPED BY XYZ"), *_ass_body(8))
    out, removed = strip_ad_events(text)
    assert _dialogue_texts(out) == [f"Line number {i}." for i in range(8)]
    assert removed[-1] == "JANE ROE RIPPED BY XYZ [track:credit_run]"


def test_any_markup_beside_a_label_keeps_the_cue():
    # which markup is real depends on the format: braces are visible text in WebVTT, "<i>" in ASS
    for kept in ("{\\an8}-- English --", "-- English -- {\\server\\share}", "-- English {\\i1}--", "<i>-- English --</i>"):
        text = _srt((0, 1, kept), *_body(12)[1:])
        assert strip_ad_cues(text) == (text, [])
        ass = _ass((1, 2, kept), *_ass_body(8))
        assert strip_ad_events(ass) == (ass, [])


def test_soft_breaks_count_as_line_breaks_and_unrelated_events_keep_theirs():
    text = _ass((1, 2, "Captioned by Jo\\nWe have to go."), (3, 4, "Soft\\nbreak stays."), *_ass_body(6))
    out, _ = strip_ad_events(text)
    assert _dialogue_texts(out)[:2] == ["We have to go.", "Soft\\nbreak stays."]


def test_events_are_judged_in_start_order_and_typesetting_does_not_count_as_a_cue():
    """The edge rules look at the first/last cues of the track: signs without words are no cues,
    and a file that lists its events out of order is read by time."""
    sign = "Dialogue: 0,0:00:00.10,0:00:09.00,Default,,0,0,0,,{\\pos(5,5)}♪"
    late_ad = (60, 61, "jane.doe89@example.com")
    text = _ass(late_ad, sign, sign, sign, *_ass_body(8), (0, 1, "Hello."))
    out, removed = strip_ad_events(text)
    assert "jane.doe89" not in out and len(removed) == 1 and out.count(sign) == 3


def test_crlf_line_endings_are_kept():
    text = _ass((1, 2, "Subtitles by Jo"), *_ass_body(6), nl="\r\n")
    out, _ = strip_ad_events(text)
    assert out == _ass(*_ass_body(6), nl="\r\n")


@pytest.mark.parametrize("text", [
    "",
    "not an ass file",
    _ASS_HEAD.replace("[Events]", "[Other]") + "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Subtitles by Jo\n",
    _ASS_HEAD.replace("Effect, Text", "Text, Effect") + "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,Subtitles by Jo,\n",
    _ass("Comment: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Subtitles by Jo"),
    _ass((1, 2, "{\\p1}m 0 0 l 9 9{\\p0}Subtitles by Jo")),
    _ass((1, 2, "Subtitles by Jo"), (3, 4, "www.addic7ed.com")),                    # nothing but ads
    _ass((1, 2, "x" * (MAX_CUE_CHARS + 1)), (3, 4, "Subtitles by Jo")),            # an event over the bound
    _ass("Dialogue: 0,not a time,0:00:02.00,Default,,0,0,0,,Subtitles by Jo", (3, 4, "Hello.")),
], ids=["empty", "not-ass", "no-events-section", "text-not-last", "comment-only", "drawing-only",
        "only-ads", "junk-event", "unparseable-time"])
def test_an_ass_file_it_cannot_judge_safely_comes_back_unchanged(text):
    out, removed = strip_ad_events(text)
    assert out is text and removed == []


def test_a_spoken_url_in_an_ass_event_survives():
    text = _ass((1, 2, "Visit www.example.com."), (3, 4, "He got ripped by a bear."), *_ass_body(6))
    out, removed = strip_ad_events(text)
    assert out is text and removed == []


# --- strip_ad_vtt: the WebVTT level ---

_VTT_HEAD = "WEBVTT\nKind: captions\n\nNOTE Subtitles by Jo, kept: it is a comment\n\nSTYLE\n::cue { color: yellow }\n\n"


def _vtt(*cues, head=_VTT_HEAD, nl="\n"):
    """A WebVTT file from cue blocks: `(identifier or None, start, end, settings or None, payload)`
    or a ready block string."""
    blocks = []
    for c in cues:
        if isinstance(c, str):
            blocks.append(c)
            continue
        ident, a, b, settings, payload = c
        timing = f"00:00:{a:02d}.000 --> 00:00:{b:02d}.500" + (f" {settings}" if settings else "")
        blocks.append("\n".join(([ident] if ident else []) + [timing, payload]))
    return (head + "\n\n".join(blocks) + "\n").replace("\n", nl)


def _vtt_body(n, first=10):
    return [(f"c{i}", first + i, first + i, "line:90% align:start", f"<v Bob>Line number {i}.") for i in range(n)]


def test_a_webvtt_file_without_ads_comes_back_as_the_same_string():
    text = _vtt(*_vtt_body(8))
    out, removed = strip_ad_vtt(text)
    assert out is text and removed == []


def test_an_ad_cue_is_dropped_with_its_identifier_and_settings_and_every_other_byte_is_kept():
    ad = ("intro", 1, 2, "line:80% align:start", "<v Bob>Sync &amp; corrections by <i>nickone</i>\nwww.addic7ed.com")
    body = _vtt_body(8)
    out, removed = strip_ad_vtt(_vtt(ad, *body))

    assert out == _vtt(*body)                     # the NOTE (a credit-looking comment), STYLE and settings stay
    assert len(removed) == 2 and removed[0].startswith("Sync &amp; corrections by nickone [credit:")


def test_a_credit_inside_cue_tags_is_recognised_and_a_tail_is_cut_from_the_payload_alone():
    text = _vtt((None, 1, 2, "position:10%", "<c.yellow>Captioned by Jo</c>"),
                ("x", 3, 4, "align:left", "<i>Hello there.</i>\n<c.cyan>What happened Ripped By someuser</c>"),
                *_vtt_body(8))
    out, removed = strip_ad_vtt(text)

    assert out == _vtt(("x", 3, 4, "align:left", "<i>Hello there.</i>\n<c.cyan>What happened</c>"), *_vtt_body(8))
    assert removed[-1] == "Ripped By someuser [tail:ripped_by]"


def test_an_all_caps_credit_is_cut_from_a_cue_payload_and_the_rest_of_the_file_is_kept():
    text = _vtt(("x", 1, 2, "align:left", "<i>WHAT HAPPENED</i>\n<c.cyan>RIPPED BY XYZ</c>"), *_vtt_body(8))
    out, removed = strip_ad_vtt(text)

    assert out == _vtt(("x", 1, 2, "align:left", "<i>WHAT HAPPENED</i>"), *_vtt_body(8))
    assert removed == ["RIPPED BY XYZ [tail:ripped_by_caps]"]


def test_braces_in_a_webvtt_cue_are_text_so_a_label_beside_them_is_not_a_label_cue():
    body = _vtt_body(8)
    text = _vtt(("l", 1, 2, None, "-- English --\n{What did she say?}"), *body)
    assert strip_ad_vtt(text) == (text, [])

    for visible in ("-- English -- {What did she say?}", "-- English -- {\\server\\share}", "-- English {\\i1}--",
                    "{\\server\\share} -- English --", "{\\an8}-- English --"):
        inline = _vtt(("l", 1, 2, None, visible), *body)
        assert strip_ad_vtt(inline) == (inline, [])

    out, removed = strip_ad_vtt(_vtt(("l", 1, 2, None, "-- English --"), *body))
    assert out == _vtt(*body) and removed == ["-- English -- [edge:language_label]"]
    for tagged in ("<c.yellow>-- English --</c>", "<i>-- English --</i>"):   # markup keeps the line, as in native ASS
        text = _vtt(("l", 1, 2, None, tagged), *body)
        assert strip_ad_vtt(text) == (text, [])


def test_a_cue_without_an_identifier_and_crlf_line_endings_are_handled():
    text = _vtt((None, 1, 2, None, "Subtitles by Jo"), *_vtt_body(6), nl="\r\n")
    out, _ = strip_ad_vtt(text)
    assert out == _vtt(*_vtt_body(6), nl="\r\n")


def test_cues_are_judged_in_start_order_and_the_edge_rules_count_cues_with_words_only():
    late_ad = ("z", 60, 61, None, "jane.doe89@example.com")
    sign = (None, 1, 9, None, "♪")
    out, removed = strip_ad_vtt(_vtt(late_ad, sign, sign, sign, *_vtt_body(8), (None, 0, 1, None, "Hello.")))
    assert "jane.doe89" not in out and len(removed) == 1 and out.count("♪") == 3


def test_a_header_with_a_byte_order_mark_is_not_a_cue():
    text = "﻿" + _vtt((None, 1, 2, None, "Subtitles by Jo"), *_vtt_body(6))
    out, _ = strip_ad_vtt(text)
    assert out == "﻿" + _vtt(*_vtt_body(6))


@pytest.mark.parametrize("text", [
    "",
    "not a webvtt file",
    "WEBVTT\n\nNOTE\nSubtitles by Jo\n",
    _vtt((None, 1, 2, None, "Subtitles by Jo"), (None, 3, 4, None, "www.addic7ed.com")),     # nothing but ads
], ids=["empty", "not-vtt", "no-cues", "only-ads"])
def test_a_webvtt_file_it_cannot_judge_safely_comes_back_unchanged(text):
    out, removed = strip_ad_vtt(text)
    assert out is text and removed == []


def test_a_webvtt_with_a_cue_over_the_bound_comes_back_unchanged_credit_beside_it_included():
    """Like an SRT text with a junk line (and unlike a junk event of an ASS file): nothing is scanned."""
    text = _vtt((None, 1, 2, None, "Subtitles by Jo"), (None, 3, 4, None, "x" * (MAX_CUE_CHARS + 1)), *_vtt_body(6))
    out, removed = strip_ad_vtt(text)
    assert out is text and removed == []



def test_a_webvtt_cue_over_the_bound_in_short_lines_comes_back_unchanged_quickly():
    """Many short lines of unmatched braces: each under the line bound, the cue over the cue bound."""
    junk = "\n".join(["{" * 900] * 200)
    text = _vtt((None, 1, 2, None, "Subtitles by Jo"), (None, 3, 4, None, junk), *_vtt_body(6))
    started = time.monotonic()
    out, removed = strip_ad_vtt(text)
    assert out is text and removed == []
    assert time.monotonic() - started < 2

def test_a_spoken_url_or_a_credit_looking_word_in_a_webvtt_cue_survives():
    text = _vtt((None, 1, 2, None, "Visit www.example.com."), (None, 3, 4, None, "He got ripped by a bear."),
                *_vtt_body(6))
    out, removed = strip_ad_vtt(text)
    assert out is text and removed == []
