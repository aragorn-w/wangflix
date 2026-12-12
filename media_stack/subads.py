"""Deterministic filter for third-party ad and credit text in subtitle cues.

    clean_cue(text, pos=None) -> str | None
    clean_track(cues)         -> list of (start, end, text)
    strip_ad_cues(srt_text)   -> (new srt text, removed texts)
    strip_ad_events(ass_text) -> (new ass text, removed texts)
    strip_ad_vtt(vtt_text)    -> (new webvtt text, removed texts)

Subtitle sites, rippers, sync teams, caption agencies and subtitle authors insert promo and
credit cues ("Sync & corrections by X", "www.addic7ed.com", "Captioned by Y", e-mail
addresses). This module removes them without touching dialogue: a character who says a URL
or an e-mail address out loud keeps the line.

clean_cue returns None to drop the whole cue, otherwise the cleaned text, which is the very
same string object when nothing matched. It works per LINE of the cue on the markup-free text
(<i>, <b>, <font>, {\\an8} are ignored for matching and kept in the output). `pos` (CuePos)
switches on the generic URL/e-mail rules, which only fire in the first/last EDGE cues of a
track; without it only the curated rules run.

Line rules
  TAIL   credit appended to dialogue ("what happened Ripped By someuser"): cut only the tail,
         keep the dialogue. The all-caps form ("RIPPED BY SOMEUSER") is applied last, only to a
         first/last EDGE cue the other rules left unchanged, on its last non-blank line and
         only when that whole line is upper case; it removes just the matched tail text, so it
         never changes what the other rules see.
  LABEL  curated credit phrase at the start of a line, or a named promo site / agency /
         uploader anywhere in it: drop the line and the continuation lines under it (credits
         wrap: "Captioned by" / "Soundwriters"). A named site or address inside a question, or
         inside a spoken sentence ("The files are on The Pirate Bay.", "Email me at
         support@opensubtitles.org."), is a mention, at any position: see `_spoken`. A sentence
         that carries explicit promo or credit wording ("... become VIP member to remove all ads
         from www.OpenSubtitles.org") is not.
  WEAK   "By NICK", "Improved by X", "Translation": dropped only beside a LABEL line (when
         everything above the label is credit-like too) or, in an edge cue, beside a
         URL/e-mail/handle, because dialogue contains "created by God", "by who?".
  EDGE   a line that is only a URL or e-mail, in the first/last EDGE cues.

clean_track adds the two rules that need the neighbouring cue: the sponsor block that follows
a broadcast "Captioning sponsored by" credit (contiguous in time with it), and a name list that
shares the exact timing of a dropped credit cue. A bare contact cue that answers a question in
the cue before it ("Where should I send it?" / "jane@example.com") is dialogue and stays, even
when the address is a named site's.

Last of all, a first/last EDGE cue that no other rule changed and that is made only of ripper
language labels ("-- English --", "== ESPAÑOL ==": one language name, nothing else, between two
runs of 2+ decoration characters) is dropped whole. It seeds no credit run and moves no neighbour.
Known residual: a label that shares its cue with any other text, or carries a qualifier ("-- English
SDH --") or any markup ("<i>-- English --</i>", "{\\an8}-- English --"), stays.

Known residual: a spoken sentence wrapped so that a line starts with "uploaded by NAME" and
names a promo site ("You can see it was\nuploaded by John to RARBG.") loses that line, because
a credit line also starts that way. No such dialogue occurs in the surveyed subtitles.
Likewise the all-caps tail rule is applied last, only to an edge cue the other rules left
unchanged and only on its last non-blank line when that line is all upper case, so shouted
dialogue that ends a first/last cue without punctuation ("HE GOT RIPPED BY WOLVES" becomes "HE
GOT") loses its end, and an all-caps credit placed above dialogue in the same cue, or beside a
credit another rule cut, is not caught, and a ripper's contact line next to such a credit is
left in place; mid-track all-caps tails stay because they read like shouted dialogue.

The patterns are deliberately narrow: each named site, agency or nick is a proper noun that
rarely occurs in dialogue (and then in a sentence, which the `_spoken` guard keeps), and every
generic rule is gated by position or by a neighbouring credit. Widen one only with a test that
shows the dialogue it must not touch. The known cost of the guards: a short spoken fragment that
is only a site's name or address ("- The Pirate Bay.", "Visit thepiratebay.org.") still reads as
a credit.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import srt

EDGE = 3  # generic contact rules apply to the first/last EDGE cues of a track


@dataclass(frozen=True)
class CuePos:
    index: int  # 0-based position in the track
    count: int  # number of cues in the track

    @property
    def at_edge(self) -> bool:
        return self.index < EDGE or self.index >= self.count - EDGE


_LEADING = re.compile(r"[\W_]*")  # decoration before a credit: "- ", "~ ", "=", "<<", quotes


def _lead(plain: str) -> str:
    """`plain` without its leading decoration (linear; a `[\\W_]*` prefix in each regex is not)."""
    m = _LEADING.match(plain)
    return plain[m.end():] if m else plain


D = r"\s?\.\s?"    # garbled credits pad dots: "ydy. com", "crazy4tv. Com"
AMP = r"&(?:amp;)?"  # WebVTT (and HTML-made SRT) write the "&" of "Sync & corrections" as an entity

# Proper nouns that name a promo site, uploader, caption agency or subtitle team. None of
# them occurs in dialogue.
_NAMED = {
    "site:addic7ed": r"addic7ed|addicted" + D + r"com",
    "site:opensubtitles": r"open-?subtitles?",
    "site:other_subtitle": r"sub-?scene|podnapisi|titlovi|tvsubtitles|yifysubtitles|subs4free|subf2m|"
                           r"subtitulos" + D + r"es|subdl" + D + r"com|osdb" + D + r"link",
    "site:yify_psa_misc": r"yify|yts" + D + r"(?:mx|am|lt|ag|to|me)\b|psarips|crazy4tv|movieddl|1000fr|southparknews",
    "site:torrent": r"rarbg|torrentgalaxy|1337x|thepiratebay|pirate\s?bay|\beztv\b|\bettv\b|limetorrents|"
                    r"nyaa" + D + r"si",
    "site:ydy_ytet": r"(?:sfile)?ydy" + D + r"com|ytet(?:" + D + r"org|\b)|yyets",
    "agency:wgbh_soundwriters": r"\bwgbh\b|media access group|soundwriters|point" + D + r"360\b|sd[il1] media group|"
                                r"\bvitac\b|national captioning institute|caption colorado|"
                                r"roundabout entertainment|axium digital",
    "nick:subtitler": r"explosiveskull|\banoxmous\b",
    "credit:sync_and_correct": r"\bsync(?:ed|hed)?\s*(?:" + AMP + r"|and|\+)\s*correct(?:ed|ions?)\b",
}
NAMED_RE = re.compile("|".join(f"(?P<{k.replace(':', '__')}>{v})" for k, v in _NAMED.items()), re.I)

# Credit labels, anchored at the start of a line. STRONG ones are never dialogue, even when
# a wrapped sentence puts them at the start of line 2. FIRST ones ("sync by", "corrected by",
# "translated by") count only on the first text line of a cue, when it is short, because a
# wrapped line "fixed by staring at a lake." or "sync by GPS." looks identical.
_ART = r"(?!\s+(?:the|a|an|my|his|her|our|their|this|that|these|those|your|its|some|any|no)\b)"
_BY = r"by\b" + _ART
_V1 = r"(?:re-?)?(?:syn(?:c|ced|ched|chronized|chronised|ch)?|correct(?:ed|ions?))"
_V2 = _V1 + r"|fix(?:ed)?|edits?|tim(?:ed|ing)"
_SYNC = r"(?:re-?)?syn(?:c|ced|ched)?"
_CONN = r"(?:\s*(?:" + AMP + r"|[+,])\s*|\s+(?:and\s+)?)"  # non-empty: words can only be split at a connector (no exponential backtracking)
_STRONG = {
    "credit:captioning": r"(?:closed\s+)?caption(?:ed|ing|s)\b\s*(?:(?:enhanced|improved|optimi[sz]ed)\s+)?"
                         r"(?:by\b|made\s+possible|sponsored|provided|paid\s+for|funded|courtesy|:)",
    "credit:subtitles_by": r"sub(?:title)?s?\s+(?:(?:made|provided|created|edited|translated|synced|corrected|fixed|"
                           r"downloaded|encoded|ripped|optimi[sz]ed|enhanced|improved|supplied)\s+)?(?:by|from)\b|"
                           r"subtitled\s+by\b",
    "credit:subtitle_translation": r"subtitles?\s+(?:translation|translator|timing|editing|editor|credits?)\b",
}
CHEVRON_RE = re.compile(r"^[ \t\-~=*#_]*>{2,}\s*[\w.-]+\s*<{2,}\W*$")  # uploader nick: >>>>nick<<<<<
_FIRST = {
    "credit:sync_by": r"(?:%s)(?:%s(?:%s))*\s*%s|"
                      r"(?:fix(?:ed)?|corrected|corrections?)%s(?:%s)(?:%s(?:%s))*\s*%s"
                      % (_SYNC, _CONN, _V2, _BY, _CONN, _SYNC, _CONN, _V2, _BY),
    "credit:sync_colon": r"%s(?:%s(?:correct\w*|edits?))*\s*:" % (_SYNC, _CONN),
    "credit:resync": r"re-?sync(?:ed|hronized|hronised)?\s+(?:by\b|for\b|(?:web-?dl|blu-?ray|hdtv|web-?rip|bd-?rip|dvd-?rip|\d{3,4}p)\b)",
    "credit:corrected_by": (r"(?:corrected|corrections?)\s+%s|clean(?:ed)?\s+(?:and|" + AMP
                            + r")\s+correct(?:ed|ions?)\s+%s") % (_BY, _BY),
    "credit:encoded_by": r"(?:created\s+and\s+)?(?:re-?)?encoded\s+%s" % _BY,
    "credit:ocr_by": r"ocr(?:'?d|ed)?\b[\w ,'-]{0,30}?\b%s" % _BY,
    "credit:transcript_translated": r"(?:transcript(?:ion)?|transcribed|translat(?:ed|ion))\s*(?:%s|:)" % _BY,
    "credit:timing_proofread": r"(?:timing|timed|proof-?read(?:ing)?|subrip(?:ped)?)\s+(?:and\s+\w+\s+)?%s" % _BY,
}
STRONG_RE = re.compile("(?:" + "|".join(f"(?P<{k.replace(':', '__')}>{v})" for k, v in _STRONG.items()) + ")", re.I)
FIRST_RE = re.compile("(?:" + "|".join(f"(?P<{k.replace(':', '__')}>{v})" for k, v in _FIRST.items()) + ")", re.I)

# Credits only when corroborated by a LABEL line or an edge contact (see module doc).
_WEAK = [
    r"by\b" + _ART + r"\s+[\w.-]+(?:\s+[\w.-]+)?\W*$",
    r"(?:improved|enhanced|edited|created|uploaded|posted|made|shared|presented|provided|subtitled|"
    r"translated|resynced?|synced|fixed|reviewed|checked|optimi[sz]ed|corrected)\b[^\n]{0,40}?\bby\b" + _ART,
    r"creator\s*:",
    r"(?:translation(?:\s+check)?|quality\s+check)\W*$",
    r"support\s+us\b[^\n]{0,30}?\bvip\s+member\b",   # "Support us and become VIP member" / "to remove all ads from ..."
]
WEAK_RE = re.compile("(?:" + "|".join(f"(?:{p})" for p in _WEAK) + ")", re.I)

# Credit appended to dialogue, cut from the credit to the end of the line: (regex, edge_only).
# Case-sensitive "Ripped By" (title case, as every credit seen in practice) and one nick token
# that does not end in punctuation, so "He got ripped by a bear." and "Ripped by bears." stay.
TAIL_RES = {
    "tail:ripped_by": (re.compile(r"[ \t]{0,3}(?:[-\u2013][ \t]{0,3})?\bRipped By\s+\w(?:[\w.-]*\w)?\s*$"), False),
    "tail:handle_email": (re.compile(r"[ \t]{0,3}@\w+[ \t]{0,3}\|[ \t]{0,3}\\?[\w.+-]+@[\w-]+(?:\.[\w-]+)+\s*$"), True),  # "@handle | \mail@x.com"
}

# All-caps "RIPPED BY NICK": not in TAIL_RES, because it is applied last (`_caps_pass`) so that it
# never changes what another rule sees. Only on the last non-blank line of a first/last EDGE cue
# the other rules left unchanged, and only when that whole line is upper case (`_caps_kinds`),
# since mid-track it reads like shouted dialogue, and it skips an article or possessive ("RIPPED
# BY THE WOLVES" stays). Case-sensitive uppercase, same nick token as "Ripped By".
CAPS_RIPPED_RE = re.compile(r"[ \t]{0,3}(?:[-\u2013][ \t]{0,3})?\bRIPPED BY(?i:" + _ART
                            + r")\s+\w(?:[\w.-]*\w)?\s*$")

UPLOADER_TAG_RE = re.compile(r"[\w-]+(?:\.[\w-]+)*\.torrents?\W*$", re.I)  # "Some.uploader.torrents"
TITLE_CARD_RE = re.compile(r"^\W*\*[^*]{1,40}\*\W*$")  # "*Show title*" branding beside a credit

_TLD = (r"com|org|net|to|io|me|cc|tv|info|ws|se|ru|mx|lt|link|xyz|ag|club|site|online|us|co|"
        r"gov|uk|edu|biz|eu|de|fr|es|pl|app|ly|am|tk|si")
URL_RE = re.compile(r"(?:https?://\S+|www\.\S+|[\w-]+(?:\.[\w-]+)*\.(?:" + _TLD + r")\b(?:/\S*)?)", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
HANDLE_RE = re.compile(r"(?<!\w)@\w{3,}")

SPEAKER_RE = re.compile(r"^\s*(?:[-\u2013\u2014]|>>|\[|\()")  # new speaker / sound cue: never a continuation

# SRT/HTML markup, ASS overrides and WebVTT cue tags (class, voice, language, ruby, timestamps)
_TAG_RE = re.compile(r"</?(?:i|b|u|s|em|strong|font|c|v|lang|ruby|rt|rp)(?=[\s/>.])[^>]*>"
                     r"|<\d+:\d\d(?::\d\d)?\.\d{3}>|\{[^}]*\}", re.I)
_EMPTY_PAIR_RE = re.compile(r"<(\w+)[^>]*>(?:\s|\{[^}]*\})*</\1>")
_ASS_LEAD_RE = re.compile(r"^(?:\{[^}]*\})+")
_AN_RE = re.compile(r"\{[^}]*\\an\d[^}]*\}")


def _plain(line: str) -> tuple[str, list[int]]:
    """Markup-free text of a line and, per plain char, its index in `line`."""
    out: list[str] = []
    idx: list[int] = []
    pos = 0
    for m in _TAG_RE.finditer(line):
        out.extend(line[pos:m.start()])
        idx.extend(range(pos, m.start()))
        pos = m.end()
    out.extend(line[pos:])
    idx.extend(range(pos, len(line)))
    return "".join(out), idx


def _has_text(plain: str) -> bool:
    return re.search(r"\w", plain) is not None


# Bounds on junk input: the longest of 1.9M real cues has 398 characters and 245 per line, while
# several rules (the URL search, the markup scans) are quadratic in the length they are given.
MAX_CUE_CHARS = 1000                # a longer cue is not dialogue (nor a credit): it is left as it is
MAX_CONTACT_TOKEN = MAX_CUE_CHARS   # a longer token is no address


def _has_contact(plain: str) -> bool:
    """A URL, e-mail address or handle in the line. None of them contains whitespace, so each
    token is searched alone, and one longer than MAX_CONTACT_TOKEN is no address."""
    return any(len(tok) <= MAX_CONTACT_TOKEN
               and (URL_RE.search(tok) or EMAIL_RE.search(tok) or HANDLE_RE.search(tok))
               for tok in plain.split())


_SENTENCE_END_RE = re.compile(r"[.!?][\"')\]]*\s*$")
_QUESTION_END_RE = re.compile(r"\?[\"')\]]*\s*$")


def _sentence(plain: str) -> bool:
    """At least 6 words, or at least 4 that end in sentence punctuation."""
    words = sum(1 for w in plain.split() if _has_text(w))
    return words >= 6 or (words >= 4 and _SENTENCE_END_RE.search(plain) is not None)


def _asks(plain: str) -> bool:
    """The line ends in a question mark. Credits never ask."""
    return _QUESTION_END_RE.search(plain) is not None


# Advertisement and credit wording that a spoken sentence does not have. On a line that names a
# site it lifts the `_spoken` guard at any position and whatever the length: what the unguarded
# rules do with such a line is to drop it, and this never drops anything else. The "created by"
# kind counts only when the text starts with it ("Created and Encoded by X of YIFY"): inside a
# sentence it is how a character says it ("You can see it was uploaded by my brother to RARBG.").
_PROMO = (
    r"^[\W_]*(?:created|encoded|ripped|uploaded|presented)\s+(?:and\s+(?:re-?)?encoded\s+)?by\b",
    r"\bthe\s+best\s+\d{3,4}p\b",                  # "... The Best 720p/1080p/3d movies with ..."
    r"\bvip\s+member",                              # "Support us and become VIP member to
    r"\bremove\s+(?:all\s+)?(?:the\s+)?ads\b",       #  remove all ads from www.OpenSubtitles.org"
    r"\bsupport\s+us\b",
    r"\brate\s+this\s+subtitle",                    # "Please rate this subtitle at ..."
)
_PROMO_RE = re.compile("|".join(_PROMO), re.I)


def _spoken(plain: str) -> bool:
    """Reads as a spoken sentence rather than a credit (see `_sentence`) and has no promo or credit
    wording (`_PROMO_RE`). Credits are fragments ("Downloaded from RARBG"), so a site named inside
    a sentence ("The files are on The Pirate Bay.") is being talked about, and so is an address a
    character says ("Email me at support@opensubtitles.org."): an address alone is not evidence of a
    credit, in the first/last EDGE cues either."""
    return _sentence(plain) and _PROMO_RE.search(plain) is None


def _wrapped_sentence(plains: list[str]) -> bool:
    """A cue that is ONE spoken sentence wrapped over lines ("I found all of them on" / "The
    Pirate Bay."): no line before the last ends a sentence or opens a new speaker."""
    return (len(plains) > 1
            and not any(_SENTENCE_END_RE.search(p) for p in plains[:-1])
            and not any(SPEAKER_RE.match(p) for p in plains[1:])
            and _spoken(" ".join(plains)))


def _bare_contact(plain: str) -> bool:
    """The whole line is a URL/e-mail plus decoration, with no sentence punctuation."""
    s = plain.strip(" \t-\u2013\u2014~=*|<>()[]\u266a\"'_")
    if not s or s[-1] in ".!?,;:" or " " in s:
        return False
    return bool(URL_RE.fullmatch(s) or EMAIL_RE.fullmatch(s))


# A ripper's language label ("-- English --"): ONE language name between runs of 2+ decoration
# characters on BOTH sides, with only spaces around it. Nothing else may be on the line (no
# qualifier: "-- English SDH --" and "-- English (laughs) --" are kept), so no sentence punctuation
# can occur, and "English", "- English -" or "[in English]" never match.
_LANGUAGES = (
    r"english|spanish|espa[nñ]ol|french|fran[cç]ais|german|deutsch|italian|italiano|"
    r"portuguese|portugu[eê]s|dutch|nederlands|swedish|svenska|norwegian|norsk|danish|dansk|"
    r"finnish|suomi|polish|polski|czech|[cč]e[sš]tina|hungarian|magyar|romanian|rom[aâ]n[aă]|"
    r"greek|ελληνικά|turkish|t[uü]rk[cç]e|russian|русский|ukrainian|українська|arabic|العربية|"
    r"hebrew|עברית|hindi|हिन्दी|japanese|日本語|korean|한국어|chinese|中文|indonesian|malay|"
    r"bahasa\s+(?:indonesia|melayu)|thai|ไทย|vietnamese|ti[eế]ng\s+vi[eệ]t"
)
_LABEL_DECORATION = r"[-=~*#_]{2,}"
_LANGUAGE_LABEL_RE = re.compile(
    _LABEL_DECORATION + r"\s*(?:" + _LANGUAGES + r")\s*" + _LABEL_DECORATION, re.I)
MAX_LANGUAGE_LABEL = 60   # the longest label is far shorter; this bounds the work per line


def _language_label(line: str) -> bool:
    """The whole line, as written, is a decorated language label (see `_LANGUAGE_LABEL_RE`)."""
    s = line.strip()
    return len(s) <= MAX_LANGUAGE_LABEL and _LANGUAGE_LABEL_RE.fullmatch(s) is not None


def _short(plain: str) -> bool:
    """Credit-shaped: at most 10 words and no ; or ? (credits end in "Enjoy!" but never ask); the
    `;` of an `&amp;` entity does not count."""
    return len(plain.split()) <= 10 and not re.search(r"[;?]", plain.replace("&amp;", "&"))


def _credit_like(plain: str) -> bool:
    """A name or short label: at most 6 words and no terminal sentence punctuation."""
    return len(plain.split()) <= 6 and not re.search(r"[.!?]\s*$", plain)


def _name_like(plain: str) -> bool:
    """A person's name or a role label: credit-like, not a speaker line, every word capitalised."""
    return (_credit_like(plain) and not SPEAKER_RE.match(plain)
            and all(w[0].isupper() or not w[0].isalpha() for w in plain.split()))


def _line_kind(plain: str, edge: bool, zone: bool, wrapped: Callable[[], bool] = lambda: False
               ) -> tuple[str, list[tuple[int, int]], str]:
    """(kind, cut spans, rule name); kind is 'cut' | 'label' | 'drop' | 'keep'. A named site in
    a question, or in a spoken sentence (the line itself, or the cue when `wrapped()` says it is
    one sentence wrapped over lines), is mentioned, not credited."""
    body = _lead(plain)
    m = CHEVRON_RE.match(plain) or STRONG_RE.match(body) or (FIRST_RE.match(body) if zone and _short(plain) else None)
    if m:
        return "label", [], (m.lastgroup or "credit:chevron_nick").replace("__", ":")
    named = NAMED_RE.search(plain)
    if named and (_asks(plain) or _spoken(plain) or wrapped()):
        named = None
    for name, (rx, edge_only) in TAIL_RES.items():
        t = rx.search(plain) if (edge or not edge_only) else None
        # a tail that holds the named nick ("Hi Ripped By explosiveskull") is cut, not the whole line
        if t and (not named or (t.start() <= named.start() and named.end() <= t.end())):
            return "cut", [(t.start(), t.end())], name
    if named:
        return "label", [], (named.lastgroup or "?").replace("__", ":")
    if UPLOADER_TAG_RE.match(body):
        return "drop", [], "tag:torrent_uploader"
    if edge and not SPEAKER_RE.match(plain) and _bare_contact(plain):
        return "drop", [], "edge:bare_contact"
    return "keep", [], ""


def _caps_kinds(plains: list[tuple[str, list[int]]], edge: bool
                ) -> tuple[list[str], list[list[tuple[int, int]]], list[str]]:
    """`_classify` for the caps-only mode: every line is kept except the all-caps ripper tail on
    the last non-blank line of an edge cue, when that whole line is upper case. A line that names
    a known nick or site is left alone: the normal pass kept it, so it was judged to be spoken."""
    kinds = ["keep"] * len(plains)
    spans: list[list[tuple[int, int]]] = [[] for _ in plains]
    names = [""] * len(plains)
    last = max((i for i, (p, _) in enumerate(plains) if p.strip()), default=-1)
    plain = plains[last][0] if last >= 0 else ""
    # strictly upper case: a titlecase letter ("\u01c5") or a lowercase one is not
    if edge and not NAMED_RE.search(plain) and plain == plain.upper() and plain != plain.lower():
        t = CAPS_RIPPED_RE.search(plain)
        if t:
            kinds[last], spans[last], names[last] = "cut", [(t.start(), t.end())], "tail:ripped_by_caps"
    return kinds, spans, names


def _classify(text: str, pos: CuePos | None, caps_only: bool = False) -> tuple[
        list[str], list[tuple[str, list[int]]], list[str], list[list[tuple[int, int]]], list[str]]:
    lines = re.split(r"\r?\n", text)
    edge = pos is not None and pos.at_edge
    plains = [_plain(ln) for ln in lines]
    if caps_only:
        cut_kinds, cut_spans, cut_names = _caps_kinds(plains, edge)
        return lines, plains, cut_kinds, cut_spans, cut_names
    weak = [bool(WEAK_RE.match(_lead(p)) or TITLE_CARD_RE.match(p)) for p, _ in plains]
    # "zone" = may start a credit: every line above is a title card or a weak credit line
    # ("*Show title*", "Improved by NICK"). "first" rules (sync by, corrected by, ...) need it.
    zone: list[bool] = []
    clear = True
    for w in weak:
        zone.append(clear)
        clear = clear and w
    kinds: list[str] = []
    spans: list[list[tuple[int, int]]] = []
    names: list[str] = []
    one_sentence: list[bool] = []     # computed once, and only if a line names a site

    def credit_shaped(j: int) -> bool:
        body = _lead(plains[j][0])
        return weak[j] or bool(CHEVRON_RE.match(plains[j][0]) or STRONG_RE.match(body)
                               or (FIRST_RE.match(body) and _short(plains[j][0])))

    def wrapped() -> bool:
        # a cue with a credit line in it ("Subtitles created by" / "Roundabout Inc.") is no sentence
        if not one_sentence:
            one_sentence.append(not any(credit_shaped(j) for j in range(len(plains)))
                                and _wrapped_sentence([p for p, _ in plains]))
        return one_sentence[0]

    for i, (p, _) in enumerate(plains):
        k, sp, nm = _line_kind(p, edge, zone[i], wrapped)
        kinds.append(k)
        spans.append(sp)
        names.append(nm)
    # a credit whose "by" wrapped onto the next line: "Corrected & synched" / "by SomeNick. Enjoy!"
    for i in range(len(lines) - 1):
        if zone[i] and kinds[i] == kinds[i + 1] == "keep":
            head = _lead(plains[i][0])
            joined = head + " " + plains[i + 1][0]
            m = STRONG_RE.match(joined) or (FIRST_RE.match(joined) if _short(joined) else None)
            if m and m.end() > len(head):
                nm = (m.lastgroup or "?").replace("__", ":")
                kinds[i], names[i], kinds[i + 1], names[i + 1] = "label", nm, "drop", nm

    # A bare URL/e-mail only counts when it is the whole cue: a spoken URL can wrap onto its
    # own line ("Welcome to\nexample-movie.com --").
    if any(n == "edge:bare_contact" for n in names):
        if any(k == "keep" and _has_text(p) for k, (p, _) in zip(kinds, plains)):
            kinds = ["keep" if n == "edge:bare_contact" else k for k, n in zip(kinds, names)]

    drop = "corroborated:weak_or_continuation"
    if "label" in kinds:
        lab = kinds.index("label")
        # above the label: only when every line above is credit-like too ("By NICK" / "Improved by NICK")
        if all(kinds[i] != "keep" or weak[i] for i in range(lab)):
            for i in range(lab):
                if kinds[i] == "keep":
                    kinds[i], names[i] = "drop", drop
        # below the label: wrapped credit text up to the first line that is a speaker or a sentence
        for i in range(lab + 1, len(lines)):
            if kinds[i] != "keep":
                continue
            if SPEAKER_RE.match(plains[i][0]) or not _credit_like(plains[i][0]):
                break
            kinds[i], names[i] = "drop", drop
    elif edge:
        # one line that is both a weak credit and a contact: "Creator: J.D. Roe (facebook.com/J.D.Roe)"
        for i, (p, _) in enumerate(plains):
            if kinds[i] == "keep" and WEAK_RE.match(_lead(p)) and not TITLE_CARD_RE.match(p) and _has_contact(p):
                kinds[i], names[i] = "drop", drop
    return lines, plains, kinds, spans, names


def _balance(lines: list[str]) -> list[str]:
    """Close <i>/<b>/<u> spans that lost their closing line (innermost first), and re-open
    spans whose opening line was removed."""
    stack: list[str] = []
    stray: list[str] = []
    for m in re.finditer(r"<(/?)([ibu])\b[^>]*>", "\n".join(lines), re.I):
        tag = m.group(2).lower()
        if not m.group(1):
            stack.append(tag)
        elif tag in stack:
            del stack[len(stack) - 1 - stack[::-1].index(tag):]
        else:
            stray.append(tag)
    if stack:
        lines[-1] += "".join(f"</{t}>" for t in reversed(stack))
    if stray:
        k = _ASS_LEAD_RE.match(lines[0])
        end = k.end() if k else 0
        lines[0] = lines[0][:end] + "".join(f"<{t}>" for t in reversed(stray)) + lines[0][end:]
    return lines


def _clean(text: str, pos: CuePos | None, caps_only: bool = False
           ) -> tuple[str | None, list[tuple[str, str]]]:
    """`clean_cue` plus what it removed: (rule name, markup-free removed text) per removed line
    or cut fragment. `caps_only` runs just the all-caps ripper tail (see `_caps_pass`)."""
    lines, plains, kinds, spans, names = _classify(text, pos, caps_only)
    if all(k == "keep" for k in kinds):
        return text, []
    nl = "\r\n" if "\r\n" in text else "\n"
    out: list[str] = []
    removed: list[tuple[str, str]] = []
    lost_ass = ""
    for i, ln in enumerate(lines):
        k = kinds[i]
        if k == "keep":
            out.append(ln)
            continue
        if k == "cut":
            gone = {plains[i][1][j] for a, b in spans[i] for j in range(a, b)}
            new = "".join(c for j, c in enumerate(ln) if j not in gone)
            while _EMPTY_PAIR_RE.search(new):
                new = _EMPTY_PAIR_RE.sub("", new)
            new = new.rstrip()
            if _has_text(_plain(new)[0]):
                out.append(new)
                removed.append((names[i], _plain("".join(ln[j] for j in sorted(gone)))[0].strip()))
                continue
        removed.append((names[i], plains[i][0].strip()))
        if not out and not lost_ass:
            m = _AN_RE.search(ln)  # keep the position override of a removed first line
            lost_ass = m.group(0) if m else ""
    if not any(_has_text(_plain(ln)[0]) for ln in out):
        return None, removed  # nothing but music notes / punctuation left
    if lost_ass and not _AN_RE.search("\n".join(out)):
        out[0] = lost_ass + out[0]
    return nl.join(_balance(out)), removed


def _caps_pass(text: str, pos: CuePos | None) -> tuple[str | None, list[tuple[str, str]]]:
    """The all-caps "RIPPED BY NICK" tail: applied last, to a first/last EDGE cue that no other rule
    touched, and only on its last non-blank line. It removes the matched tail text and nothing
    else (a cue left with no text is dropped); no rule is judged again on what is left."""
    if pos is None or not pos.at_edge:
        return text, []
    return _clean(text, pos, caps_only=True)


def _label_pass(text: str, pos: CuePos | None) -> tuple[str | None, list[tuple[str, str]]]:
    """A first/last EDGE cue made only of language labels (`_language_label`) is dropped whole. It
    is a whole-cue rule applied last, like `_caps_pass`: a label next to any other text is left
    alone, and a dropped label cue seeds no credit run and changes what no neighbour sees. A line is
    judged exactly as written, with no markup removed (not through `_plain`): which markup is real
    depends on the format ("{...}" is visible text in WebVTT, "<i>" in ASS), and a cue does not say
    which it came from. Only a line blank as written is skipped, so a line with any other text, or
    any markup, keeps the cue."""
    if pos is None or not pos.at_edge:
        return text, []
    labels = [ln.strip() for ln in re.split(r"\r?\n", text) if ln.strip()]
    if labels and all(_language_label(ln) for ln in labels):
        return None, [("edge:language_label", ln) for ln in labels]
    return text, []


def _final_pass(text: str, pos: CuePos | None) -> tuple[str | None, list[tuple[str, str]]]:
    """What is applied last, to a first/last EDGE cue no other rule changed: the all-caps ripper
    tail, then a cue of language labels only. The two never apply to the same cue (a cue the first
    changes is not made only of labels)."""
    new, removed = _caps_pass(text, pos)
    return (new, removed) if new != text else _label_pass(text, pos)


def clean_cue(text: str, pos: CuePos | None = None) -> str | None:
    """Remove inserted credit/promo lines or fragments from one cue's text."""
    new = _clean(text, pos)[0]
    return _final_pass(text, pos)[0] if new == text else new


# --------------------------------------------------------------- track level
_SPONSOR_CREDIT_RE = re.compile(r"caption(?:ing|ed)?\s+(?:sponsored|made\s+possible|paid)", re.I)
# A broadcaster's sponsor ad that follows its "Captioning sponsored by" credit: tier 1 may
# start it (directly after the credit), tier 2 continues it (directly after a tier 1/2 cue).
_SPONSOR_AD1_RE = re.compile(r"brought\s+to\s+you\s+by|sign\s+then\s+drive|fox\s+broadcasting|20th\s+century\s+fox|"
                             r"volkswagen\s+jetta|das\s+auto", re.I)
_SPONSOR_AD2_RE = re.compile(r"where\s+you\s+can|drive\s+away\s+in|in\s+any\s+new|\d{4}\s+vw|just\s+your\s+signature|"
                             r"\bvw\b", re.I)
# "Translation    Jane Roe" beside "Subtitle Timing    John Doe": a credit run.
_ROLE_RE = re.compile(r"^\W*(?:translation(?:\s+check)?|quality\s+check|subtitle\s+(?:timing|editing))\s*(?:\s{2,}\S.*)?$", re.I)
RUN_GAP_S = 6.0  # max gap between cues of one credit run
SPONSOR_GAP_S = 1.0  # max gap between the cues of a sponsor block: broadcast captions run back to back
SPONSOR_MAX_WORDS = 20  # the longest real sponsor cue has 15


def _answers_a_question(cues: list[tuple[float, float, str]], res: list[str | None], i: int) -> bool:
    """Cue `i` follows, within RUN_GAP_S, a kept dialogue cue that ends in "?" or ":" ("Where
    should I send it?"): what comes next is the answer, however much it looks like a contact."""
    if i == 0 or res[i - 1] != cues[i - 1][2] or len(cues[i - 1][2]) > MAX_CUE_CHARS:
        return False
    if cues[i][0] - cues[i - 1][1] > RUN_GAP_S:
        return False
    plain = " ".join(_plain(ln)[0] for ln in cues[i - 1][2].split("\n")).rstrip()
    return plain.endswith(("?", ":"))


def _sponsor_shaped(plain: str) -> bool:
    return len(plain.split()) <= SPONSOR_MAX_WORDS and "?" not in plain


def _track(cues: Iterable[tuple[float, float, str]]) -> tuple[
        list[str | None], list[list[tuple[str, str]]]]:
    """Per cue: the cleaned text or None if the cue is dropped (neighbour rules included), and
    what was removed from it."""
    cues = list(cues)
    n = len(cues)
    res: list[str | None] = []
    removed: list[list[tuple[str, str]]] = []
    sponsor = 0  # 1 right after a sponsor credit, 2 right after a sponsor ad cue
    for i, (s, e, t) in enumerate(cues):
        if len(t) > MAX_CUE_CHARS:
            res.append(t)
            removed.append([])
            sponsor = 0
            continue
        new, rem = _clean(t, CuePos(i, n))
        if rem and all(_bare_contact(text) for _, text in rem) and _answers_a_question(cues, res, i):
            new, rem = t, []
        plain = " ".join(_plain(ln)[0] for ln in t.split("\n"))
        if new != t and _SPONSOR_CREDIT_RE.search(plain):
            sponsor = 1
        elif (new == t and sponsor and s - cues[i - 1][1] <= SPONSOR_GAP_S and _sponsor_shaped(plain)
              and (_SPONSOR_AD1_RE.search(plain) or (sponsor == 2 and _SPONSOR_AD2_RE.search(plain)))):
            new, sponsor = None, 2
            rem = [("track:sponsor_ad", plain.strip())]
        else:
            sponsor = 0
        res.append(new)
        removed.append(rem)

    # A cue next to a dropped cue joins its credit run when it has the exact timing of that cue
    # (a name list in the first/last EDGE cues) or is a role label, and reads like a name/label.
    todo = [i for i, r in enumerate(res) if r is None]
    while todo:
        j = todo.pop()
        for i in (j - 1, j + 1):
            if not 0 <= i < n or res[i] != cues[i][2] or len(cues[i][2]) > MAX_CUE_CHARS:
                continue
            lines = [_plain(ln)[0] for ln in cues[i][2].split("\n")]
            gap = cues[i][0] - cues[j][1] if i > j else cues[j][0] - cues[i][1]
            same_timing = (cues[i][0], cues[i][1]) == (cues[j][0], cues[j][1])
            name_list = same_timing and CuePos(i, n).at_edge and all(_name_like(p) for p in lines)
            role = gap <= RUN_GAP_S and _ROLE_RE.match(lines[0]) and all(_name_like(p) for p in lines[1:])
            if name_list or role:
                res[i] = None
                removed[i] = [("track:credit_run", " ".join(p.strip() for p in lines))]
                todo.append(i)

    # Last, and only on a cue nothing else touched, so that no other rule (nor a neighbour) ever
    # sees a cue the all-caps tail has edited or a label cue has dropped.
    for i, r in enumerate(res):
        if r is not None and r == cues[i][2] and len(r) <= MAX_CUE_CHARS and CuePos(i, n).at_edge:
            res[i], more = _final_pass(r, CuePos(i, n))
            removed[i].extend(more)
    return res, removed


def track_results(cues: Iterable[tuple[float, float, str]]) -> list[str | None]:
    """Per cue: the cleaned text, or None if the cue is dropped (neighbour rules included)."""
    return _track(cues)[0]


def clean_track(cues: Iterable[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    """clean_cue over a track of (start, end, text) plus the neighbour rules."""
    cues = list(cues)
    return [(s, e, r) for (s, e, _), r in zip(cues, track_results(cues)) if r is not None]


# --------------------------------------------------------------- SRT level
def strip_ad_cues(srt_text: str) -> tuple[str, list[str]]:
    """Remove ad/credit cues and fragments from an SRT: `(new text, removed)`, `removed` being
    one `"<text> [<rule>]"` per removed line or cut fragment, for logging.

    Cues left empty are dropped and the rest renumbered. Input that changes nothing comes back
    as the same string (no recompose, so byte-identical). Unparseable input, and a track that
    would be left without a cue (every cue an ad, or only zero-length ones besides), also come
    back unchanged: an emptied track is worse than an ad. So does a text with a line longer than
    MAX_CUE_CHARS (junk, and the SRT parser is quadratic on one), and a cue that long is skipped."""
    if any(len(line) > MAX_CUE_CHARS for line in srt_text.splitlines()):
        return srt_text, []
    try:
        subs = list(srt.parse(srt_text))
    except srt.SRTParseError:
        return srt_text, []
    results, removals = _track(
        (sub.start.total_seconds(), sub.end.total_seconds(), sub.content) for sub in subs)
    if all(new == sub.content for new, sub in zip(results, subs)):
        return srt_text, []
    kept = []
    removed: list[str] = []
    for sub, new, rem in zip(subs, results, removals):
        removed.extend(f"{text} [{rule}]" for rule, text in rem)
        if new is not None:
            sub.content = new
            kept.append(sub)
    composed = srt.compose(kept)
    if not composed.strip():   # compose skips zero-length cues: nothing but those is left
        return srt_text, []
    return composed, removed


# --------------------------------------------------------------- ASS/SSA level
_ASS_SECTION_RE = re.compile(r"^\s*\[([^\]]*)\]\s*$")
_ASS_TIME_RE = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})[.:](\d+)\s*$")
_ASS_DRAWING_RE = re.compile(r"\\p[1-9]")   # drawing mode: the text of such an event is vector data
_ASS_BREAK_RE = re.compile(r"\\[Nn]")


def _ass_seconds(stamp: str) -> float | None:
    m = _ASS_TIME_RE.match(stamp)
    if not m:
        return None
    h, mi, sec, frac = m.groups()
    return int(h) * 3600 + int(mi) * 60 + int(sec) + int(frac) / 10 ** len(frac)


def strip_ad_events(ass_text: str) -> tuple[str, list[str]]:
    """`strip_ad_cues` for an ASS/SSA file: `(new text, removed)`, the same rules over the text of
    its `Dialogue:` events. Only the events that hold an ad are touched (dropped, or their text
    cut as for an SRT cue); the header, styles, `Comment:` lines, drawings and every other event
    stay as they were, byte for byte, which converting to SRT cannot promise. `\\N` and `\\n`
    count as line breaks, an edited event is written back with `\\N`, and events are judged in
    start-time order whatever their order in the file. Unchanged input, a file without a
    parseable `[Events]` section whose `Text` field comes last, one with a line over
    MAX_CUE_CHARS in an event, and a result that would drop every event all come back unchanged."""
    lines = ass_text.splitlines(keepends=True)
    fields: list[str] | None = None
    in_events = False
    # (line number, start, end, text, offset of the text in the line)
    events: list[tuple[int, float, float, str, int]] = []
    for n, raw in enumerate(lines):
        body = raw.rstrip("\r\n")
        section = _ASS_SECTION_RE.match(body)
        if section:
            in_events = section.group(1).strip().lower() == "events"
            continue
        if not in_events:
            continue
        key, _, value = body.partition(":")
        key = key.strip().lower()
        if key == "format":
            fields = [f.strip().lower() for f in value.split(",")]
        elif key == "dialogue" and fields and fields[-1] == "text" and "start" in fields and "end" in fields:
            parts = value.lstrip().split(",", len(fields) - 1)
            if len(parts) != len(fields):
                continue
            start = _ass_seconds(parts[fields.index("start")])
            end = _ass_seconds(parts[fields.index("end")])
            text = parts[-1]
            if start is None or end is None or _ASS_DRAWING_RE.search(text) or len(text) > MAX_CUE_CHARS:
                continue
            events.append((n, start, end, text, len(body) - len(text)))
    if not events:
        return ass_text, []
    # Events with no word in them (typesetting, blank lines) take no part, so they do not count
    # towards "the first/last cues of the track" either.
    spoken = [e for e in events if _has_text(_plain(_ASS_BREAK_RE.sub("\n", e[3]))[0])]
    spoken.sort(key=lambda e: e[1])   # stable: file order among equal start times
    cues = [(e[1], e[2], _ASS_BREAK_RE.sub("\n", e[3])) for e in spoken]
    results, removals = _track(cues)
    if all(r is None for r in results):
        return ass_text, []
    removed: list[str] = []
    for (n, _s, _e, text, offset), new, rem in zip(spoken, results, removals):
        removed.extend(f"{what} [{rule}]" for rule, what in rem)
        if new is None:
            lines[n] = ""
        elif new != _ASS_BREAK_RE.sub("\n", text):
            raw = lines[n]
            tail = raw[len(raw.rstrip("\r\n")):]
            lines[n] = raw[:offset] + new.replace("\r\n", "\n").replace("\n", "\\N") + tail
    return ("".join(lines), removed) if removed else (ass_text, [])


# --------------------------------------------------------------- WebVTT level
_VTT_TIMING_RE = re.compile(
    r"^[ \t]*(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})[ \t]+-->[ \t]+(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})(?:[ \t]|$)")
_VTT_NONCUE_RE = re.compile(r"^(?:NOTE|STYLE|REGION)(?:[ \t]|$)")


def _vtt_seconds(h: str | None, m: str, s: str, ms: str) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def strip_ad_vtt(vtt_text: str) -> tuple[str, list[str]]:
    """`strip_ad_cues` for a WebVTT file: `(new text, removed)`, the same rules over the payload of
    its cues. Only the cues that hold an ad are touched (dropped with their identifier and
    settings line, or their payload cut as for an SRT cue); the header, NOTE, STYLE and REGION
    blocks, and every other cue with its identifier and settings, stay as they were, byte for
    byte, which converting to SRT cannot promise. Cues are judged in start-time order; cues with
    no word in them take no part. Entities are not decoded: only the `&amp;` of the
    "Sync & corrections" credits is matched (`AMP`). Unchanged input, a file with a line over
    MAX_CUE_CHARS (not even scanned), and a result that would drop every cue come back unchanged."""
    lines = list(io.StringIO(vtt_text, newline=""))
    if any(len(ln.rstrip("\r\n")) > MAX_CUE_CHARS for ln in lines):
        return vtt_text, []   # junk, and the markup scans below are quadratic on one such line

    def blank(k: int) -> bool:
        return not lines[k].rstrip("\r\n")

    # (first line of the block, timing line, end of block (exclusive), start, end, text)
    cues: list[tuple[int, int, int, float, float, str]] = []
    a = 0
    while a < len(lines):
        if blank(a):
            a += 1
            continue
        b = a
        while b < len(lines) and not blank(b):
            b += 1
        lead = lines[a].rstrip("\r\n").lstrip("\ufeff")
        timing = next((k for k in (a, a + 1) if k < b and _VTT_TIMING_RE.match(lines[k].rstrip("\r\n"))), None)
        if timing is not None and not _VTT_NONCUE_RE.match(lead):
            m = _VTT_TIMING_RE.match(lines[timing].rstrip("\r\n"))
            assert m is not None
            text = "\n".join(ln.rstrip("\r\n") for ln in lines[timing + 1:b])
            if len(text) > MAX_CUE_CHARS:   # junk, like a long line: the markup scan is quadratic on it
                return vtt_text, []
            if _has_text(_plain(text)[0]):
                cues.append((a, timing, b, _vtt_seconds(*m.groups()[:4]), _vtt_seconds(*m.groups()[4:]), text))
        a = b
    if not cues:
        return vtt_text, []
    cues.sort(key=lambda c: c[3])   # stable: file order among equal start times
    results, removals = _track((c[3], c[4], c[5]) for c in cues)
    if all(r is None for r in results):
        return vtt_text, []
    removed: list[str] = []
    gone: set[int] = set()
    edited: dict[int, str] = {}   # first payload line -> its new text (with line endings)
    for (first, timing, end, _s, _e, text), new, rem in zip(cues, results, removals):
        removed.extend(f"{what} [{rule}]" for rule, what in rem)
        if new is None:
            k = end
            while k < len(lines) and blank(k):   # the blank lines that separated it from the next block
                k += 1
            gone.update(range(first, k))
        elif new != text:
            eol = lines[timing][len(lines[timing].rstrip("\r\n")):] or "\n"
            tail = lines[end - 1][len(lines[end - 1].rstrip("\r\n")):]
            edited[timing + 1] = eol.join(new.split("\n")) + tail
            gone.update(range(timing + 2, end))
    if not removed:
        return vtt_text, []
    return "".join(edited.get(k, ln) for k, ln in enumerate(lines) if k not in gone), removed
