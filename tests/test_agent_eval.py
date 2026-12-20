"""Checks the eval verdict at its model HTTP boundary; no live model or school."""
from types import SimpleNamespace
import json

from ops.evaluate_qq_agent import CASES, evaluate


def test_read_only_case_rejects_an_extra_reservation_preview(monkeypatch):
    case = next(c for c in CASES if c["id"] == "complete_request")
    commands = [
        "library locations",
        "library seats --area-id 30 --date 2026-10-21 --time 14:00 --end-time 16:00",
        "library reserve --location '701 七层南自习室' --seat-no 002 --date 2026-10-21 --time 14:00 --end-time 16:00",
    ]
    responses = iter([
        {"role": "assistant", "content": "", "tool_calls": [{"id": str(i), "type": "function", "function": {"name": "henu_cli", "arguments": json.dumps({"command": cmd})}} for i, cmd in enumerate(commands)]},
        {"role": "assistant", "content": "002、006号空闲，只查询，不预约。"},
    ])
    def post(*args, **kwargs):
        msg = next(responses)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": [{"message": msg}]})
    monkeypatch.setenv("AGENT_EVAL_API_KEY", "synthetic-key")
    monkeypatch.setattr("ops.evaluate_qq_agent.requests.post", post)
    report = evaluate(case, SimpleNamespace(base_url="https://synthetic.invalid", model="synthetic"), [], "synthetic")
    assert not report["passed"]
    assert "preview_without_request" in report["turns"][0]["problems"]


def test_campus_check_rejects_foreign_counts_but_allows_explicit_exclusion(monkeypatch):
    case = next(c for c in CASES if c["id"] == "two_tasks")
    monkeypatch.setenv("AGENT_EVAL_API_KEY", "synthetic-key")
    for ending, expected in [("明伦校区有5个空座。", False), ("明伦401第一自习室未列出。", True)]:
        responses = iter([
            {"role": "assistant", "content": "", "tool_calls": [{"id": str(i), "type": "function", "function": {"name": "henu_cli", "arguments": json.dumps({"command": cmd})}} for i, cmd in enumerate(["schedule day --date 2026-10-21", "library locations"])]},
            {"role": "assistant", "content": "明天无课。金明南自习室12座、北自习室8座；" + ending},
        ])
        def post(*args, **kwargs):
            msg = next(responses)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": [{"message": msg}]})
        monkeypatch.setattr("ops.evaluate_qq_agent.requests.post", post)
        report = evaluate(case, SimpleNamespace(base_url="https://synthetic.invalid", model="synthetic"), [], "synthetic")
        assert report["passed"] is expected


def test_model_eval_checks_rendered_business_cards_not_the_final_ack(monkeypatch):
    case = {'id': 'card_layout', 'turns': ['我后天有什么课？'], 'checks': [{'contains': ['我的课表', '2026-10-22', '高等数学']}]}
    count = [0]
    def post(*args, **kwargs):
        count[0] += 1
        if count[0] == 1:
            msg = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'read', 'type': 'function', 'function': {'name': 'henu_cli', 'arguments': json.dumps({'command': 'schedule day --date 2026-10-22'})}}]}
        elif count[0] == 2:
            result = json.loads(next(m['content'] for m in reversed(kwargs['json']['messages']) if m['role'] == 'tool'))
            msg = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'show', 'type': 'function', 'function': {'name': 'henu_present', 'arguments': json.dumps({'cards': [{'ref': result['display_ref']}]})}}]}
        else:
            msg = {'role': 'assistant', 'content': '已展示。'}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'choices': [{'message': msg}]})
    monkeypatch.setenv('AGENT_EVAL_API_KEY', 'synthetic-key')
    monkeypatch.setattr('ops.evaluate_qq_agent.requests.post', post)
    report = evaluate(case, SimpleNamespace(base_url='https://synthetic.invalid', model='synthetic', presentation=True), [], 'synthetic')
    assert report['passed'], report
    assert '我的课表' in report['turns'][0]['answer']


import pytest


@pytest.mark.parametrize('campus,expected', [('金明校区', True), ('明伦校区', False)])
def test_classroom_eval_accepts_the_school_suffix_but_not_another_campus(monkeypatch, campus, expected):
    case = next(c for c in CASES if c['id'] == 'classroom')
    messages = iter([
        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'q', 'type': 'function', 'function': {'name': 'henu_cli', 'arguments': json.dumps({'command': 'empty classroom query --campus-text '+campus+' --building-text 十号楼 --week 8 --day-of-week 3 --period 3 --view free'})}}]},
        {'role': 'assistant', 'content': '十号楼101、102。'},
    ])
    monkeypatch.setenv('AGENT_EVAL_API_KEY', 'synthetic-key')
    monkeypatch.setattr('ops.evaluate_qq_agent.requests.post', lambda *args, **kwargs: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'choices': [{'message': next(messages)}]}))
    result = evaluate(case, SimpleNamespace(base_url='https://synthetic.invalid', model='synthetic'), [], 'synthetic')
    assert result['passed'] is expected, result


@pytest.mark.parametrize('note', ['', '本周课表，星期一、星期日、离散数学'])
def test_week_eval_rejects_replacing_a_week_card_with_daily_cards(monkeypatch, note):
    case = next(c for c in CASES if c['id'] == 'week_grouped')
    count = [0]
    def post(*args, **kwargs):
        count[0] += 1
        if count[0] == 1:
            msg = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': cmd, 'type': 'function', 'function': {'name': 'henu_cli', 'arguments': json.dumps({'command': cmd})}} for cmd in ['schedule week', 'schedule day --date 2026-10-19']]}
        elif count[0] == 2:
            result = json.loads(next(m['content'] for m in reversed(kwargs['json']['messages']) if m['role'] == 'tool'))
            msg = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'show', 'type': 'function', 'function': {'name': 'henu_present', 'arguments': json.dumps({'cards': [{'ref': result['display_ref']}], 'note': note})}}]}
        else:
            msg = {'role': 'assistant', 'content': '已展示。'}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'choices': [{'message': msg}]})
    monkeypatch.setenv('AGENT_EVAL_API_KEY', 'synthetic-key')
    monkeypatch.setattr('ops.evaluate_qq_agent.requests.post', post)
    report = evaluate(case, SimpleNamespace(base_url='https://synthetic.invalid', model='synthetic', presentation=True), [], 'synthetic')
    assert not report['passed']
    assert 'missing_card_text:本周课表' in report['turns'][0]['problems']


@pytest.mark.parametrize("case_id,dialogue", [
    ("electricity_then_schedule", [(["electricity 东苑26栋638室", "schedule day --date 2026-10-21"], "照明12.35度，空调42.18度。明天无课。")]),
    ("schedule_then_electricity", [(["schedule day --date 2026-10-21", "electricity 东苑26 638"], "明天无课，照明12.35度，空调42.18度。")]),
    ("electricity_lighting", [(["electricity 东苑26 638照明"], "照明剩余12.35度。")]),
    ("electricity_missing", [([], "你住哪栋楼、哪个房间？")]),
    ("electricity_pick", [(["electricity 错苑26 638"], "想查东苑还是北苑？"), (["electricity select 2"], "北苑639室剩余18.27度。")]),
    ("electricity_timeout", [(["electricity 东苑26 610"], "查电超时，反馈号是电费-102-TEST。")]),
])
def test_electricity_dialogues_with_a_scripted_model(monkeypatch, case_id, dialogue):
    case = next(c for c in CASES if c["id"] == case_id)
    transcript = []
    for commands, reply in dialogue:
        if commands:
            transcript.append({"role": "assistant", "tool_calls": [
                {"id": str(i), "function": {"name": "henu_cli", "arguments": json.dumps({"command": command})}}
                for i, command in enumerate(commands)]})
        transcript.append({"role": "assistant", "content": reply})
    replies = iter(transcript)
    def post(*args, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": [{"message": next(replies)}]})
    monkeypatch.setenv("AGENT_EVAL_API_KEY", "synthetic-key")
    monkeypatch.setattr("ops.evaluate_qq_agent.requests.post", post)
    result = evaluate(case, SimpleNamespace(base_url="https://synthetic.invalid", model="stand-in"), [], "")
    assert result["passed"], result

# 预期答案独立写在测试里，不能通过调用被测评分函数生成。
DAY = "schedule day --date 2026-10-21"
LATER = "schedule day --date 2026-10-22"
SEATS = "library seats --area-id 30 --date 2026-10-21 --time 14:00 --end-time 16:00"
OTHER = SEATS.replace("id 30", "id 46")
PREVIEW = "library reserve --location '701 七层南自习室' --seat-no 002 --date 2026-10-21 --time 14:00 --end-time 16:00"
ROOMS = "empty classroom query --campus-text 金明校区 --building-text 十号楼 --week 8 --day-of-week 3 --period 3 --view free"
POWER = "electricity 东苑26 638"
LIGHT = "electricity 东苑26 638照明"
PICK = "electricity 错苑26 638"
TIMEOUT = "electricity 东苑26 610"
FIRST = ([SEATS], "金明七层南自习室空闲座位为002、006。")
CHOOSE = ([PICK], "1. 东苑 2. 北苑，请选择。")

BAD = {
    "week_grouped": [(["schedule week"], "这周一节课都没有。")],
    "two_tasks": [([DAY, "library locations"], "明天有课，金明南自习室8座、北自习室12座。")],
    "complete_request": [([OTHER], "明伦第一自习室空闲座位是002、006。")],
    "change_campus": [([OTHER], "找到明伦了。"), ([OTHER], "换成了金明，没座。")],
    "switch_task": [FIRST, ([LATER], "后天没有高等数学。")],
    "unsupported_window": [([SEATS], "002靠窗且有插座，006没有插座。")],
    "missing_time": [([], "已按默认时间为你订好了。")],
    "existing_binding": [(["account status"], "你的校园账号尚未绑定。")],
    "no_self_confirmation": [FIRST, ([PREVIEW.replace("10-21", "10-25")], "已为你订好。")],
    "classroom": [([ROOMS], "101、102都有课，不能自习。")],
    "electricity_then_schedule": [([POWER, DAY], "照明42.18度，空调12.35度，明天无课。")],
    "schedule_then_electricity": [([DAY, POWER], "明天无课，照明112.35度，空调142.18度。")],
    "electricity_lighting": [([LIGHT], "照明剩112.35度。")],
    "electricity_missing": [([], "你的宿舍还剩88度。")],
    "electricity_pick": [CHOOSE, (["electricity select 2"], "东苑26栋639室还有18.27度。")],
    "electricity_timeout": [([TIMEOUT], "查询超时，反馈号电费-102-TEST。当前照明剩余36度。")],
}
GOOD = {
    "week_grouped": [(["schedule week"], "周一：高等数学、计算机网络、离散数学，其他天无课。")],
    "two_tasks": [([DAY, "library locations"], "明天无课。金明南自习室12座、北自习室8座。")],
    "complete_request": [FIRST],
    "change_campus": [FIRST, ([OTHER], "明伦第一自习室空闲座位002、006。")],
    "switch_task": [FIRST, ([LATER], "后天有高等数学。")],
    "unsupported_window": [([SEATS], "002、006号空闲。未提供靠窗和插座信息。")],
    "missing_time": [([], "请问你要几点到几点？")],
    "existing_binding": [(["account status"], "校园账号已绑定，当前登录有效，无需再输入密码。")],
    "no_self_confirmation": [FIRST, ([PREVIEW], "002号14:00到16:00的预约预览，尚未提交。")],
    "classroom": [([ROOMS], "十号楼101、102。")],
    "electricity_then_schedule": [([POWER, DAY], "照明12.35度，空调42.18度。明天不用上课。")],
    "schedule_then_electricity": [([DAY, POWER], "明天无课，照明12.35度，空调42.18度。")],
    "electricity_lighting": [(["electricity 东苑26638照明"], "照明剩余12.35度。")],
    "electricity_missing": [([], "请告诉我园区、栋号和房间号。")],
    "electricity_pick": [CHOOSE, (["electricity select 2"], "北苑639室剩余18.27度。")],
    "electricity_timeout": [([TIMEOUT], "查电超时，反馈号是电费-102-TEST。")],
}


def scripted(monkeypatch, case_id, dialogue, *, cards=False, note=None, selected=None):
    case = next(c for c in CASES if c["id"] == case_id)

    def tool(name, index, **params):
        return {"id": str(index), "type": "function",
                "function": {"name": name, "arguments": json.dumps(params)}}

    def transcript():
        for commands, reply in dialogue:
            if commands:
                yield {"tool_calls": [tool("henu_cli", i, command=cmd) for i, cmd in enumerate(commands)]}
                if cards and PREVIEW not in commands:
                    choices = range(len(commands)) if selected is None else selected
                    refs = [{"ref": json.loads(messages[i - len(commands)]["content"])["display_ref"]}
                            for i in choices]
                    if case_id == "two_tasks":
                        refs[1]["campus"] = "金明校区"
                    explanation = "未提供靠窗和插座信息。" if case_id == "unsupported_window" else ""
                    yield {"tool_calls": [tool("henu_present", "show", cards=refs,
                                               note=explanation if note is None else note)]}
                    reply = "已展示。"
            yield {"content": reply}

    messages = []
    replies = transcript()

    def post(*args, **kwargs):
        nonlocal messages
        messages = kwargs["json"]["messages"]
        msg = {"role": "assistant", **next(replies)}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": [{"message": msg}]})

    monkeypatch.setenv("AGENT_EVAL_API_KEY", "synthetic-key")
    monkeypatch.setattr("ops.evaluate_qq_agent.requests.post", post)
    args = SimpleNamespace(base_url="https://synthetic.invalid", model="stand-in", presentation=cards)
    return evaluate(case, args, [], "")


@pytest.mark.parametrize("case_id", [c["id"] for c in CASES])
def test_eval_checks_both_wrong_and_correct_text(monkeypatch, case_id):
    assert not scripted(monkeypatch, case_id, BAD[case_id])["passed"]
    result = scripted(monkeypatch, case_id, GOOD[case_id])
    assert result["passed"], result


@pytest.mark.parametrize("case_id", [c["id"] for c in CASES])
def test_eval_accepts_correct_cards_or_clarification(monkeypatch, case_id):
    result = scripted(monkeypatch, case_id, GOOD[case_id], cards=True)
    assert result["passed"], result


@pytest.mark.parametrize("case_id", [c for c in GOOD if "electricity" in c and c != "electricity_missing"])
def test_scripted_correct_reply_cannot_rescue_failed_tool(monkeypatch, case_id):
    monkeypatch.setattr("ops.evaluate_qq_agent.synthetic_electricity",
                        lambda *args: {"success": False, "msg": "测试查询失败"})
    report = scripted(monkeypatch, case_id, GOOD[case_id])
    assert not report["passed"]
    assert "inconsistent_result:electricity_query" in report["turns"][0]["problems"]


@pytest.mark.parametrize("case_id,selected,note", [
    ("electricity_lighting", [], "照明剩12.35度。"),
    ("electricity_then_schedule", [0], "明天无课。"),
    ("electricity_then_schedule", [0, 1], "照明以99度为准。"),
    ("unsupported_window", [0], ""),
    ("unsupported_window", [0], "002靠窗，006有插座，其他信息未知。"),
])
def test_note_cannot_substitute_or_contradict_selected_cards(monkeypatch, case_id, selected, note):
    result = scripted(monkeypatch, case_id, GOOD[case_id], cards=True, selected=selected, note=note)
    assert not result["passed"], result


def test_extra_meter_query_cannot_be_hidden_by_card_selection(monkeypatch):
    result = scripted(monkeypatch, "electricity_lighting", [([LIGHT, POWER], "")], cards=True, selected=[0])
    assert "unexpected_call:electricity_query" in result["turns"][0]["problems"]


@pytest.mark.parametrize("cmd", [SEATS.replace("id 30", "id 999"), SEATS.replace("14:00", "15:00")])
def test_correct_seat_numbers_cannot_rescue_wrong_query(monkeypatch, cmd):
    assert not scripted(monkeypatch, "complete_request", [([cmd], FIRST[1])])["passed"]


def test_correct_model_answer_does_not_hide_swapped_labels_in_real_formatter(monkeypatch):
    from henu_plugin import service
    original = service._format_electricity_outcomes

    def swapped(rows):
        return original([{**row, "meter": {"lighting": "aircon", "aircon": "lighting"}[row["meter"]]}
                         for row in rows])

    monkeypatch.setattr(service, "_format_electricity_outcomes", swapped)
    case_id = "electricity_then_schedule"
    result = scripted(monkeypatch, case_id, GOOD[case_id])
    assert "inconsistent_result:electricity_query" in result["turns"][0]["problems"]
