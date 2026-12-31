"""Keep a model's remarks and leftover Japanese letters out of the subtitles.

Only shapes that a subtitle cannot have are touched. Nothing here asks a model.
"""
import re

MARKER = re.compile(r"(\[\[.*?(?:\]\]|$))", re.DOTALL)
JAPANESE = r"ぁ-ゖァ-ヺー一-龯々"
KANJI = re.compile(r"[一-龯々]")
# A Japanese spelling in parentheses after its Korean: 사쿠라(サクラ)의
GLOSS = re.compile(rf"\s?[(（](?=[^()（）]*[{JAPANESE}])[^()（）가-힣]*[)）]")
JAPANESE_RUN = re.compile(rf"[가-힣]?[{JAPANESE}]+")
# A long hiragana run is an untranslated phrase, not a name to be spelled out.
PHRASE = re.compile(r"[ぁ-ゖ]{6,}")
QUOTED = re.compile(rf"\s*[\"'“‘][^\"'”’\n]*[{JAPANESE}]")
REMARK = re.compile(r"불완전한 발화|이전 발화|앞선? 발화|앞 발화|원문 그대로|번역 결과|들리는 대로 옮|"
                    r"발음대로 옮|한국어로 옮기|고유명사가|지침에 따라|확정된 (?:이전 )?번역|그대로 두었습니다")
LABEL = re.compile(r"^\s*(?:output|korean|translation|번역|자막)\s*[:：]\s*", re.I)
MARKUP = re.compile(r"<[^<>\n]{0,20}>|\*{2,}|~{2,}")

COMMENTARY, UNTRANSLATED = "commentary", "japanese"

_KANA = dict(zip(
    "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヰヱヲ"
    "ガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポヴァィゥェォャュョヮヵヶ",
    "아이우에오카키쿠케코사시스세소타치츠테토나니누네노하히후헤호마미무메모야유요라리루레로와이에오"
    "가기구게고자지즈제조다지즈데도바비부베보파피푸페포부아이우에오야유요와카케"))
_PAIRS = {small: dict(zip(bases.split(), sounds)) for small, bases, sounds in (
    ("ャ", "キ シ チ ニ ヒ ミ リ ギ ジ ヂ ビ ピ", "캬샤차냐햐먀랴갸자자뱌퍄"),
    ("ュ", "キ シ チ ニ ヒ ミ リ ギ ジ ヂ ビ ピ テ デ フ", "큐슈추뉴휴뮤류규주주뷰퓨튜듀퓨"),
    ("ョ", "キ シ チ ニ ヒ ミ リ ギ ジ ヂ ビ ピ", "쿄쇼초뇨효묘료교조조뵤표"),
    ("ァ", "フ ツ ヴ ク グ", "파차바콰과"),
    ("ィ", "フ テ デ ウ ヴ ツ ク", "피티디위비치퀴"),
    ("ゥ", "ト ド", "투두"),
    ("ェ", "フ シ チ ジ ウ ヴ ツ ク", "페셰체제웨베체퀘"),
    ("ォ", "フ ウ ヴ ツ ク", "포워보초쿼"))}


def spell_kana(text):
    """サクラ → 사쿠라. A leading Hangul syllable may take the first ン or ッ."""
    result, bases = [], []
    text = re.sub("(?:ション|しょん)", "션", text)  # the usual Korean spelling
    for char in text:
        kana = chr(ord(char)+0x60) if "ぁ" <= char <= "ゖ" else char
        if kana == "ー":
            continue
        if kana in "ンッ":
            last = result[-1] if result else ""
            if "가" <= last <= "힣" and (ord(last)-0xAC00) % 28 == 0:
                result[-1] = chr(ord(last) + (4 if kana == "ン" else 19))
            elif kana == "ン":
                result.append("응")
            continue
        sound = _PAIRS.get(kana, {}).get(bases[-1]) if bases else None
        if sound:
            result[-1] = sound
        else:
            result.append(_KANA.get(kana, char))
        bases.append(kana)
    return "".join(result)


def _outside(raw, change):
    """Apply a change to the text only. Alignment markers quote Japanese on purpose."""
    return "".join(piece if piece.startswith("[[") else change(piece) for piece in MARKER.split(raw))


def _spell_run(match):
    run = match.group()
    if KANJI.search(run):
        # Hiragana beside kanji belongs to that word: never leave it half converted.
        return re.sub(r"[ァ-ヺー]{2,}", lambda m: spell_kana(m.group()), run)
    return spell_kana(run)


def _spell(piece):
    piece = JAPANESE_RUN.sub(_spell_run, GLOSS.sub("", piece))
    return re.sub(r"(?<=[가-힣])[・･](?=[가-힣])", "·", piece)


def _english(text, source):
    """English words the speaker did not say."""
    known = source.lower()
    return [word for word in re.findall(r"[A-Za-z][a-z']+", text) if word.lower() not in known]


def is_commentary(source, text):
    long = len(text) > 1.5*len(source) + 10
    return bool(len(_english(text, source)) >= 6 or len(text) > 3*len(source) + 40
                or (long and (QUOTED.match(text) or REMARK.search(text)))
                or (re.fullmatch(r"\s*[(（][^()（）]*[)）]\s*", text) and not re.search(r"[(（]", source)))


def presentable(source, text):
    """Whether a partial translation may be shown before the answer is complete."""
    text = text.strip()
    if "\n" in text or MARKUP.search(text) or KANJI.search(text) or PHRASE.search(text):
        return False
    if text[:1] in "\"'“‘(（" and not (len(text) > 2 and re.match(r"[\"'“‘(（][가-힣A-Za-z0-9 ,.!?]+[\"'”’)）]", text)):
        return False
    return len(_english(text, source)) < 3 and not is_commentary(source, text)


def show_kana(text):
    return _spell(text)


def japanese_words(raw):
    """Words left in Japanese, to name them when asking again."""
    text = GLOSS.sub("", MARKER.sub("", raw))
    return list(dict.fromkeys(re.findall(rf"[{JAPANESE}]+", text)))[:8]


def clean(source, raw):
    """Return (usable raw answer or "", problem). A problem is worth one more request."""
    plain = lambda piece: MARKER.sub("", piece).strip()
    lines = [line for line in MARKUP.sub("", raw).splitlines() if plain(line)]
    if any(is_commentary(source, plain(line)) for line in lines):
        # The real answer usually follows the remarks as the last paragraph.
        answer = LABEL.sub("", lines[-1])
        text = plain(answer)
        if (len(lines) == 1 or is_commentary(source, text) or not re.search("[가-힣]", text)
                or _english(text, source)[2:] or REMARK.search(text) or QUOTED.match(text)
                or (len(source) >= 12 and len(text) < len(source)/4)):
            return "", COMMENTARY
        lines = [answer]
    if not lines:
        return "", COMMENTARY
    cleaned = " ".join(line.strip() for line in lines)
    if MARKUP.search(raw):
        cleaned = _outside(cleaned, lambda piece: re.sub(r" {2,}", " ", piece))
    leftover = plain(_outside(cleaned, lambda piece: GLOSS.sub("", piece)))
    problem = UNTRANSLATED if KANJI.search(leftover) or PHRASE.search(leftover) else None
    return _outside(cleaned, _spell), problem
