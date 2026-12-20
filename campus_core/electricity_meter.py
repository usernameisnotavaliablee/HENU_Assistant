"""从官方房间目录定位电表，按楼栋已确认的规则区分表型。"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal


_LONGZIHU_CAMPUS = "龙子湖"
_LONGZIHU_DORMS = tuple(f"{number}斋" for number in "一二三四五六七八")
_LONGZIHU_DORM_ALIASES = {f"{i}斋": name for i, name in enumerate(_LONGZIHU_DORMS, 1)}


class ElectricityError(Exception):
    pass


class ElectricityInputError(ElectricityError):
    pass


class MeterLookupError(ElectricityInputError, ValueError):
    """目录和各查询入口共享地址错误及可供重查的候选项。"""

    def __init__(self, message: str, candidates: tuple["LookupCandidate", ...] = (), *,
                 reason: str = "missing"):
        super().__init__(message)
        self.candidates = tuple(candidates)
        self.reason = reason


@dataclass(frozen=True)
class LookupCandidate:
    """查不到或多处匹配时给用户的近似选项，command_text 可直接再查。"""

    campus: str
    building: str
    room: str
    command_text: str
    floor: str | None = None
    meter: str | None = None


@dataclass(frozen=True)
class RoomOption:
    id: str
    name: str


@dataclass(frozen=True)
class FloorDirectory:
    campus: str
    building: str
    floor: str
    rooms: tuple[RoomOption, ...]
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedMeter:
    kind: Literal["aircon", "lighting", "unknown"]
    campus: str
    building: str
    floor: str
    room: str
    label: str
    roomverify: str

    def query_params(self, *, schoolcode: str, pay_pro_id: str, business_type: str) -> dict[str, str]:
        return {
            "schoolcode": schoolcode, "payProId": pay_pro_id,
            "businesstype": business_type, "roomverify": self.roomverify,
        }


def _normalize(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split())


def _building(value: str) -> str:
    return re.sub(r"(?:号(?:公寓|宿舍|楼|栋)?|栋|幢)$", "", _normalize(value))


def _campus_key(value: str) -> str:
    name = _normalize(value).removesuffix("校区")
    return _LONGZIHU_CAMPUS if name == "郑州" else name


def _building_key(campus: str, value: str) -> str:
    name = _building(value)
    return _LONGZIHU_DORM_ALIASES.get(name, name) if campus == _LONGZIHU_CAMPUS else name


def _floor(value: str) -> str:
    return re.sub(r"[楼层]$", "", _normalize(value))


def _numbered_building(value: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"([^0-9]*)([0-9]+)", _building(value))
    return (match[1], match[2]) if match else None


def _area(value: str) -> str:
    return re.sub(r"(?:学生公寓|公寓|宿舍|园区)$", "", value)


@dataclass(frozen=True)
class MeterAddress:
    place: str
    number: str
    meter: Literal["aircon", "lighting", "both"] | None
    building_number: str | None = None
    floor: str | None = None
    campus: str | None = None

    @property
    def is_longzihu_dorm(self) -> bool:
        return self.campus == _LONGZIHU_CAMPUS and self.place in _LONGZIHU_DORMS and self.building_number is None

    def matches_building(self, campus: str, building: str, aliases: tuple[str, ...], *, exact=False) -> bool:
        campus_key = _campus_key(campus)
        if self.campus is not None and campus_key != self.campus:
            return False
        if exact or self.is_longzihu_dorm:
            return _building_key(campus_key, building) == self.place
        numbered = _numbered_building(building)
        if numbered is None:
            return False
        stem, number = numbered
        return self.building_number in (None, number) and matches_area(self.place, campus, stem, aliases)

    def compact_building_prefixes(self, buildings: Sequence[str]) -> set[str]:
        prefixes = {parts[1] for name in buildings if (parts := _numbered_building(name))
                    and self.number.startswith(parts[1]) and self.number != parts[1]}
        if not prefixes and len(buildings) > 1:
            raise MeterLookupError("该园区有多个楼栋，请补楼号。")
        return prefixes

    def matching_buildings(self, rows, *, exact=False, per_floor=False):
        """先按校区、园区或指定楼栋过滤。导入目录每层一行，判断是否跨栋前要去重。"""
        matches = [(campus, name, data) for campus, name, aliases, data in rows
                   if self.matches_building(campus, name, aliases, exact=exact)]
        if not exact and self.building_number is None and not self.is_longzihu_dorm:
            buildings = [(campus, name) for campus, name, _ in matches]
            if per_floor:
                buildings = {(_normalize(campus), _building(name)) for campus, name in buildings}
            prefixes = self.compact_building_prefixes([name for _, name in buildings])
            if prefixes:
                return [data for _, name, data in matches if _numbered_building(name)[1] in prefixes]
        return [data for _, _, data in matches]


def parse_meter_text(text: str, *, meter: str | None = None, floor: str | None = None) -> MeterAddress:
    text = re.sub(r"^(?:帮我查|查询|查)", "", unicodedata.normalize("NFKC", text).strip()).strip()
    address, option, suffix = text.partition("--floor")
    if option and not suffix[:1].isspace():
        raise MeterLookupError("楼层格式无效，请使用 --floor <楼层号>。")
    floor_number = None
    for value in (suffix if option else None, floor):
        if value is None:
            continue
        number = _floor(value)
        if len(value.split()) != 1 or not number or number.startswith("--"):
            raise MeterLookupError("楼层格式无效，请使用 --floor <楼层号>。")
        if floor_number and floor_number != number:
            raise MeterLookupError("请指定一个明确的楼层。")
        floor_number = number
    campus_match = re.match(r"^([^0-9]+?)校区\s*(?=[^0-9\s]|[1-8]斋)", address)
    campus = _campus_key(campus_match[1]) if campus_match else None
    if campus_match:
        address = address[campus_match.end():]
    dorm = re.match(r"^\s*([1-8一二三四五六七八]斋)(?=\s*[0-9])", address)
    if dorm and campus in (None, _LONGZIHU_CAMPUS):
        campus = _LONGZIHU_CAMPUS
        address = _building_key(campus, dorm[1]) + address[dorm.end():]
    # 保留两个数字段之间的分隔，其余空格可由用户自由输入。
    address = re.sub(r"(?<=[0-9])\s+(?=[0-9])", " ", address.strip())
    address = re.sub(r"(?<![0-9])\s+|\s+(?![0-9])", "", address)
    match = re.fullmatch(
        r"([^0-9]+)(?:([0-9]+)(?: |号(?:公寓|宿舍|楼|栋)?|栋|幢))?"
        r"([0-9]+)(?:房间|房|室)?"
        r"(?:(?:的)?(?:(空调|照明)(?:电量|电费|电|表)?|(空调和照明|照明和空调|两块都查|都查)))?",
        address,
    )
    if not match:
        raise MeterLookupError("请提供园区和房间编号。")
    place, building_number, number, label, both = match.groups()
    kind = "both" if both else {"空调": "aircon", "照明": "lighting"}.get(label)
    if meter and kind and meter != kind:
        raise MeterLookupError("地址和 meter 指定的表型不一致。")
    return MeterAddress(_area(place), number, meter or kind, building_number, floor_number, campus)


def matches_area(place: str, campus: str, stem: str, aliases: tuple[str, ...]) -> bool:
    campus = _normalize(campus)
    areas = {_area(stem), *(_area(_normalize(alias)) for alias in aliases)}
    return any(
        place == prefix + name for prefix in ("", campus, campus.removesuffix("校区"))
        for name in areas if name
    )


def _similarity(place: str, names: Sequence[str]) -> float:
    score = max((SequenceMatcher(None, place, name).ratio() for name in names if name), default=0.0)
    if any(len(name) >= 2 and (name in place or place in name) for name in names):
        return max(score, 0.85)
    return score


def _candidate(campus: str, building: str, room: str, meter: str | None, floor: str | None = None) -> LookupCandidate:
    campus_label = _normalize(campus).removesuffix("校区") + "校区"
    suffix = {"lighting": "照明", "aircon": "空调", "both": "空调和照明"}.get(meter, "")
    command = f"{campus_label} {_building(building)} {room}{suffix}"
    if floor is not None:
        command += f" --floor {_floor(floor)}"
    return LookupCandidate(campus, building, room, command, floor, meter)


def suggest_targets(
    buildings: Sequence[tuple[str, str, tuple[str, ...]]], address: MeterAddress | str, *, limit: int = 3,
) -> tuple[LookupCandidate, ...]:
    """按园区相似度给出楼栋建议，房号仍须重查。"""
    if isinstance(address, str):
        try:
            address = parse_meter_text(address)
        except MeterLookupError:
            return ()
    scored = []
    for campus, building, aliases in buildings:
        if address.campus is not None and _campus_key(campus) != address.campus:
            continue
        numbered = _numbered_building(building)
        if numbered is None:
            continue
        stem, prefix = numbered
        if address.building_number not in (None, prefix):
            continue
        names = [_area(stem), _area(_normalize(campus)), _normalize(campus).removesuffix("校区"),
                 *(_area(_normalize(alias)) for alias in aliases)]
        score = _similarity(address.place, names)
        room = address.number
        if address.building_number is None and room.startswith(prefix):
            room = room[len(prefix):]
            score += 0.5
        if room:
            scored.append((score, _candidate(campus, building, room, address.meter, address.floor)))
    scored.sort(key=lambda item: item[0], reverse=True)
    return tuple(dict.fromkeys(candidate for _, candidate in scored))[:limit]


def resolve_meter_text(
    directory: tuple[FloorDirectory, ...], address: MeterAddress | str, *, require_pair: bool = False, exact=False,
) -> tuple[ResolvedMeter, ...]:
    if isinstance(address, str):
        address = parse_meter_text(address)
    rows = ((e.campus, e.building, e.aliases, e) for e in directory)
    floors = address.matching_buildings(rows, exact=exact, per_floor=True)
    if address.floor is not None:
        floors = [e for e in floors if _floor(e.floor) == address.floor]
    return select_meters(floors, address, require_pair, exact=exact)


def resolve_meters(
    directory: tuple[FloorDirectory, ...], *, campus: str, building: str, room: str,
    meter: Literal["aircon", "lighting", "both"] | None = None, floor: str | None = None,
    require_pair: bool = False,
) -> tuple[ResolvedMeter, ...]:
    """directory 包含该分表楼栋的候选楼层，ID 来自每层官方 roomlist。"""
    address = exact_address(campus, building, room, meter, floor)
    return resolve_meter_text(directory, address, require_pair=require_pair, exact=True)


def exact_address(campus, building, room, meter=None, floor=None) -> MeterAddress:
    if not all(isinstance(item, str) for item in (campus, building, room)):
        raise MeterLookupError("请给出校区、楼栋和实际房号。")
    campus_key = _campus_key(campus)
    building_key = _building_key(campus_key, building)
    room_number = re.sub(r"(?:房间|房|室)$", "", _normalize(room))
    if not campus_key or not building_key or not re.fullmatch(r"[0-9]+", room_number):
        raise MeterLookupError("请给出校区、楼栋和实际房号。")
    if meter not in (None, "aircon", "lighting", "both"):
        raise MeterLookupError("请选择空调、照明或两项。")
    if floor is not None and (not isinstance(floor, str) or not _floor(floor)):
        raise MeterLookupError("楼层格式无效。")

    return MeterAddress(building_key, room_number, meter, floor=_floor(floor) if floor else None, campus=campus_key)


def select_meters(floors: Sequence[FloorDirectory], address: MeterAddress, require_pair: bool, *, exact=False):
    """只从已匹配楼栋和楼层的目录中取表。连写编号需有同层房号佐证。"""
    if exact and not floors:
        raise MeterLookupError("官方目录中未匹配到该校区、楼栋或楼层。", reason="no_match")
    untyped, meter = address.is_longzihu_dorm, address.meter
    compact = not exact and address.building_number is None
    if untyped and meter is not None:
        raise MeterLookupError("暂无法确认龙子湖该房间的表型，去掉空调或照明选项后可查官方读数。")
    matches = {}
    for entry in floors:
        labels = {}
        for item in entry.rooms:
            label = _normalize(item.name).removesuffix("房间")
            labels[label] = None if label in labels else item
        room = address.number
        names = {"unknown": room}
        if not untyped:
            building = _numbered_building(entry.building)
            if building is None:
                raise MeterLookupError("官方楼栋没有唯一楼号，无法按分表规则匹配。")
            prefix = building[1]
            if compact and room not in labels:
                continue
            if compact and room.startswith(prefix):
                actual = room[len(prefix):]
                if actual in labels:
                    if prefix + room in labels:
                        raise MeterLookupError("官方目录无法区分实际房号与照明表编号，请核对房间。")
                    room = actual
                elif prefix + room not in labels:
                    raise MeterLookupError("目录缺少同房的实际房号，无法确认这个编号的表型。")
            if room in labels and room.startswith(prefix) and room[len(prefix):] in labels:
                raise MeterLookupError("该编号可能是照明表，请填写实际房号并另选表型。")
            names = {"aircon": room, "lighting": prefix + room}

        options = {}
        for kind, name in names.items():
            if name not in labels:
                continue
            option = labels[name]
            if option is None:
                raise MeterLookupError("官方目录有重复电表项，请核对房间。")
            if not option.id.strip():
                raise MeterLookupError("官方目录未提供电表 ID。")
            options[kind] = ResolvedMeter(kind, entry.campus, entry.building, entry.floor, room, option.name, option.id)
        if options:
            campus = _campus_key(entry.campus)
            key = campus, _building_key(campus, entry.building), _floor(entry.floor), room
            if key in matches:
                raise MeterLookupError("官方目录有重复电表项，请核对房间。")
            matches[key] = (entry, room, options)

    if not matches:
        raise MeterLookupError("官方目录未收录该园区的这个编号，请更新目录或核对编号。", reason="no_match")
    if len(matches) > 1:
        candidates = tuple(_candidate(e.campus, e.building, room, meter, e.floor)
                           for e, room, _ in list(matches.values())[:3])
        raise MeterLookupError("该编号匹配多个目录项，请补楼层、楼栋或校区。", candidates, reason="ambiguous")
    _, _, options = next(iter(matches.values()))
    if len({item.roomverify for item in options.values()}) != len(options):
        raise MeterLookupError("空调和照明指向同一目录 ID，请核对表型。")
    if require_pair and not untyped and len(options) != 2:
        raise MeterLookupError("目录未确认该房间为空调、照明分表，请核对表型。")
    if meter == "both" and len(options) != 2:
        raise MeterLookupError("目录未同时提供空调表和照明表。")
    if meter in (None, "both"):
        return tuple(options.values())
    if meter not in options:
        raise MeterLookupError("官方目录未找到指定类型的电表。")
    return (options[meter],)
