"""用真实 MCP 会话和合成目录验证宿舍电量工具。"""
import asyncio
import json
import sys
from threading import Event

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

import mcp_server
from campus_core import electricity_client as ec
from campus_core.atomic_io import atomic_write_json
from henu_mcp.tools import electricity


@pytest.fixture
def operator(monkeypatch, tmp_path):
    path = tmp_path / "private-context.json"
    room = {"campus": "金明校区", "building": "东苑26栋", "floor": "6层",
            "rooms": [{"name": "638房间", "id": "private-air"}, {"name": "26638房间", "id": "private-lamp"}]}
    context = {"cookie": "SESSION=private-cookie", "referer": ec.ORIGIN + "/CloudPayment/bill/selectPayProject.do",
               "schoolcode": "s", "payProId": "p", "businesstype": "e", "directory": [room]}
    atomic_write_json(path, context)
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(path))
    seen = []

    def handle(request):
        assert request.method == "GET" and request.url.path == httpx.URL(ec.ROOM_STATE).path
        meter = request.url.params["roomverify"]
        seen.append(meter)
        if meter == "private-air":
            return httpx.Response(503, text="private-failure")
        return httpx.Response(200, json={"returncode": "100", "quantity": "36.20", "quantityunit": "度"})

    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(handle)))
    return path, context, seen


def test_unified_mcp_lists_and_calls_readonly_tool(operator):
    _, _, seen = operator

    async def run():
        async with create_connected_server_and_client_session(mcp_server.mcp) as session:
            tool, = [t for t in (await session.list_tools()).tools if t.name == "electricity_query"]
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            assert set(tool.inputSchema["properties"]) == {"address", "meter", "floor"}
            assert tool.inputSchema["required"] == ["address"]
            assert (await session.call_tool(tool.name, {"address": "东苑26 638", "meter": "invalid"})).isError
            reply = await session.call_tool(tool.name, {"address": "东苑26638"})
            assert not reply.isError and "private-" not in reply.model_dump_json()
            result = reply.structuredContent
            assert result["success"] and "503" in result["errors"][0]["error"]
            assert result["errors"][0]["meter"] == "aircon"
            reading, = result["readings"]
            assert (reading["meter"], reading["quantity"], reading["unit"]) == ("lighting", "36.20", "度")
            assert seen == ["private-air", "private-lamp"]
            single = await session.call_tool(tool.name, {"address": "东苑26 638", "meter": "lighting", "floor": "6"})
            assert single.structuredContent["success"] and "errors" not in single.structuredContent
            assert seen == ["private-air", "private-lamp", "private-lamp"]

    asyncio.run(run())


def test_candidates_round_trip_and_conflicting_inputs_do_not_query(operator):
    path, context, seen = operator
    context["directory"].append({**context["directory"][0], "floor": "7层"})
    atomic_write_json(path, context)

    async def run():
        for address, kwargs in [("东苑26638照明", {"meter": "aircon"}), ("东苑26638 --floor 6", {"floor": "7"}),
                                ("东苑26638", {"floor": "6 7"})]:
            assert not (await electricity.electricity_query(address, **kwargs))["success"]
        ambiguous = await electricity.electricity_query("东苑26 638", meter="lighting")
        assert not ambiguous["success"] and seen == []
        assert [c["floor"] for c in ambiguous["candidates"]] == ["6层", "7层"]
        reply = await electricity.electricity_query(ambiguous["candidates"][1]["command_text"])
        assert reply["readings"][0]["floor"] == "7层" and seen == ["private-lamp"]

    asyncio.run(run())


def test_timeout_preserves_completed_meter(operator, monkeypatch):
    release = Event()

    def handle(request):
        if request.url.params["roomverify"] == "private-lamp":
            assert release.wait(5)
        return httpx.Response(200, json={"returncode": "100", "quantity": "7", "quantityunit": "度"})

    monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(electricity, "QUERY_SECONDS", 0.25)
    try:
        result = asyncio.run(electricity.electricity_query("东苑26638"))
        assert result["success"] and result["readings"][0]["meter"] == "aircon"
        assert "超时" in result["errors"][0]["error"]
    finally:
        release.set()


def test_standalone_stdio_has_only_electricity_tool(tmp_path):
    path = tmp_path / "private-test.json"
    atomic_write_json(path, {"cookie": "private-cookie"})

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "henu_mcp.tools.electricity"],
                                       env={"HENU_ELECTRICITY_CONTEXT": str(path)})
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tool, = (await session.list_tools()).tools
            assert tool.name == "electricity_query"
            reply = await session.call_tool(tool.name, {"address": "东苑26638"})
            assert not reply.structuredContent["success"]
            assert "private-" not in json.dumps(reply.structuredContent)

    asyncio.run(run())
