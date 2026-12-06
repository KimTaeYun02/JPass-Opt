import re
import unicodedata


def parse_clock_minutes(text: str) -> int | None:
    """화면에 표시된 시각을 자정부터의 분으로 변환한다."""
    match = re.search(
        r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)",
        unicodedata.normalize("NFKC", text),
    )
    if match is None:
        return None
    return int(match[1]) * 60 + int(match[2])


def parse_duration(text: str) -> int | None:
    """일본어 소요시간을 분으로 변환한다. 인식할 수 없으면 None."""
    text = unicodedata.normalize("NFKC", text).split("(")[0]
    hours = re.search(r"(\d+)\s*時間", text)
    minutes = re.search(r"(\d+)\s*分", text)
    if not hours and not minutes:
        return None
    try:
        return (int(hours.group(1)) * 60 if hours else 0) + (
            int(minutes.group(1)) if minutes else 0
        )
    except ValueError:
        return None


def parse_fee(text: str) -> int | None:
    """일본어 운임을 엔 단위 정수로 변환한다. 인식할 수 없으면 None."""
    text = unicodedata.normalize("NFKC", text)
    match = re.search(r"([\d,]+)\s*円", text)
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None
