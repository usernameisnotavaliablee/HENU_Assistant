"""用有效的云缴费会话查询已选房间的剩余电量。"""

import argparse
import json
import hashlib
import logging
import os
import re
import shlex
import stat
import sys
import time
import tomllib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import cache, partial
from http.cookiejar import Cookie
from pathlib import Path
from uuid import uuid4
from urllib.parse import parse_qsl, urlsplit

import httpx

from .atomic_io import atomic_write_json, file_transaction
from .wmxy_auth import AuthCredentialsError, AuthError, AuthNetworkError, AuthTimeout, login_and_refresh
from .electricity_meter import (
    FloorDirectory, MeterAddress, MeterLookupError, ResolvedMeter, RoomOption, _campus_key, _floor, _normalize,
    _numbered_building, exact_address, matches_area, parse_meter_text, resolve_meter_text,
    select_meters, suggest_targets,
)

ORIGIN = "https://h5cloud.17wanxiao.com:18443"
ROOM_STATE = f"{ORIGIN}/CloudPayment/user/getRoomState.do"
ROOM_CATALOG = f"{ORIGIN}/CloudPayment/user/getRoom.do"
ROOM_ACCESS = f"{ORIGIN}/CloudPayment/user/checkRoomCount.do"
# 云缴费换票：token=校区 sessionId，302 时下发可用的 SESSION。2026-11-19 实测。
PAY_EXCHANGE = f"{ORIGIN}/CloudPayment/user/pay.do"
EXCHANGE_PARAMS = {"UAinfo": "wanxiao", "systemType": "Android", "versioncode": "10589101"}
EXCHANGE_HEADERS = {"X-Requested-With": "com.newcapec.mobile.ncp"}
ADDRESS_FIELDS = {"campus", "building", "room"}
PROJECT_FIELDS = {"schoolcode", "payProId", "businesstype"}
ROOM_FIELDS = PROJECT_FIELDS | {"roomverify"}
CONTEXT_FIELDS = PROJECT_FIELDS | {"cookie", "referer"}
DEVICE_FIELDS = {"deviceId": "device_id", "telephoneModel": "device_model",
                 "shebeixinghao": "device_product", "telephoneInfo": "device_release"}
LOGIN_FIELDS = {"login_token", "user_id", "login_name", "device_id"}
RENEWAL_FIELDS = {"session_id", "custom_id", *LOGIN_FIELDS, *DEVICE_FIELDS.values()}
CONTEXT_EXTRAS = RENEWAL_FIELDS | {"directory", "cookie_jar", "operator_scope"}

# httpx 的 INFO 请求日志含完整 URL，云缴费查询参数里有电表 ID，不进宿主日志。
logging.getLogger("httpx").addFilter(lambda record: ORIGIN not in str(record.args))
# httpcore 的 DEBUG 会打印响应头（含 Set-Cookie）。
logging.getLogger("httpcore").setLevel(logging.WARNING)


class ElectricityError(Exception):
    pass


class ElectricityInputError(ElectricityError):
    pass


class ElectricityLookupError(ElectricityInputError):
    """查不到或多处匹配；candidates 为可直接再查的近似选项。"""

    def __init__(self, message: str, candidates=()):
        super().__init__(message)
        self.candidates = tuple(candidates)


class ElectricityAuthError(ElectricityError):
    pass


class ElectricityExpiredError(ElectricityAuthError):
    """官方选房接口明确认定会话过期。"""


class ElectricityAccessDenied(ElectricityError):
    """服务端暂未允许选房或额度受限；不是登录失效，不要触发 token 轮换。"""


class ElectricityNetworkError(ElectricityError):
    pass


class ElectricityTimeout(ElectricityNetworkError):
    pass


class ElectricityProtocolError(ElectricityError):
    pass


@dataclass(frozen=True)
class Reading:
    quantity: Decimal | None
    unit: str | None
    currency_balance: None
    queried_at: str


class MeterProgress:
    """每单最多两块表。只有查询线程写，换整份快照，超时方始终读到完整的上一次更新。"""

    def __init__(self):
        self.reset(str)

    def reset(self, on_meter_error, *, renew=False):
        self.results: dict[ResolvedMeter, Reading | ElectricityError | None] = {}
        self.on_meter_error = on_meter_error
        self.renew = renew

    def read(self, http, context, address, read_meter, deadline):
        validate_context(context)
        if not context["cookie"].strip():
            raise ElectricityExpiredError("云缴费会话已过期。")
        _restore_jar(http, context)
        if not self.results:
            self.results = dict.fromkeys(_directory_meters(http, address, context))
        for meter, previous in self.results.items():
            if previous is not None and not isinstance(previous, ElectricityAuthError):
                continue
            try:
                params = meter.query_params(schoolcode=context["schoolcode"], pay_pro_id=context["payProId"],
                                            business_type=context["businesstype"])
                read = partial(query_balance, http, params, cookie=_query_cookie(http, context, ROOM_STATE),
                               referer=context["referer"])
                value = read() if read_meter is None else read_meter(meter.roomverify, read)
                if value.quantity is None:
                    raise ElectricityProtocolError("云缴费未返回该表电量。")
            except ElectricityError as exc:
                value = exc
            if deadline is not None and time.monotonic() > deadline:
                value = ElectricityTimeout("电量查询超时。")
            self.results = {**self.results, meter: value}
        return self.partial()

    def partial(self, interrupted=None):
        """成功、部分失败和超时都从同一份快照生成结果。"""
        results = self.results
        success = any(isinstance(v, Reading) for v in results.values())
        if interrupted:
            if not success:
                return []
            results = {m: interrupted if v is None or isinstance(v, ElectricityAuthError) else v
                       for m, v in results.items()}
        elif self.renew or not success:
            for value in results.values():
                if isinstance(value, ElectricityAuthError):
                    raise value
            if not success:
                for error in results.values():
                    if len(results) == 1 or isinstance(error, ElectricityAccessDenied):
                        raise error
        return [
            {"campus": m.campus, "building": m.building, "floor": m.floor, "room": m.room,
             "meter": m.kind, "label": m.label,
             **(asdict(v) if isinstance(v, Reading) else {"error": self.on_meter_error(v)})}
            for m, v in results.items()
        ]


def _session_headers(cookie: str, referer: str) -> dict[str, str]:
    def valid(value):
        return isinstance(value, str) and value and value.isascii() and value.isprintable() and value == value.strip()

    if not valid(cookie):
        raise ElectricityInputError("缺少有效的云缴费会话。")
    if not valid(referer):
        raise ElectricityInputError("缺少云缴费页面地址。")
    page = re.split(r"[?#]", referer, maxsplit=1)[0]
    if re.sub(r"(?i)^https:", "https:", page) != ORIGIN + "/CloudPayment/bill/selectPayProject.do":
        raise ElectricityInputError("云缴费页面地址不匹配。")
    return {"Cookie": cookie, "Referer": referer, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


_EXCHANGE_HTTP_REASONS = {
    401: "上游身份认证未通过",
    403: "上游拒绝本次请求",
    429: "上游限制请求频率",
    500: "上游服务内部故障",
    502: "网关收到无效的后端响应",
    503: "上游服务暂不可用",
    504: "网关等待后端响应超时",
}


def _get(http, url, *, exchange=False, **kwargs):
    """换票允许显式处理同站跳转。普通查询收到跳转时由调用方判定登录失效。"""
    try:
        response = http.get(url, follow_redirects=False, **kwargs)
    except (httpx.TimeoutException, ElectricityTimeout):
        message = "刷新电费登录态超时，未收到 HTTP 状态码，请稍后再试。" if exchange else "电量查询超时。"
        raise ElectricityTimeout(message) from None
    except httpx.DecodingError:
        message = "刷新电费登录态失败，无法解码云缴费响应，请稍后再试。" if exchange else "无法解码云缴费响应。"
        raise ElectricityProtocolError(message) from None
    except httpx.RequestError:
        message = "刷新电费登录态失败，无法连接云缴费换票接口，请稍后再试。" if exchange else "无法连接云缴费查询接口。"
        raise ElectricityNetworkError(message) from None
    if exchange and response.is_error:
        code = response.status_code
        reason = _EXCHANGE_HTTP_REASONS.get(code, "上游服务出错" if response.is_server_error else "上游拒绝本次请求")
        raise ElectricityProtocolError(f"刷新电费登录态失败（HTTP {code}）。{reason}，请稍后再试。")
    return response


def _get_json(http, url, params, headers, *, verify_exchange=False) -> dict:
    response = _get(http, url, params=params, headers=headers, exchange=verify_exchange)
    if verify_exchange and response.status_code != 200:
        raise ElectricityProtocolError(f"刷新电费登录态失败（HTTP {response.status_code}）。上游未返回选房验证结果，请稍后再试。")
    if response.status_code == 403:
        raise ElectricityAccessDenied("云缴费拒绝查询（HTTP 403）。")
    if response.status_code == 401:
        raise ElectricityAuthError(f"云缴费会话需要重新认证或授权（HTTP {response.status_code}）。")
    if response.has_redirect_location:
        raise ElectricityAuthError("云缴费接口返回重定向，请核对会话并按需重新认证。")
    if response.status_code != 200:
        raise ElectricityProtocolError(f"电量查询返回 HTTP {response.status_code}。")
    try:
        data = response.json()
    except ValueError:
        raise ElectricityProtocolError("云缴费返回了非 JSON 内容。") from None
    if not isinstance(data, dict):
        raise ElectricityProtocolError("云缴费未返回有效 JSON 对象。")
    if str(data.get("returncode")) == "-600" or "idserial为空" in str(data.get("returnmsg", "")):
        raise ElectricityExpiredError("云缴费会话已过期，需要重新导入登录态。")
    return data


def query_balance(
    http: httpx.Client, room_ref: dict[str, str], *, cookie: str, referer: str
) -> Reading:
    if (not _has_text_fields(room_ref, ROOM_FIELDS) or room_ref.keys() != ROOM_FIELDS
            or any(not value.isprintable() or len(value) > 4096 for value in room_ref.values())):
        raise ElectricityInputError("房间参数必须来自官方用电页的查询请求。")
    data = _get_json(http, ROOM_STATE, room_ref, _session_headers(cookie, referer))
    if data.get("returncode") != "100":
        raise ElectricityProtocolError("云缴费未返回查询成功状态。")

    quantity = data.get("quantity")
    if quantity in (None, "", "-1"):
        value = None
    elif isinstance(quantity, str) and re.fullmatch(r"[+-]?\d{1,18}(?:\.\d{1,12})?", quantity, flags=re.ASCII):
        value = Decimal(quantity)
    else:
        raise ElectricityProtocolError("云缴费返回了无法解析的电量。")
    unit = data.get("quantityunit")
    return Reading(value, unit if isinstance(unit, str) and len(unit) <= 12 else None, None,
                   datetime.now(timezone.utc).isoformat())


def _room_options(rows: object) -> tuple[RoomOption, ...]:
    if not isinstance(rows, list) or not all(_has_text_fields(row, ("id", "name")) for row in rows):
        raise ElectricityProtocolError("云缴费房间目录格式无效。")
    return tuple(RoomOption(row["id"], row["name"]) for row in rows)


def _area_aliases() -> dict[str, dict[str, str]]:
    path = Path(__file__).with_name("config") / "electricity_area_aliases.toml"
    try:
        aliases = tomllib.loads(path.read_text(encoding="utf-8"))
    except PermissionError:
        raise
    except (OSError, ValueError):
        raise ElectricityInputError("无法读取园区别名数据。") from None
    if any(not isinstance(entries, dict) or not all(isinstance(v, str) and v for v in entries.values())
           for entries in aliases.values()):
        raise ElectricityInputError("园区别名数据格式无效。")
    return aliases


def _building_aliases(campus: str, building: str, aliases: dict[str, dict[str, str]]) -> tuple[str, ...]:
    numbered = _numbered_building(building)
    if numbered is None:
        return ()
    scope = aliases.get(_normalize(campus).removesuffix("校区"), {})
    return tuple(alias for alias, official in scope.items() if _normalize(official) == numbered[0])


def _room_access(http: httpx.Client, context: dict, cookie: str, *, verify_exchange: bool = False) -> None:
    """选房权限接口同时是会话是否仍被识别的探针。"""
    access = _get_json(http, ROOM_ACCESS, {"schoolCode": context["schoolcode"]},
                       _session_headers(cookie, context["referer"]), verify_exchange=verify_exchange)
    # 2026-11-19 实测：会话空闲过期后返回 returncode=-600「idserial为空」。
    business = access.get("businessData")
    flag = business.get("useFlag") if isinstance(business, dict) else None
    if str(flag) == "0":
        raise ElectricityAccessDenied("云缴费暂未允许选房或查询，请稍后再试或核对查询额度。")
    if str(flag) != "1":
        raise ElectricityProtocolError("云缴费未返回选房权限状态。")


def _level(http: httpx.Client, context: dict, optype: str, **parents: str) -> tuple[RoomOption, ...]:
    data = _get_json(http, ROOM_CATALOG, {
        "schoolcode": context["schoolcode"], "payProId": context["payProId"],
        "businesstype": context["businesstype"], "optype": optype,
        "areaid": "0", "buildid": "0", "levelid": "0", "unitid": "0", **parents,
    }, _session_headers(_query_cookie(http, context, ROOM_CATALOG), context["referer"]))
    if data.get("code") != "SUCCESS":
        raise ElectricityProtocolError("云缴费官方目录查询失败。")
    return _room_options(data.get("roomlist"))


def _directory_meters(http, address, context):
    exact = isinstance(address, dict)
    live = "directory" not in context
    floors = []
    try:
        if exact:
            address = exact_address(**address)
        aliases = {} if exact else _area_aliases()
        if not live:
            directory = _imported_directory(context["directory"], aliases)
            meters = resolve_meter_text(directory, address, exact=exact)
            if context.get("session_id"):
                _room_access(http, context, _query_cookie(http, context, ROOM_ACCESS))
            return meters

        _room_access(http, context, _query_cookie(http, context, ROOM_ACCESS))
        scoped = {address.campus} if address.campus is not None else {
            campus for campus, names in aliases.items()
            if any(matches_area(address.place, campus, official, (alias,)) for alias, official in names.items())
        }
        # 候选建议复用前两级目录，不为未命中的楼栋请求楼层、房间。
        level = cache(partial(_level, http, context))

        def buildings(scope):
            for campus in level("1"):
                if scope and _campus_key(campus.name) not in scope:
                    continue
                for building in level("2", areaid=campus.id):
                    names = _building_aliases(campus.name, building.name, aliases)
                    yield campus.name, building.name, names, (campus, building)

        for campus, building in address.matching_buildings(buildings(scoped), exact=exact):
            parents = {"areaid": campus.id, "buildid": building.id}
            for floor in _level(http, context, "3", **parents):
                if address.floor is None or _floor(floor.name) == address.floor:
                    rooms = _level(http, context, "4", **parents, levelid=floor.id)
                    floors.append(FloorDirectory(campus.name, building.name, floor.name, rooms))
        return select_meters(floors, address, require_pair=True, exact=exact)
    except MeterLookupError as exc:
        candidates = exc.candidates
        if exc.reason == "no_match" and live and not exact and not floors:
            candidates = suggest_targets([row[:3] for row in buildings(None)], address)
        raise ElectricityLookupError(str(exc), candidates) from None


def _imported_directory(entries: object, aliases: dict[str, dict[str, str]]) -> tuple[FloorDirectory, ...]:
    if not isinstance(entries, list):
        raise ElectricityInputError("云缴费上下文中的官方房间目录格式无效。")
    directory = []
    for entry in entries:
        if (not _has_text_fields(entry, ("campus", "building", "floor"))
                or not isinstance(entry.get("aliases", []), list)
                or any(not isinstance(alias, str) or not alias.strip() for alias in entry.get("aliases", []))):
            raise ElectricityInputError("云缴费上下文中的官方房间目录格式无效。")
        directory.append(FloorDirectory(
            entry["campus"], entry["building"], entry["floor"], _room_options(entry.get("rooms")),
            (*_building_aliases(entry["campus"], entry["building"], aliases), *entry.get("aliases", [])),
        ))
    return tuple(directory)


def _has_text_fields(data, keys):
    return isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k].strip() for k in keys)


def validate_context(context: object) -> None:
    if not (_has_text_fields(context, PROJECT_FIELDS | {"referer"})
            and context.keys() <= CONTEXT_FIELDS | CONTEXT_EXTRAS
            and isinstance(context.get("cookie"), str)
            and (context["cookie"].strip() or context.get("session_id"))):
        raise ElectricityInputError("云缴费上下文缺少有效会话和项目字段。")
    _session_headers(context["cookie"] or "SESSION=expired", context["referer"])


def _parse_address(address):
    if isinstance(address, str):
        try:
            return parse_meter_text(address)
        except MeterLookupError as exc:
            raise ElectricityLookupError(str(exc), exc.candidates) from None
    if isinstance(address, MeterAddress):
        return address
    if (_has_text_fields(address, ADDRESS_FIELDS) and address.keys() <= ADDRESS_FIELDS | {"meter", "floor"}
            and address.get("meter") in (None, "aircon", "lighting", "both")
            and (address.get("floor") is None or isinstance(address["floor"], str))):
        return address
    raise ElectricityInputError("地址需要 campus、building、room，可选 meter、floor。")


def query_address(http: httpx.Client, address: dict | str | MeterAddress, *, context: dict,
                  on_meter_error=str, read_meter=None, progress=None, deadline=None) -> list[dict]:
    """用官方目录定位电表，逐表返回读数或脱敏错误。"""
    progress = progress or MeterProgress()
    progress.reset(on_meter_error)
    return progress.read(http, context, _parse_address(address), read_meter, deadline)


def _load_context(path: Path, *, expected_scope=None) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ElectricityInputError("云缴费上下文必须是本人独享的普通文件，例如权限 0600。")
            context = json.load(file)
            if not isinstance(context, dict):
                raise ElectricityInputError("云缴费上下文必须是 JSON 对象。")
            if expected_scope is not None and _scope(context) != expected_scope:
                raise ElectricityAuthError("缴费账号或项目已切换，请重新查询。")
            return context
    except PermissionError:
        raise
    except (OSError, ValueError):
        raise ElectricityInputError("无法读取云缴费上下文 JSON。") from None


def _import_curl(text: str) -> dict:
    """从 DevTools「Copy as cURL」的 getRoomState.do 请求取出会话和缴费项目。"""
    try:
        args = shlex.split(text.replace("\\\n", " "))
    except ValueError:
        raise ElectricityInputError("无法解析 cURL 命令。") from None
    headers = {}
    for flag, value in zip(args, args[1:]):
        if flag in ("-H", "--header"):
            name, _, header = value.partition(":")
            headers[name.strip().lower()] = header.strip()
        elif flag in ("-b", "--cookie"):
            headers["cookie"] = value
    url = next((arg for arg in args if arg.startswith(ROOM_STATE + "?")), "")
    params = dict(parse_qsl(urlsplit(url).query))
    context = {
        "cookie": headers.get("cookie"), "referer": headers.get("referer"),
        **{key: params.get(key) for key in PROJECT_FIELDS},
    }
    if not _has_text_fields(context, CONTEXT_FIELDS):
        raise ElectricityInputError("请复制 getRoomState.do 请求的 cURL，需含 Cookie、Referer 和缴费项目参数。")
    _session_headers(context["cookie"], context["referer"])
    return context


def _restore_jar(http: httpx.Client, context: dict, *, renew: bool = False) -> None:
    """老文件只有一个 Cookie 头；新文件保留不同页面的同名 Cookie。"""
    host = httpx.URL(ORIGIN).host
    rows = context.get("cookie_jar")
    if rows is None:
        for part in context["cookie"].split(";"):
            name, separator, value = part.strip().partition("=")
            if separator and not (renew and name == "SESSION"):
                http.cookies.set(name, value, domain=host, path="/")
        return
    try:
        for row in rows:
            name, value, domain, path, secure, expires = row
            if renew and name == "SESSION":
                continue
            if not domain or not (host == domain.lstrip(".") or host.endswith("." + domain.lstrip("."))):
                raise ValueError
            http.cookies.jar.set_cookie(Cookie(
                0, name, value, None, False, domain, True, domain.startswith("."), path,
                True, secure, expires, expires is None, None, None, {},
            ))
    except (ValueError, TypeError, AttributeError):
        raise ElectricityInputError("无法读取云缴费的分页面登录凭证。") from None


def _cookie_for(http: httpx.Client, url, *, required=False, require_session=False) -> str:
    request = httpx.Request("GET", url)
    http.cookies.set_cookie_header(request)
    selected = {}
    for part in request.headers.get("Cookie", "").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator:
            selected.setdefault(name, value)  # 标准 Cookie jar 已按页面路径从长到短排列。
    if (required and not selected) or (require_session and not selected.get("SESSION")):
        raise ElectricityExpiredError("该缴费页面的登录凭证已过期。")
    names = dict.fromkeys(c.name for c in http.cookies.jar)
    return "; ".join(f"{name}={selected[name]}" for name in names if name in selected)


def _requires_session(context: dict) -> bool:
    # 旧配置可能使用其他名称，只对明确含 SESSION 的可续期配置强制检查。
    return bool(context.get("session_id")) and (
        any(part.strip().startswith("SESSION=") for part in context["cookie"].split(";"))
        or any(row[0] == "SESSION" for row in context.get("cookie_jar") or ())
    )


def _query_cookie(http: httpx.Client, context: dict, url: str) -> str:
    return _cookie_for(http, url, required=True, require_session=_requires_session(context))


def _cookie_snapshot(http: httpx.Client, context=None) -> dict:
    cookies = list(http.cookies.jar)
    try:
        state = {"cookie": _cookie_for(http, ROOM_STATE, require_session=bool(context and _requires_session(context)))}
    except ElectricityExpiredError:
        return {}  # 读数有效，但响应清除了登录态。
    if any(c.path != "/" or c.expires is not None or c.secure or c.domain != httpx.URL(ORIGIN).host
           for c in cookies):
        state["cookie_jar"] = [[c.name, c.value, c.domain, c.path, c.secure, c.expires] for c in cookies]
    return state


def _save_cookies(path, context, cookies):
    updated = context.copy()
    if not any(context.get(k) for k in ("user_id", "login_name", "session_id")):
        updated.setdefault("operator_scope", _legacy_owner(context))
    updated.pop("cookie_jar", None)
    atomic_write_json(path, {**updated, **cookies})


def _seconds_left(deadline: float | None, cap: float) -> float:
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ElectricityTimeout("电费查询超时，请稍后再试。")
    return min(cap, remaining)


def _http_client(deadline: float | None) -> httpx.Client:
    def apply_budget(request: httpx.Request) -> None:
        request.extensions["timeout"] = httpx.Timeout(_seconds_left(deadline, 12)).as_dict()

    return httpx.Client(timeout=12, trust_env=False, event_hooks={"request": [apply_budget]})


def _query_once(context, address, deadline, progress, read_meter):
    with _http_client(deadline) as http:
        outcomes = progress.read(http, context, address, read_meter, deadline)
        return outcomes, _cookie_snapshot(http, context)


def _legacy_owner(context: dict) -> str:
    return context.get("operator_scope") or hashlib.sha256(str(context.get("cookie")).encode()).hexdigest()


def _scope(context: dict) -> str:
    owner = context.get("user_id") or context.get("login_name") or context.get("session_id") or _legacy_owner(context)
    fields = (owner, *(context.get(k) for k in sorted(PROJECT_FIELDS)))
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def meter_job_key(context, address):
    if "directory" not in context:
        return address
    directory = _imported_directory(context["directory"], _area_aliases())
    try:
        return address.meter or "both", resolve_meter_text(directory, address)
    except MeterLookupError:
        return address  # 由正式查询给出候选。


def saved_scope(path: Path) -> str:
    return _scope(_load_context(path))


def _auth_stamp(context):
    # 页面更新 Cookie 不代表已完成续期。
    login = (_scope(context), context.get("session_id"), context.get("login_token"))
    return hashlib.sha256(json.dumps(login, sort_keys=True).encode()).hexdigest()


def _renewal_file_stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    # 即使令牌不变，续期回执也会被原子替换。
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


_RENEWAL_ERRORS = {kind.__name__: kind for kind in (
    ElectricityExpiredError, ElectricityAuthError, ElectricityTimeout, ElectricityNetworkError,
    ElectricityProtocolError, ElectricityAccessDenied, ElectricityInputError)}


def _renew_query_session(path, receipt_path, seen, context, error, deadline):
    with file_transaction(path, timeout=_seconds_left(deadline, 30)):
        current = _load_context(path, expected_scope=_scope(context))
        stamp = _auth_stamp(context)
        version = _renewal_file_stamp(receipt_path)
        last = _load_context(receipt_path) if version is not None and version != seen else {}
        if last.get("stamp") == stamp:
            if last.get("error"):
                kind = _RENEWAL_ERRORS.get(last["error"], ElectricityProtocolError)
                raise kind(last["message"]) from None
            return current

        try:
            report = refresh_saved(path, deadline=deadline)
            if not report["recognized"]:
                if report.get("session_expired") or not report.get("reason"):
                    raise error
                raise ElectricityProtocolError(report["reason"]) from None
        except ElectricityError as exc:
            atomic_write_json(receipt_path, {"stamp": stamp, "error": type(exc).__name__, "message": str(exc)})
            raise
        atomic_write_json(receipt_path, {"stamp": stamp})
        return _load_context(path)


def query_saved(path: Path, address: dict | str | MeterAddress, *, auto_refresh: bool = True,
                deadline: float | None = None, expected_scope: str | None = None,
                on_meter_error=str, read_meter=None, progress: MeterProgress | None = None) -> list[dict]:
    """用私有上下文文件查询；会话过期时先 pay.do 换票重试一次，有读数时回写 Cookie。"""
    address = _parse_address(address)
    # 读取时避开尚未完成的续期，普通网络查询期间不占锁。
    with file_transaction(path, timeout=_seconds_left(deadline, 30)):
        context = _load_context(path, expected_scope=expected_scope)
        receipt_path = Path(f"{path}.renewal.json")
        can_refresh = auto_refresh and bool(context.get("session_id"))
        seen = _renewal_file_stamp(receipt_path) if can_refresh else None
    progress = progress or MeterProgress()
    progress.reset(on_meter_error, renew=can_refresh)
    try:
        outcomes, cookies = _query_once(context, address, deadline, progress, read_meter)
    except ElectricityAuthError as exc:
        if not can_refresh:
            raise
        progress.renew = False
        try:
            context = _renew_query_session(path, receipt_path, seen, context, exc, deadline)
            outcomes, cookies = _query_once(context, address, deadline, progress, read_meter)
        except (ElectricityError, OSError) as error:
            if isinstance(error, TimeoutError):
                error = ElectricityTimeout("刷新电费登录态超时，请稍后再试。")
            elif isinstance(error, OSError):
                error = ElectricityInputError("暂时无法读写电费登录态，请联系管理员。")
            if partial_results := progress.partial(error):
                return partial_results
            raise
    old_cookies = {k: context[k] for k in ("cookie", "cookie_jar") if k in context}
    if cookies.get("cookie") and cookies != old_cookies and any("error" not in item for item in outcomes):
        try:
            with file_transaction(path, timeout=_seconds_left(deadline, 30)):
                if _load_context(path) == context:
                    _save_cookies(path, context, cookies)
        except (OSError, ElectricityInputError, ElectricityTimeout) as exc:
            logging.getLogger(__name__).warning(
                "feedback=电费-Cookie-%s cause=%s errno=%s reason=读表成功，未能保存更新的登录 Cookie",
                uuid4().hex[:16].upper(), type(exc).__name__, getattr(exc, "errno", None),
            )
    return outcomes


def _exchange_destination(base: httpx.URL, location: str) -> httpx.URL:
    origin = httpx.URL(ORIGIN)
    try:
        target = base.join(location)
    except httpx.InvalidURL:
        raise ElectricityProtocolError("云缴费换票跳转地址无效。") from None
    if (target.scheme, target.host, target.port) != (origin.scheme, origin.host, origin.port) or target.userinfo:
        raise ElectricityProtocolError("云缴费换票跳转超出原站点。")
    return target


def _exchange_cookie(http: httpx.Client, context: dict, session_id: str | None) -> dict:
    """用校区会话换云缴费 SESSION；recognized 为真时附带新 Cookie。"""
    if not session_id:
        return {"page_status": None, "issued": [], "recognized": False, "reason": "缺少 session_id。"}
    _restore_jar(http, context, renew=True)
    base = _cookie_for(http, PAY_EXCHANGE)
    page = _get(http, PAY_EXCHANGE, exchange=True, params={
        "customerId": str(context.get("custom_id") or "1"), "token": session_id, **EXCHANGE_PARAMS,
    }, headers={"Cookie": base, **EXCHANGE_HEADERS})
    jar = {item.name: item.value for item in http.cookies.jar}
    report = {"page_status": page.status_code, "issued": sorted(jar)}
    if not jar.get("SESSION") or not page.has_redirect_location:
        if page.status_code == 200 and "出错啦" in page.text:
            return report | {"recognized": False, "session_expired": True,
                             "reason": "校园会话已失效（HTTP 200），云缴费未接受本次换票。"}
        return report | {"recognized": False, "reason": (
            f"刷新电费登录态失败（HTTP {page.status_code}）。上游未返回可用会话，请稍后再试。"
        )}
    current = httpx.URL(PAY_EXCHANGE)
    for _ in range(3):
        current = _exchange_destination(current, page.headers["location"])
        page = _get(http, current, exchange=True, headers={"Cookie": _cookie_for(http, current)})
        if not page.has_redirect_location:
            break
    else:
        raise ElectricityProtocolError("云缴费换票跳转次数超限。")
    if page.status_code != 200 or not any(c.name == "SESSION" and c.value for c in http.cookies.jar):
        return report | {"recognized": False, "follow_status": page.status_code, "reason": (
            f"刷新电费登录态失败（HTTP {page.status_code}）。上游未返回可用会话，请稍后再试。"
        )}
    try:
        _room_access(http, context, _cookie_for(http, ROOM_ACCESS, require_session=True), verify_exchange=True)
    except ElectricityExpiredError:
        return report | {"recognized": False, "session_expired": True,
                         "reason": "换票后的会话未通过选房验证（HTTP 200）。"}
    cookies = _cookie_snapshot(http)
    if not any(part.strip().startswith("SESSION=") and part.strip() != "SESSION="
               for part in cookies["cookie"].split(";")):
        raise ElectricityProtocolError("选房验证后云缴费未保留可用会话，请稍后再试。")
    return report | {"recognized": True, "follow_status": page.status_code, **cookies}


def _exchange_saved(path, context, deadline):
    with _http_client(deadline) as http:
        report = _exchange_cookie(http, context, context.get("session_id"))
    if report["recognized"]:
        _save_cookies(path, context, {k: report.pop(k) for k in ("cookie", "cookie_jar") if k in report})
    return report


def refresh_saved(path: Path, *, deadline: float | None = None) -> dict:
    """先用现有 session_id 换票；明确过期时才用 token 续期一次。"""
    with file_transaction(path, timeout=_seconds_left(deadline, 30)):
        context = _load_context(path)
        validate_context(context)
        report = _exchange_saved(path, context, deadline)
        if not report.get("session_expired") or not all(context.get(field) for field in LOGIN_FIELDS):
            return report
        try:
            # 认证域和两次云缴费换票分别用独立 Cookie jar。
            with _http_client(deadline) as auth_http:
                session, user = login_and_refresh(
                    auth_http, token=context["login_token"], user_id=context["user_id"],
                    user_name=context["login_name"], device={k: context.get(v) for k, v in DEVICE_FIELDS.items()})
        except AuthTimeout:
            raise ElectricityTimeout("刷新电费登录态超时，请稍后再试。") from None
        except AuthNetworkError:
            raise ElectricityNetworkError("暂时连不上电费登录服务，请稍后再试。") from None
        except AuthCredentialsError:
            return report | {"reason": "完美校园登录态已失效，请重新导入。"}
        except (AuthError, ValueError):
            raise ElectricityProtocolError("电费登录服务返回异常，请稍后再试。") from None
        # 续期会轮换 token，先落盘再换票。
        context = {**context, "login_token": str(user.get("token") or context["login_token"]),
                   "session_id": session.session,
                   "custom_id": str(user.get("customId") or context.get("custom_id") or "")}
        atomic_write_json(path, context)
        return _exchange_saved(path, context, deadline) | {"token_refreshed": True}


def split_readings(outcomes):
    result = {"readings": [item for item in outcomes if "error" not in item]}
    if errors := [item for item in outcomes if "error" in item]:
        result["errors"] = errors
    return result


def main(argv: list[str] | None = None) -> int:
    """从标准输入读取宿舍简写、地址 JSON 或原有的低层请求。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", type=Path, help="含有效授权会话及缴费项目的私有 JSON 文件")
    parser.add_argument("--import-curl", action="store_true", help="从标准输入的 getRoomState.do cURL 写入 --context")
    parser.add_argument("--refresh", action="store_true", help="先用校园会话换票，确认过期且有续期信息时再续期")
    parser.add_argument("--keep-renewal", action="store_true", help="重导入同一账号时保留原生续期信息")
    args = parser.parse_args(argv)
    if args.keep_renewal and (not args.import_curl or args.refresh):
        parser.error("--keep-renewal 只用于 --import-curl")
    try:
        if (args.refresh or args.import_curl) and args.context is None:
            raise ElectricityInputError("刷新或导入需要 --context 指定保存位置。")
        if args.refresh:
            report = refresh_saved(args.context)
            print(json.dumps(report, ensure_ascii=False))
            return 0 if report["recognized"] else 1
        if args.import_curl:
            context = _import_curl(sys.stdin.read())
            with file_transaction(args.context):
                previous = _load_context(args.context) if args.context.exists() else {}
                changed = {key for key in context if previous.get(key) != context[key]}
                if changed & {"cookie", "schoolcode"}:
                    previous.pop("cookie_jar", None)
                if "schoolcode" in changed or ("cookie" in changed and not args.keep_renewal):
                    for field in RENEWAL_FIELDS | {"operator_scope"}:
                        previous.pop(field, None)
                if changed & (PROJECT_FIELDS | {"cookie"}):
                    previous.pop("directory", None)
                atomic_write_json(args.context, {**previous, **context})
            print(f"已保存云缴费登录态：{args.context}", file=sys.stderr)
            return 0

        raw = sys.stdin.read().strip()
        try:
            config = json.loads(raw)
        except ValueError:
            config = raw
        is_address = isinstance(config, str) or (isinstance(config, dict) and bool(ADDRESS_FIELDS & config.keys()))
        if is_address:
            if args.context is None:
                raise ElectricityInputError("地址输入需要 --context 指向含有效会话和缴费项目的私有 JSON。")
            result = split_readings(query_saved(args.context, config))
        elif not isinstance(config, dict) or config.keys() != {"room_ref", "cookie", "referer"}:
            raise ElectricityInputError("请提供地址 JSON，或底层的 room_ref、cookie 和 referer。")
        else:
            with httpx.Client(timeout=12, trust_env=False) as http:
                result = asdict(query_balance(http, **config))
        print(json.dumps(result, default=str, ensure_ascii=False))
    except ElectricityError as exc:
        print(exc, file=sys.stderr)
        for index, candidate in enumerate(getattr(exc, "candidates", ()), 1):
            print(f"{index}. {candidate.command_text}", file=sys.stderr)
        return 1
    except OSError:
        print("暂时无法读写云缴费上下文。", file=sys.stderr)
        return 1
    return 1 if is_address and not result["readings"] else 0


if __name__ == "__main__":
    sys.exit(main())
