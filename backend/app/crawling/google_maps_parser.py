"""Google Maps 경로 상세 HTML을 클래스명 없이 구간별 데이터로 정리한다."""

import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser

VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
TIME = re.compile(
    r"(?:(오전|오후|午前|午後|AM|PM)\s*)?(\d{1,2}):(\d{2})(?:\s*(AM|PM))?",
    re.IGNORECASE,
)
DURATION = re.compile(
    r"(?:(?P<hours>\d+)\s*(?:시간|時間|hours?|hrs?|h)"
    r"(?:\s*(?P<minutes>\d+)\s*(?:분|分|minutes?|mins?))?"
    r"|(?P<only_minutes>\d+)\s*(?:분|分|minutes?|mins?))",
    re.IGNORECASE,
)
MODES = {
    "도보": "walk",
    "Walking": "walk",
    "徒歩": "walk",
    "버스": "bus",
    "Bus": "bus",
    "バス": "bus",
    "기차": "train",
    "Train": "train",
    "電車": "train",
    "列車": "train",
    "지하철": "subway",
    "Subway": "subway",
    "地下鉄": "subway",
    "트램": "tram",
    "Tram": "tram",
    "路面電車": "tram",
    "페리": "ferry",
    "Ferry": "ferry",
    "フェリー": "ferry",
}
YEN = re.compile(r"(?:JP¥|JPY\s*|¥)\s*([\d,]+)|([\d,]+)\s*円")


def clean_text(text: str) -> str:
    text = "".join(c for c in text if unicodedata.category(c) not in ("Co", "Cf"))
    return " ".join(text.split())


@dataclass(eq=False)
class _Element:
    tag: str
    attrs: dict[str, str | None]
    parent: "_Element | None" = field(default=None, repr=False)
    children: list = field(default_factory=list, repr=False)

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Element):
                yield from child.walk()

    def hidden(self) -> bool:
        node = self
        while node is not None:
            style = re.sub(r"\s+", "", node.attrs.get("style") or "").lower()
            if (
                node.tag in ("script", "style")
                or "hidden" in node.attrs
                or node.attrs.get("aria-hidden") == "true"
                or "display:none" in style
                or "visibility:hidden" in style
            ):
                return True
            node = node.parent
        return False

    def text(self, *, exclude_groups: bool = False) -> str:
        if self.hidden() or (exclude_groups and "data-group-id" in self.attrs):
            return ""
        return clean_text(
            " ".join(
                child.text(exclude_groups=exclude_groups)
                if isinstance(child, _Element)
                else child
                for child in self.children
            )
        )


class _HTMLTree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Element("root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Element(tag, dict(attrs), self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _headings(root: _Element) -> list[_Element]:
    return [n for n in root.walk() if n.tag == "h2" and not n.hidden()]


def _clock(text: str) -> str | None:
    match = TIME.search(unicodedata.normalize("NFKC", text))
    if match is None:
        return None
    meridiem, hour, minute, suffix = match.groups()
    hour, minute = int(hour), int(minute)
    period = (meridiem or suffix or "").upper()
    if period:
        if not 1 <= hour <= 12:
            raise ValueError(f"잘못된 12시간제 시각: {match.group(0)}")
        hour %= 12
        if period in ("오후", "午後", "PM"):
            hour += 12
    if hour > 23 or minute > 59:
        raise ValueError(f"잘못된 시각: {match.group(0)}")
    return f"{hour:02}:{minute:02}"


def _duration(text: str) -> tuple[int | None, str | None]:
    match = DURATION.search(unicodedata.normalize("NFKC", text))
    if match is None:
        return None, None
    minutes = int(match["hours"] or 0) * 60 + int(
        match["minutes"] or match["only_minutes"] or 0
    )
    return minutes, match.group(0)


def _elapsed(start: str | None, end: str | None) -> int | None:
    if start is None or end is None:
        return None
    start_hour, start_minute = map(int, start.split(":"))
    end_hour, end_minute = map(int, end.split(":"))
    return ((end_hour - start_hour) * 60 + end_minute - start_minute) % (24 * 60)


def _point(heading: _Element) -> dict:
    box = heading.parent
    while box is not None:
        if len(_headings(box)) == 1 and _clock(box.text()) is not None:
            break
        box = box.parent
    if box is None:
        raise ValueError(f"지점의 표시 시각을 찾지 못했습니다: {heading.text()}")
    text = box.text()
    platform = re.search(r"(?:승강장|Platform|番線)\s*([\w-]+)", text)
    return {
        "name": heading.text(),
        "displayedTime": _clock(text),
        "platform": platform.group(1) if platform else None,
    }


def _address(heading: _Element) -> str | None:
    # 주소는 끝점의 h2를 감싼 div 다음에 있는 텍스트다. 역은 없을 수 있다.
    parent = heading.parent
    if parent is None or parent.parent is None:
        return None
    siblings = [c for c in parent.parent.children if isinstance(c, _Element)]
    index = siblings.index(parent)
    if index + 1 >= len(siblings):
        return None
    sibling = siblings[index + 1]
    if any(n.attrs.get("data-group-id") for n in sibling.walk()):
        return None
    text = sibling.text()
    return text or None


def _distance(text: str) -> int | float | None:
    match = re.search(
        r"([\d,]+(?:\.\d+)?)\s*"
        r"(킬로미터|キロメートル|kilometers?|km|미터|メートル|meters?|m)(?![A-Za-z])",
        unicodedata.normalize("NFKC", text),
        re.IGNORECASE,
    )
    if match is None:
        return None
    meters = float(match.group(1).replace(",", ""))
    if match.group(2).lower() in (
        "킬로미터",
        "キロメートル",
        "km",
        "kilometer",
        "kilometers",
    ):
        meters *= 1000
    return int(meters) if meters.is_integer() else meters


def _yen(text: str) -> int | None:
    normalized = unicodedata.normalize("NFKC", text)
    matches = {
        int((prefix or suffix).replace(",", ""))
        for prefix, suffix in YEN.findall(normalized)
    }
    return next(iter(matches)) if len(matches) == 1 else None


def _group(group: _Element) -> dict:
    group_id = group.attrs["data-group-id"]
    header = next(
        (n for n in group.walk() if n.attrs.get("data-groupid") == group_id), None
    )
    if header is None:
        raise ValueError(f"이동 구간의 요약을 찾지 못했습니다: {group_id}")
    image = next(
        (
            n
            for n in header.walk()
            if n.tag == "img" and n.attrs.get("alt") in MODES and not n.hidden()
        ),
        None,
    )
    if image is None:
        raise ValueError(f"이동수단을 찾지 못했습니다: {group_id}")
    mode = MODES[image.attrs["alt"]]
    text = header.text()
    duration, duration_text = _duration(text)
    tokens = list(
        dict.fromkeys(
            n.text()
            for n in header.walk()
            if n.attrs.get("dir") == "ltr" and not n.hidden() and n.text()
        )
    )
    line = direction = service_type = None
    if mode != "walk":
        if tokens:
            line = text.split(tokens[0], 1)[0].strip() or None
            direction = tokens[-1]
            service_type = " ".join(tokens[:-1]) or None
        elif duration_text:
            line = text.split(duration_text, 1)[0].strip() or None
    normalized = unicodedata.normalize("NFKC", text)
    station_id = re.search(
        r"(?:정거장 ID|Stop ID|駅ID|乗換地点 ID)\s*:\s*([\w-]+)", normalized
    )
    return {
        "mode": mode,
        "points": [_point(h) for h in _headings(group)],
        "line": line,
        "serviceType": service_type,
        "direction": direction,
        "durationMinutes": duration,
        "fare": 0 if mode == "walk" else _yen(group.text()),
        "distanceMeters": _distance(text) if mode == "walk" else None,
        "departureStationId": station_id.group(1) if station_id else None,
    }


def extract_route(
    html: str, *, source_url: str | None = None, summary_text: str | None = None
) -> dict:
    """주요 지점·논리 구간을 추출한다. HTML 안의 스크립트는 실행하지 않는다."""
    tree = _HTMLTree()
    tree.feed(html)
    headings = _headings(tree.root)
    if len(headings) < 2:
        raise ValueError("출발지와 도착지 제목을 찾지 못했습니다.")
    groups = {}
    for node in tree.root.walk():
        group_id = node.attrs.get("data-group-id") or ""
        if re.fullmatch(r"transit_group_\d+", group_id):
            groups.setdefault(int(group_id.rsplit("_", 1)[1]), node)
    if not groups:
        raise ValueError("이동 구간의 data-group-id를 찾지 못했습니다.")
    ordered = [_group(groups[index]) for index in sorted(groups)]
    origin, destination = _point(headings[0]), _point(headings[-1])
    current = origin
    segments = []
    for index, group in enumerate(ordered):
        points = group["points"]
        if group["mode"] != "walk":
            if len(points) != 2:
                raise ValueError(
                    f"{index + 1}번 구간의 승차·하차 지점을 구분할 수 없습니다."
                )
            start, end = points
        else:
            start = current
            following_points = (
                ordered[index + 1]["points"] if index + 1 < len(ordered) else []
            )
            if index + 1 < len(ordered) and not following_points:
                raise ValueError("도보 뒤의 도착 지점을 구분할 수 없습니다.")
            end = following_points[0] if following_points else destination
        if current["name"] != start["name"]:
            raise ValueError(
                f"이동 구간이 연결되지 않습니다: {current['name']} → {start['name']}"
            )
        segment = {
            "order": index + 1,
            **{k: v for k, v in group.items() if k != "points"},
        }
        segment.update({"from": start, "to": end})
        gap = _elapsed(start["displayedTime"], end["displayedTime"])
        duration = group["durationMinutes"]
        segment["waitingAfterMinutesEstimate"] = (
            gap - duration
            if group["mode"] == "walk"
            and gap is not None
            and duration is not None
            and gap >= duration
            else None
        )
        segments.append(segment)
        current = end
    if current["name"] != destination["name"]:
        raise ValueError("마지막 구간이 도착지와 연결되지 않습니다.")

    if summary_text is None:
        summary_text = next((n.text() for n in tree.root.walk() if n.tag == "h1"), "")
    displayed_total, _ = _duration(summary_text)
    total = (
        displayed_total
        if displayed_total is not None
        else _elapsed(origin["displayedTime"], destination["displayedTime"])
    )
    total_fare = _yen(tree.root.text(exclude_groups=True))
    fare = {"amount": total_fare, "currency": "JPY"} if total_fare is not None else None

    def sum_minutes(items):
        values = [s["durationMinutes"] for s in items]
        return sum(values) if all(v is not None for v in values) else None

    transit = [s for s in segments if s["mode"] != "walk"]
    movement = sum_minutes(segments)
    waiting = (
        total - movement
        if total is not None and movement is not None and total >= movement
        else None
    )
    return {
        "sourceUrl": source_url,
        "summary": {
            "origin": {**origin, "address": _address(headings[0])},
            "destination": {**destination, "address": _address(headings[-1])},
            "durationMinutes": total,
            "durationSource": "displayed_summary"
            if displayed_total is not None
            else "endpoint_times",
            "fare": fare,
            "transitLegCount": len(transit),
            "transferCount": max(0, len(transit) - 1),
            "walkingMinutes": sum_minutes([s for s in segments if s["mode"] == "walk"]),
            "inVehicleMinutes": sum_minutes(transit),
            "waitingMinutesEstimate": waiting,
        },
        "segments": segments,
    }
