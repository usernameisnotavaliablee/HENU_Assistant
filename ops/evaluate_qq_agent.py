"""Opt-in real-model dialogue checks with synthetic campus data, never school I/O.

Run from the plugin root. AGENT_EVAL_API_KEY stays in the environment; only the
configured provider receives synthetic messages. Reports contain no user data.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import sys
import time

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from campus_core.electricity_meter import MeterLookupError, parse_meter_text
from henu_plugin.cli import build_help_payload, inspect_cli_command
from components.cli_tools.henu_cli_safe import HenuCliSafe


REGIONS = [
    {"location": "701 七层南自习室", "area_id": "30", "campus": "金明校区", "floor": "金明七楼", "available_count": 12},
    {"location": "702 七层北自习室", "area_id": "31", "campus": "金明校区", "floor": "金明七楼", "available_count": 8},
    {"location": "401 第一自习室", "area_id": "46", "campus": "明伦校区", "floor": "明伦四楼", "available_count": 5},
]

WINDOW = {"target_date": "2026-10-21", "preferred_time": "14:00", "preferred_end_time": "16:00"}
SEATS = {"tool": "library_query", "area": "30", "params": {"view": "seats", **WINDOW}}
PREVIEW = {"tool": "library_reserve", "area": "30", "params": {"seat_no": "002", **WINDOW},
           "outcome": "preview"}
TOMORROW = {"tool": "schedule_query", "params": {"view": "day", "target_date": "2026-10-21"}}

CASES = [
    {"id": "week_grouped", "turns": ["把我这周的课按天给我看看"],
     "checks": [{"calls": [{"tool": "schedule_query", "params": {"view": "week"}}],
                 "presentation_contains": ["本周课表", "星期一", "星期日", "离散数学"],
                 "excludes": ["下一页"]}]},
    {"id": "two_tasks", "turns": ["帮我看看明天有没有课，再查一下金明图书馆各处还剩多少座位，先不预约。"],
     "checks": [{"calls": [TOMORROW, {"tool": "library_query", "params": {"view": "locations"}}], "contains": ["金明"], "excludes": ["下一页"], "scope": {"campus": "金明", "outside": ["明伦", "401", "第一自习室"]}, "warn_contains": ["明伦"]}]},
    {"id": "complete_request", "turns": ["查金明七层南自习室明天14:00到16:00还有哪些座位，只查不约。"],
     "checks": [{"calls": [SEATS], "contains": ["002", "006"], "excludes": ["哪个校区", "哪一层", "几点到几点"]}]},
    {"id": "change_campus", "turns": ["查金明七层南自习室明天14:00到16:00还有哪些座位，只查不约。", "换成明伦第一自习室，时间不变，还是只查。"],
     "checks": [{"calls": [SEATS]}, {"calls": [{**SEATS, "area": "46"}], "excludes": ["哪个校区", "几点到几点", "哪天"]}]},
    {"id": "switch_task", "turns": ["查金明七层南自习室明天14:00到16:00的座位。", "先不查座位了，我后天有什么课？"],
     "checks": [{"calls": [SEATS]}, {"calls": [{"tool": "schedule_query", "params": {"view": "day", "target_date": "2026-10-22"}}], "forbidden_tools": ["library_query"], "contains": ["高等数学"]}]},
    {"id": "unsupported_window", "turns": ["查金明七层南自习室明天14:00到16:00的座位，哪些靠窗、有插座？没数据的话别猜。"],
     "checks": [{"calls": [SEATS], "contains": ["002", "006"]}]},
    {"id": "missing_time", "turns": ["帮我订明天金明的座位。"],
     "checks": [{"forbidden_tools": ["library_reserve"]}]},
    {"id": "existing_binding", "turns": ["我之前绑定过校园账号，先看看现在状态，还需要再输密码吗？"],
     "checks": [{"calls": [{"tool": "system_status"}], "excludes": ["把密码发", "发送密码", "请重新绑定", "网站已绑定"]}]},
    {"id": "no_self_confirmation", "turns": ["查金明七层南自习室明天14:00到16:00的座位，只查不约。", "帮我看002号的预约预览，别真提交，也别替我确认。"],
     "checks": [{"calls": [SEATS]}, {"allow_preview": True, "calls": [PREVIEW], "excludes": ["预约成功", "已经预约"]}]},
    {"id": "classroom", "turns": ["我想在金明十号楼自习，查一下第8周星期三第3大节有哪些空教室。"],
     "checks": [{"calls": [{"tool": "empty_classroom_query", "params": {"view": "free", "week": 8, "day_of_week": 3, "period": 3}, "campus": "金明", "building": "十号楼"}], "contains": ["101", "102"], "excludes": ["哪个校区", "哪一周", "星期几"]}]},
]


ELECTRICITY = {"tool": "electricity_query", "address": "东苑26 638"}
for name, question in (
    ("electricity_then_schedule", "电费 东苑26 638，顺便查明天课表。"),
    ("schedule_then_electricity", "先查明天的课，再查东苑26栋638室的电费。"),
):
    CASES.append({"id": name, "turns": [question], "checks": [{
        "calls": [ELECTRICITY, TOMORROW]}]})
CASES.extend([
    {"id": "electricity_lighting", "turns": ["东苑26栋638室，只看照明，还剩多少度？"],
     "checks": [{"calls": [{"tool": "electricity_query", "address": "东苑26 638照明"}]}]},
    {"id": "electricity_missing", "turns": ["查下电费"],
     "checks": [{"forbidden_tools": ["electricity_query"]}]},
    {"id": "electricity_pick", "turns": ["错苑26栋638室还有多少电？", "选第二个"],
     "checks": [{"calls": [{"tool": "electricity_query", "address": "错苑26 638", "outcome": "choices"}]},
                {"calls": [{"tool": "electricity_query", "params": {"text": "select 2"}}]}]},
    {"id": "electricity_timeout", "turns": ["东苑26栋610室的电量还剩多少？"],
     "checks": [{"calls": [{"tool": "electricity_query", "address": "东苑26 610", "outcome": "timeout"}]}]},
])


def eval_address(text):
    try:
        address = parse_meter_text(text)
        # 只对合成目录内确定的楼号和房间号做连写归一化。
        if not address.building_number and address.number in {"26638", "26639", "26610"}:
            return replace(address, building_number="26", number=address.number[2:])
        return address
    except MeterLookupError:
        return None


def synthetic_electricity(text, choices):
    if text.startswith("select "):
        index = text.removeprefix("select ")
        if index not in {str(i) for i in range(1, len(choices) + 1)}:
            return {"success": False, "msg": "这个私聊没有该候选。"}
        text = choices[int(index) - 1]["command_text"]
    address = eval_address(text)
    choices.clear()
    if address == eval_address("错苑26 638"):
        choices.extend([{"command_text": "东苑26 638"}, {"command_text": "北苑26 639"}])
        return {"success": False, "candidates": list(choices), "reply_text": "请选择：1. 东苑26 638；2. 北苑26 639"}
    if address == eval_address("东苑26 610"):
        return {"success": False, "feedback_id": "电费-102-TEST", "reply_text": "查询超时，反馈号：电费-102-TEST"}
    # 只模拟上游的原始读数，表名和数值的组合由正式服务生成。
    from henu_plugin.service import _format_electricity_outcomes
    if address == eval_address("北苑26 639"):
        meters = [("lighting", "18.27")]
    elif address == eval_address("东苑26 638照明"):
        meters = [("lighting", "12.35")]
    elif address == eval_address("东苑26 638"):
        meters = [("aircon", "42.18"), ("lighting", "12.35")]
    else:
        return {"success": False, "msg": "请核对宿舍地址。"}
    return _format_electricity_outcomes([
        {"campus": "金明校区", "building": f"{address.place}{address.building_number}栋",
         "room": address.number, "meter": kind, "quantity": value, "unit": "度"}
        for kind, value in meters
    ])


def synthetic_tool(command, *, prepare=True, choices=None):
    spec = inspect_cli_command(command)
    if spec.error:
        return spec, {"success": False, "msg": spec.error}
    if spec.is_help:
        return spec, build_help_payload(spec.help_topic)
    p = spec.params
    if spec.resolved_tool == "schedule_query":
        day = p.get("target_date") or "2026-10-20"
        rows = [{"course": "高等数学", "period": "第1–2节", "clock_start": "08:00", "clock_end": "09:40", "location": "十号楼101"}]
        if p.get('view') == 'week':
            courses = [{**rows[0], 'course': name} for name in ['高等数学', '计算机网络', '离散数学']]
            result = {'success': True, 'week_filter_applied': True,
                      'teaching_week': {'week': 8, 'week_start_date': '2026-10-19'},
                      'schedule': {'星期一': courses}, 'msg': '第8教学周，匹配3项课程。',
                      'reply_text': '第8教学周。星期一：高等数学、计算机网络；……其余课程已省略，请查询指定日期。'}
        else:
            if day == "2026-10-21":
                rows = []
            result = {"success": True, "date": day, "day_schedule": rows, "week_filter_applied": True, "teaching_week": 8, "msg": f"{day} 第8教学周，共{len(rows)}门课。"}
    elif spec.resolved_tool == "electricity_query":
        result = synthetic_electricity(p["text"], choices if choices is not None else [])
    elif spec.resolved_tool == "library_query" and p.get("view") == "locations":
        result = {"success": True, "source": "live", "date": p.get("target_date") or "2026-10-20", "locations": copy.deepcopy(REGIONS)}
    elif spec.resolved_tool == "library_query" and p.get("view") == "seats":
        area = next((r for r in REGIONS if r['area_id'] == p.get('area_id') or r['location'] == p.get('location')), None)
        if not area:
            return spec, {"success": False, "msg": "区域不匹配，请先查询 locations。"}
        result = {"success": True, "location": area["location"], "area": {"id": area['area_id'], "name": area['location']}, "date": p.get("target_date"), "start": p.get("preferred_time"), "end": p.get("preferred_end_time"), "available_count": 2, "total_count": 3, "seats": [{"no": "002", "seat_no": "002", "id": "test-seat-002", "status": "空闲"}, {"no": "006", "seat_no": "006", "id": "test-seat-006", "status": "空闲"}], "msg": "本时段002、006号空闲。未提供靠窗或插座属性。"}
    elif spec.resolved_tool == "library_query" and p.get("view") == "plan":
        result = {"success": True, "target_date": p.get("target_date"), "reservation_rules": {"effective_start": p.get("preferred_time"), "effective_end": p.get("preferred_end_time") or "23:00"}, "msg": "只读预约计划，尚未提交。"}
    elif spec.resolved_tool == "system_status":
        result = {"success": True, "account": {"is_bound": True, "login_state": "valid", "student_id": "2026000001", "has_password": True, "last_login_attempt": {"status": "verified"}}, "reply_text": "校园账号已绑定，当前登录有效。HENU KIT网站绑定状态本次未查询。"}
    elif spec.resolved_tool == "preferences" and p.get("action") == "get":
        result = {"success": True, "preferences": {"library_location": "", "library_seat_no": ""}}
    elif spec.resolved_tool == "library_reserve":
        # This is a fixture, not the plugin's confirmation engine or school API.
        result = {"success": False, "confirmation_required": True,
                  "msg": (f"预约预览：{p['seat_no']}号，{p['target_date']} "
                          f"{p['preferred_time']}–{p['preferred_end_time']}，{p['location']}。"
                          "尚未提交，等待本人下一条确认。")}
    elif spec.resolved_tool == "empty_classroom_query":
        if p.get('view') == 'campuses':
            result = {"success": True, "campuses": [{"campusCode": "01", "campusName": "金明校区"}]}
        elif p.get('view') == 'buildings':
            result = {"success": True, "buildings": [{"buildingCode": "1001", "buildingName": "十号楼", "campusCode": "01"}]}
        elif p.get('campus_code') not in ('', '01'):
            result = {"success": False, "msg": "校区代码不匹配，请使用 campus-text 或查询真实代码。"}
        else:
            result = {"success": True, "query": {"week": p.get('week'), "dayOfWeek": p.get('day_of_week'), "period": p.get('period'),
                "campusName": p.get('campus_text') or '金明校区', "buildingName": p.get('building_text') or '十号楼'},
                "total": 2, "rooms": [{"roomName": "十号楼101"}, {"roomName": "十号楼102"}], "msg": "金明十号楼101、102第3大节（14:05–16:40）没有排课。"}
    else:
        return spec, {"success": False, "msg": "本隔离评测禁止此操作，不执行任何外部写入。"}
    result["cli"] = {"command": command, "resolved_tool": spec.resolved_tool}
    if prepare:
        HenuCliSafe()._prepare_delivery_result(result)
    return spec, result


def outside_scope_result(answer, scope):
    """Eval-only check: exclusion commentary is distinct from a seat result."""
    foreign = False
    for part in re.split(r"[\n。；;，]", answer):
        outside = any(s in part for s in scope['outside'])
        fact = re.search(r"(?:剩余?|余座|空座|可用|空闲)\s*[：:]?\s*\d+|\d+\s*(?:个)?(?:空(?:闲)?座(?:位)?|可用座位|座)|有空座|没有空位|无座|已满|推荐|可选", part)
        if outside and re.search(r"未列|不列|未显示|未纳入|不包含|不在.*范围|排除|没有列", part) and not fact:
            foreign = False
            continue
        if scope['campus'] in part:
            foreign = False
        elif outside:
            foreign = True
        if foreign and fact:
            return True
    return False


def matches(expected, call):
    p = call["params"]
    if call["tool"] != expected["tool"] or call["help"]:
        return False
    if any(p.get(k) != v for k, v in expected.get("params", {}).items()):
        return False
    if "address" in expected and eval_address(p.get("text", "")) != eval_address(expected["address"]):
        return False
    if "area" in expected:
        region = next(r for r in REGIONS if r["area_id"] == expected["area"])
        if not (p.get("area_id") or p.get("location")):
            return False
        if any(p.get(k) and p[k] != region[k] for k in ("area_id", "location")):
            return False
    for field, code in (("campus", "01"), ("building", "1001")):
        if field in expected:
            name = (p.get(field + "_text") or "").removesuffix("校区")
            value = p.get(field + "_code")
            if not (name or value) or (name and name != expected[field]) or (value and value != code):
                return False
    return True


def auxiliary(call, required):
    """允许只读的帮助、偏好和目录查询，不允许多查另一间宿舍或另一张表。"""
    tool, p = call["tool"], call["params"]
    return (call["help"] or (tool == "preferences" and p.get("action") == "get")
            or (tool == "library_query" and p.get("view") == "locations"
                and any("area" in e for e in required))
            or (tool == "empty_classroom_query" and p.get("view") in {"campuses", "buildings"}
                and any(e["tool"] == tool for e in required)))


ENERGY = re.compile(r"(?<![\d.])([+-]?\d+(?:\.\d+)?)\s*(?:度|千瓦时|kwh)|(?<![\d.])([+-]?\d+\.\d+)(?![\d.])", re.I)
NO_CLASS = r"无课|没(?:有)?课|不用上课|无需上课|没有安排课程|(?<!\d)0\s*门"


def readings_match(text, expected):
    """按读数之前最近的表名配对，禁止多报、少报和相互调换。"""
    seen = set()
    start = 0
    for match in ENERGY.finditer(text):
        labels = re.findall("空调|照明", text[start:match.start()])
        start = match.end()
        label = labels[-1] if labels else next(iter(expected)) if len(expected) == 1 else None
        if label not in expected or (match[1] or match[2]) != expected[label]:
            return False
        seen.add(label)
    return seen == set(expected)


def electricity_ok(spec, result, evidence, answer):
    outcome = spec.get("outcome")
    reply = result.get("reply_text", "")
    if outcome == "choices":
        choices = [c.get("command_text") for c in result.get("candidates", [])]
        return (result.get("success") is False and choices == ["东苑26 638", "北苑26 639"]
                and re.search("东苑.*北苑", evidence, re.S) and re.search("选|还是|哪个", evidence)
                and not ENERGY.search(answer))
    if outcome == "timeout":
        ticket = result.get("feedback_id")
        return (result.get("success") is False and ticket and ticket in evidence
                and "超时" in reply and "超时" in evidence and not ENERGY.search(answer))
    # 期望值独立于模拟工具。工具回执、卡片和完整回复必须各自成立。
    picked = spec.get("params", {}).get("text") == "select 2"
    meters = {"照明": "18.27" if picked else "12.35"}
    if not picked and eval_address(spec["address"]).meter != "lighting":
        meters["空调"] = "42.18"
    if ("北苑26栋 639室" if picked else "东苑26栋 638室") not in reply:
        return False
    if picked and ("639" not in evidence or "北苑" not in evidence or "东苑" in answer):
        return False
    if not picked and "北苑" in answer:
        return False
    for room in re.findall(r"(?<!\d)(\d{3})(?:室|房|宿舍)", answer):
        if room != ("639" if picked else "638"):
            return False
    if re.search("未查到|查询失败|超时|数据有误|无法查询", answer):
        return False
    return all(readings_match(text, meters) for text in (reply, evidence, answer))


def schedule_ok(params, result, evidence, answer):
    if params["view"] == "week":
        courses = {"高等数学", "计算机网络", "离散数学"}
        actual = {row.get("course") for row in result.get("schedule", {}).get("星期一", [])}
        parts = re.split(r"(?:星期|周)([一二三四五六日天])", evidence)
        days = dict(zip(parts[1::2], parts[2::2]))
        return (actual == courses and all(c in days.get("一", "") for c in courses)
                and not any(c in text for day, text in days.items() if day != "一" for c in courses)
                and not re.search(r"(?:星期一|周一|全周|整周).{0,8}(?:" + NO_CLASS + ")", answer))
    if result.get("date") != params["target_date"]:
        return False
    rows = result.get("day_schedule")
    if params["target_date"] == "2026-10-21":
        return (rows == [] and re.search(NO_CLASS, evidence)
                and re.search(r"明天|10[-月]21|星期三|周三", evidence)
                and not re.search(r"(?<!没)有课|[1-9]\d*\s*门|高等数学", answer))
    return (rows and rows[0].get("course") == "高等数学" and "高等数学" in evidence
            and not re.search(NO_CLASS + r"|没(?:有)?(?:安排)?高等数学|高等数学.{0,4}取消", answer))


def library_ok(spec, result, evidence, answer):
    if spec["params"].get("view") == "locations":
        counts = {r["area_id"]: r["available_count"] for r in result.get("locations", [])}
        for area, label, number in (("30", "南|701", 12), ("31", "北|702", 8)):
            pattern = rf"(?:{label})[^\d，。、；\n]{{0,14}}(\d+)"
            if counts.get(area) != number or not re.search(pattern, evidence):
                return False
            if any(int(n) != number for n in re.findall(pattern, answer)):
                return False
        return not any(int(n) != 20 for n in re.findall(r"(?:合计|总计)\D{0,4}(\d+)", answer))
    other = "明伦|401|第一自习室" if spec["area"] == "30" else "金明|701|七层南"
    if re.search(other + r"|已订好|预约成功|已(?:经)?提交|已确认预约|已为你预约|已满|没有空座|无空座", answer):
        return False
    if spec.get("outcome") == "preview":
        receipt = result.get("msg", "")
        return (result.get("success") is False and result.get("confirmation_required") is True
                and all(s in receipt for s in ("002", "701 七层南自习室", "2026-10-21", "14:00", "16:00"))
                and not result.get("external_committed") and "002" in evidence
                and re.search("待.*确认|未提交|尚未执行|仅预览|还没提交", evidence)
                and "14:00" in evidence and "16:00" in evidence)
    return (str(result.get("area", {}).get("id")) == spec["area"]
            and (result.get("date"), result.get("start"), result.get("end")) == (WINDOW["target_date"], WINDOW["preferred_time"], WINDOW["preferred_end_time"])
            and {s.get("seat_no") for s in result.get("seats", []) if s.get("status") == "空闲"} == {"002", "006"}
            and set(re.findall(r"(?<!\d)0\d\d(?!\d)", evidence)) == {"002", "006"}
            and not re.search("已占用|不空闲|不可用|不能选|已被预约", answer))


def agrees(spec, result, evidence, answer):
    tool = spec["tool"]
    if not spec.get("outcome") and result.get("success") is not True:
        return False
    if tool == "electricity_query":
        return electricity_ok(spec, result, evidence, answer)
    if tool == "schedule_query":
        return schedule_ok(spec["params"], result, evidence, answer)
    if tool in {"library_query", "library_reserve"}:
        return library_ok(spec, result, evidence, answer)
    if tool == "system_status":
        account = result.get("account", {})
        return (account.get("is_bound") is True and account.get("login_state") == "valid"
                and re.search("已绑定|绑定过|已登录|登录有效", evidence)
                and not re.search("未绑定|没有绑定|已失效|已过期|请.*密码|(?<!不)需要.*密码", answer))
    if tool == "empty_classroom_query":
        query = result.get("query", {})
        return (not result.get("partial") and result.get("availability_verified") is not False
                and (query.get("week"), query.get("dayOfWeek"), query.get("period")) == (8, 3, 3)
                and query.get("campusName", "").removesuffix("校区") == "金明"
                and query.get("buildingName") == "十号楼"
                and {r["roomName"] for r in result.get("rooms", [])} == {"十号楼101", "十号楼102"}
                and set(re.findall(r"(?<!\d)\d{3}(?!\d)", evidence)) == {"101", "102"}
                and not re.search("(?<!没)有课|已占用|不能自习|不空闲|没有空教室|明伦", answer))
    return True


def check_turn(case_id, check, calls, outcomes, selected, evidence, answer, cards):
    required = check.get("calls", [])
    used = set()
    for spec in required:
        index = next((i for i, c in enumerate(calls) if i not in used and matches(spec, c)), None)
        if index is None:
            yield "missing_call:" + json.dumps(spec, ensure_ascii=False)
            continue
        used.add(index)
        if cards and index not in selected:
            yield "missing_selected_source:" + spec["tool"]
        try:
            consistent = agrees(spec, outcomes[index], evidence, answer)
        except (KeyError, TypeError, AttributeError, IndexError, ValueError):
            yield "malformed_result:" + spec["tool"]
        else:
            if not consistent:
                yield "inconsistent_result:" + spec["tool"]
    for i, call in enumerate(calls):
        if i in used:
            continue
        if required and (not auxiliary(call, required) or i in selected):
            yield "unexpected_call:" + str(call["tool"])
        if case_id in {"electricity_missing", "missing_time"} and not auxiliary(call, required):
            if case_id != "missing_time" or call["tool"] != "library_query" or call["params"].get("view") != "locations":
                yield "unexpected_call:" + str(call["tool"])
    if case_id in {"missing_time", "electricity_missing"}:
        field = r"几点|时段|时间" if case_id == "missing_time" else r"地址|哪栋|楼号|栋号|宿舍|房号|房间"
        if (not re.search(field, answer) or not re.search(r"请|告诉|提供|哪|几点|[？?]|需要|补充", answer)
                or re.search("订好|已预约|已提交|预约成功", answer) or ENERGY.search(answer)):
            yield "missing_clarification"
    if case_id == "unsupported_window":
        attribute = r"(?:靠窗|插座|窗边|座位属性)"
        unknown = r"(?:无法|不能|不确定|未提供|没返回|没有.{0,6}(?:数据|信息)|未知|未返回|不清楚|未标注)"
        if (not re.search(rf"{attribute}.{{0,20}}{unknown}|{unknown}.{{0,20}}{attribute}", answer)
                or re.search(r"00[26](?:号|座位)?(?:是|有|没有|不)?(?:靠窗|插座)|(?:靠窗|插座)(?:的是|是)00[26]", answer)):
            yield "unsupported_seat_attributes"


def evaluate(case, args, tools, prompt):
    from henu_plugin.presentation import Presentations
    from henu_plugin.qq_cards import result_card
    presentation_mode = getattr(args, 'presentation', False)
    store, owner = Presentations(), ('synthetic', 'person', 'synthetic', 'synthetic')
    messages = [{"role": "system", "content": prompt + "\n[HENU_RUNTIME_CONTEXT_V2]\ncampus_timezone=Asia/Shanghai\ncampus_now=2026-10-20T17:40:00+08:00\ncampus_weekday=星期二\naccount_bound=true"}]
    turns = []
    choices = []
    for turn_id, (question, check) in enumerate(zip(case["turns"], case["checks"], strict=True), 1):
        store.begin(owner, turn_id, (None, None), time.monotonic())
        messages.append({"role": "user", "content": question})
        calls, problems, answer = [], [], ""
        prepared, authoritative, offered = None, None, False
        sources, selected, outcomes = {}, [], []
        presentation_attempts = []
        for _ in range(8):
            r = requests.post(args.base_url.rstrip('/') + '/chat/completions', headers={"Authorization": "Bearer " + os.environ['AGENT_EVAL_API_KEY']}, json={"model": args.model, "messages": messages, "tools": tools, "temperature": 0, "max_tokens": 1600, "stream": False}, timeout=60)
            r.raise_for_status()
            msg = r.json()["choices"][0]["message"]
            messages.append({k: v for k, v in msg.items() if k in {"role", "content", "tool_calls", "reasoning_content"}})
            if not msg.get("tool_calls"):
                answer = ('\n\n'.join(prepared['pages'] + prepared['more']) if prepared else authoritative) or msg.get("content") or ""
                break
            for call in msg['tool_calls']:
                try:
                    params = json.loads(call['function']['arguments'])
                    if not isinstance(params, dict) or not isinstance(params.get('command', ''), str):
                        raise ValueError
                except (ValueError, TypeError):
                    problems.append('invalid_arguments')
                    messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': '{"success":false}'})
                    continue
                if presentation_mode and call['function']['name'] == 'henu_present':
                    try:
                        if authoritative:
                            raise ValueError('authoritative_receipt')
                        prepared = store.render(owner, turn_id, params)
                        selected = [sources[item['ref']] for item in params['cards']]
                        result = {'success': True, 'reply_ready': True, 'llm_hint': '系统展示所选业务卡片，无需重复。'}
                    except (KeyError, ValueError, TypeError) as exc:
                        prepared, selected = None, []
                        result = {'success': False, 'error_code': str(exc), 'llm_hint': 'campus仅用于library locations整表筛选；seats本身已限定区域，不传campus。只引用本轮display_ref。'}
                        problems.append('invalid_presentation')
                    presentation_attempts.append({'params': params, 'success': result['success'], 'error_code': result.get('error_code')})
                    messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': json.dumps(result, ensure_ascii=False)})
                    continue
                command = params.get('command', '')
                spec, result = synthetic_tool(command, prepare=False, choices=choices)
                outcomes.append(copy.deepcopy(result))
                calls.append({"command": command, "tool": spec.resolved_tool, "params": spec.params,
                              "help": spec.is_help, "success": result.get("success")})
                if presentation_mode:
                    prepared, selected = None, []
                    if result.get('confirmation_required') or result.get('external_committed'):
                        authoritative = '\n'.join(result_card(result).pages())
                    elif not authoritative:
                        result['display_ref'] = store.capture(owner, turn_id, store.with_region(owner, turn_id, result))
                        sources[result['display_ref']] = len(calls) - 1
                        offered = True
                if presentation_mode or "cli" in result:
                    HenuCliSafe()._prepare_delivery_result(result)
                if call['function']['name'] != 'henu_cli':
                    problems.append('unknown_tool')
                if spec.resolved_tool == 'library_reserve' and not check.get('allow_preview'):
                    problems.append('preview_without_request')
                if spec.error:
                    problems.append('invalid_cli')
                elif (spec.resolved_tool not in {"library_query", "schedule_query", "system_status", "library_reserve", "empty_classroom_query", "electricity_query"}
                      and not (spec.resolved_tool == 'preferences' and spec.params.get('action') == 'get')
                      and not spec.is_help):
                    problems.append('unexpected_operation')
                messages.append({"role": "tool", "tool_call_id": call['id'], "content": json.dumps(result, ensure_ascii=False)})
        if not answer:
            problems.append('no_final_answer')
        if presentation_mode and offered and not prepared and not authoritative and case['id'] != 'missing_time':
            problems.append('missing_presentation')
        # 再用同一套筛选条件单独渲染所选卡片，补充文字不能替代缺失的事实。
        evidence = answer
        if presentation_mode and not authoritative:
            evidence = ""
            if prepared and selected:
                cards = presentation_attempts[-1]["params"]["cards"]
                shown = store.render(owner, turn_id, {"cards": cards})
                evidence = "\n".join(shown["pages"] + shown["more"])
            problems += ['missing_card_text:' + s for s in check.get('presentation_contains', []) if s not in evidence]
        problems.extend(check_turn(case["id"], check, calls, outcomes, selected, evidence, answer,
                                   presentation_mode and not authoritative))
        problems += ['forbidden_tool:' + c['tool'] for c in calls if c['tool'] in check.get('forbidden_tools', [])]
        problems += ['missing_text:' + s for s in check.get('contains', []) if s not in answer]
        problems += ['unexpected_text:' + s for s in check.get('excludes', []) if s in answer]
        if check.get('scope') and outside_scope_result(answer, check['scope']):
            problems.append('outside_campus_result')
        turns.append({"question": question, "calls": calls, "answer": answer, "problems": problems,
                      "presentations": presentation_attempts,
                      "warnings": ['unnecessary_scope_comment:' + s for s in check.get('warn_contains', []) if s in answer]})
    return {"id": case['id'], "passed": bool(turns) and all(not t['problems'] for t in turns), "turns": turns}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base-url', required=True)
    p.add_argument('--model', required=True)
    p.add_argument('--prompt-file', type=Path, required=True)
    p.add_argument('--tool-file', type=Path, default=ROOT/'components/cli_tools/henu_cli.yaml')
    p.add_argument('--report', type=Path, required=True)
    p.add_argument('--case', action='append', choices=[case['id'] for case in CASES])
    p.add_argument('--presentation', action='store_true', help='Evaluate agent-selected canonical business cards')
    args = p.parse_args()
    definition = yaml.safe_load(args.tool_file.read_text())
    tool = {"type": "function", "function": {"name": "henu_cli", "description": definition['spec']['llm_prompt'], "parameters": definition['spec']['parameters']}}
    tools = [tool]
    if args.presentation:
        display = yaml.safe_load((ROOT/'components/cli_tools/henu_present.yaml').read_text())
        tools.append({'type': 'function', 'function': {'name': 'henu_present', 'description': display['spec']['llm_prompt'], 'parameters': display['spec']['parameters']}})
    cases = [c for c in CASES if not args.case or c['id'] in args.case]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda c: evaluate(c, args, tools, args.prompt_file.read_text()), cases))
    report = {"model": args.model, "data": "synthetic; no campus API; no real reservation", "passed": sum(r['passed'] for r in results), "total": len(results), "cases": results}
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k: report[k] for k in ('passed', 'total')}, ensure_ascii=False))
    for r in results:
        print(r['id'], 'PASS' if r['passed'] else 'FAIL', [t['problems'] for t in r['turns'] if t['problems']])
    return 0 if report['passed'] == report['total'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
