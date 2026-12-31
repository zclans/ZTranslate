"""Guard a recurrent outro without dropping ordinary thanks or quoted speech."""
import re
import unicodedata


def compact(text):
    return re.sub(r"[^\wぁ-んァ-ヶ一-龥]", "", unicodedata.normalize("NFKC", text))


OUTRO = re.compile(r"(?:ご?視聴(?:いただき|していただき)?ありがとうございま(?:した|す))+")
KOREAN = re.compile(r"시청(?:해|하여)?주셔서감사합니다")


def isolated_outro(text):
    return bool(OUTRO.fullmatch(compact(text)))


def recognition_loop(text):
    # Extreme decoder loops, not ordinary repeated words or fillers.
    return bool(re.search(r"(.)\1{15,}", text) or re.search(r"(.{2,16}?)\1{7,}", compact(text)))


def added_ellipsis(source, text):
    return bool(re.search(r"…|\.{3,}", text) and not re.search(r"…|\.{3,}", source))


def unsupported_outro(source, text):
    japanese = compact(source)
    return bool(KOREAN.search(compact(text))) and not (
        any(word in japanese for word in ("視聴", "見て", "ご覧", "観て", "見に来"))
        and any(word in japanese for word in ("ありがと", "有難", "感謝")))


def safe_partial(source, text):
    # Hold a possible invented sign-off until its meaning is clear.
    normalized = compact(text)
    return not unsupported_outro(source, text) and not any(
        normalized.endswith(phrase[:i]) for phrase in ("시청해주셔서감사합니다", "시청하여주셔서감사합니다",
                                                     "시청주셔서감사합니다")
        for i in range(1, len(phrase)))
