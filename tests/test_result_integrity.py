"""河大助手输出回归测试。全部使用离线合成数据。

在插件根目录运行 python -m pytest -q tests/test_result_integrity.py
需要仓库的测试依赖和 LangBot SDK。无需真实账号、学校接口或模型。
故障样例要求标明未知、拒绝无依据的结果或准确展示真实范围。
正常样例同时核对数字与对应的课程、星期、地点等信息。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import re
from socket import socket
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import requests

from campus_core import HenuCampusBot, storage_paths
from campus_core.empty_classroom import query, storage
from henu_mcp.core.schedule_cleaner import parse_schedule_grid_html
from henu_mcp.tools import server_impl as api
from henu_plugin import grades
from henu_plugin.library_availability import availability_card
from henu_plugin.qq_cards import result_card
from henu_plugin.schedule_reminders import KEY, ScheduleReminders


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("离线样例不应发起 HTTP 请求")
    monkeypatch.setattr(requests.Session, "request", no_network)
    monkeypatch.setattr(socket, "connect", no_network)


def pages(data, tool):
    return "\n".join(result_card(data, tool).pages())


DAY = "2026-10-21"
FREE = {"no": "002", "status": "1", "status_name": "空闲"}


def lookup(monkeypatch, *, day=DAY, start="14:00", payload=None, slots=None):
    """使用真实的日期、时段选择和座位解析逻辑，只替换外部数据来源。"""
    bot = HenuCampusBot.__new__(HenuCampusBot)
    bot._is_token_valid = lambda: True
    bot._resolve_area = lambda *_: ("30", "701 七层南自习室")
    slot = dict(start=start, end="16:00", id="slot", status=1)
    bot._get_space_map = lambda *_: {
        "type": "1", "date": {"reserveType": "1", "list": [{"day": day, "times": slots if slots is not None else [slot]}]}
    }
    sent = []

    def response(path, params):
        assert path == "/v4/Space/seat"
        sent.append((params["day"], params["start_time"], params["end_time"]))
        return {"code": 0, "data": {"list": [dict(FREE)]} if payload is None else payload}

    bot._post_json = response
    bot.get_cookies = bot.get_cas_cookies = lambda: {}
    monkeypatch.setattr(api, "_effective_profile", lambda: dict(student_id="demo", password="demo"))
    monkeypatch.setattr(api, "_build_library_bot", lambda *args: bot)
    for name in ("_save_cas_cookies", "_save_library_cookies", "_enrich_library_seats"):
        monkeypatch.setattr(api, name, lambda *args: None)
    data = api.library_query(view="seats", area_id="30", target_date=DAY,
                             preferred_time="14:00", preferred_end_time="16:00")
    return data, sent, pages(data, "library_query")


def test_seat_exact_window(monkeypatch):
    data, sent, text = lookup(monkeypatch)
    assert data["success"] and sent == [(DAY, "14:00", "16:00")]
    assert data["available_count"] == 1 and "空闲座位：002" in text and DAY in text


@pytest.mark.parametrize("day,start", [("2026-10-22", "14:00"), (DAY, "15:00")])
def test_seat_actual_window_must_match_the_success_card(monkeypatch, day, start):
    data, sent, text = lookup(monkeypatch, day=day, start=start)
    assert not data["success"] and data["error_code"] == "query_failed"
    assert sent == [] and "空闲座位：" not in text


def test_disabled_slot_cannot_supply_availability(monkeypatch):
    data, sent, _ = lookup(monkeypatch, slots=[dict(start="14:00", end="16:00", id="closed", status=0)])
    assert not data["success"] and not sent


def test_exact_slot_is_preferred_to_shorter_slot(monkeypatch):
    slots = [dict(start="14:00", end=end, id=end, status=1) for end in ("15:00", "16:00")]
    data, sent, _ = lookup(monkeypatch, slots=slots)
    assert data["success"] and sent == [(DAY, "14:00", "16:00")]


@pytest.mark.parametrize("label", ["已预约", "使用中", "不可用"])
def test_conflicting_seat_is_not_an_available_seat(monkeypatch, label):
    rows = [dict(FREE), {"no": "003", "status": "1", "status_name": label}]
    data, _, text = lookup(monkeypatch, payload={"list": rows})
    assert data["success"] and data["unknown_count"] == 1 and data["available_count"] is None
    assert [item["no"] for item in data["seats"]] == ["002"]
    assert "空闲座位：002" in text and "1 座状态未知" in text and "已预约 0 座" not in text
    assert not re.search(r"空闲座位：.*003", text), text


@pytest.mark.parametrize("payload", [{}, {"list": [{"no": "005", "status": "99"}]}])
def test_missing_or_uninterpretable_seats_do_not_prove_zero(monkeypatch, payload):
    data, _, text = lookup(monkeypatch, payload=payload)
    if "list" in payload:
        assert data["success"] and data["available_count"] is None and "1 座状态未知" in text
    else:
        assert not data["success"] and data["error_code"] == "query_failed"
    assert "剩余 0 座" not in text


def test_partial_classroom_evidence_cannot_certify_an_empty_room(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_paths, "_BASE_DIR", tmp_path)
    parsed = {"classrooms": [{"room_name": "金明综合楼3101", "room_id": "r1"}],
              "cells": [], "parse_errors": ["unreadable occupancy"]}
    storage.save_parsed_schedule(parsed, "2026,1", "02", "18")
    storage.save_schedule_html("<html>offline</html>", "2026,1", "02", "18")
    client = NS(get_campus_map=lambda: {"02": "金明校区"},
                get_building_map=lambda code: {"18": "金明综合楼3"},
                fetch_buildings=lambda code: [NS(building_code="18")])
    monkeypatch.setattr(api, "_get_empty_classroom_client", lambda: client)
    monkeypatch.setattr(query, "sync_schedule", lambda **kwargs: NS(sync_status="success", error=""))
    data = api.empty_classroom_query(view="free", term_code="2026,1", week=9, day_of_week=2,
                                     period=2, campus_code="02", building_code="18", freshness="live")
    assert data["success"] and data["freshness"]["partial"]
    assert data["availability_verified"] is False and data["rooms"] == [] and data["total"] is None
    text = pages(data, "empty_classroom_query")
    assert "待核验" in text and "金明综合楼3101" not in text
    assert "间空教室" not in text and "空闲教室" not in data["msg"]


@pytest.mark.parametrize("tag", ["font", "span"])
def test_timetable_markup_change_cannot_become_a_verified_day_off(tag, tmp_path, monkeypatch):
    cells = "".join(f"<{tag}>{s}</{tag}>" for s in ("数据结构", "张老师", "1-18周 二[1-2]", "教室101"))
    html = ('<table id="mytable"><tr><td>节次</td><td>星期一</td><td>星期二</td></tr>'
            f'<tr><td>一</td><td></td><td><div>{cells}</div></td></tr></table>')
    parsed = parse_schedule_grid_html(html)
    (tmp_path / "schedule_clean_latest.json").write_text(json.dumps(parsed), encoding="utf-8")
    monkeypatch.setattr(api, "OUTPUT_DIR", tmp_path)
    now = datetime(2026, 10, 20, 7, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(api, "_now_dt", lambda timezone: now)
    data = api.schedule_query(view="week")
    assert data["success"]
    tuesday = pages(data, "schedule_query").split("## 星期二")[1].split("## 星期三")[0]
    assert "数据结构" in tuesday and "当天无课" not in tuesday, tuesday


def test_week_card_assigns_each_course_to_its_actual_day():
    schedule = {"星期一": [{"course": "编译原理"}], "星期二": [{"course": "离散数学"}]}
    text = pages(dict(success=True, schedule=schedule, week_filter_applied=True), "schedule_query")
    monday = text.split("## 星期一")[1].split("## 星期二")[0]
    tuesday = text.split("## 星期二")[1].split("## 星期三")[0]
    assert text.count("编译原理") == text.count("离散数学") == 1, text
    assert "编译原理" in monday and "离散数学" not in monday, monday
    assert "离散数学" in tuesday and "编译原理" not in tuesday, tuesday


def test_grade_rows_keep_their_own_scores(monkeypatch):
    records = [dict(name="数学", score="80", earned_credits=2),
               dict(name="程序设计", score="90", earned_credits=3)]
    monkeypatch.setattr(grades.GradeClient, "read", lambda self: dict(records=records, school_total=None))
    data = grades.query_grades(NS(session=NS(close=lambda: None)), "demo", view="list")
    text = pages(data, "grade_query")
    assert re.findall(r"^(数学|程序设计)：(\d+)；", text, re.M) == [("数学", "80"), ("程序设计", "90")], text


def test_mismatched_transcript_total_must_be_flagged(monkeypatch):
    def row(*values):
        return "<tr>" + "".join(f"<td>{v}</td>" for v in values) + "</tr>"
    header = row("序号", "课程/环节", "学分", "总学时", "类别", "修读性质", "考核方式",
                 "成绩", "获得学分", "绩点", "学分绩点", "备注")
    course = row("1", "[A01]数学", 2, 32, "基础", "主修", "考试", 80, 2, 3, 6, "")
    total = row("", "修读课程环节数", "学分", "获得学分", "获得绩点", "获得学分绩点")
    html = (f"<table>{header}{course}</table><table>{total}"
            + row("总计", 2, 5, 5, 7, 18) + "</table>")
    monkeypatch.setattr(grades.GradeClient, "read", lambda self: grades.parse_transcript(html))
    data = grades.query_grades(NS(session=NS(close=lambda: None)), "demo", view="list")
    text = pages(data, "grade_query")
    assert not data["success"] and data["error_code"] == "grade_count_mismatch"
    assert "不一致" in text, text


def test_nonperfect_quiz_score_is_not_the_maximum():
    data = dict(success=True, quiz=dict(title="课堂练习", assessment_type="quiz", status=2),
                grade=dict(visible=True, score=11, total_score=15, incorrect_numbers=[1]))
    text = pages(data, "yuketang_quiz_result")
    assert re.findall(r"^成绩：(\d+) / (\d+)$", text, re.M) == [("11", "15")], text


def test_actual_reminder_has_both_course_and_room(monkeypatch):
    async def run():
        store = {KEY: json.dumps({"alice": dict(enabled=True, bot="bot", journal={})}).encode()}
        plugin = NS(get_plugin_storage=AsyncMock(side_effect=store.get),
                    set_plugin_storage=AsyncMock(side_effect=store.__setitem__),
                    send_message=AsyncMock())
        course = dict(course="计算机网络", period="第1-2节", location="十号楼101")
        times = {"1": dict(start="08:00", end="08:45"), "2": dict(start="08:55", end="09:40")}
        data = dict(success=True, week_filter_applied=True, day_schedule=[course], period_times=times)
        monkeypatch.setattr(ScheduleReminders, "query", AsyncMock(return_value=data))
        await ScheduleReminders(plugin).tick(datetime(2026, 10, 20, 7, 45, tzinfo=ZoneInfo("Asia/Shanghai")))
        plugin.send_message.assert_awaited_once()
        sent = plugin.send_message.await_args.args
        assert sent[:3] == ("bot", "person", "alice")
        text = sent[3].root[0].text
        assert "计算机网络" in text and "十号楼101" in text and "08:00" in text, text
    asyncio.run(run())


def test_library_total_is_the_sum_of_distinct_regions():
    rows = [dict(campus="金明校区", area_id=str(i), location=name, available_count=n)
            for i, (name, n) in enumerate([("南厅", 12), ("北厅", 8)], 1)]
    text = "\n".join(availability_card(dict(success=True, locations=rows)).pages())
    assert re.findall(r"余座合计 (\d+) 座", text) == ["20"], text
    assert re.findall(r"^(南厅|北厅) · 剩余 (\d+) 座$", text, re.M) == [("南厅", "12"), ("北厅", "8")], text


@pytest.mark.parametrize("view", ["list", "gpa"])
def test_incomplete_transcript_cannot_publish_a_partial_gpa(monkeypatch, view):
    # A deleted term still leaves the official count of two courses.
    from test_grades_cli import School
    html = School().markup
    first = html.index("</table>") + len("</table>")
    truncated = html[:first] + html[html.rindex("<table>"):]
    monkeypatch.setattr(grades.GradeClient, "read", lambda self: grades.parse_transcript(truncated))
    data = grades.query_grades(NS(session=NS(close=lambda: None)), "demo", view=view)
    assert data.get("error_code") == "grade_count_mismatch"
    assert not data["success"] and "average_gpa" not in data and "records" not in data


def test_unknown_course_markup_preserves_the_last_good_schedule(tmp_path):
    from henu_mcp.core.schedule_cleaner import clean_schedule_grid_file
    current = tmp_path / "schedule_clean_latest.json"
    current.write_text('{"schedule":{"星期一":[]}}', encoding="utf-8")
    source = tmp_path / "grid.html"
    source.write_text('<table id="mytable"><tr><td>节次</td><td>星期一</td></tr>'
                      '<tr><td>一</td><td><section>数据结构</section></td></tr></table>', encoding="utf-8")
    with pytest.raises(ValueError):
        clean_schedule_grid_file(source, tmp_path)
    assert json.loads(current.read_text(encoding="utf-8")) == {"schedule": {"星期一": []}}


def test_only_unverified_period_is_withheld_from_daily_list():
    slots = [dict(period=1, total=1, rooms=[{"roomName": "甲教室"}]),
             dict(period=2, total=1, rooms=[{"roomName": "乙教室"}], freshness={"partial": True})]
    text = pages(dict(success=True, data=dict(periods=slots)), "empty_classroom_query")
    assert "甲教室" in text and "乙教室" not in text and "待核验" in text
