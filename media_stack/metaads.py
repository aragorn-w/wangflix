"""Third-party ad and release-group text in an MKV's own header: the container title and track names.

    plan_metadata_cleanup(identified, tags, chapters) -> MetadataPlan     (pure)
    strip_metadata_ads(path, dry_run=False, before_write=None) -> MetadataResult

Release groups and indexers write their names into the container title and the track names of the
files they release, and into image attachments, hidden tags and chapter names. Jellyfin shows the title
and the names; the rest is only REPORTED, never edited. Subtitle text is `subads.py`'s job. The "ad
signal" of a tag value or a chapter name is `subads`'s URL, e-mail and named-site patterns plus `@handle`; that of a
track NAME is narrower (below).

What is edited (`plan_metadata_cleanup`), and nothing else:
  container title    always deleted (Jellyfin names an item from its metadata providers)
  video track names  always deleted (Jellyfin builds a descriptive title itself)
  audio, subtitle    ONLY A DEFINITE AD IS DELETED (`track_name_class`), and the ad signals of a NAME
  track names        are these three and nothing else: a URL with a scheme or `www.`, an e-mail
                     address of a strict shape (a local part that starts with a letter, a domain
                     whose last label is letters only: "2.0@44.1kHz" is a sample rate) and a release
                     group of `RELEASE_GROUPS` (whole word, any case, unless it is one of the track's own
                     language subtags: "BTM AAC" on a `btm` track). The matchers `subads` built for
                     subtitle TEXT (a bare domain, the named-site pattern), release-name patterns, credit
                     wording ("encoded by", "subs by") and `@handle`s misfire on short labels or
                     swallow role words ("Castellano.ES PGS", "YIFY-AD", "AAC 2.0 @VBR") and are not
                     used: every ad the library has is a group. Any other name
                     is KEPT: a name of the pipeline's, a commentary and a name of only words of
                     `NAME_WORDS` (languages, codecs, layouts, units, ... and, for that track alone, its own
                     Language and LanguageBCP47 subtags: "zh-Hant-TW SRT" on a `zh-Hant-TW` track)
                     silently, and a name with words that are none of these (no ad signal) with a
                     WARN ("unknown words, no ad signal"), so that the vocabulary never has to be
                     complete. An ad with a ROLE word (`ROLE_WORDS`: forced, sdh, dub, ...), or one
                     the pipeline classifies by its text, is rewritten to its allowed words
                     ("English Forced - YIFY" -> "English Forced"); and a name whose deletion or
                     rewrite would change what ANY of the pipeline's name classifiers
                     (`NAME_CLASSIFIERS`) says about it is kept as it is and reported ("kept for its
                     role")
A track's Name is also left alone, and reported, when a `TITLE` tag could reach that track: ffmpeg
shows such a tag in place of the Name (and under another key), so deleting or rewriting the Name, or
a tag deleted later, changes what the pipeline reads. "Could reach" is generous: a tag that names the
track's UID, UID 0 (all tracks), a UID that cannot be read, a TrackUID mixed with any other target (a
zero Attachment or Chapter UID included) or a target that is not one of the known ones. The tags are read the way
the pipeline reads them: `mkvextract` finds the Tags through the SeekHead, as ffprobe's matroskadec does, so what its
fast scan sees (and a file with a second, unindexed Tags element shows no more) is what the pipeline sees, and the
classifier parity of a name holds for both.

What is only reported, as a WARN: an attachment that is not a font (a cover image; fonts are kept
silently, ASS needs them), a hidden tag whose value has an ad signal or whose name is one release groups
use (`RELEASE_TEXT_TAGS`: COMMENT, GROUP, HANDLER_NAME but not an MP4 muxer's stock `SoundHandler`, an
orphan FILENAME/MIMETYPE, ...), a chapter name with an ad signal, a name kept for its role, a name with
unknown words, or one held back by a TITLE tag. ATTACHMENTS, TAGS AND CHAPTERS ARE NEVER WRITTEN: no `--delete-attachment`, no `--tags`,
no `--chapters`. Rewriting the tag block is what made earlier versions unsafe (target order, labels,
defaults, what ffmpeg lets win); deleting an attachment can leave a tag pointing at a UID that is not
there, and what a size-changing edit did to the media was the hardest thing to prove.

`strip_metadata_ads` applies the plan in place with ONE `mkvpropedit` call (`--edit info --delete
title`, `--edit track:=UID --delete name` or `--set name=`: header edits, no stream is rewritten) and
checks the result with a fresh read, every part through the open file. It edits only a file whose header
holds nothing but elements the editor is known to preserve (`_SAFE_TOP_LEVEL`, `_SAFE_CHILDREN`: what the
media library has, shown to survive a real edit); a file with any other element is left alone before any
write, because mkvpropedit silently drops some elements and leaves some CRC-32s stale. After the edit every
SeekHead entry before the first Cluster must still land on a top-level element with its ID, every one at or after it
must be identical (same SeekID, same SeekPosition; no walk through the Clusters), every CRC-32 a top-level element
had must be there and valid, and the Segment's declared size must be what it was. The header, everything before the
first Cluster, is compared as raw EBML (`_read_header`, `_verify_header`): every top-level element but
SeekHead, Void, Info and Tracks (Tags, Chapters, Attachments, a Cues element, anything else) byte for byte
and in the same order, the first Cluster where it was; Info and every TrackEntry child by child, recursively,
by element ID and value (integers as numbers, Void and CRC-32 aside, the order free), with the Title gone and
each planned Name gone or the planned one. That sees what `mkvmerge -J` and the exported XML do not: an
element mkvpropedit dropped (a Matroska v2 TrackTimestampScale), a CRC-32 replaced by a Void. Then every
attachment's name, type, UID and SHA-256 (`mkvextract attachments` into a private temp dir, before and
after), the tags and chapters as `mkvextract` prints them (for any that sit past the first Cluster), and the
media (`_media_before`): the size EXACTLY what it was and the SHA-256 of the file's tail (the last 64 MiB,
never before the first Cluster) identical. A header-only edit that keeps both cannot have truncated or moved
the media, and it reads at most 64 MiB. The modification time is put back after the edit (see
`_restore_times`); an edit whose time cannot be put back is a FAIL, because the file then looks new to
everything that keys on it.

An in-place edit changes every hard link of the file (a seeding torrent's payload, say), so a file
with more than one link is left alone, and so is a symlink. The edit is bound to the file that was
checked, not to the path: the file is opened once, its identity compared with what was read, and
mkvpropedit, the time restore and the read-back all work on that open file (`/proc/.../fd/N`), so a
file an *arr import puts at the path meanwhile is never touched; the path is checked once more
afterwards.

No edit may need mkvpropedit to MOVE an element: MKVToolNix 65 (issue #3338, fixed in 72.0.0) appends to the file again
and again when Info or Tracks must be relocated and the SeekHead entry needs more bytes. So every edit frees at least
`_MIN_SHRINK` bytes (a deletion always does; a rewrite that does not is not applied, and the name is kept with a WARN),
the executor refuses a plan that breaks the rule before any editor runs, and while mkvpropedit runs a watchdog reads the
size of the open file every 50 ms and kills it, with what it started, as soon as the file grew at all (a FAIL). The
editor's timeout is a minute. Every Seek entry, past the first Cluster too, is read once before the edit: the bytes
there must begin with its SeekID and the element must fit in the file, or the file is left alone.

The edit is uninterruptible (`hold_termination`): SIGTERM, SIGINT and SIGHUP wait, blocked, from the open of the
file until the read-back is done and the result is returned (the CLI holds them until its result line is logged),
and mkvpropedit is started ignoring them, so that the per-file flock this process holds is never released under a
writer, and an edited file is never left unverified by a signal.

Every tool run goes through `_run_tool` (mkvpropedit, whose own status is read, apart): only a status of 0 or 1
(warnings) is a success. A timeout, a status of 2 or more and a NEGATIVE status (killed by a signal) are failures,
and what such a run printed is never read. Before the edit a read that fails leaves the file alone (SKIP, nothing
written); after it, a FAIL.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from media_stack.audio import is_commentary_audio
from media_stack.mux import (
    ENG_DUB_TRACK_NAME, ENG_GENERATED_TRACK_NAME, ENG_TRACK_NAME, FORCED_TRACK_NAME, STATISTICS_TAGS,
)
from media_stack.probe import CONSOLIDATED_TAG, NORMALIZED_TAG
from media_stack.subads import EMAIL_RE, MAX_CUE_CHARS, NAMED_RE, URL_RE
from media_stack.subtitles import is_dub_track, is_forced_track, is_generated_track, is_sdh_track

# A handle: an @ not inside a word or another @, then a letter or underscore and at least two more word characters
# or dots (`@NAHOM`, `@some.one`). `@256kb/s` in "ENG EAC3 6ch @256kb/s" is a bit rate, not a handle.
_HANDLE_RE = re.compile(r"(?<![\w@])@[A-Za-z_][\w.]{2,}")
_WORD_RE = re.compile(r"(?i:tx3g)|[A-Za-z]+")          # `TX3G` is one word, the one label with a digit inside

# mkvpropedit and mkvextract read headers only, but a slow disk may need a while.
_EDIT_TIMEOUT_S = 60       # a header edit in place: a minute is generous
_EXTRACT_TIMEOUT_S = 120
# The tail of the file that is hashed before and after an edit (see `_media_before`).
_TAIL_BYTES = 64 * 1024 * 1024
_HASH_CHUNK = 4 * 1024 * 1024


def has_ad_signal(text: str) -> bool:
    """A URL, e-mail address, named promo site or release group, or `@handle` in `text`. The URL
    pattern is quadratic in what it is given, so text over `MAX_CUE_CHARS` (not a label, name or
    short comment) is not judged: callers decide what an unjudged text means."""
    if len(text) > MAX_CUE_CHARS:
        return False
    return bool(URL_RE.search(text) or EMAIL_RE.search(text) or NAMED_RE.search(text)
                or _HANDLE_RE.search(text))


# --- audio and subtitle track names ---

# Names the pipeline (or the tools it follows) writes: kept as they are.
PIPELINE_TRACK_NAMES = frozenset(n.casefold() for n in (
    ENG_TRACK_NAME, ENG_GENERATED_TRACK_NAME, ENG_DUB_TRACK_NAME, FORCED_TRACK_NAME,
    "English [CC]", "English (SDH)"))

# Every alphabetic token of a kept name is one of these (case-insensitive). A name made of them
# only describes the track; a release group's name or a title is not one of them.
NAME_WORDS = frozenset(w.casefold() for w in """
    english japanese korean chinese mandarin cantonese spanish castilian latin french german italian
    portuguese brazilian russian hindi tamil telugu arabic hebrew turkish dutch swedish norwegian
    danish finnish polish czech hungarian greek thai vietnamese indonesian malay filipino tagalog
    ukrainian romanian bulgarian croatian serbian slovak slovenian icelandic persian farsi bengali
    urdu catalan basque
    aac ac dd ddp eac e dolby digital plus truehd atmos dts hd ma x master audio opus flac pcm lpcm
    mp vorbis core es ex lossless
    mono stereo surround ch chan channel channels
    khz hz kbps mbps kb bit bits
    commentary director directors s descriptive description described dub dubbed dubtitle dubtitles
    original censored uncensored
    main feature compatibility track remix mix isolated score music effects international
    theatrical extended version signs songs forced full sdh cc hi generated
    subtitle subtitles closed caption captions hearing impaired dialogue only
    with and w vo us uk
""".split())

# Plain technical labels: the language codes a muxer or a ripper writes as a track name, and the subtitle
# formats. Keeping a technical label is the safe direction, so the codes are the WHOLE of ISO 639-2 (the
# three-letter codes, the bibliographic and the terminology forms: fre and fra, ger and deu, chi and zho, nob and
# nno, plus und, mul, mis and zxx) and ALL the two-letter ISO 639-1 codes, the ones that are also English words
# (it, no, is, he, to, or, as, ...) included: "IT AAC" and "NO PGS" are labels, not prose.
# SOURCE: the Library of Congress registry as shipped in Debian's iso-codes 4.9.0 (iso_639-2.json: 505 three-letter
# codes, 184 two-letter codes); the reserved range qaa-qtz is a range, not a code, and is not listed.
LANGUAGE_CODES_639_2 = frozenset("""
    aar abk ace ach ada ady afa afh afr ain aka akk alb ale alg alt amh ang anp apa ara arc arg arm arn arp
    art arw asm ast ath aus ava ave awa aym aze bad bai bak bal bam ban baq bas bat bej bel bem ben ber bho
    bih bik bin bis bla bnt bod bos bra bre btk bua bug bul bur byn cad cai car cat cau ceb cel ces cha chb
    che chg chi chk chm chn cho chp chr chu chv chy cmc cop cor cos cpe cpf cpp cre crh crp csb cus cym cze
    dak dan dar day del den deu dgr din div doi dra dsb dua dum dut dyu dzo efi egy eka ell elx eng enm epo
    est eus ewe ewo fan fao fas fat fij fil fin fiu fon fra fre frm fro frr frs fry ful fur gaa gay gba gem
    geo ger gez gil gla gle glg glv gmh goh gon gor got grb grc gre grn gsw guj gwi hai hat hau haw heb her
    hil him hin hit hmn hmo hrv hsb hun hup hye iba ibo ice ido iii ijo iku ile ilo ina inc ind ine inh ipk
    ira iro isl ita jav jbo jpn jpr jrb kaa kab kac kal kam kan kar kas kat kau kaw kaz kbd kha khi khm kho
    kik kin kir kmb kok kom kon kor kos kpe krc krl kro kru kua kum kur kut lad lah lam lao lat lav lez lim
    lin lit lol loz ltz lua lub lug lui lun luo lus mac mad mag mah mai mak mal man mao map mar mas may mdf
    mdr men mga mic min mis mkd mkh mlg mlt mnc mni mno moh mon mos mri msa mul mun mus mwl mwr mya myn myv
    nah nai nap nau nav nbl nde ndo nds nep new nia nic niu nld nno nob nog non nor nqo nso nub nwc nya nym
    nyn nyo nzi oci oji ori orm osa oss ota oto paa pag pal pam pan pap pau peo per phi phn pli pol pon por
    pra pro pus que raj rap rar roa roh rom ron rum run rup rus sad sag sah sai sal sam san sas sat scn sco
    sel sem sga sgn shn sid sin sio sit sla slk slo slv sma sme smi smj smn smo sms sna snd snk sog som son
    sot spa sqi srd srn srp srr ssa ssw suk sun sus sux swa swe syc syr tah tai tam tat tel tem ter tet tgk
    tgl tha tib tig tir tiv tkl tlh tli tmh tog ton tpi tsi tsn tso tuk tum tup tur tut tvl twi tyv udm uga
    uig ukr umb und urd uzb vai ven vie vol vot wak wal war was wel wen wln wol xal xho yao yap yid yor ypk
    zap zbl zen zgh zha zho znd zul zun zxx zza
""".split())
LANGUAGE_CODES_639_1 = frozenset("""
    aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs cu cv cy da de dv dz
    ee el en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik
    io is it iu ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg mh mi mk ml
    mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd
    se sg si sk sl sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi
    vo wa wo xh yi yo za zh zu
""".split())
LANGUAGE_CODES = LANGUAGE_CODES_639_2 | LANGUAGE_CODES_639_1
SUBTITLE_FORMATS = frozenset("""
    pgs sup srt ass ssa vobsub vob idx sub dvb dvbsub webvtt vtt tx3g subrip hdmv
""".split())
# Regional and variant labels: "Spanish (Latin America)", "Chinese (Traditional)", "Portuguese (Brazil)".
REGION_WORDS = frozenset("""
    latin america american latino castilian spain european brazil brazilian portugal canada canadian quebec france
    belgium swiss austria simplified traditional mandarin cantonese hong kong taiwan mainland uk us british australian
    international region dialect formal informal
""".split())
# Other plain descriptive and technical words found in the names of the media library that the planner would have
# deleted although they are labels (the vocabulary only decides what is kept SILENTLY now: a name with words that
# are not in it is kept and reported, `track_name_class`) ("English (United States)", "Surround Sound", "Main Movie", a bit rate cut short
# as "640 k" or "640 kbp", the disc source "USBD"/"JPBD", "DTSMA"), and the names of the main languages in other
# languages ("Anglais"). Accents are folded away before a name is read (`_fold`), so "Inglés" is "ingles".
DESCRIPTIVE_WORDS = frozenset("""
    united states kingdom sound movie usbd jpbd dtsma k kbp
    lc ad dvs latinoamerica latam iberian vbr cbr abr
    anglais japonais francais espagnol allemand italien portugais russe chinois coreen
    englisch japanisch franzosisch deutsch spanisch italienisch portugiesisch russisch chinesisch koreanisch
    ingles japones frances aleman espanol portugues ruso chino coreano
    inglese giapponese francese tedesco spagnolo portoghese russo cinese
""".split())
# "Czech (Czechia)", "Hindi (India)", "Norwegian Bokmal (Norway)": a language and the country it is spoken in, the
# way a locale is named. Every word of the English names of the countries and of the languages, so that a new
# release's labels do not need a new word each time. SOURCE: Debian's iso-codes 4.9.0, iso_3166-1.json (the name,
# common name and official name of each of the 249 countries) and iso_639-2.json (the name of each of the 486
# languages), split into words and folded; "turkiye" is the name the registry's edition does not have yet.
COUNTRY_WORDS = frozenset("""
    administrative afghanistan africa african aland albania algeria america american and andorra angola
    anguilla antarctica antigua arab arabia argentina argentine armenia aruba ascension australia austria
    azerbaijan bahamas bahrain bangladesh barbados barbuda barthelemy belarus belgium belize benin bermuda
    bhutan bissau bolivarian bolivia bonaire bosnia botswana bouvet brazil britain british brunei bulgaria
    burkina burundi cabo caicos caledonia cambodia cameroon canada cayman central chad chile china christmas
    city cocos colombia commonwealth comoros confederation congo cook costa cote croatia cuba cunha curacao
    cyprus czech czechia d da darussalam democratic denmark djibouti dominica dominican duchy dutch eastern
    ecuador egypt el emirates equatorial eritrea estonia eswatini ethiopia eustatius falkland faroe faso
    federal federated federation federative fiji finland france french futuna gabon gabonese gambia georgia
    germany ghana gibraltar grand great greece greenland grenada grenadines guadeloupe guam guatemala
    guernsey guiana guinea guyana haiti hashemite heard helena hellenic herzegovina holy honduras hong
    hungary iceland independent india indian indonesia iran iraq ireland islamic island islands isle israel
    italian italy ivoire jamaica jan japan jersey jordan kazakhstan keeling kenya kingdom kiribati kitts
    kong korea kuwait kyrgyz kyrgyzstan lanka lao latvia lebanese lebanon leone lesotho leste liberia libya
    liechtenstein lithuania lucia luxembourg maarten macao macedonia madagascar malawi malaysia maldives
    mali malta malvinas man mariana marino marshall martin martinique mauritania mauritius mayen mayotte
    mcdonald mexican mexico micronesia minor miquelon moldova monaco mongolia montenegro montserrat morocco
    mozambique myanmar nam namibia nauru nepal netherlands nevis new nicaragua niger nigeria niue norfolk
    north northern norway ocean of oman outlying pakistan palau palestine panama papua paraguay part people
    peru philippines pierre pitcairn plurinational poland polynesia portugal portuguese principality
    principe province puerto qatar region republic reunion rica rico romania russian rwanda rwandese s saba
    sahara saint salvador samoa san sandwich sao saudi see senegal serbia seychelles sierra singapore sint
    slovak slovakia slovenia socialist solomon somalia south southern spain special sri state states sudan
    sultanate suriname svalbard sweden swiss switzerland syrian taiwan tajikistan tanzania territories
    territory thailand the timor tobago togo togolese tokelau tome tonga trinidad tristan tunisia turkey
    turkmenistan turks tuvalu u uganda ukraine union united uruguay uzbekistan vanuatu vatican venezuela
    verde viet vietnam vincent virgin wallis western yemen zambia zealand zimbabwe
    turkiye
""".split())
LANGUAGE_NAME_WORDS = frozenset("""
    abkhazian achinese acoli adangme adygei adyghe afar afrihili afrikaans afro ainu akan akkadian albanian
    alemannic aleut algonquian alsatian altai altaic american amharic ancient and angika apache applicable
    arabic aragonese aramaic arapaho arawak armenian aromanian artificial arumanian asiatic assamese
    association asturian asturleonese athapascan australian austronesian auxiliary avaric avestan awadhi
    aymara azerbaijani b bable balinese balkar baltic baluchi bambara bamileke banda bantu basa based
    bashkir basque batak bce bedawiyet beja belarusian bemba bengali berber bhasa bhojpuri bihari bikol
    bilin bini bislama blin bliss blissymbolics blissymbols bokmal bosnian braj breton buginese bulgarian
    buriat burmese c ca caddo carib castilian catalan caucasian cebuano celtic central chagatai chamic
    chamorro chechen cherokee chewa cheyenne chibcha chichewa chinese chinook chipewyan choctaw chuang
    church chuukese chuvash classical content cook coptic cornish corsican cree creek creole creoles crimean
    croatian cushitic czech dakota danish dargwa dayak delaware dene dhivehi dimili dimli dinka divehi dogri
    dogrib dravidian duala dutch dyula dzongkha eastern edo efik egyptian ekajuk elamite english erzya
    esperanto estonian european ewe ewondo fang fanti faroese fijian filipino finnish finno flemish fon for
    french frisian friulian fulah ga gaelic galibi galician ganda gayo gbaya geez georgian german germanic
    gikuyu gilbertese gondi gorontalo gothic grebo greek greenlandic guarani gujarati gwich haida haitian
    hausa hawaiian hebrew herero high hiligaynon himachali hindi hiri hittite hmong hol hungarian hupa iban
    icelandic ido igbo ijo iloko imperial in inari indian indic indo indonesian ingush interlingua
    interlingue international inuktitut inupiaq iranian irish iroquoian islands italian japanese jargon
    javanese jingpho judeo kabardian kabyle kachin kalaallisut kalmyk kalpak kamba kannada kanuri
    kapampangan kara karachay karelian karen kashmiri kashubian katanga kawi kazakh kenya khasi khmer
    khoisan khotanese kikuyu kimbundu kinyarwanda kirdki kirghiz kirmanjki klingon kmaq ko komi kongo
    konkani kordofanian korean kosraean kpelle kru kuanyama kumyk kurdish kurukh kutenai kwanyama kyrgyz
    ladino lahnda lamba land language languages lao latin latvian leonese letzeburgesch lezghian limburgan
    limburger limburgish lingala linguistic lithuanian local lojban low lower lozi luba luiseno lule lulua
    lunda luo lushai luxembourgish macedo macedonian madurese magahi maithili makasar malagasy malay
    malayalam maldivian maltese manchu mandar mandingo manipuri manobo manx maori mapuche mapudungun marathi
    mari marshallese marwari masai mayan mende mi micmac middle minangkabau mirandese modern mohawk moksha
    moldavian moldovan mon mong mongo mongolian moroccan mossi motu multiple munda n nahuatl nauru navaho
    navajo ndebele ndonga neapolitan nepal nepali newari nias niger nilo niuean no nogai norse north
    northern norwegian not nubian nuosu nyamwezi nyanja nyankole nyasa nynorsk nyoro nzima occidental
    occitan official oirat ojibwa old oriya oromo osage ossetian ossetic other otomian ottoman pahari
    pahlavi palauan pali pampanga pangasinan panjabi papiamento papuan pashto pedi persian philippine
    phoenician pidgins pilipino pisin pohnpeian polish portuguese post prakrit provencal punjabi pushto
    quechua rajasthani rapanui rarotongan reserved romance romanian romansh romany rundi russian saharan
    sakan salishan samaritan sami samoan sandawe sango sanskrit santali sardinian sasak saxon scots scottish
    selkup semitic sepedi serbian serer shan shona sichuan sicilian sidamo sign siksika sindhi sinhala
    sinhalese sino siouan skolt slave slavic slavonic slovak slovenian sogdian somali songhai soninke
    sorbian sotho south southern spanish sranan standard sukuma suline sumerian sundanese susu swahili swati
    swedish swiss syriac tagalog tahitian tai tajik tamashek tamazight tamil tanzania tatar telugu tereno
    tetum thai tibetan tigre tigrinya timne tiv tlhingan tlingit to tok tokelau tonga tongo tsimshian tsonga
    tswana tumbuka tupi turkish turkmen tuvalu tuvinian twi udmurt ugaritic ugrian uighur ukrainian umbundu
    uncoded undetermined upper urdu use uyghur uzbek vai valencian venda vietnamese volapuk votic wakashan
    walamo walloon waray washo welsh western wolof xhosa yakut yao yapese yi yiddish yoruba yupik zande
    zapotec zaza zazaki zenaga zhuang zulu zuni
""".split())
NAME_WORDS = (NAME_WORDS | LANGUAGE_CODES | SUBTITLE_FORMATS | REGION_WORDS | DESCRIPTIVE_WORDS | COUNTRY_WORDS
              | LANGUAGE_NAME_WORDS)


def _fold(text: str) -> str:
    """`text` without its accents (`Inglés` is `Ingles`), so that a letter with a mark is one letter and a word."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def own_language_words(props: dict) -> frozenset[str]:
    """The words a track's OWN language adds to the vocabulary of its name: EVERY subtag of its Language and
    LanguageBCP47 (`mkvmerge -J`: `language`, `language_ietf`; split on `-` and `_`: `zh-Hant-TW` is `zh`, `hant`
    and `tw`, because the name is read as words and a hyphen ends one), the primary subtag among them, folded and
    lower case. A code that is technical for one track is not for another ("YUE AAC" on a `yue` track is kept,
    "zh-Hant-TW SRT" on a `zh-Hant-TW` track too), and the whole ISO 639-3 list is NOT added: it holds common
    English words."""
    words: set[str] = set()
    for key in ("language", "language_ietf"):
        value = props.get(key)
        if isinstance(value, str):
            text = _fold(value).casefold()
            words.update(part for part in re.split(r"[-_]", text) if part.strip())
            words.update(_WORD_RE.findall(text))
    return frozenset(words)


# Release groups, uploaders and encoders: a name that has one of these as a whole word is an ad. SOURCE: the video, audio
# and subtitle track names of this media library (a read-only inventory of every `.mkv`) and the groups and
# uploaders known to put their name in a track. Matched as whole words, case-insensitive (`_GROUP_RE`).
RELEASE_GROUPS = (
    "MiNX", "GalaxyRG", "VijayRaj", "BTM", "Maleno85", "Sylar", "KONTRAST", "YURASUKA", "ImEverlasting",
    "Beatrice-Raws", "MTBB", "r00t", "SEPH1", "PSA", "RARBG", "YIFY", "YTS", "LEGi0N", "SWTYBLZ", "BEN.THE.MEN",
    "WMAN-LorD", "Mkvking", "HashMiner", "MgB", "Mesc", "BiTOR", "TheBlackKing", "NAHOM", "FraMeSToR",
    "iDN_CreW", "realDMDJ", "DUSKLiGHT", "HHWEB",
    "AAAUHD", "FGT", "CMRG", "ION10", "Tigole", "QxR", "ExKinoRay", "CtrlHD", "ShAaNiG", "PublicHD", "MeGusta",
    "NTb", "TGx", "EtHD", "AMRAP",                  # (groups that are also plain English words, "Sparks", are left out)
    "PSArips", "TorrentGalaxy",                     # (sites that put their own name in a track)
)
_GROUP_RE = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(g) for g in sorted(RELEASE_GROUPS, key=len, reverse=True))
                       + r")(?![A-Za-z0-9])", re.I)
# The ad signals of an audio or subtitle NAME are these three and nothing else: a URL with a scheme or `www.`, an e-mail
# address of a strict shape, and a release group of `RELEASE_GROUPS`. The matchers `subads` built for subtitle TEXT (the
# bare-domain URL pattern, the named-site pattern), release-name patterns, a credit wording ("encoded by", "subs by")
# and the `@handle` all misfired on short labels or swallowed role words ("Castellano.ES PGS", "Hrvatski titlovi",
# "YIFY-AD", "AAC 2.0 @VBR"), and every ad the library has is a release group; a name that is no ad is kept anyway
# (and a name with words that are unknown is reported). `@` handles stay out of names altogether.
#
# A URL in a name ends at the first character that cannot be part of one there: a space or a bracket of any kind
# (`[www.yify.com][Signs/Songs]` loses the URL only), a pipe or a quote.
_NAME_URL_RE = re.compile(r"(?:https?://|www\.)[^\s\[\]()<>|{}\"']+", re.I)
# An e-mail address in a name: a local part that starts with a letter, and a domain whose last label is two letters or
# more and nothing else. `2.0@44.1kHz` and `5.1@48kHz` are a sample rate, not an address.
_NAME_EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z][\w.+-]*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])")


def _group_spans(text: str, own: frozenset[str] = frozenset()) -> list[tuple[int, int]]:
    """Where a release group of `RELEASE_GROUPS` is in `text`, as a whole word, EXCEPT a word that is one of the track's own
    language subtags (`own`): "BTM AAC" on a `btm` (Batak Mandailing) track is a language label, on an English one it
    is a group."""
    return [m.span() for m in _GROUP_RE.finditer(text) if m.group(0).casefold() not in own]


def _ad_spans(text: str, own: frozenset[str] = frozenset()) -> list[tuple[int, int]]:
    """Where the ad signals of a track name are in `text`: exactly what each one matched (the URL, the e-mail address,
    the group word), NOT widened to the word or the token around it: "[Signs/Songs]-YIFY" loses "YIFY" and keeps its
    role words. They may overlap; `_blank` merges them."""
    return [m.span() for pattern in (_NAME_URL_RE, _NAME_EMAIL_RE) for m in pattern.finditer(text)] + _group_spans(text, own)


def track_name_ad_reason(text: str, own: frozenset[str] = frozenset()) -> str | None:
    """Why `text` (an audio or subtitle track name) is a DEFINITE ad, or None: a URL with a scheme or `www.`, an
    e-mail address, or a release group of `RELEASE_GROUPS` as a whole word that is not one of the track's own language
    subtags (`own`). Text over `MAX_CUE_CHARS` is not judged (None)."""
    if len(text) > MAX_CUE_CHARS:
        return None
    if _NAME_URL_RE.search(text) or _NAME_EMAIL_RE.search(text):
        return "a URL or e-mail address"
    if _group_spans(text, own):
        return "a release group"
    return None


def track_name_class(name: str, own: frozenset[str] = frozenset()) -> str:
    """What an audio or subtitle track's name is. `"ad"`: a definite ad (`track_name_ad_reason`), the only thing that is ever
    deleted. `"plain"`: a name the pipeline writes, a commentary, or only the words of `NAME_WORDS` (and `own`, the track's
    own language words: `own_language_words`). `"unknown"`: any other, kept and reported for a person to look at, as is
    a name too long to be judged."""
    text = name.strip()
    if text.casefold() in PIPELINE_TRACK_NAMES:
        return "plain"
    if len(text) > MAX_CUE_CHARS:
        return "unknown"
    if track_name_ad_reason(text, own):
        return "ad"
    if "commentary" in text.casefold():
        return "plain"
    if all(word.casefold() in NAME_WORDS or word.casefold() in own for word in _WORD_RE.findall(_fold(text))):
        return "plain"
    return "unknown"


def keep_track_name(name: str, own: frozenset[str] = frozenset()) -> bool:
    """Should an audio or subtitle track keep `name`? Yes unless it is a definite ad: a name made of unknown words
    is kept too (and reported). See the module docstring."""
    return track_name_class(name, own) != "ad"


# A word that says what a track IS. The pipeline reads these from the name (`NAME_CLASSIFIERS`),
# so a name that carries one is rewritten rather than deleted (when that changes nothing it reads).
ROLE_WORDS = frozenset("""
    forced sdh cc hi commentary signs songs dub dubbed dubtitle dubtitles descriptive description
    described closed captions generated ad dvs
""".split())


def _stream(title: str) -> dict:
    return {"tags": {"title": title}}


# Every function of the pipeline that classifies a track by its NAME (found by reading `media_stack/`
# and `consolidate-subs.py` for what they do with a title; `tests/test_metaads.py` audits that none
# is missing). `is_dub_track` and `has_dub_subtitle` build on `is_sdh_track`/`is_forced_track`;
# `consolidate-subs.py` also compares a title with `ENG_DUB_TRACK_NAME` exactly (`_verify_added_dub`),
# the one place a title is compared whole.
NAME_CLASSIFIERS: dict[str, Callable[[str], bool]] = {
    "forced": lambda name: is_forced_track(_stream(name)),
    "generated": lambda name: is_generated_track(_stream(name)),
    "sdh/cc/hi": lambda name: is_sdh_track(_stream(name)),
    "dub": lambda name: is_dub_track(_stream(name)),
    "commentary/description": lambda name: is_commentary_audio(_stream(name)),
    "pipeline dub name": lambda name: name == ENG_DUB_TRACK_NAME,
}


def name_roles(name: str) -> tuple[str, ...]:
    """The classifiers of `NAME_CLASSIFIERS` that say yes for a track named `name` ("" is no name)."""
    return tuple(label for label, classify in NAME_CLASSIFIERS.items() if classify(name))


def _blank(text: str, spans: list[tuple[int, int]]) -> str:
    """`text` with every span blanked to one space. The spans may overlap or touch (a URL with a group inside it, an
    e-mail address whose domain is a group): they are MERGED first, so that none of them is cut by another."""
    merged: list[list[int]] = []
    for start, end in sorted(span for span in spans if span[0] < span[1]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    for start, end in reversed(merged):
        text = text[:start] + " " + text[end:]
    return text


def _without_ad_spans(text: str, own: frozenset[str] = frozenset()) -> str:
    """`text` with every ad in it blanked (`_ad_spans`)."""
    return _blank(text, _ad_spans(text, own))


def rewrite_track_name(name: str, own: frozenset[str] = frozenset()) -> str | None:
    """For an audio or subtitle name that is a definite ad (`keep_track_name` refuses it): with a role word in it
    (`ROLE_WORDS`, outside any ad) or a role the pipeline reads from it (`name_roles`), the in-order
    sequence of its `NAME_WORDS` tokens of two letters or more, so that "English Forced - YIFY" becomes
    "English Forced";
    None (delete the name) without one, for a name over `MAX_CUE_CHARS`, or when nothing acceptable
    is left. It does not judge whether the result reads the same: `track_name_decision` does. `own`: as for
    `keep_track_name`."""
    text = name.strip()
    if not text or len(text) > MAX_CUE_CHARS:
        return None
    words = _WORD_RE.findall(_fold(_without_ad_spans(text, own)))
    if not (any(w.casefold() in ROLE_WORDS for w in words) or name_roles(name)):
        return None
    # A single letter is a scrap of a release name or a code ("S01E01" is S and E, "x264" is x), never a label.
    new = " ".join(w for w in words if len(w) > 1 and (w.casefold() in NAME_WORDS or w.casefold() in own))
    return new if new and track_name_class(new, own) == "plain" else None


def track_name_decision(name: str, own: frozenset[str] = frozenset()) -> tuple[str | None, tuple[str, ...]]:
    """What to do with an audio or subtitle name that is a definite ad: `(new_name, ())` to
    rewrite it (`None`: delete it), or `(None, roles)` to keep it unchanged because the rewrite or
    the deletion would change what the classifiers in `roles` say about it."""
    new = rewrite_track_name(name, own)
    before, after = set(name_roles(name)), set(name_roles(new or ""))
    differing = tuple(label for label in NAME_CLASSIFIERS if (label in before) != (label in after))
    return (None, differing) if differing else (new, ())


# --- attachments ---

_FONT_TYPE_WORDS = ("font", "truetype", "opentype")
_FONT_SUFFIXES = (".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2", ".pfb", ".pfa")


def is_font(content_type: str, file_name: str) -> bool:
    """A font: a content type that says so (`font/ttf`, `application/x-font-ttf`,
    `application/x-truetype-fonts`, `application/vnd.ms-opentype`, ...: it contains "font",
    "truetype" or "opentype") or a font file name. ASS subtitles need them."""
    mime = content_type.lower()
    return any(word in mime for word in _FONT_TYPE_WORDS) or file_name.strip().lower().endswith(_FONT_SUFFIXES)


# --- tags and chapters: read, judged for the report, never written ---

# Tags where release groups and muxers put their names. Reported whatever they say, never edited.
# Plain descriptions (TITLE, DESCRIPTION, GENRE, ...) are reported only when their value carries an ad.
RELEASE_TEXT_TAGS = frozenset("""
    COMMENT ARTIST COPYRIGHT PRODUCTION_COPYRIGHT GROUP ENCODED_BY PUBLISHER LABEL URL WWW
    PURCHASE_ITEM PURCHASE_INFO PURCHASE_OWNER FILENAME MIMETYPE HANDLER_NAME
""".split())


def _is_generic(name: str, value: str) -> bool:
    """An MP4 muxer's stock `HANDLER_NAME` ("SoundHandler", "VideoHandler", "GPAC ISO Audio Handler"):
    nearly every file that came from an MP4 has one, and it names no group. Reported only for an ad."""
    return name == "HANDLER_NAME" and value.strip().casefold().endswith("handler")
# Never reported: the pipeline's markers, mkvmerge's statistics and the ids of the metadata providers.
_NEVER_REPORTED = frozenset({CONSOLIDATED_TAG, NORMALIZED_TAG}) | STATISTICS_TAGS
_ID_TAG_PREFIXES = ("IMDB", "TMDB", "TVDB")
_TARGET_KINDS = (("TrackUID", "track"), ("EditionUID", "edition"), ("ChapterUID", "chapter"),
                 ("AttachmentUID", "attachment"))
_KNOWN_TARGETS = frozenset({"TargetTypeValue", "TargetType", "TrackUID", "EditionUID", "ChapterUID",
                            "AttachmentUID"})


def _tag_name(simple: ET.Element) -> str:
    return (simple.findtext("Name") or "").strip().upper()


def _is_protected(name: str) -> bool:
    return name in _NEVER_REPORTED or name.startswith(_ID_TAG_PREFIXES)


def _tag_value(simple: ET.Element) -> str:
    return simple.findtext("String") or ""


def _scope(tag: ET.Element, track_ids: dict[int, int]) -> str:
    """Where a `<Tag>` applies, for the log: "global", "track 2", "attachment", ..."""
    targets = tag.find("Targets")
    parts = []
    for element, label in _TARGET_KINDS:
        uids = [e.text.strip() for e in (targets.findall(element) if targets is not None else [])
                if e.text and e.text.strip()]
        if not uids:
            continue
        if label == "track":
            ids = [str(track_ids.get(int(u), f"uid {u}")) if u.isdigit() else u for u in uids]
            parts.append("track " + ",".join(ids))
        else:
            parts.append(label)
    return " + ".join(parts) or "global"


def _tag_warnings(tags: Sequence[ET.Element], track_ids: dict[int, int]) -> list[str]:
    """One line per hidden tag that carries ad text or is free text (never a marker, a statistics
    tag or an id): reported, not edited."""
    out = []
    for tag in tags:
        scope = _scope(tag, track_ids)
        for simple in tag.iter("Simple"):
            name = _tag_name(simple)
            value = _tag_value(simple)
            if _is_protected(name) or not value.strip():
                continue
            if has_ad_signal(value):
                why = "ad text in the value"
            elif name in RELEASE_TEXT_TAGS and not _is_generic(name, value):
                why = "release-text tag"
            else:
                continue
            out.append(f"tag {(simple.findtext('Name') or '').strip()}={_q(value)} ({scope}; {why}): "
                       "left as it is (tags are not edited)")
    return out


def _chapter_warnings(chapters: ET.Element | None) -> list[str]:
    """One line per chapter name with an ad signal: reported, not edited."""
    out = []
    for edition in (chapters.iter("EditionEntry") if chapters is not None else ()):
        for position, atom in enumerate(edition.iter("ChapterAtom"), 1):
            for display in atom.findall("ChapterDisplay"):
                text = display.findtext("ChapterString") or ""
                if has_ad_signal(text):
                    out.append(f"chapter {position} name {_q(text)} has ad text: "
                               "left as it is (chapter names are not edited)")
    return out


def _title_reach(tags: Sequence[ET.Element]) -> tuple[dict[int, str], str | None]:
    """The tracks a `TITLE` tag could reach: `({track UID: why}, why-for-ALL-tracks or None)`.
    Generous on purpose, because ffmpeg shows a track-scoped TITLE in place of the Name and a tool that
    reads tags differently may attribute it differently: a `TITLE` simple tag (at any depth) in a tag
    whose targets name the track's UID, name UID 0 (all tracks), name a UID that cannot be read, mix a
    TrackUID with any other target (a zero Attachment or Chapter UID is how that hides), contain an
    element that is not one of the known targets, or are of track level (30 or under) and name nothing."""
    by_uid: dict[int, str] = {}
    everywhere: str | None = None
    for tag in tags:
        if not any(_tag_name(s) == "TITLE" for s in tag.iter("Simple")):
            continue
        targets = tag.find("Targets")
        elements = list(targets) if targets is not None else []
        track_uids = [e for e in elements if e.tag == "TrackUID"]
        others = [e for e in elements if e.tag in ("EditionUID", "ChapterUID", "AttachmentUID")]
        unknown = [e for e in elements if e.tag not in _KNOWN_TARGETS]
        if unknown:
            everywhere = everywhere or f"a target it cannot place ({unknown[0].tag})"
        if not track_uids:
            # No track named. ffmpeg then reads the tag as the file's own. But a tag of track level or
            # below (30 and under, the Matroska way to say "for a track") that names nothing is a tag
            # for tracks in general, so every track could be reached.
            level = (targets.findtext("TargetTypeValue") or "50").strip() if targets is not None else "50"
            if not others and (not level.isdigit() or int(level) <= 30):
                everywhere = everywhere or f"a TITLE tag of level {level!r} that names no track"
            continue
        if others:
            everywhere = everywhere or "a tag with a TrackUID mixed with other targets"
        for element in track_uids:
            text = (element.text or "").strip()
            if not text.isdigit():
                everywhere = everywhere or f"a TrackUID it cannot read ({text!r})"
            elif int(text) == 0:
                everywhere = everywhere or "a TITLE tag for all tracks (TrackUID 0)"
            else:
                by_uid.setdefault(int(text), "a TITLE tag names its UID")
    return by_uid, everywhere


# --- the plan ---

@dataclass(frozen=True)
class NameChange:
    """A track name to delete, or (`new_name`) to rewrite."""
    track_id: int            # mkvmerge track ID (position, from 0)
    uid: int | None
    kind: str                # "video", "audio" or "subtitles"
    name: str
    new_name: str | None = None

    @property
    def selector(self) -> str:
        # The UID names one track whatever its position; `track:N` counts from 1 in file order,
        # which is mkvmerge's ID + 1.
        return f"track:={self.uid}" if self.uid else f"track:{self.track_id + 1}"

    @property
    def action(self) -> list[str]:
        return ["--delete", "name"] if self.new_name is None else ["--set", f"name={self.new_name}"]


@dataclass(frozen=True)
class KeptName:
    """A track name the policy would delete or rewrite but left alone, because the pipeline
    classifies the track by it (`roles`: the `NAME_CLASSIFIERS` that would answer differently)."""
    track_id: int
    kind: str
    name: str
    roles: tuple[str, ...]


@dataclass(frozen=True)
class UnknownName:
    """An audio or subtitle name with words the vocabulary does not know and no ad signal: kept as it is, and
    reported so that a person can look at it."""
    track_id: int
    kind: str
    name: str


@dataclass(frozen=True)
class UnshrunkName:
    """A name the policy would rewrite, kept as it is because the rewrite would not make it at least `_MIN_SHRINK` bytes
    shorter (see `shrinks_enough`)."""
    track_id: int
    kind: str
    name: str
    new_name: str


@dataclass(frozen=True)
class HeldName:
    """A track name the policy would delete or rewrite but left alone, because a `TITLE` tag could
    reach the track (`why`)."""
    track_id: int
    kind: str
    name: str
    why: str


@dataclass(frozen=True)
class KeptAttachment:
    """An attachment that is not a font: left as it is and reported (attachments are never deleted)."""
    id: int
    uid: int | None
    file_name: str
    content_type: str


@dataclass
class MetadataPlan:
    """Everything `plan_metadata_cleanup` would edit (`title` and `track_names`: the whole of what
    `strip_metadata_ads` writes) and everything it only reports (`kept_names`, `held_names`,
    `kept_attachments`, `tag_warnings`, `chapter_warnings`), with the old values for the log."""
    title: str | None = None
    track_names: list[NameChange] = field(default_factory=list)
    kept_names: list[KeptName] = field(default_factory=list)
    unknown_names: list[UnknownName] = field(default_factory=list)
    unshrunk_names: list[UnshrunkName] = field(default_factory=list)
    held_names: list[HeldName] = field(default_factory=list)
    kept_attachments: list[KeptAttachment] = field(default_factory=list)
    tag_warnings: list[str] = field(default_factory=list)
    chapter_warnings: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.title or self.track_names)

    def warnings(self) -> list[str]:
        """Everything that was left as it is and the reader should know: names kept for their role,
        names held back by a TITLE tag, attachments that are not fonts, hidden tags and chapter names
        with ad text."""
        return ([f"kept track {k.track_id} ({k.kind}) name {_q(k.name)} for its role ({', '.join(k.roles)}): "
                 "the pipeline reads it from the name" for k in self.kept_names]
                + [f"kept track {u.track_id} ({u.kind}) name {_q(u.name)}: unknown words, no ad signal"
                   for u in self.unknown_names]
                + [f"kept track {n.track_id} ({n.kind}) name {_q(n.name)}: renaming it to {_q(n.new_name)} would not make it "
                   f"{_MIN_SHRINK} bytes shorter, and mkvpropedit would have to move the element (MKVToolNix 65 can corrupt "
                   "a file that way)" for n in self.unshrunk_names]
                + [f"track {h.track_id} ({h.kind}) name {_q(h.name)} left as it is: a TITLE tag could reach "
                   f"this track and hide or replace it ({h.why})" for h in self.held_names]
                + [f"attachment {_q(a.file_name)} ({a.content_type or 'no type'}) left as it is "
                   "(attachments are not deleted)" for a in self.kept_attachments]
                + self.tag_warnings + self.chapter_warnings)

    def describe(self) -> list[str]:
        """One line per change."""
        lines = []
        if self.title:
            lines.append(f"remove container title {_q(self.title)}")
        for n in self.track_names:
            if n.new_name is None:
                lines.append(f"remove track {n.track_id} ({n.kind}) name {_q(n.name)}")
            else:
                lines.append(f"rename track {n.track_id} ({n.kind}) name {_q(n.name)} to {_q(n.new_name)}")
        return lines


# Every element an edit touches must come out at least this many bytes SMALLER: the bytes it frees become a Void (an EBML
# Void needs two), and nothing has to be moved. MKVToolNix 65 (issue #3338, fixed in 72.0.0) appends to the file again and
# again when Info or Tracks must be relocated and the SeekHead entry needs more bytes. Deleting a Title or a Name always
# frees more (its id, its size and its text); a rewritten Name must be shorter by this much.
_MIN_SHRINK = 2


def shrinks_enough(old: str, new: str) -> bool:
    """Does renaming a track from `old` to `new` free at least `_MIN_SHRINK` bytes (UTF-8, as it is written)?"""
    return len(new.encode("utf-8")) + _MIN_SHRINK <= len(old.encode("utf-8"))


def _q(text: str, limit: int = 100) -> str:
    text = " ".join(text.split())
    return repr(text if len(text) <= limit else text[:limit] + "...")


def plan_metadata_cleanup(identified: dict, tags: Sequence[ET.Element] = (),
                          chapters: ET.Element | None = None) -> MetadataPlan:
    """What to edit in a file, and what to report. `identified` is `mkvmerge -J`'s result,
    `tags` the file's `<Tag>` elements and `chapters` its `<Chapters>` root
    (None or empty when it has none): both only read, for the report and for the
    TITLE check. Pure: reads nothing, changes nothing."""
    plan = MetadataPlan()
    title = ((identified.get("container") or {}).get("properties") or {}).get("title")
    if isinstance(title, str) and title:
        plan.title = title

    reach_by_uid, reach_all = _title_reach(tags)
    track_ids: dict[int, int] = {}
    for track in identified.get("tracks") or []:
        props = track.get("properties") or {}
        track_id, kind, name, uid = track.get("id"), track.get("type"), props.get("track_name"), props.get("uid")
        if not isinstance(track_id, int):
            continue
        if isinstance(uid, int):
            track_ids[uid] = track_id
        if not isinstance(name, str) or not name or kind not in ("video", "audio", "subtitles"):
            continue
        uid_or_none = uid if isinstance(uid, int) else None
        own = own_language_words(props)
        if kind == "video":
            change: NameChange | None = NameChange(track_id, uid_or_none, kind, name)
        elif (name_class := track_name_class(name, own)) != "ad":
            if name_class == "unknown":
                plan.unknown_names.append(UnknownName(track_id, kind, name))
            change = None
        else:
            new_name, roles = track_name_decision(name, own)
            if roles:
                plan.kept_names.append(KeptName(track_id, kind, name, roles))
                change = None
            elif new_name is not None and not shrinks_enough(name, new_name):
                plan.unshrunk_names.append(UnshrunkName(track_id, kind, name, new_name))
                change = None
            else:
                change = NameChange(track_id, uid_or_none, kind, name, new_name)
        if change is None:
            continue
        why = reach_all or (reach_by_uid.get(uid) if isinstance(uid, int) else None) \
            or ("a TITLE tag exists and this track has no UID to tell" if reach_by_uid and uid_or_none is None else None)
        if why:
            plan.held_names.append(HeldName(track_id, kind, name, why))
        else:
            plan.track_names.append(change)

    for att in identified.get("attachments") or []:
        content_type, file_name = att.get("content_type") or "", att.get("file_name") or ""
        if not is_font(content_type, file_name):
            uid = (att.get("properties") or {}).get("uid")
            plan.kept_attachments.append(KeptAttachment(att.get("id", -1), uid if isinstance(uid, int) else None,
                                                        file_name, content_type))

    plan.tag_warnings = _tag_warnings(tags, track_ids)
    plan.chapter_warnings = _chapter_warnings(chapters)
    return plan


# --- reading the file: all through `mkvmerge`/`mkvextract`, on the path given ---

def _run_tool(argv: list[str], timeout: int, *, text: bool = False) -> subprocess.CompletedProcess | None:
    """Run a Matroska tool, and return the result only if it ended on its own with status 0 or 1 (1: warnings
    only, the output is still good). A timeout, a program that cannot be run, status 2 or more, and a NEGATIVE
    status (the tool was killed by a signal: `-15` is SIGTERM) all give None, and what such a run left on
    stdout (nothing, or half of it) is never looked at. Every read of the file goes through here."""
    try:
        r = subprocess.run(argv, capture_output=True, text=text, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r if r.returncode in (0, 1) else None


def _extract(path: Path, what: str) -> bytes | None:
    """`mkvextract PATH tags|chapters -`, raw (empty for a file without any); None if it fails in any way."""
    r = _run_tool(["mkvextract", str(path), what, "-"], _EXTRACT_TIMEOUT_S)
    return None if r is None else r.stdout


def _identify(path: Path) -> dict | None:
    """`mkvmerge -J` of `path` (tracks with their Matroska properties, attachments, chapters, global tags); None
    if it fails in any way or does not print a JSON object."""
    r = _run_tool(["mkvmerge", "-J", str(path)], _EXTRACT_TIMEOUT_S, text=True)
    if r is None:
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _parse(raw: bytes, root: str) -> ET.Element | None:
    """The XML of `raw` (an element without children for none); None if it does not parse."""
    try:
        return ET.fromstring(raw) if raw.strip() else ET.Element(root)
    except ET.ParseError:
        return None


@dataclass
class MetadataResult:
    """`status` is SKIP (nothing to do, a dry run, a file left alone, or `before_write` refused),
    FIXED or FAIL. `changes` are the planned changes (`MetadataPlan.describe`): for FIXED they
    were verified in the file, for SKIP they are what a dry run would do, for FAIL what was
    tried. `warnings` is everything that was reported and not edited. The size is never changed by
    an edit that passes, and the modification time is put back (`mtime_restored` says whether it was)."""
    path: str
    status: str
    detail: str
    changes: list[str] = field(default_factory=list)
    mtime_restored: bool = True
    warnings: list[str] = field(default_factory=list)


@dataclass
class _Snapshot:
    ident: dict
    tags_raw: bytes
    chapters_raw: bytes
    tags: list[ET.Element]
    chapters: ET.Element


def _snapshot(path: Path) -> _Snapshot | None:
    """What the tools say about the file: `mkvmerge -J` and the raw tags and chapters. None if any of it cannot
    be read, in any way (see `_run_tool`)."""
    ident, tags_raw, chapters_raw = _identify(path), _extract(path, "tags"), _extract(path, "chapters")
    if ident is None or tags_raw is None or chapters_raw is None:
        return None
    tags, chapters = _parse(tags_raw, "Tags"), _parse(chapters_raw, "Chapters")
    if tags is None or chapters is None:
        return None
    return _Snapshot(ident, tags_raw, chapters_raw, tags.findall("Tag"), chapters)


# --- verifying the result ---

def _verify(before: _Snapshot, after: _Snapshot) -> str | None:
    """The first way the tags or the chapters differ from what they were, else None. They must be the very
    bytes `mkvextract` printed before: nothing here writes them. (The header before the first Cluster is
    compared as raw EBML by `_verify_header`; this adds the tags and chapters that sit anywhere else in the
    file, which `mkvextract` finds by its own index.)"""
    if after.tags_raw != before.tags_raw:
        return "the tags changed"
    if after.chapters_raw != before.chapters_raw:
        return "the chapters changed"
    return None


# EBML element ids (Matroska) the header comparison needs.
_EBML_HEADER, _SEGMENT, _CLUSTER = 0x1A45DFA3, 0x18538067, 0x1F43B675
_SEEK_HEAD, _VOID, _CRC32, _INFO, _TRACKS, _TRACK_ENTRY = 0x114D9B74, 0xEC, 0xBF, 0x1549A966, 0x1654AE6B, 0xAE
_CHAPTERS, _ATTACHMENTS, _TAGS, _CUES = 0x1043A770, 0x1941A469, 0x1254C367, 0x1C53BB6B
_TITLE, _TRACK_NAME, _TRACK_UID = 0x7BA9, 0x536E, 0x73C5
_VIDEO, _AUDIO, _COLOUR, _MASTERING = 0xE0, 0xE1, 0x55B0, 0x55D0
_SEEK, _SEEK_ID, _SEEK_POSITION = 0x4DBB, 0x53AB, 0x53AC

# WHAT THE EDITOR IS KNOWN TO PRESERVE. mkvpropedit rewrites Info and Tracks, and drops what it does not know
# (v65 drops TrackTimestampScale, TrackOffset, CodecSettings, CodecInfoURL and CodecDownloadURL; a CRC-32 that
# is a direct child of the Segment goes stale). So a file is edited only if everything before its first Cluster
# is in the sets below; any other element and the file is left alone (`_plan_fits`).
# SOURCE of the sets: a read-only inventory of the element ids before the first Cluster in all 3176 `.mkv`
# files of the media library (3160 written by mkvmerge, 16 by libavformat, which also writes Tags before the
# first Cluster and a CRC-32 in Info and Tracks), INTERSECTED with the elements that survived a real
# mkvpropedit title and name edit, read back by `_verify_header` (and, for the CRC-32s, valid afterwards), on
# copies of the smallest library file that holds each of them. Cues before the first Cluster, which no
# library file has, come from an ffmpeg file written with `-reserve_index_space` (tests/test_metaads.py).
# `tests/test_metaads.py` fails if a file mkvmerge writes today has an element outside the sets, and if a set
# and `_KINDS` disagree. To add an element: find it in a library file or a fixture, show that a real edit
# keeps it, give it a kind, then add it here.
_SAFE_TOP_LEVEL = frozenset({_SEEK_HEAD, _VOID, _INFO, _TRACKS, _CHAPTERS, _ATTACHMENTS, _TAGS, _CUES})
_SAFE_CHILDREN: dict[int, frozenset[int]] = {
    _INFO: frozenset({0xBF, 0x4461, 0x4489, 0x4D80, 0x5741, 0x73A4, _TITLE, 0x2AD7B1}),
    _TRACKS: frozenset({_TRACK_ENTRY, 0xBF}),
    _TRACK_ENTRY: frozenset({0x83, 0x86, 0x88, 0x9C, 0xD7, _VIDEO, _AUDIO, _TRACK_NAME, 0x55AA, 0x55AE, 0x56AA,
                             0x56BB, 0x63A2, _TRACK_UID, 0x22B59C, 0x22B59D, 0x23E383}),
    _VIDEO: frozenset({0xB0, 0xBA, 0x54B0, 0x54B2, 0x54BA, _COLOUR}),
    _COLOUR: frozenset({0x55B1, 0x55B7, 0x55B8, 0x55B9, 0x55BA, 0x55BB, 0x55BC, 0x55BD, _MASTERING}),
    _MASTERING: frozenset(range(0x55D1, 0x55DB)),
    _AUDIO: frozenset({0x9F, 0xB5, 0x6264}),
}
# What kind of value each of those elements holds. A rewrite writes an integer in the fewest bytes (a
# DisplayWidth of `00 00 00 40` comes back as `40`), so integers are compared as numbers; a string may come
# back without the zero bytes that padded it; floats, binary data and dates are compared as bytes.
_KINDS: dict[int, str] = {
    0xBF: "binary", 0x4461: "binary", 0x4489: "float", 0x4D80: "string", 0x5741: "string", 0x73A4: "binary",
    _TITLE: "string", 0x2AD7B1: "uint",                                                                    # Info
    _TRACK_ENTRY: "master",                                                                                 # Tracks
    0x83: "uint", 0x86: "string", 0x88: "uint", 0x9C: "uint", 0xD7: "uint", _VIDEO: "master", _AUDIO: "master",
    _TRACK_NAME: "string", 0x55AA: "uint", 0x55AE: "uint", 0x56AA: "uint", 0x56BB: "uint", 0x63A2: "binary",
    _TRACK_UID: "uint", 0x22B59C: "string", 0x22B59D: "string", 0x23E383: "uint",                           # TrackEntry
    0xB0: "uint", 0xBA: "uint", 0x54B0: "uint", 0x54B2: "uint", 0x54BA: "uint", _COLOUR: "master",           # Video
    0x55B1: "uint", 0x55B7: "uint", 0x55B8: "uint", 0x55B9: "uint", 0x55BA: "uint", 0x55BB: "uint",
    0x55BC: "uint", 0x55BD: "uint", _MASTERING: "master",                                                   # Colour
    **{i: "float" for i in range(0x55D1, 0x55DB)},                                                          # Mastering
    0x9F: "uint", 0xB5: "float", 0x6264: "uint",                                                            # Audio
}
_MASTER_IDS = frozenset(i for i, kind in _KINDS.items() if kind == "master")
_UINT_IDS = frozenset(i for i, kind in _KINDS.items() if kind == "uint")
_STRING_IDS = frozenset(i for i, kind in _KINDS.items() if kind == "string")
# Names for the messages; the rest are shown as hex.
_ID_NAMES = {_TITLE: "Title", _TRACK_NAME: "Name", _TRACK_UID: "TrackUID", 0xD7: "TrackNumber", 0x83: "TrackType",
             0xB9: "FlagEnabled", 0x88: "FlagDefault", 0x55AA: "FlagForced", 0x9C: "FlagLacing",
             0x23E383: "DefaultDuration", 0x23314F: "TrackTimestampScale", 0x22B59C: "Language",
             0x86: "CodecID", 0x63A2: "CodecPrivate", 0xE0: "Video", 0xE1: "Audio", 0x2AD7B1: "TimestampScale",
             0x4489: "Duration", 0x4D80: "MuxingApp", 0x5741: "WritingApp",
             0x1254C367: "Tags", 0x1043A770: "Chapters", 0x1941A469: "Attachments", 0x1C53BB6B: "Cues",
             0x1549A966: "Info", 0x1654AE6B: "Tracks", 0x114D9B74: "SeekHead", 0x1F43B675: "Cluster"}


def _id_name(element_id: int) -> str:
    return f"{_ID_NAMES.get(element_id, 'element')} (0x{element_id:X})"


def _short_name(element_id: int) -> str:
    return _ID_NAMES.get(element_id, f"element 0x{element_id:X}")


def _size_text(size: int | None) -> str:
    return "unknown" if size is None else str(size)


def _element_at(head: bytes) -> tuple[int, int, int | None] | None:
    """The EBML element header at the start of `head` (12 bytes are enough): `(id, header length, size)`;
    size None when unknown (all ones). None when it is not one."""
    if not head or head[0] == 0 or head[0].bit_length() < 5:        # an id is 1 to 4 bytes
        return None
    id_len = 9 - head[0].bit_length()
    if len(head) <= id_len or head[id_len] == 0:
        return None
    size_len = 9 - head[id_len].bit_length()
    if len(head) < id_len + size_len:
        return None
    raw = int.from_bytes(head[id_len:id_len + size_len], "big")
    value = raw & ((1 << (7 * size_len)) - 1)
    unknown = value == (1 << (7 * size_len)) - 1
    return int.from_bytes(head[:id_len], "big"), id_len + size_len, None if unknown else value


def _element(fd: int, offset: int) -> tuple[int, int, int | None] | None:
    try:
        return _element_at(os.pread(fd, 12, offset))
    except OSError:
        return None


def _segment_extent(fd: int) -> tuple[int, int, int | None] | None:
    """`(where the children of the Segment start, the length of its header, its declared size)` (None: the
    unknown-size marker). The start is the byte after the header: the zero of every position in a SeekHead.
    None if the file does not begin with an EBML header and a Segment."""
    head = _element(fd, 0)
    if head is None or head[0] != _EBML_HEADER or head[2] is None:
        return None
    offset = head[1] + head[2]
    segment = _element(fd, offset)
    if segment is None or segment[0] != _SEGMENT:
        return None
    return offset + segment[1], segment[1], segment[2]


def _segment_start(fd: int) -> int | None:
    """Where the children of the Segment start, or None (see `_segment_extent`)."""
    extent = _segment_extent(fd)
    return None if extent is None else extent[0]


def _top_level(fd: int, size: int) -> list[tuple[int, int, int, int]] | None:
    """The top-level elements of the Segment up to and including the first Cluster, `(id, offset, header
    length, size)`: the EBML header, the Segment header and then each element (SeekHead, Void, Info, Tracks,
    Attachments, Chapters, Tags, ...) stepped over by its size, the first Cluster last (its size is not read:
    the media starts there). None if the file is not laid out like that or an element reaches past the file."""
    offset = _segment_start(fd)
    if offset is None:
        return None
    found: list[tuple[int, int, int, int]] = []
    for _ in range(10_000):
        if offset >= size:
            return None
        element = _element(fd, offset)
        if element is None:
            return None
        if element[0] == _CLUSTER:
            return [*found, (element[0], offset, element[1], element[2] or 0)]
        if element[2] is None or offset + element[1] + element[2] > size:
            return None
        found.append((element[0], offset, element[1], element[2]))
        offset += element[1] + element[2]
    return None


def _media_start(fd: int, size: int) -> int | None:
    """Where the first Cluster (the first block of audio, video or subtitles) starts, or None (the caller
    leaves the file alone)."""
    elements = _top_level(fd, size)
    return None if elements is None else elements[-1][1]


def _children(body: bytes, *, ordered: bool = False) -> list | None:
    """The children of an EBML master element's `body`, as a comparable tree: `(id, value bytes)` for a leaf,
    `(id, number)` for an integer element (`_UINT_IDS`), `(id, children)` for a master of `_MASTER_IDS`;
    Void and CRC-32 elements left out (mkvpropedit rewrites what it touches with a new CRC-32, which
    `_crc_valid` checks, and its own padding), the strings stripped of padding zero bytes, and, unless `ordered`,
    sorted: a rewrite may write the same children in another order, with other size widths, and that is not
    a change. None if the body is not well formed."""
    out: list[tuple] = []
    pos = 0
    while pos < len(body):
        element = _element_at(body[pos:pos + 12])
        if element is None:
            return None
        element_id, header, size = element
        if size is None or pos + header + size > len(body):
            return None
        value = body[pos + header:pos + header + size]
        pos += header + size
        if element_id in (_VOID, _CRC32):
            continue
        if element_id in _MASTER_IDS:
            sub = _children(value)
            if sub is None:
                return None
            out.append((element_id, tuple(sub)))
        elif element_id in _UINT_IDS:
            out.append((element_id, int.from_bytes(value, "big")))
        else:
            out.append((element_id, value.rstrip(b"\0") if element_id in _STRING_IDS else value))
    return out if ordered else sorted(out, key=repr)


@dataclass(frozen=True)
class _Header:
    """The part of the file before the first Cluster, read through the descriptor: where the media starts,
    what every top-level element other than SeekHead, Void, Info and Tracks was, byte for byte (`fixed`:
    `(id, length, SHA-256)` in file order), the children of Info and the children of each TrackEntry;
    `foreign` is the first element id in it that is not in the sets of what the editor is known to preserve
    (None: every one is), `crcs` the id of every top-level element that carries a CRC-32 (every SeekHead
    included, one entry each, sorted) and `bad_crcs` those whose CRC-32 is wrong, `seek_ids` the element ids
    the SeekHeads index and `seek_problem` the first entry (or SeekHead) that does not land on a top-level
    element with the id it names (None: all do), and `segment` the length of the Segment's header and its
    declared size (None: the unknown-size marker), and `seek_late` the `(SeekID, SeekPosition)` of every Seek entry
    that points at or past the first Cluster (see `_check_seeks`)."""
    media_start: int
    fixed: list[tuple[int, int, str]]
    info: list
    tracks: list
    foreign: int | None = None
    crcs: tuple[int, ...] = ()
    bad_crcs: tuple[int, ...] = ()
    seek_ids: frozenset[int] = frozenset()
    seek_problem: str | None = None
    segment: tuple[int, int | None] = (0, 0)
    seek_late: frozenset[tuple[int, int]] = frozenset()

    @property
    def crc_ok(self) -> bool:
        return not self.bad_crcs


def _foreign(body: bytes, parent: int) -> int | None:
    """The first child of the master `body` (an element `parent`), at any depth, that is not in
    `_SAFE_CHILDREN`; None if every one is. (`body` is well formed: `_children` read it.)"""
    allowed = _SAFE_CHILDREN[parent]
    pos = 0
    while pos < len(body):
        element = _element_at(body[pos:pos + 12])
        if element is None:
            return None
        element_id, header, size = element
        if size is None:
            return None
        if element_id not in allowed:
            return element_id
        if element_id in _SAFE_CHILDREN:
            inner = _foreign(body[pos + header:pos + header + size], element_id)
            if inner is not None:
                return inner
        pos += header + size
    return None


def _seek_entries(body: bytes) -> list[tuple[bytes, int]] | None:
    """The `(SeekID bytes, SeekPosition)` of every Seek entry in the body of a SeekHead; None if it is not well
    formed or an entry lacks one of the two."""
    entries: list[tuple[bytes, int]] = []
    pos = 0
    while pos < len(body):
        element = _element_at(body[pos:pos + 12])
        if element is None:
            return None
        element_id, header, length = element
        if length is None or pos + header + length > len(body):
            return None
        value = body[pos + header:pos + header + length]
        pos += header + length
        if element_id != _SEEK:
            continue
        seek_id: bytes | None = None
        seek_position: int | None = None
        inner = 0
        while inner < len(value):
            part = _element_at(value[inner:inner + 12])
            if part is None:
                return None
            part_id, part_header, part_length = part
            if part_length is None or inner + part_header + part_length > len(value):
                return None
            payload = value[inner + part_header:inner + part_header + part_length]
            inner += part_header + part_length
            if part_id == _SEEK_ID:
                seek_id = payload
            elif part_id == _SEEK_POSITION:
                seek_position = int.from_bytes(payload, "big")
        if seek_id is None or seek_position is None:
            return None
        entries.append((seek_id, seek_position))
    return entries


def _check_seeks(fd: int, size: int, segment_start: int, boundaries: set[int], first_cluster: int,
                 first: list[int]) -> tuple[frozenset[int], str | None, list[int], list[int], frozenset[tuple[int, int]]]:
    """Follow the SeekHeads (`first`: the offsets of the ones before the first Cluster, then any a Seek entry
    points to) and sort the entries by where their SeekPosition, counted from `segment_start`, points.

    An entry that points BEFORE the first Cluster is judged here: it must land on the first byte of an element whose
    id is its SeekID, and that must be one of the `boundaries` the walk of the header found, so that a copy of an
    element inside a Void, with the right bytes and the right CRC-32, is not taken for the element.

    An entry that points AT OR AFTER the first Cluster gets ONE small read, of the element it points to: the bytes there
    must start with its SeekID and the declared size of that element must fit inside the file (a stale pointer, or one
    that runs off the end, makes the file's seek index inconsistent: the file is left alone). Nothing walks the
    Clusters to judge it further (thousands of small reads all over a file of several gigabytes: a minute on a spinning
    disk). A SeekHead such an entry points to is read for its own entries, which are sorted the same way. The entries
    are returned as `(SeekID, SeekPosition)` for `_verify_header` to demand that they are IDENTICAL after the edit,
    which keeps them as true as they were: mkvpropedit rewrites what comes before the first Cluster and never moves
    anything past it, the size is exactly what it was and the tail hash and the comparison of the header say that
    nothing moved, so what a position past the first Cluster pointed at, it still points at.

    Returns `(the ids indexed, why not or None, the SeekHeads before the first Cluster that carry a CRC-32,
    those whose is wrong, the entries past the first Cluster)`."""
    ids: set[int] = set()
    with_crc: list[int] = []
    bad_crc: list[int] = []
    late: set[tuple[int, int]] = set()
    pending, seen = list(first), set()
    while pending:
        at = pending.pop()
        if at in seen:
            continue
        seen.add(at)
        if len(seen) > 16:
            return frozenset(ids), "more than 16 SeekHeads", with_crc, bad_crc, frozenset(late)
        element = _element(fd, at)
        if element is None or element[0] != _SEEK_HEAD or element[2] is None or at + element[1] + element[2] > size:
            if at < first_cluster:
                return frozenset(ids), f"a SeekHead at {at} cannot be read", with_crc, bad_crc, frozenset(late)
            continue                                    # a SeekHead past the first Cluster that is not one: not judged
        body = os.pread(fd, element[2], at + element[1])
        if at < first_cluster and _has_crc(body):
            with_crc.append(_SEEK_HEAD)
            if not _crc_valid(body):
                bad_crc.append(_SEEK_HEAD)
        parsed = _seek_entries(body)
        if parsed is None:
            if at < first_cluster:
                return frozenset(ids), f"the SeekHead at {at} is not well formed", with_crc, bad_crc, frozenset(late)
            continue
        for seek_id, position in parsed:
            wanted = int.from_bytes(seek_id, "big")
            target = segment_start + position
            ids.add(wanted)
            if wanted == _SEEK_HEAD:
                pending.append(target)
            found = _element(fd, target) if target < size else None
            if found is None or found[0] != wanted or (wanted.bit_length() + 7) // 8 != len(seek_id):
                return frozenset(ids), (f"the entry for {_id_name(wanted)} points to {position}, where that "
                                        "element does not start"), with_crc, bad_crc, frozenset(late)
            if found[2] is not None and target + found[1] + found[2] > size:
                return frozenset(ids), (f"the entry for {_id_name(wanted)} points to {position}, to an element "
                                        "that ends past the end of the file"), with_crc, bad_crc, frozenset(late)
            if target >= first_cluster:
                # Read, not walked: `_verify_header` requires the same entry (same SeekID, same SeekPosition) after
                # the edit. What it points at is already proven unchanged by the exact size, the tail hash and the
                # comparison of the header: mkvpropedit never moves anything past the first Cluster.
                late.add((wanted, position))
                continue
            if target not in boundaries:
                return frozenset(ids), (f"the entry for {_id_name(wanted)} points to {position}, which is not the "
                                        "start of a top-level element"), with_crc, bad_crc, frozenset(late)
    return frozenset(ids), None, with_crc, bad_crc, frozenset(late)


def _has_crc(body: bytes) -> bool:
    """Does the master `body` start with a CRC-32 element?"""
    first = _element_at(body[:12])
    return first is not None and first[0] == _CRC32 and first[2] == 4


def _crc_valid(body: bytes) -> bool:
    """Is the CRC-32 that starts the master `body`, if it has one, the CRC-32 (IEEE, little-endian) of the
    elements after it?"""
    first = _element_at(body[:12])
    if first is None or first[0] != _CRC32 or first[2] != 4:
        return True
    start = first[1]
    return zlib.crc32(body[start + 4:]) == int.from_bytes(body[start:start + 4], "little")


def _scan(fd: int, offset: int, header: int, length: int) -> tuple[str, bool, bool] | None:
    """`(SHA-256 of the whole element, whether it starts with a CRC-32, whether that is valid)` of the element at
    `offset`, read once; None if it cannot be read to its end."""
    h = hashlib.sha256()
    try:
        first = _element_at(os.pread(fd, 12, offset + header)) if length >= 6 else None
        has_crc = first is not None and first[0] == _CRC32 and first[2] == 4
        crc_from = offset + header + 6 if has_crc else 0
        stored = int.from_bytes(os.pread(fd, 4, offset + header + 2), "little") if has_crc else 0
        crc = 0
        pos, end = offset, offset + header + length
        while pos < end:
            chunk = os.pread(fd, min(_HASH_CHUNK, end - pos), pos)
            if not chunk:
                return None
            h.update(chunk)
            if has_crc and pos + len(chunk) > crc_from:
                crc = zlib.crc32(chunk[max(0, crc_from - pos):], crc)
            pos += len(chunk)
    except OSError:
        return None
    return h.hexdigest(), has_crc, (not has_crc) or crc == stored


def _read_header(fd: int, size: int) -> _Header | None:
    """`_Header` of the open file, None if it cannot be read or is not well formed."""
    elements = _top_level(fd, size)
    if elements is None:
        return None
    fixed: list[tuple[int, int, str]] = []
    info: list = []
    tracks: list = []
    foreign: int | None = None
    crcs: list[int] = []
    bad: list[int] = []
    seek_heads: list[int] = []
    try:
        for element_id, offset, header, length in elements[:-1]:
            if element_id not in _SAFE_TOP_LEVEL and foreign is None:
                foreign = element_id
            if element_id == _SEEK_HEAD:
                seek_heads.append(offset)
            if element_id in (_SEEK_HEAD, _VOID):
                continue
            if element_id in (_INFO, _TRACKS):
                body = os.pread(fd, length, offset + header)
                children = _children(body, ordered=element_id == _TRACKS)
                if children is None:
                    return None
                if _has_crc(body):
                    crcs.append(element_id)
                    if not _crc_valid(body):
                        bad.append(element_id)
                inner = _foreign(body, element_id)
                if foreign is None:
                    foreign = inner
                if element_id == _INFO:
                    info.extend(children)
                else:
                    tracks.extend(children)
                continue
            scanned = _scan(fd, offset, header, length)
            if scanned is None:
                return None
            fixed.append((element_id, header + length, scanned[0]))
            if scanned[1]:
                crcs.append(element_id)
                if not scanned[2]:
                    bad.append(element_id)
    except OSError:
        return None
    extent = _segment_extent(fd)
    if extent is None:
        return None
    start, segment_header, declared = extent
    seek_ids, seek_problem, seek_crcs, seek_bad, seek_late = _check_seeks(
        fd, size, start, {e[1] for e in elements}, elements[-1][1], seek_heads)
    return _Header(elements[-1][1], fixed, info, tracks, foreign, tuple(sorted(crcs + seek_crcs)),
                   tuple(sorted(bad + seek_bad)), seek_ids, seek_problem, (segment_header, declared), seek_late)


def _first_difference(expected: list, actual: list) -> str:
    """The first element that is in one list of children and not in the other, named for a message."""
    missing = [item for item in expected if item not in actual]
    extra = [item for item in actual if item not in expected]
    if missing:
        different = any(item[0] == missing[0][0] for item in extra)
        return f"{_id_name(missing[0][0])} is {'different' if different else 'missing'}"
    if extra:
        return f"{_id_name(extra[0][0])} is unexpected"
    return "an element is there more or fewer times than it was"


def _late_difference(before: frozenset[tuple[int, int]], after: frozenset[tuple[int, int]]) -> str:
    """How the Seek entries that point past the first Cluster differ, for a message."""
    gone, new = sorted(before - after), sorted(after - before)
    if gone:
        seek_id, position = gone[0]
        moved = [p for i, p in new if i == seek_id]
        if moved:
            return (f"the entry for {_id_name(seek_id)} that points past the first Cluster was at {position} "
                    f"and is now at {moved[0]}")
        return f"the entry for {_id_name(seek_id)} at {position}, past the first Cluster, is gone"
    return f"a new entry for {_id_name(new[0][0])} points past the first Cluster"


def _verify_header(before: _Header, after: _Header | None, plan: MetadataPlan) -> str | None:
    """The first way the header before the first Cluster is not what it was plus the planned edit, else None.
    Every top-level element other than SeekHead, Void, Info and Tracks must be byte for byte what it was (a
    Tags, Chapters or Attachments element, a Cues element before the first Cluster, anything else), in the
    same order and count, which also means nothing was added before the first Cluster; the first Cluster is
    where it was. Info and every TrackEntry must have the very children they had (by id and value, recursively,
    Void and CRC-32 aside, whatever the order) except that the Title is gone when planned and each planned
    Name is gone or the planned one."""
    if after is None:
        return "the header of the edited file could not be read"
    if after.media_start != before.media_start:
        return f"the first Cluster moved from {before.media_start} to {after.media_start}"
    if after.seek_problem:
        return f"SeekHead: {after.seek_problem}"
    if after.seek_ids != before.seek_ids:
        gone = sorted(before.seek_ids - after.seek_ids)
        new = sorted(after.seek_ids - before.seek_ids)
        return ("SeekHead: it no longer indexes " + ", ".join(_id_name(i) for i in gone) if gone
                else "SeekHead: it now indexes " + ", ".join(_id_name(i) for i in new))
    if after.seek_late != before.seek_late:
        return f"SeekHead: {_late_difference(before.seek_late, after.seek_late)}"
    lost_crcs = Counter(before.crcs) - Counter(after.crcs)
    if lost_crcs:
        return f"the CRC-32 of {_short_name(min(lost_crcs))} is gone"
    if after.bad_crcs:
        return f"the CRC-32 of {_short_name(after.bad_crcs[0])} is not valid"
    if after.segment != before.segment:
        return f"the Segment's declared size is {_size_text(after.segment[1])} now, it was {_size_text(before.segment[1])}"
    if len(after.fixed) != len(before.fixed):
        return "an element was added or removed before the first Cluster"
    for was, now in zip(before.fixed, after.fixed):
        if was != now:
            return f"the {_id_name(was[0])} element changed (byte for byte) or moved"
    expected_info = [item for item in before.info if not (plan.title and item[0] == _TITLE)]
    if sorted(expected_info, key=repr) != after.info:
        return f"Info: {_first_difference(sorted(expected_info, key=repr), after.info)}"
    if len(after.tracks) != len(before.tracks):
        return "the number of tracks changed"
    changes = {n.track_id: n for n in plan.track_names}
    for index, (was, now) in enumerate(zip(before.tracks, after.tracks)):
        if was[0] != _TRACK_ENTRY or now[0] != _TRACK_ENTRY:
            return f"Tracks: an element other than a track entry ({_id_name(now[0])})"
        expected = list(was[1])
        change = changes.get(index)
        if change is not None:
            expected = [item for item in expected if item[0] != _TRACK_NAME]
            if change.new_name is not None:
                expected.append((_TRACK_NAME, change.new_name.encode("utf-8")))
        expected = sorted(expected, key=repr)
        if expected != list(now[1]):
            return f"track {index}: {_first_difference(expected, list(now[1]))}"
    return None


def _digest(fd: int, begin: int, end: int) -> str | None:
    """SHA-256 of bytes `begin` to `end` of the open file, read through the descriptor; None if it
    cannot be read to the end."""
    h, offset = hashlib.sha256(), begin
    try:
        while offset < end:
            chunk = os.pread(fd, min(_HASH_CHUNK, end - offset), offset)
            if not chunk:
                return None
            h.update(chunk)
            offset += len(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _attachment_digests(target: Path, ident: dict) -> list[tuple[str, str, int | None, str]] | None:
    """`(name, MIME type, UID, SHA-256 of the content)` of every attachment of the file `ident` describes
    (`mkvmerge -J`), extracted with `mkvextract attachments` into a private temp dir that is removed
    afterwards; `[]` for a file without any; None if an attachment could not be extracted."""
    attachments = ident.get("attachments") or []
    if not attachments:
        return []
    ids = [a.get("id") for a in attachments]
    if not all(isinstance(i, int) for i in ids):
        return None
    with tempfile.TemporaryDirectory(prefix="metaads-") as tmp:       # 0700, and gone when this block ends
        if _run_tool(["mkvextract", str(target), "attachments", *[f"{i}:{tmp}/{i}" for i in ids]],
                     _EXTRACT_TIMEOUT_S) is None:
            return None
        out = []
        for a in attachments:
            h = hashlib.sha256()
            try:
                with open(f"{tmp}/{a['id']}", "rb") as fh:
                    for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
                        h.update(chunk)
            except OSError:
                return None
            uid = (a.get("properties") or {}).get("uid")
            out.append((a.get("file_name") or "", a.get("content_type") or "", uid if isinstance(uid, int) else None,
                        h.hexdigest()))
        return out


@dataclass(frozen=True)
class _MediaBefore:
    """What the file looked like before the edit, read through a descriptor of it: the size, the SHA-256 of
    its tail (from `tail_start`: the last `_TAIL_BYTES`, but never before the first Cluster, because the
    header is what is edited), the content of every attachment and the header before the first Cluster."""
    size: int
    tail_start: int
    tail_sha: str
    attachments: list[tuple[str, str, int | None, str]]
    header: _Header


def _plan_fits(plan: MetadataPlan, header: _Header) -> str | None:
    """Why the plan cannot be applied and checked against `header`, else None: an element in it that the editor
    is not known to preserve (`_SAFE_CHILDREN`: mkvpropedit would drop it or leave a CRC-32 stale, silently),
    the Title or a Name the plan deletes is not where it says, or a track UID is another one."""
    if header.foreign is not None:
        return f"header has element 0x{header.foreign:X} that the editor is not known to preserve"
    if header.seek_problem:
        return f"the file's seek index is not consistent: {header.seek_problem}"
    if header.bad_crcs:
        return f"the CRC-32 of {_short_name(header.bad_crcs[0])} is not valid"
    if plan.title and not any(item[0] == _TITLE for item in header.info):
        return "the container title of the plan is not in the Info element"
    for change in plan.track_names:
        if change.new_name is not None and not shrinks_enough(change.name, change.new_name):
            return (f"renaming track {change.track_id} would not make its name {_MIN_SHRINK} bytes shorter: "
                    "mkvpropedit would have to move the element")
        if change.track_id >= len(header.tracks):
            return f"track {change.track_id} is not in the Tracks element"
        children = header.tracks[change.track_id][1]
        if not any(item[0] == _TRACK_NAME for item in children):
            return f"track {change.track_id} has no Name element"
        if change.uid is not None:
            uids = [item[1] for item in children if item[0] == _TRACK_UID]
            if uids != [change.uid]:
                return f"track {change.track_id} is not the track the plan names"
    return None


def _header_refusal(path: Path, plan: MetadataPlan) -> str | None:
    """Why a real run would leave the file alone because of its header (`_read_header`, `_plan_fits`), else
    None: read-only, for a dry run."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        return f"cannot open the file: {exc}"
    try:
        header = _read_header(fd, os.fstat(fd).st_size)
    finally:
        os.close(fd)
    if header is None:
        return "could not read the header of the file; left alone"
    unfit = _plan_fits(plan, header)
    return f"{unfit}; left alone" if unfit else None


def _media_before(path: Path, st: os.stat_result, ident: dict,
                  plan: MetadataPlan) -> tuple[str | None, _MediaBefore | None]:
    """The media, the header and the attachments of the file the plan was made from, read through a
    descriptor of it (never through the path): `(refusal, record)`. The file is opened and compared with `st`
    first, so this is that very file.

    The proof that an edit left the media alone is the size and a hash of the tail. A header-only edit that
    keeps the size and the tail bytes cannot have truncated or moved the media: mkvpropedit rewrites the
    header elements where they are (a removed or shortened element leaves a Void of the same size), so the
    clusters are not touched, and a cut or an append shows in the size and in the tail. This reads at most
    `_TAIL_BYTES` of the file, instead of the whole file the end of every track can need. The header is
    outside that window, so it is compared as raw EBML (`_verify_header`) and the attachments, whose bytes
    the plan does not touch, by content."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        return f"cannot open the file: {exc}", None
    try:
        if _identity(os.fstat(fd)) != _identity(st):
            return "the file changed since it was read, left alone", None
        header = _read_header(fd, st.st_size)
        if header is None:
            return "could not read the header of the file; left alone", None
        unfit = _plan_fits(plan, header)
        if unfit:
            return f"{unfit}; left alone", None
        tail_start = max(header.media_start, st.st_size - _TAIL_BYTES)
        sha = _digest(fd, tail_start, st.st_size)
        if sha is None:
            return "could not read the end of the file, left alone", None
        attachments = _attachment_digests(Path(f"/proc/{os.getpid()}/fd/{fd}"), ident)
        if attachments is None:
            return "could not read the attachments of the file, left alone", None
        return None, _MediaBefore(st.st_size, tail_start, sha, attachments, header)
    finally:
        os.close(fd)


def _verify_media(before: _MediaBefore, size_after: int, tail_after: str | None,
                  attachments_after: list[tuple[str, str, int | None, str]] | None) -> str | None:
    """The first sign that the edit cost the media or an attachment something, else None. The size must be
    exactly what it was, `tail_after` (the hash of the same byte range as before, taken only when the size
    is unchanged: None otherwise) the same, and every attachment must have the same name, MIME type, UID
    and content."""
    if size_after != before.size:
        return (f"the file is {size_after} bytes after an edit of the header that keeps the size, "
                f"it was {before.size}")
    if tail_after != before.tail_sha:
        return f"the last {before.size - before.tail_start} bytes of the file changed"
    if attachments_after is None:
        return "could not read the attachments of the edited file"
    if attachments_after != before.attachments:
        for was, now in zip(before.attachments, attachments_after):
            if was != now:
                return f"attachment {_q(was[0])} changed (its name, type, UID or content)"
        return "the attachments changed"
    return None


# --- the executor ---

def _restore_times(fd: int, atime_ns: int, mtime_ns: int) -> bool:
    """Put the access and modification times of the open file back (False if that failed). A header
    edit does not touch the video, so the file is the same one for everything that keys on its
    modification time: Jellyfin's subtitle cache (size:mtime) and the pipeline's state entries (size,
    mtime). With the size unchanged nothing re-extracts; a size change is reported to the caller.
    Through the descriptor, never the path: the path may name another file by now."""
    try:
        if os.fstat(fd).st_mtime_ns != mtime_ns:
            os.utime(fd, ns=(atime_ns, mtime_ns))
        return True
    except OSError:
        return False


_EDIT_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


@contextmanager
def hold_termination() -> Iterator[None]:
    """SIGTERM, SIGINT and SIGHUP held back (blocked in this thread, so they wait as pending) while it lasts, and
    delivered when the mask is put back. `strip_metadata_ads` holds them from the open of the file to its return: the
    edit, the restoring of the times and the whole read-back, and the CLI holds them over its call of it and the logging
    of the result (so that the outcome, FIXED or FAIL with its detail, is on record before a signal is acted on: a
    process that ends between the edit and the read-back leaves a file that was edited and never verified, and the next
    run, which sees nothing left to do, would never look at it). The per-file lock is an flock of this process, and a
    process that dies while mkvpropedit is still writing lets go of the lock under it, and another runner can take the
    lock and start on the same file. (Python starts a child with an empty signal mask, so mkvpropedit is made to ignore
    the same signals, `_ignore_termination`: a signal sent to the whole group, a systemd stop or a Ctrl-C, does not cut
    its write short either; only SIGKILL, and the timeout that sends it, end it.) Holds nest. Only the thread that calls
    this is protected: the CLI runs one file at a time in its main thread, which is where Python runs signal
    handlers."""
    try:
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, _EDIT_SIGNALS)
    except (AttributeError, OSError, ValueError):      # no thread masks here: nothing to hold the signals with
        yield
        return
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _ignore_termination() -> None:
    """`preexec_fn` of the mkvpropedit child, run between fork and exec: SIGTERM, SIGINT and SIGHUP are ignored for the
    program (an ignored signal stays ignored across exec). Safe here because this process is single-threaded when it
    edits."""
    for sig in _EDIT_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


_WATCH_INTERVAL_S = 0.05


class _EditorWatch:
    """A watchdog over mkvpropedit while it runs. A header edit in place only ever makes the file SMALLER or leaves its size
    alone (the planner sees to it: every edit frees at least `_MIN_SHRINK` bytes), so a file that GROWS is MKVToolNix 65
    (issue #3338, fixed in 72.0.0) relocating Info or Tracks and appending to the file again and again. The size of the open
    file is read every `_WATCH_INTERVAL_S` and mkvpropedit, with whatever it started, is killed at once if it grew at all
    (`grew_to` then says to what). The tick is a SIGALRM handler of the main thread, so that nothing else runs while a
    child is forked (no thread, no deadlock in `preexec_fn`); the child tells its pid through a pipe."""

    def __init__(self, fd: int, size: int) -> None:
        self.fd, self.size = fd, size
        self.pid: int | None = None
        self.grew_to: int | None = None
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)

    def child_setup(self) -> None:
        """`preexec_fn` of the mkvpropedit child (between fork and exec): say who it is, and ignore the signals that
        would cut its write short (`_ignore_termination`)."""
        os.write(self.write_fd, f"{os.getpid()}\n".encode())
        _ignore_termination()

    def tick(self, signum: int, frame: object) -> None:
        if self.grew_to is not None:
            return
        if self.pid is None:
            try:
                self.pid = int(os.read(self.read_fd, 64).split()[0])
            except (BlockingIOError, IndexError, ValueError, OSError):
                return
        try:
            size = os.fstat(self.fd).st_size
        except OSError:
            return
        if size > self.size:
            self.grew_to = size
            try:
                os.killpg(self.pid, signal.SIGKILL)         # the child leads its own group (`process_group=0`)
            except OSError:
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except OSError:
                    pass

    def close(self) -> None:
        for fd in (self.read_fd, self.write_fd):
            try:
                os.close(fd)
            except OSError:
                pass


@contextmanager
def _watching_the_size(fd: int, size: int) -> Iterator[_EditorWatch]:
    """The watchdog over the editor (`_EditorWatch`), armed while the block runs. Without the main thread (a signal handler
    cannot be installed elsewhere) there is no tick: the planner's rule that every edit shrinks the header is then all there is."""
    watch = _EditorWatch(fd, size)
    try:
        previous = signal.signal(signal.SIGALRM, watch.tick)
    except ValueError:
        previous = None
    try:
        if previous is not None:
            signal.setitimer(signal.ITIMER_REAL, _WATCH_INTERVAL_S, _WATCH_INTERVAL_S)
        yield watch
    finally:
        if previous is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        watch.close()


def _identity(st: os.stat_result) -> tuple:
    """Which file, in which state: device, inode, size, modification and change time."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _linked(links: int) -> str:
    return f"hard-linked ({links} links): an in-place edit would change every link; left alone"


def _names_the_file(path: Path, st: os.stat_result) -> bool:
    """Does `path` still name the file `st` (an `fstat` of the open file) describes?"""
    try:
        now = path.stat()
    except OSError:
        return False
    return (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino)


def _edit_command(target: str, plan: MetadataPlan) -> list[str]:
    """The one mkvpropedit call: container title and track names. Never `--tags`, `--chapters` or
    `--delete-attachment`."""
    cmd = ["mkvpropedit", target]
    if plan.title:
        cmd += ["--edit", "info", "--delete", "title"]
    for n in plan.track_names:
        cmd += ["--edit", n.selector, *n.action]
    return cmd


def strip_metadata_ads(path: Path, *, dry_run: bool = False,
                       before_write: Callable[[], str | None] | None = None) -> MetadataResult:
    """Remove the ad and credit text from the container title and track names of the MKV `path`, in
    place, with one `mkvpropedit` call, then verify it with a fresh read, all through the file's descriptor:
    the raw EBML header as planned (`_verify_header`; before the edit it must hold only elements that the
    editor is known to preserve, else SKIP), every attachment's content, the tags and the chapters
    as they were, and the media intact (`_media_before`: the same size and tail bytes). Hidden tags and
    chapter names with ad text are only reported. The caller holds the file's lock. A path that is a symlink is SKIPped.
    Never raises on a tool failure.

    The order is: read and plan; record the media, the header and the attachment contents; THEN the final
    gates, immediately before the edit: `before_write`, if given (the caller's playback and identity check; a string it returns
    refuses the edit: SKIP, nothing written), then the file is opened once and, on that open file,
    its link count (more than one hard link: SKIP, the edit would change every link) and its
    identity against the state the plan was made from (changed: SKIP). Everything after works on that
    open file, so a file that replaces the path meanwhile is not touched; a path that no longer names
    the edited file at the end is a FAIL. `dry_run` plans and writes nothing. The modification time is
    restored after the edit (`_restore_times`); if that fails the result is a FAIL saying the edit was
    applied."""
    p = str(path)
    if path.suffix.lower() != ".mkv":      # mkvpropedit reads Matroska only
        return MetadataResult(p, "SKIP", "not an mkv")
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):     # the file is edited by its own name, never through a link
            return MetadataResult(p, "SKIP", "a symlink: left alone (name the file it points to)")
        st = path.stat()
    except OSError as exc:
        return MetadataResult(p, "FAIL", f"cannot stat the file: {exc}")
    if not stat.S_ISREG(st.st_mode):
        return MetadataResult(p, "SKIP", "not a regular file")
    before = _snapshot(path)
    if before is None:        # nothing has been touched: left for a run in which the tools can read it
        return MetadataResult(p, "SKIP", "mkvmerge or mkvextract could not read the metadata; left alone")
    plan = plan_metadata_cleanup(before.ident, before.tags, before.chapters)
    changes, warnings = plan.describe(), plan.warnings()

    def done(status: str, detail: str) -> MetadataResult:
        return MetadataResult(p, status, detail, changes, True, warnings)

    if plan.empty:
        kept = f"nothing to remove; {len(warnings)} warning(s)" if warnings else "clean: no ad text in the metadata"
        return done("SKIP", kept)
    if st.st_nlink > 1:
        return done("SKIP", _linked(st.st_nlink))
    if dry_run:
        refusal = _header_refusal(path, plan)             # what a real run would leave alone, it says too
        return done("SKIP", refusal or f"dry-run: would remove {len(changes)} item(s)")

    # What the media looks like now, from the file the plan was made from; the edit must leave it so.
    refusal, media = _media_before(path, st, before.ident, plan)
    if refusal or media is None:
        return done("SKIP", refusal or "could not read the media of the file, left alone")

    # Nothing is prepared from here to the edit: the gates are the last thing before it.
    if before_write is not None:
        refusal = before_write()
        if refusal:
            return done("SKIP", refusal)
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        return done("FAIL", f"cannot open the file: {exc}")
    try:
        with hold_termination():     # the edit, the times, the read-back and the return of the result: signals wait
            return _edit_open_file(path, fd, st, before, plan, media, done)
    finally:
        os.close(fd)


def _edit_open_file(path: Path, fd: int, st: os.stat_result, before: _Snapshot, plan: MetadataPlan,
                    media: _MediaBefore, done: Callable[[str, str], MetadataResult]) -> MetadataResult:
    """The edit of `strip_metadata_ads`, on the open file `fd`: `st` is the state `before` and `plan`
    were made from, `media` what its media looked like. mkvpropedit is given `/proc/self/fd/N` and
    inherits the descriptor (its own `/proc/self`); this process names the same file
    `/proc/<pid>/fd/N` for the read-back tools. Called with SIGTERM, SIGINT and SIGHUP held (`hold_termination`)."""
    now = os.fstat(fd)
    if now.st_nlink > 1:         # linked since it was looked at
        return done("SKIP", _linked(now.st_nlink))
    if _identity(now) != _identity(st):
        return done("SKIP", "the file changed since it was read, left alone")

    try:
        with _watching_the_size(fd, now.st_size) as watch:
            r = subprocess.run(_edit_command(f"/proc/self/fd/{fd}", plan),
                               capture_output=True, text=True, timeout=_EDIT_TIMEOUT_S, pass_fds=(fd,),
                               process_group=0, preexec_fn=watch.child_setup)
        problem = None
        if watch.grew_to is not None:   # the watchdog killed it: a header edit never makes the file bigger
            problem = (f"mkvpropedit was stopped when the file grew from {now.st_size} to {watch.grew_to} bytes "
                       "(a header edit only ever shrinks it: MKVToolNix 65 relocating an element); not read back")
        elif r.returncode < 0:   # killed by a signal: nothing it wrote is to be trusted, whatever the file looks like
            problem = f"mkvpropedit was killed by signal {-r.returncode}"
        elif r.returncode > 1:   # 1 is warnings only; the check below judges the file
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
            problem = f"mkvpropedit failed: {tail[0][:200]}"
    except subprocess.TimeoutExpired:
        problem = "mkvpropedit timed out"
    except OSError as exc:
        problem = f"mkvpropedit could not run: {exc}"
    restored = _restore_times(fd, now.st_atime_ns, now.st_mtime_ns)
    edited = os.fstat(fd)

    def result(status: str, detail: str) -> MetadataResult:
        res = done(status, detail)
        res.mtime_restored = restored
        return res

    if problem:
        return result("FAIL", problem)
    after = _snapshot(Path(f"/proc/{os.getpid()}/fd/{fd}"))
    if after is None:
        return result("FAIL", "verify: the edited file could not be read back")
    mismatch = _verify(before, after)
    if mismatch:
        return result("FAIL", f"verify: {mismatch}")
    # The media, the attachments and the header (see `_media_before`): the same size and tail bytes, every
    # attachment with the same content, and the raw header as planned, all through the same open file.
    tail_after = (_digest(fd, media.tail_start, edited.st_size)
                  if edited.st_size == media.size else None)
    lost = (_verify_media(media, edited.st_size, tail_after,
                          _attachment_digests(Path(f"/proc/{os.getpid()}/fd/{fd}"), after.ident))
            or _verify_header(media.header, _read_header(fd, edited.st_size), plan))
    if lost:
        return result("FAIL", f"verify: {lost}")
    # The path must still name the file that was edited (checked on the descriptor, never by reopening it).
    if not _names_the_file(path, os.fstat(fd)):
        return result("FAIL", "the file was replaced while it was edited: the edit went to the file "
                              "that was checked and the new one at the path was not touched")
    if not restored:
        return result("FAIL", f"the edit was applied ({len(plan.describe())} item(s)), but the modification time "
                              "was not restored: the file looks new to everything that keys on it")
    return result("FIXED", f"removed {len(plan.describe())} item(s)")
