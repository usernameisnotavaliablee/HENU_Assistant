"""会话受限与网络异常的回归测试。"""

from pathlib import Path

import httpx
import pytest

from campus_core.electricity_client import (
    ORIGIN, PAY_EXCHANGE, ROOM_ACCESS, ElectricityAccessDenied, ElectricityNetworkError,
    _exchange_cookie, query_address, query_saved)


def _context():
    return {
        "cookie": "TEST=x", "referer": ORIGIN + "/CloudPayment/bill/selectPayProject.do",
        "schoolcode": "school", "payProId": "project", "businesstype": "electricity",
    }


@pytest.mark.parametrize(("config", "reason"), [
    (b'HENU_ELECTRICITY_CONTEXT="incomplete\n', "HENU_ELECTRICITY_CONTEXT 的引号不完整"),
    (b'HENU_ELECTRICITY_CONTEXT="incomplete\xff"\n', "无法按 UTF-8 读取电费配置"),
])
def test_broken_electricity_path_does_not_prevent_plugin_startup(monkeypatch, tmp_path, caplog, config, reason):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    from henu_plugin import custom_events, library_automation, library_seat_alerts, schedule_reminders, service
    from main import HenuAssistantPlugin

    path = tmp_path / ".env"
    path.write_bytes(config)
    monkeypatch.delenv("HENU_ELECTRICITY_CONTEXT", raising=False)
    monkeypatch.setattr(service, "ENV_FILE", path)
    modules = [(custom_events, "CustomEvents"), (schedule_reminders, "ScheduleReminders"),
               (library_automation, "LibraryAutomation"), (library_seat_alerts, "LibrarySeatAlerts")]
    starters = []
    for module, name in modules:
        starter = Mock()
        monkeypatch.setattr(module, name, starter)
        starters.append(starter)

    plugin = SimpleNamespace()
    asyncio.run(HenuAssistantPlugin.initialize(plugin))

    for starter in starters:
        starter.assert_called_once_with(plugin)
        starter.return_value.start.assert_called_once_with()
    assert reason in caplog.text
    assert "incomplete" not in caplog.text
    assert not plugin.service._electricity_query({"text": "东苑26 638"})["success"]


def test_electricity_lock_permission_error_fails_immediately(monkeypatch, tmp_path):
    from campus_core.empty_classroom.lock import FileLock

    def deny(*args):
        raise PermissionError("synthetic lock denial")

    monkeypatch.setattr(FileLock, "acquire", deny)
    with pytest.raises(PermissionError):
        query_saved(tmp_path / "context.json", "东苑26 638")


def test_use_flag_zero_is_access_denied_not_auth():
    def handle(request):
        assert str(request.url).split("?", 1)[0] == ROOM_ACCESS
        return httpx.Response(200, json={"businessData": {"useFlag": "0"}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(ElectricityAccessDenied, match="未允许选房"):
            query_address(http, "东苑26 638", context=_context())


def test_access_denied_does_not_trigger_refresh(monkeypatch, tmp_path):
    from campus_core import electricity_client as ec

    path = tmp_path / "context.json"
    path.write_text('{"cookie":"TEST=x","referer":"%s","schoolcode":"s","payProId":"p",'
                    '"businesstype":"b","session_id":"sess"}' % (ORIGIN + "/CloudPayment/bill/selectPayProject.do"),
                    encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr(ec, "_query_once", lambda context, address, deadline, on_meter_error, read_meter: (_ for _ in ()).throw(
        ElectricityAccessDenied("云缴费暂未允许选房或查询。")))
    monkeypatch.setattr(ec, "refresh_saved", lambda p: pytest.fail("受限不应触发换票"))
    with pytest.raises(ElectricityAccessDenied):
        query_saved(path, "东苑26 638")


def test_exchange_network_error_is_wrapped():
    def boom(request):
        raise httpx.ConnectError("boom", request=request)

    with httpx.Client(transport=httpx.MockTransport(boom)) as http:
        with pytest.raises(ElectricityNetworkError, match="无法连接云缴费换票接口"):
            _exchange_cookie(http, _context(), "session")


@pytest.mark.parametrize(("failure", "message"), [
    (None, "暂时连不上电费登录服务，请稍后再试。"),
    ([], "电费登录服务返回异常，请稍后再试。"),
    ({"code_": "100600", "result_": False}, "电费查询的登录态已失效，请联系管理员重新导入。"),
])
def test_renewal_failure_reaches_bot_without_overwriting_context(monkeypatch, tmp_path, failure, message):
    import hashlib
    import json

    from campus_core import wmxy_auth
    from campus_core.atomic_io import atomic_write_json
    from henu_plugin.service import HenuPluginService

    path = tmp_path / "context.json"
    atomic_write_json(path, {**_context(), "session_id": "old-session", "login_token": "old-token",
                             "user_id": "user", "login_name": "login", "device_id": "device"})
    before = path.read_bytes()

    def respond(request):
        url = str(request.url).split("?", 1)[0]
        if url == ROOM_ACCESS:
            return httpx.Response(200, json={"returnmsg": "idserial为空"})
        if url == PAY_EXCHANGE:
            return httpx.Response(200, text="出错啦")
        assert url == wmxy_auth.LOGIN_URL
        if failure is None:
            raise httpx.ConnectError("synthetic connection error", request=request)
        body = json.dumps(failure).encode()
        return httpx.Response(200, content=body, headers={"campusSign": hashlib.sha256(body).hexdigest()})

    monkeypatch.setattr(wmxy_auth, "exchange_secret",
                        lambda _: wmxy_auth.CampusSession("0123456789abcdef01234567", "fixture-session"))
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(path))
    result = HenuPluginService(tmp_path)._electricity_query({"text": "东苑26 638"})
    assert not result["success"] and result["msg"] == message
    assert result["feedback_id"] in result["reply_text"]
    assert path.read_bytes() == before


def test_reimport_invalidates_directory_when_project_changes(monkeypatch, tmp_path):
    import io
    import json
    import sys

    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    atomic_write_json(path, {**_context(), "directory": [], "login_token": "previous-token"})
    imported = {**_context(), "payProId": "new-project"}
    monkeypatch.setattr(sys, "stdin", io.StringIO("synthetic import"))
    monkeypatch.setattr(ec, "_import_curl", lambda text: imported)
    assert ec.main(["--context", str(path), "--import-curl"]) == 0
    actual = json.loads(path.read_text())
    assert actual == {**imported, "login_token": "previous-token"}


def test_wmxy_login_validates_project_and_keeps_old_cookie_on_exchange_failure(monkeypatch, tmp_path):
    import json
    import runpy
    import sys
    from types import SimpleNamespace

    from campus_core.atomic_io import atomic_write_json

    main = runpy.run_path(str(Path(__file__).parents[1] / "ops" / "wmxy-login.py"))["main"]
    path = tmp_path / "context.json"
    device = tmp_path / "device.json"
    atomic_write_json(device, {"id": "test-device"})
    monkeypatch.setenv("WMXY_ACCOUNT", "synthetic")
    monkeypatch.setenv("WMXY_PASSWORD", "synthetic")
    monkeypatch.setattr(sys, "argv", ["wmxy-login", "--context", str(path), "--device", str(device)])
    logins = []
    exchange_secret = lambda http: logins.append("login") or SimpleNamespace(session="new-session")
    monkeypatch.setitem(main.__globals__, "exchange_secret", exchange_secret)
    monkeypatch.setitem(main.__globals__, "login_password", lambda *args, **kwargs: {
        "token": "new-token", "id": "test-user", "customId": "test-customer",
    })
    requests = []
    def reject_exchange(request):
        requests.append(request.url.path)
        return httpx.Response(503)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reject_exchange), **kw))
    atomic_write_json(path, {"cookie": "TEST=old"})
    assert main() == 1
    assert logins == requests == []
    assert json.loads(path.read_text()) == {"cookie": "TEST=old"}

    atomic_write_json(path, _context())
    assert main() == 1
    assert len(logins) == len(requests) == 1
    saved = json.loads(path.read_text())
    assert saved["cookie"] == _context()["cookie"] and saved["login_token"] == "new-token"


def test_reimport_waits_for_refresh_and_keeps_latest_token(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import io
    import json
    import sys
    from threading import Event
    from types import SimpleNamespace

    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    atomic_write_json(path, {
        **_context(), "session_id": "stale", "login_token": "old-token",
        "user_id": "synthetic", "login_name": "synthetic", "device_id": "synthetic",
    })
    rotating, finish, importing, imported = Event(), Event(), Event(), Event()

    def rotate_token(http, **kwargs):
        rotating.set()
        assert finish.wait(2)
        return SimpleNamespace(session="fresh"), {"token": "new-token"}

    def parse_import(text):
        importing.set()
        return {**_context(), "cookie": "SESSION=imported"}

    def import_context():
        result = ec.main(["--context", str(path), "--import-curl", "--keep-renewal"])
        imported.set()
        return result

    monkeypatch.setattr(ec, "login_and_refresh", rotate_token)
    monkeypatch.setattr(ec, "_exchange_cookie", lambda http, context, session_id: {
        "recognized": False, "session_expired": True,
    })
    monkeypatch.setattr(ec, "_import_curl", parse_import)
    monkeypatch.setattr(sys, "stdin", io.StringIO("synthetic"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending_refresh = pool.submit(ec.refresh_saved, path)
        try:
            assert rotating.wait(1)
            pending_import = pool.submit(import_context)
            assert importing.wait(1)
            assert not imported.wait(0.1)
        finally:
            finish.set()
        assert not pending_refresh.result()["recognized"]
        assert pending_import.result() == 0
    saved = json.loads(path.read_text())
    assert saved["cookie"] == "SESSION=imported" and saved["login_token"] == "new-token"


def test_file_transaction_times_out_before_entering_busy_transaction(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from campus_core.atomic_io import file_transaction

    path = tmp_path / "context.json"

    def contend():
        with file_transaction(path, timeout=0.01):
            pytest.fail("超时的线程不能进入事务")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with file_transaction(path), file_transaction(path, timeout=0):
            with pytest.raises(TimeoutError, match="file transaction lock timed out"):
                pool.submit(contend).result(timeout=2)


def test_file_transaction_passes_remaining_budget_to_file_lock(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from campus_core import atomic_io

    process_lock = Mock()
    clock = iter((10.0, 10.0, 10.75))
    monkeypatch.setattr(atomic_io, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(atomic_io, "_process_lock", lambda _: process_lock)
    file_lock = Mock()
    file_lock.return_value.acquire.return_value = False
    monkeypatch.setattr(atomic_io, "FileLock", file_lock)
    with pytest.raises(TimeoutError, match="file transaction lock timed out"):
        with atomic_io.file_transaction(tmp_path / "context.json", timeout=1):
            pytest.fail("超时的线程不能进入事务")
    process_lock.acquire.assert_called_once_with(timeout=1)
    process_lock.release.assert_called_once()
    assert file_lock.call_args.kwargs["timeout"] == 0.25


def test_request_budget_stops_later_requests_and_shrinks_timeout(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    atomic_write_json(path, _context())
    clock = [100.0]
    monkeypatch.setattr(ec, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    requests = []

    def respond(request):
        requests.append(request)
        assert request.extensions["timeout"]["read"] == 2.0
        clock[0] += 3
        return httpx.Response(200, json={"businessData": {"useFlag": "1"}})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    with pytest.raises(ElectricityNetworkError, match="超时"):
        ec.query_saved(path, "示例苑26 638", deadline=102.0)
    assert len(requests) == 1


def test_exchange_origin_policy_and_same_origin_hop_limit():
    from campus_core.electricity_client import ElectricityProtocolError, _exchange_destination

    base = httpx.URL(PAY_EXCHANGE)
    assert _exchange_destination(base, "/result") == httpx.URL(f"{ORIGIN}/result")
    for unrelated in ("http://example.invalid", "https://example.invalid", base.copy_with(port=443)):
        with pytest.raises(ElectricityProtocolError):
            _exchange_destination(base, str(unrelated))

    requests = []
    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Set-Cookie": "SESSION=synthetic; Path=/", "Location": "/result"})

    with httpx.Client(transport=httpx.MockTransport(redirect)) as http:
        with pytest.raises(ElectricityProtocolError, match="跳转次数超限"):
            _exchange_cookie(http, _context(), "synthetic-session")
    assert len(requests) == 4


@pytest.mark.parametrize(("overrides", "keep_option", "keeps_renewal", "keeps_directory"), [
    ({}, False, True, True),
    ({"cookie": "SESSION=other"}, False, False, False),
    ({"cookie": "SESSION=same-account"}, True, True, False),
    ({"schoolcode": "new-school"}, True, False, False),
    ({"cookie": "SESSION=same-account", "payProId": "new-project"}, True, True, False),
    ({"businesstype": "new-business"}, False, True, False),
])
def test_reimport_separates_credentials_and_cached_directory(monkeypatch, tmp_path, overrides,
                                                            keep_option, keeps_renewal, keeps_directory):
    import io
    import sys

    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    credentials = {
        "login_token": "old-token", "session_id": "old-session", "custom_id": "old-customer",
        "user_id": "old-user", "login_name": "old-name", "device_id": "old-device",
        "device_model": "old-model", "device_product": "old-product", "device_release": "old-release",
    }
    atomic_write_json(path, {**_context(), **credentials, "directory": []})
    new_context = {**_context(), **overrides}
    monkeypatch.setattr(ec, "_import_curl", lambda text: new_context)
    monkeypatch.setattr(sys, "stdin", io.StringIO("synthetic cURL"))
    args = ["--import-curl", "--context", str(path)]
    if keep_option:
        args.append("--keep-renewal")
    assert ec.main(args) == 0
    expected = new_context.copy()
    if keeps_renewal:
        expected.update(credentials)
    if keeps_directory:
        expected["directory"] = []
    assert ec._load_context(path) == expected


def test_permission_failure_has_searchable_feedback(monkeypatch, tmp_path, caplog):
    from campus_core.empty_classroom import lock
    from henu_plugin.service import HenuPluginService

    path = tmp_path / "private-room-name.json"
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(path))
    def denied(*args, **kwargs):
        raise PermissionError(13, "synthetic-secret", str(path))
    monkeypatch.setattr(lock.os, "open", denied)
    service = HenuPluginService(tmp_path)
    refs = [service._electricity_query({"text": "东苑26 638"})["feedback_id"] for _ in range(2)]
    assert refs[0] != refs[1]
    assert all(ref.startswith("电费-301-") and ref in caplog.text for ref in refs)
    assert "lock.py.acquire:" in caplog.text and "synthetic-secret" not in caplog.text
    assert "private-room-name" not in caplog.text


def test_parallel_rooms_share_one_renewal_and_keep_reimport(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "ctx"
    stale = {**_context(), "session_id": "old", "user_id": "alice"}
    atomic_write_json(path, stale)
    both_expired = Barrier(2)
    both_retried = Barrier(3)
    resume = Event()
    renewals = []

    def query(context, address, deadline, on_meter_error, read_meter):
        if context["session_id"] == "old":
            both_expired.wait(3)
            raise ec.ElectricityAuthError("过期")
        both_retried.wait(3)
        assert resume.wait(3)
        return [{"room": address.number}], {"cookie": "SESSION=from-old-request"}

    def renew(path, **kwargs):
        renewals.append(1)
        atomic_write_json(path, {**stale, "session_id": "fresh"})
        return {"recognized": True}

    monkeypatch.setattr(ec, "_query_once", query)
    monkeypatch.setattr(ec, "refresh_saved", renew)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(ec.query_saved, path, f"东苑26 {room}") for room in (101, 102)]
        both_retried.wait(3)
        imported = {**stale, "user_id": "bob", "cookie": "SESSION=imported"}
        atomic_write_json(path, imported)
        resume.set()
        assert [job.result()[0]["room"] for job in jobs] == ["101", "102"]
    assert renewals == [1] and ec._load_context(path) == imported


def test_two_overlapping_expired_requests_share_a_failed_renewal(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    path = tmp_path / "ctx"
    atomic_write_json(path, {**_context(), "session_id": "old"})
    both = Barrier(2)
    def expired(*args):
        both.wait(2)
        raise ec.ElectricityExpiredError("过期")
    attempts = []
    def renew(*args, **kwargs):
        attempts.append(1)
        raise ec.ElectricityNetworkError("网络暂时不可用")
    monkeypatch.setattr(ec, "_query_once", expired)
    monkeypatch.setattr(ec, "refresh_saved", renew)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(ec.query_saved, path, f"东苑26 {n}") for n in (101, 102)]
        for job in jobs:
            with pytest.raises(ec.ElectricityNetworkError):
                job.result(timeout=3)
    assert attempts == [1]


def test_unrelated_cookie_rotation_does_not_skip_renewal(monkeypatch, tmp_path):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    path = tmp_path / "operator"
    old = {**_context(), "cookie": "SESSION=old", "session_id": "renewable"}
    atomic_write_json(path, old)
    def query(context, *args):
        if context["cookie"].startswith("SESSION=old"):
            atomic_write_json(path, {**old, "cookie": "SESSION=old; route=ordinary"})
            raise ec.ElectricityExpiredError("过期")
        return [{"room": "101"}], {"cookie": context["cookie"]}
    def refresh(path, **kwargs):
        atomic_write_json(path, {**ec._load_context(path), "cookie": "SESSION=fresh; route=ordinary"})
        return {"recognized": True}
    monkeypatch.setattr(ec, "_query_once", query)
    monkeypatch.setattr(ec, "refresh_saved", refresh)
    assert ec.query_saved(path, "东苑26 101") == [{"room": "101"}]


def test_empty_cookie_on_success_does_not_break_next_query(tmp_path, monkeypatch):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    path = tmp_path / "operator"
    original = {**_context(), "cookie": "SESSION=old", "session_id": "renewable"}
    atomic_write_json(path, original)
    monkeypatch.setattr(ec, "_query_once", lambda *a: ([{"room": "101"}], {"cookie": ""}))
    assert ec.query_saved(path, "东苑26 101")
    assert ec._load_context(path) == original
    ec.validate_context({**original, "cookie": ""})


def test_partial_403_keeps_other_reading():
    from campus_core import electricity_client as ec
    context = {**_context(), "directory": [{
        "campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
        "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]}
    def school(request):
        if request.url.params["roomverify"] == "lamp":
            return httpx.Response(403)
        return httpx.Response(200, json={"returncode": "100", "quantity": "12", "quantityunit": "度"})
    with httpx.Client(transport=httpx.MockTransport(school)) as http:
        result = ec.query_address(http, "东苑26 638", context=context)
    assert result[0]["quantity"] == 12 and "403" in result[1]["error"]


def test_optional_cookie_write_failure_keeps_partial_reading(tmp_path, monkeypatch, caplog):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    atomic_write_json(path, {**_context(), "directory": [
        {"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
         "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]})
    original = path.read_bytes()

    def school(request):
        if request.url.params["roomverify"] == "lamp":
            return httpx.Response(503)
        return httpx.Response(200, json={"returncode": "100", "quantity": "74", "quantityunit": "度"},
                              headers={"Set-Cookie": "TEST=rotated; Path=/"})

    def deny(*args):
        raise PermissionError("synthetic private filesystem message")

    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(school)))
    monkeypatch.setattr(ec, "atomic_write_json", deny)
    results = query_saved(path, "东苑26 638")
    assert results[0]["quantity"] == 74
    assert "503" in results[1]["error"]
    assert path.read_bytes() == original
    assert "feedback=电费-Cookie-" in caplog.text
    assert "rotated" not in caplog.text and "synthetic private filesystem message" not in caplog.text


@pytest.mark.parametrize("malformed", ["line\nbreak", "x" * 4097])
def test_bad_meter_reference_does_not_hide_the_valid_reading(tmp_path, monkeypatch, malformed):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    atomic_write_json(path, {**_context(), "directory": [
        {"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
         "rooms": [{"id": "air", "name": "638房间"}, {"id": malformed, "name": "26638房间"}]}]})

    def school(request):
        assert request.url.params["roomverify"] == "air"
        return httpx.Response(200, json={"returncode": "100", "quantity": "42", "quantityunit": "度"})

    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(school)))
    results = query_saved(path, "东苑26 638")
    assert results[0]["quantity"] == 42
    assert "房间参数必须来自官方用电页" in results[1]["error"]
    with pytest.raises(ec.ElectricityInputError, match="房间参数必须来自官方用电页"):
        query_saved(path, "东苑26 638照明")


@pytest.mark.parametrize("expired", ["air", "lamp"])
@pytest.mark.parametrize("renewal", ["unavailable", "failed", "renewed", "expired_again"])
def test_partial_auth_error_preserves_other_reading_and_only_retries_missing(
    tmp_path, monkeypatch, expired, renewal,
):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    from henu_plugin.service import HenuPluginService

    path = tmp_path / "context.json"
    context = {**_context(), "cookie": "SESSION=old", "directory": [{
        "campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
        "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]}
    if renewal != "unavailable":
        context["session_id"] = "renewable"
    atomic_write_json(path, context)
    reads, renewals = [], []

    def school(request):
        url = str(request.url).split("?", 1)[0]
        if url == PAY_EXCHANGE:
            renewals.append(url)
            if renewal == "failed":
                return httpx.Response(503)
            return httpx.Response(302, headers={"Set-Cookie": "SESSION=fresh; Path=/", "Location": "/opened"})
        if request.url.path == "/opened":
            return httpx.Response(200)
        if url == ROOM_ACCESS:
            return httpx.Response(200, json={"businessData": {"useFlag": "1"}})
        assert url == ec.ROOM_STATE
        meter = request.url.params["roomverify"]
        reads.append(meter)
        if meter == expired and (request.headers["Cookie"] == "SESSION=old" or renewal == "expired_again"):
            return httpx.Response(200, json={"returncode": "-600"})
        quantity = "18" if meter == expired else "42"
        return httpx.Response(200, json={"returncode": "100", "quantity": quantity, "quantityunit": "度"})

    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(school)))
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(path))
    result = HenuPluginService(tmp_path)._electricity_query({"text": "东苑26 638"})

    assert result["success"]
    lines = result["reply_text"].splitlines()
    available, missing = ("照明", "空调") if expired == "air" else ("空调", "照明")
    assert f"{available}：剩余 42 度" in lines
    expected = {"unavailable": "登录态已失效", "failed": "HTTP 503",
                "renewed": "剩余 18 度", "expired_again": "登录态已失效"}
    assert any(line.startswith(f"{missing}：") and expected[renewal] in line for line in lines)
    assert len(renewals) == (renewal != "unavailable")
    assert reads == ["air", "lamp"] + ([expired] if renewal in {"renewed", "expired_again"} else [])


def test_meter_keys_use_verified_directory_and_waiting_read_window():
    import time
    from unittest.mock import Mock
    from campus_core import electricity_client as ec
    from henu_plugin.electricity_queue import MeterReads

    ctx = {"directory": [{"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
                          "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]}
    def key(text):
        return ec.meter_job_key(ctx, ec.parse_meter_text(text))
    assert key("东苑26 638照明") == key("东苑26638照明")
    assert key("东苑26 638") == key("东苑26 638空调和照明")
    assert key("东苑26 638照明") != key("东苑26 638空调")
    ctx["directory"][0]["rooms"].pop(0)
    assert key("东苑26 638") != key("东苑26 638照明")

    reads = MeterReads()
    school = Mock(side_effect=[12, 13, 14])
    before = time.monotonic()
    for _ in range(2):
        assert reads.read("account-project-a", before, before + 10, "lamp", school) == 12
    assert reads.read("account-project-a", time.monotonic(), before + 10, "lamp", school) == 13
    assert reads.read("account-project-b", before, before + 10, "lamp", school) == 14
    assert school.call_count == 3


def test_failed_renewal_is_shared_by_two_processes(tmp_path, monkeypatch):
    import multiprocessing
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("uses fork to share the simulated upstream")
    mp = multiprocessing.get_context("fork")
    barrier, attempts = mp.Barrier(2), mp.Value("i", 0)
    path = tmp_path / "ctx"
    atomic_write_json(path, {**_context(), "session_id": "old"})
    def query(*args):
        barrier.wait(4)
        raise ec.ElectricityExpiredError("过期")
    def renew(*args, **kwargs):
        with attempts.get_lock():
            attempts.value += 1
        raise ec.ElectricityNetworkError("暂时断网")
    monkeypatch.setattr(ec, "_query_once", query)
    monkeypatch.setattr(ec, "refresh_saved", renew)
    def work():
        with pytest.raises(ec.ElectricityNetworkError):
            ec.query_saved(path, "东苑26 101")
    jobs = [mp.Process(target=work) for _ in range(2)]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(6)
        assert job.exitcode == 0
    assert attempts.value == 1


def test_legacy_and_scoped_jars_share_the_same_login_stamp():
    from campus_core import electricity_client as ec
    old = {**_context(), "session_id": "renewable", "cookie": "SESSION=old"}
    host = httpx.URL(ec.ORIGIN).host
    jar = {**old, "cookie_jar": [["SESSION", "old", host, "/", False, None],
                                 ["route", "ordinary", host, "/CloudPayment/user/", False, None]]}
    assert ec._auth_stamp(old) == ec._auth_stamp(jar)
    jar["cookie_jar"].append(["SESSION", "old", host, "/CloudPayment/user/", False, None])
    assert ec._auth_stamp(old) == ec._auth_stamp(jar)


@pytest.mark.parametrize(("cookie_path", "expires"), [("/", 1), ("/CloudPayment/bill", None)])
def test_unusable_page_session_renews_even_with_another_cookie(tmp_path, monkeypatch, cookie_path, expires):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    host, path = httpx.URL(ec.ORIGIN).host, tmp_path / "ctx"
    context = {**_context(), "cookie": "SESSION=old", "session_id": "renewable",
               "cookie_jar": [["SESSION", "old", host, cookie_path, True, expires],
                              ["route", "ordinary", host, "/", True, None]], "directory": [
                   {"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
                    "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]}
    atomic_write_json(path, context)
    calls = []
    def renew(path, **kwargs):
        calls.append("renew")
        current = ec._load_context(path)
        current.pop("cookie_jar")
        atomic_write_json(path, {**current, "cookie": "SESSION=fresh"})
        return {"recognized": True}
    def school(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        assert request.headers["Cookie"] == "SESSION=fresh"
        return httpx.Response(200, json={"businessData": {"useFlag": "1"}, "returncode": "100", "quantity": "12"})
    monkeypatch.setattr(ec, "refresh_saved", renew)
    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(school)))
    assert ec.query_saved(path, "东苑26 638照明")[0]["quantity"] == 12
    assert calls == ["renew", "checkRoomCount.do", "getRoomState.do"]


def test_valid_session_for_request_url_does_not_turn_http_403_into_expiry(tmp_path, monkeypatch):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    atomic_write_json(path, {**_context(), "cookie": "SESSION=parent", "session_id": "renewable",
        "cookie_jar": [["SESSION", "parent", ".17wanxiao.com", "/CloudPayment/user", True, None]]})

    def school(request):
        assert request.url.path == httpx.URL(ROOM_ACCESS).path
        assert request.headers["Cookie"] == "SESSION=parent"
        return httpx.Response(403)

    monkeypatch.setattr(ec, "refresh_saved", lambda *a, **k: pytest.fail("真正的 403 不能续期"))
    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(school)))
    with pytest.raises(ElectricityAccessDenied, match="HTTP 403"):
        query_saved(path, "东苑26 638照明")


@pytest.mark.parametrize(("renewable", "auto_refresh"), [(True, False), (False, True), (True, True)])
def test_plain_read_does_not_open_a_broken_renewal_receipt(tmp_path, monkeypatch, renewable, auto_refresh):
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    path = tmp_path / "context.json"
    context = {**_context(), "directory": [
        {"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
         "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]}
    if renewable:
        context.update(session_id="renewable", cookie="SESSION=fixture")
    atomic_write_json(path, context)
    (tmp_path / "context.json.renewal.json").write_text("broken", encoding="utf-8")
    requests = []

    def school(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"businessData": {"useFlag": "1"}, "returncode": "100", "quantity": "12"})

    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(school)))
    assert query_saved(path, "东苑26 638照明", auto_refresh=auto_refresh)[0]["quantity"] == 12
    assert requests.count(httpx.URL(ec.ROOM_STATE).path) == 1
