"""Compare real menu/tool/reply interfaces with fixed school data."""
import asyncio
import copy
import pytest
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot_plugin.api.entities.builtin.provider.session import Session, LauncherTypes


@pytest.fixture
def harness(monkeypatch):
    from components.cli_tools.henu_cli_safe import HenuCliSafe
    from components.cli_tools.henu_present import HenuPresent
    from components.event_listener.qq_cards import QQCardsListener
    variables, payloads = {}, {}
    class Proxy:
        def __init__(self, query_id=1, **kwargs): self.query_id = query_id
        async def get_bot_uuid(self): return 'bot'
        async def get_query_vars(self):
            return variables.setdefault(self.query_id, {'henu_sender_id': 'alice', 'henu_launcher_id': 'alice', 'henu_launcher_type': 'person'})
        async def set_query_var(self, key, value): (await self.get_query_vars())[key] = value
    for module in ['langbot_plugin.api.proxies.query_based_api', 'components.cli_tools.base', 'components.cli_tools.henu_present']:
        monkeypatch.setattr(module + '.QueryBasedAPIProxy', Proxy)
    def execute(tool_name, params, *args):
        result = copy.deepcopy(next(v for k, v in payloads.items() if shlex.split(k) == shlex.split(params['command'])))
        result.setdefault('cli', {})['command'] = params['command']
        return result
    plugin = SimpleNamespace(plugin_runtime_handler=Mock(), get_plugin_storage=AsyncMock(return_value=b'{}'), set_plugin_storage=AsyncMock(),
        service=SimpleNamespace(run_tool=Mock(side_effect=execute), run_tool_async=AsyncMock(side_effect=execute),
            get_runtime_context=lambda *args: {'server_time': {'now_iso': '2026-10-20T18:10:00+08:00'}}))
    def context(query_id, text='', sender='alice'):
        proxy = Proxy(query_id=query_id)
        event = SimpleNamespace(launcher_type='person', launcher_id=sender, sender_id=sender,
            message_chain=MessageChain(root=[Plain(text=text)]), response_text='模型不应重新排版课程', reply=None)
        return SimpleNamespace(query_id=query_id, event=event, get_bot_uuid=proxy.get_bot_uuid, get_query_vars=proxy.get_query_vars,
            set_query_var=proxy.set_query_var, reply=AsyncMock(), prevent_default=Mock(), prevent_postorder=Mock())
    tool = HenuCliSafe(); tool.plugin = plugin
    presenter = HenuPresent(); presenter.plugin = plugin
    listener = QQCardsListener.__new__(QQCardsListener); listener.plugin = plugin
    return SimpleNamespace(payloads=payloads, variables=variables, plugin=plugin, context=context, tool=tool, presenter=presenter, listener=listener,
        session=Session(launcher_type=LauncherTypes.PERSON, launcher_id='alice', sender_id='alice'))


def week_payload():
    return {'success': True, 'week_filter_applied': True, 'teaching_week': {'week': 8, 'week_start_date': '2026-10-19'},
            'schedule': {'星期一': [{'course': '数据结构', 'period': '第9-10节', 'location': '金明综合楼2402'}]},
            'cli': {'resolved_tool': 'schedule_query'}}


def test_week_schedule_uses_the_same_card_from_menu_and_agent(harness):
    from henu_plugin.qq_navigation import handle_menu_query
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        menu = h.context(1, '本周课表')
        assert await handle_menu_query(h.plugin, menu)
        direct = menu.reply.call_args.args[0].root[0].text
        result = await h.tool.call({'command': 'schedule week'}, h.session, 2)
        assert '摘要中的省略不影响卡片' in result['llm_hint']
        receipt = await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 2)
        assert receipt['success'], receipt
        natural = h.context(2)
        await h.listener.present(natural)
        text = natural.event.reply[0]['text']
        assert text == direct
        assert '本周课表' in text and '星期一' in text and '第9–10节' in text and '金明综合楼2402' in text
        assert '校园查询' not in text and '模型不应重新排版课程' not in text
    asyncio.run(run())


def test_library_menu_and_agent_share_layout_and_scope(harness, monkeypatch):
    from henu_plugin import library_availability as lib
    from datetime import datetime
    monkeypatch.setattr(lib, 'campus_now', lambda: datetime.fromisoformat('2026-10-21T10:00:00+08:00'))
    async def run():
        h = harness
        payload = {'success': True, 'source': 'live', 'date': '2026-10-21', 'locations': [
            {'area_id': '30', 'location': '701 七层南自习室', 'campus': '金明校区', 'floor': '七层', 'available_count': 12},
            {'area_id': '31', 'location': '702 七层北自习室', 'campus': '金明校区', 'floor': '七层', 'available_count': None},
            {'area_id': '46', 'location': '401 第一自习室', 'campus': '明伦校区', 'floor': '四层', 'available_count': 5}],
            'cli': {'resolved_tool': 'library_query'}}
        monkeypatch.setattr(lib, 'query_library', AsyncMock(return_value=copy.deepcopy(payload)))
        menu = h.context(1)
        assert await lib.handle_library_availability(h.plugin, menu, '图书馆座位')
        direct = menu.reply.call_args.args[0].root[0].text
        h.payloads['library locations --date 2026-10-21'] = payload
        result = await h.tool.call({'command': 'library locations --date 2026-10-21'}, h.session, 2)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 2))['success']
        natural = h.context(2); await h.listener.present(natural)
        assert natural.event.reply[0]['text'] == direct
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref'], 'campus': '金明校区'}]}, h.session, 2))['success']
        natural = h.context(2); await h.listener.present(natural)
        text = natural.event.reply[0]['text']
        assert '701 七层南自习室' in text and '余座未知' in text and '剩余 12 座' in text
        assert '明伦' not in text and '401' not in text and '30' not in text
    asyncio.run(run())


@pytest.mark.parametrize('library_success', [True, False])
def test_agent_selects_final_results_and_keeps_explanation(harness, library_success):
    async def run():
        h = harness
        h.payloads['preferences get'] = {'success': True, 'preferences': {'library_location': '旧偏好区域'}, 'cli': {'resolved_tool': 'preferences'}}
        h.payloads['schedule week'] = week_payload()
        h.payloads['library locations'] = {'success': library_success, 'msg': '' if library_success else '图书馆暂时没查成功。',
            'locations': [{'location': '七层南自习室', 'campus': '金明校区', 'available_count': 12}] if library_success else [], 'cli': {'resolved_tool': 'library_query'}}
        await h.tool.call({'command': 'preferences get'}, h.session, 1)
        schedule = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        library = await h.tool.call({'command': 'library locations'}, h.session, 1)
        note = '你打算几点到几点去？' if library_success else '课表已查到，图书馆这次没查成。'
        assert (await h.presenter.call({'cards': [{'ref': schedule['display_ref']}, {'ref': library['display_ref']}], 'note': note}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        messages = [call.args[0].root[0].text for call in ctx.reply.call_args_list] + [ctx.event.reply[0]['text']]
        text = '\n'.join(messages)
        assert '本周课表' in text and '星期一' in text and '金明综合楼2402' in text
        assert ('剩余 12 座' if library_success else '图书馆暂时没查成功') in text
        assert note in text and '旧偏好区域' not in text
        assert len(messages) == 1 and '下一页' not in text
        assert '模型不应重新排版课程' not in text and schedule['display_ref'] not in text
    asyncio.run(run())


@pytest.mark.parametrize('invalid_kind', ['owner', 'query', 'unknown', 'expired'])
def test_presentation_rejects_foreign_or_expired_references(harness, monkeypatch, invalid_kind):
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        result = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        session, query_id, ref = h.session, 1, result['display_ref']
        if invalid_kind == 'owner': session = Session(launcher_type=LauncherTypes.PERSON, launcher_id='bob', sender_id='bob')
        if invalid_kind == 'query': query_id = 2
        if invalid_kind == 'unknown': ref = 'not-a-result'
        if invalid_kind == 'expired':
            import time
            future = time.monotonic() + 601
            monkeypatch.setattr('henu_plugin.presentation.time.monotonic', lambda: future)
        receipt = await h.presenter.call({'cards': [{'ref': ref}]}, session, query_id)
        assert not receipt['success']
        assert not h.variables.get(query_id, {}).get('_henu_presentation')
    asyncio.run(run())


def test_note_only_asks_for_missing_conditions_without_a_school_query(harness):
    async def run():
        h = harness
        assert (await h.presenter.call({'cards': [], 'note': '你打算几点到几点去？'}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        assert '你打算几点到几点去？' in ctx.event.reply[0]['text']
        assert '已完成' not in ctx.event.reply[0]['text'] and '查询完成' not in ctx.event.reply[0]['text']
        h.plugin.service.run_tool.assert_not_called()
        h.plugin.service.run_tool_async.assert_not_called()
    asyncio.run(run())


def test_prepared_presentation_expires_before_delivery(harness, monkeypatch):
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        result = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        import time
        future = time.monotonic() + 601
        monkeypatch.setattr('henu_plugin.presentation.time.monotonic', lambda: future)
        ctx = h.context(1); await h.listener.present(ctx)
        text = ctx.event.reply[0]['text'] if ctx.event.reply else ctx.event.response_text
        assert '金明综合楼2402' not in text
    asyncio.run(run())


def test_capacity_business_card_does_not_paginate_by_row_count(harness):
    async def run():
        h = harness
        h.payloads['schedule day --date 2026-10-21'] = {'success': True, 'date': '2026-10-21', 'week_filter_applied': True,
            'day_schedule': [{'course': f'课程{i}', 'period': '第1-2节', 'location': '十号楼101'} for i in range(12)],
            'cli': {'resolved_tool': 'schedule_query'}}
        result = await h.tool.call({'command': 'schedule day --date 2026-10-21'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        assert not ctx.reply.call_args_list
        text = ctx.event.reply[0]['text']
        assert '课程11' in text and '下一页' not in text and len(text.encode()) <= 3600
    asyncio.run(run())


@pytest.mark.parametrize('menu_text,payload,expected', [
    ('我的状态', {'success': True, 'account': {'student_id': '2026001234', 'has_password': True}, 'cli': {'resolved_tool': 'system_status'}}, ['我的状态', r'20\*\*\*\*34', '账号已保存']),
    ('今天课表', {'success': True, 'date': '2026-10-20', 'week_filter_applied': True, 'day_schedule': [{'course': '数据结构', 'period': '第9-10节', 'location': '金明综合楼2402'}], 'cli': {'resolved_tool': 'schedule_query'}}, ['我的课表', '第9–10节', '金明综合楼2402']),
    ('查金明校区综合楼第8周星期二第4大节的空教室', {'success': True, 'query': {'week': 8, 'dayOfWeek': 2, 'period': 4, 'campusName': '金明校区', 'buildingName': '综合楼1'}, 'rooms': [{'roomName': '金明综合楼1201', 'capacity': 242}], 'cli': {'resolved_tool': 'empty_classroom_query'}}, ['空教室', '第8周', '金明综合楼1201', '242座']),
])
def test_other_menu_entries_share_the_exact_business_layout(harness, menu_text, payload, expected):
    from henu_plugin.qq_navigation import handle_menu_query, menu_command
    async def run():
        h = harness; command = menu_command(menu_text); assert command
        h.payloads[command] = payload
        menu = h.context(1, menu_text); assert await handle_menu_query(h.plugin, menu)
        direct = menu.reply.call_args.args[0].root[0].text
        result = await h.tool.call({'command': command}, h.session, 2)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 2))['success']
        ctx = h.context(2); await h.listener.present(ctx)
        text = ctx.event.reply[0]['text']; assert text == direct
        assert all(word in text for word in expected)
        assert '2026001234' not in text
    asyncio.run(run())


def test_authoritative_confirmation_cannot_be_replaced_by_presentation(harness):
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        result = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        exact = '# 河大助手 · 座位预约\n待本人确认 · 尚未提交\n[HENU_ACTIONS_V1:test]'
        h.variables[1]['_henu_card'] = {'owner': ['bot', 'person', 'alice', 'alice'], 'page': exact, 'authoritative': True}
        assert not (await h.presenter.call({'cards': [{'ref': result['display_ref']}], 'note': '我来确认'}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        assert ctx.event.reply[0]['text'] == exact
    asyncio.run(run())


def test_new_read_invalidates_prepared_selection_and_agent_can_replace_it(harness):
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        h.payloads['library locations'] = {'success': True, 'date': '2026-10-21', 'locations': [
            {'location': '第一自习室', 'campus': '明伦校区', 'available_count': 5}], 'cli': {'resolved_tool': 'library_query'}}
        old = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': old['display_ref']}]}, h.session, 1))['success']
        new = await h.tool.call({'command': 'library locations'}, h.session, 1)
        assert h.variables[1]['_henu_presentation'] is None
        assert (await h.presenter.call({'cards': [{'ref': new['display_ref'], 'campus': '明伦校区'}]}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        assert '明伦校区' in ctx.event.reply[0]['text'] and '数据结构' not in ctx.event.reply[0]['text']
    asyncio.run(run())


def test_long_combination_keeps_all_first_screens_within_qq_limits(harness):
    async def run():
        h = harness
        h.payloads['schedule day --date 2026-10-21'] = {'success': True, 'date': '2026-10-21', 'week_filter_applied': True,
            'day_schedule': [{'course': f'课程{i}', 'period': '第1-2节', 'location': '十号楼101'} for i in range(70)], 'cli': {'resolved_tool': 'schedule_query'}}
        h.payloads['library locations'] = {'success': True, 'date': '2026-10-21', 'locations': [
            {'location': '七层南自习室', 'campus': '金明校区', 'available_count': 12}], 'cli': {'resolved_tool': 'library_query'}}
        schedule = await h.tool.call({'command': 'schedule day --date 2026-10-21'}, h.session, 1)
        library = await h.tool.call({'command': 'library locations'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': schedule['display_ref']}, {'ref': library['display_ref']}], 'note': '说' * 1170}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        messages = [call.args[0].root[0].text for call in ctx.reply.call_args_list] + [ctx.event.reply[0]['text']]
        assert len(messages) <= 5
        assert all(len(m.encode()) <= 3600 for m in messages)
        assert '剩余 12 座' in '\n'.join(messages) and '下一页' in '\n'.join(messages)
        paging = h.context(2, '下一页'); await h.listener.paging(paging)
        continuation = paging.reply.call_args.args[0].root[0].text
        assert '课程' in continuation and '余座' not in continuation
    asyncio.run(run())


def test_prepared_business_reply_uses_the_actual_sdk_reply_field(harness):
    from langbot_plugin.api.entities import events
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        result = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        ctx = h.context(1)
        ctx.event = events.NormalMessageResponded.model_construct(launcher_type='person', launcher_id='alice', sender_id='alice',
            response_text='已展示', finish_reason='stop', funcs_called=[], prefix='')
        await h.listener.present(ctx)
        field = 'reply_message_chain' if 'reply_message_chain' in type(ctx.event).model_fields else 'reply'
        wire = ctx.event.model_dump(mode='json', exclude_unset=True)[field]
        assert wire[0]['type'] == 'Plain' and wire[0]['text'].startswith('# 河大助手 · 本周课表')
        assert '数据结构' in wire[0]['text'] and '金明综合楼2402' in wire[0]['text']
    asyncio.run(run())


def test_invalid_replacement_does_not_reuse_an_earlier_display_plan(harness):
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        result = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        invalid = await h.presenter.call({'cards': [{'ref': 'unknown-ref'}]}, h.session, 1)
        assert not invalid['success']
        ctx = h.context(1); ctx.event.response_text = '这次结果没整理成功，请重新查询。'
        await h.listener.present(ctx)
        assert '金明综合楼2402' not in ctx.event.reply[0]['text']
        assert '这次结果没整理成功' in ctx.event.reply[0]['text']
    asyncio.run(run())


def test_unavailable_seat_attributes_do_not_mark_success_as_failure(harness):
    async def run():
        h = harness
        assert (await h.presenter.call({'cards': [], 'note': '数据没有标注靠窗位置，无法确认哪些座位靠窗。'}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        assert '无法确认哪些座位靠窗' in ctx.event.reply[0]['text']
        assert '未完成' not in ctx.event.reply[0]['text']
    asyncio.run(run())


def test_committed_receipt_clears_an_earlier_read_plan_once(harness):
    from henu_plugin.qq_cards import stage_card
    async def run():
        h = harness; h.payloads['schedule week'] = week_payload()
        result = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        await stage_card(h.plugin, h.session, 1, {'success': False, 'external_committed': True, 'storage_persisted': False, '_resolved_tool_name': 'library_reserve'})
        ctx = h.context(1); await h.listener.present(ctx)
        assert '不要重复提交' in ctx.event.reply[0]['text']
        again = h.context(1); await h.listener.present(again)
        assert again.event.reply is None
    asyncio.run(run())


def seat_payload():
    return {'success': True, 'area': {'id': '30', 'name': '701 七层南自习室'}, 'target_date': '2026-10-21', 'time_window': '08:00-23:00',
            'available_count': 1, 'total_count': 2, 'seats': [{'no': '002', 'status': '1'}], 'cli': {'resolved_tool': 'library_query'},
            '_qq_seat_map': [
                {'no': '001', 'point_x': 0.26, 'point_y': 81.25, 'width': 1.875, 'height': 3.365, 'status': '2', 'status_name': '已预约'},
                {'no': '002', 'point_x': 0.20, 'point_y': 77.50, 'width': 1.875, 'height': 3.65, 'status': '1', 'status_name': '空闲'}]}


def test_seat_queries_send_only_the_hd_map_and_keep_selection_available(harness, monkeypatch):
    from langbot_plugin.api.entities.builtin.platform.message import Image
    async def run():
        h = harness
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        h.payloads[command] = seat_payload()
        h.payloads['library locations'] = {'success': True, 'source': 'live', 'locations': [
            {'area_id': '30', 'location': '701 七层南自习室', 'campus': '金明校区'}], 'cli': {'resolved_tool': 'library_query'}}
        await h.tool.call({'command': 'library locations'}, h.session, 1)
        result = await h.tool.call({'command': command}, h.session, 1)
        assert '_qq_seat_map' not in result
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}],
                                       'note': '无法生成座位图，这是模型的额外说明。'}, h.session, 1))['success']
        ctx = h.context(1); await h.listener.present(ctx)
        images = [node for call in ctx.reply.call_args_list for node in call.args[0].root if isinstance(node, Image)]
        assert len(images) == 1
        import base64, io
        from PIL import Image as PILImage
        assert PILImage.open(io.BytesIO(base64.b64decode(images[0].base64))).size == (4096, 2560)
        assert ctx.event.reply == []
        assert len(ctx.reply.call_args_list) == 1
        from henu_plugin import library_seat_map as maps
        unavailable = h.context(3, '999')
        assert await maps.handle_library_text(h.plugin, unavailable, '999')
        assert '暂不可选' in unavailable.reply.call_args.args[0].root[0].text
        direct_result = {'success': True, 'seats': ['002'], 'reserved_count': 1, 'image': images[0].base64}
        monkeypatch.setattr(maps, 'query_seats', AsyncMock(return_value=direct_result))
        state = {'area': {'area_id': '30', 'location': '701 七层南自习室', 'campus': '金明校区'}, 'expires': 10**12}
        maps.states(h.plugin)[('bot', 'person', 'alice', 'alice')] = state
        menu = h.context(2)
        await maps.show_map(h.plugin, menu, state, ('2026-10-21', '08:00', '23:00'))
        assert len(menu.reply.call_args_list) == 1
        assert isinstance(menu.reply.call_args.args[0].root[0], Image)
    asyncio.run(run())


def test_ordinary_image_completion_cannot_overwrite_committed_receipt(harness, monkeypatch):
    from PIL import Image as PILImage
    from henu_plugin.qq_cards import stage_card
    import threading
    entered, release = threading.Event(), threading.Event()
    save = PILImage.Image.save
    def slow_save(image, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return save(image, *args, **kwargs)
    monkeypatch.setattr(PILImage.Image, 'save', slow_save)
    async def run():
        h = harness
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        h.payloads[command] = seat_payload()
        read = asyncio.create_task(h.tool.call({'command': command}, h.session, 1))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await stage_card(h.plugin, h.session, 1, {'success': False, 'external_committed': True, 'storage_persisted': False, '_resolved_tool_name': 'library_reserve'})
        finally:
            release.set()
        await read
        ctx = h.context(1); await h.listener.present(ctx)
        assert '不要重复提交' in ctx.event.reply[0]['text']
    asyncio.run(run())


def test_single_time_seat_image_replaces_old_paging_without_listing_seats(harness):
    async def run():
        h = harness
        h.payloads['schedule week'] = week_payload()
        schedule = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        await h.presenter.call({'cards': [{'ref': schedule['display_ref']}]}, h.session, 1)
        await h.listener.present(h.context(1))
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00'
        h.payloads[command] = {**seat_payload(), 'time_window': '08:00',
                               'seats': [{'no': str(i).zfill(3), 'status': '1'} for i in range(101)]}
        result = await h.tool.call({'command': command}, h.session, 2)
        await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 2)
        ctx = h.context(2)
        await h.listener.present(ctx)
        assert len(ctx.reply.call_args_list) == 1 and ctx.event.reply == []
        paging = h.context(3, '卡片第1页')
        assert await h.listener.paging(paging)
        text = paging.reply.call_args.args[0].root[0].text
        assert '卡片已过期' in text and '数据结构' not in text and '空闲座位' not in text
    asyncio.run(run())


def test_seat_image_keeps_other_requested_results_and_notes(harness):
    async def run():
        h = harness
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        h.payloads[command] = seat_payload()
        h.payloads['schedule week'] = week_payload()
        seat = await h.tool.call({'command': command}, h.session, 1)
        schedule = await h.tool.call({'command': 'schedule week'}, h.session, 1)
        await h.presenter.call({'cards': [{'ref': seat['display_ref']}, {'ref': schedule['display_ref']}],
                                'note': '这是你同时查询的课表。'}, h.session, 1)
        ctx = h.context(1)
        await h.listener.present(ctx)
        text = ctx.event.reply[0]['text']
        assert len(ctx.reply.call_args_list) == 1
        assert '数据结构' in text and '这是你同时查询的课表' in text
        assert '空闲座位' not in text and '选择座位' not in text
    asyncio.run(run())


def test_refresh_seat_image_clears_previous_schedule_paging(harness, monkeypatch):
    from henu_plugin import library_seat_map as maps
    async def run():
        h = harness
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        h.payloads[command] = seat_payload()
        seat = await h.tool.call({'command': command}, h.session, 1)
        await h.presenter.call({'cards': [{'ref': seat['display_ref']}]}, h.session, 1)
        first = h.context(1)
        await h.listener.present(first)
        image = first.reply.call_args.args[0].root[0].base64
        h.payloads['schedule week'] = week_payload()
        schedule = await h.tool.call({'command': 'schedule week'}, h.session, 2)
        await h.presenter.call({'cards': [{'ref': schedule['display_ref']}]}, h.session, 2)
        await h.listener.present(h.context(2))
        monkeypatch.setattr(maps, 'query_seats', AsyncMock(return_value={
            'success': True, 'seats': ['002'], 'image': image}))
        refresh = h.context(3, '刷新座位')
        assert await maps.handle_library_text(h.plugin, refresh, '刷新座位')
        assert len(refresh.reply.call_args_list) == 1
        paging = h.context(4, '卡片第1页')
        assert await h.listener.paging(paging)
        text = paging.reply.call_args.args[0].root[0].text
        assert '卡片已过期' in text and '数据结构' not in text
    asyncio.run(run())


def test_new_seat_choice_survives_an_older_image_delivery(harness):
    from langbot_plugin.api.entities.builtin.platform.message import Image
    from henu_plugin import library_seat_map as maps
    async def run():
        h = harness
        old_cmd = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        new_cmd = 'library seats --area-id 46 --date 2026-10-22 --time 14:00 --end-time 16:00'
        h.payloads[old_cmd] = seat_payload()
        h.payloads[new_cmd] = {'success': True, 'area': {'id': '46', 'name': '第一自习室'}, 'target_date': '2026-10-22', 'time_window': '14:00-16:00',
            'seats': [{'no': '011', 'status': '1'}], 'cli': {'resolved_tool': 'library_query'}}
        old = await h.tool.call({'command': old_cmd}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': old['display_ref']}]}, h.session, 1))['success']
        ctx = h.context(1)
        async def reply(chain):
            if isinstance(chain.root[0], Image):
                new = await h.tool.call({'command': new_cmd}, h.session, 2)
                assert (await h.presenter.call({'cards': [{'ref': new['display_ref']}]}, h.session, 2))['success']
                await h.listener.present(h.context(2))
        ctx.reply.side_effect = reply
        await h.listener.present(ctx)
        state = maps.states(h.plugin)[('bot', 'person', 'alice', 'alice')]
        assert state['area']['area_id'] == '46' and state['window'] == ('2026-10-22', '14:00', '16:00')
        assert '旧' in ctx.event.reply[0]['text'] or '已更新' in ctx.event.reply[0]['text']
    asyncio.run(run())


def test_failed_image_uses_the_shared_text_fallback_without_resending(harness):
    from langbot_plugin.api.entities.builtin.platform.message import Image
    async def run():
        h = harness
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        h.payloads[command] = seat_payload()
        result = await h.tool.call({'command': command}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        ctx = h.context(1)
        async def reply(chain):
            if isinstance(chain.root[0], Image): raise ConnectionError('unknown delivery')
        ctx.reply.side_effect = reply
        await h.listener.present(ctx)
        text = ctx.event.reply[0]['text']
        assert '座位图没能显示' in text and '空闲座位：002' in text and '高清图' not in text
        assert len(ctx.reply.call_args_list) == 1
    asyncio.run(run())


def test_combination_over_twenty_pages_is_explicitly_rejected(harness):
    async def run():
        h = harness
        for day in ['2026-10-21', '2026-10-22']:
            h.payloads['schedule day --date '+day] = {'success': True, 'date': day, 'week_filter_applied': True,
                'day_schedule': [{'course': '课程'+str(i)+'字'*90, 'period': '第1-2节', 'location': '十号楼101'} for i in range(160)], 'cli': {'resolved_tool': 'schedule_query'}}
        first = await h.tool.call({'command': 'schedule day --date 2026-10-21'}, h.session, 1)
        second = await h.tool.call({'command': 'schedule day --date 2026-10-22'}, h.session, 1)
        receipt = await h.presenter.call({'cards': [{'ref': first['display_ref']}, {'ref': second['display_ref']}]}, h.session, 1)
        assert not receipt['success'] and receipt['error_code'] == 'too_many_pages'
        assert '20' in receipt['llm_hint'] and not h.variables[1].get('_henu_presentation')
    asyncio.run(run())


def test_query_started_before_a_new_choice_cannot_adopt_its_generation(harness, monkeypatch):
    from PIL import Image as PILImage
    from henu_plugin import library_seat_map as maps
    import threading
    entered, release = threading.Event(), threading.Event()
    save = PILImage.Image.save
    def slow_save(image, *args, **kwargs):
        entered.set(); assert release.wait(5)
        return save(image, *args, **kwargs)
    monkeypatch.setattr(PILImage.Image, 'save', slow_save)
    async def run():
        h = harness
        old_cmd = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        new_cmd = 'library seats --area-id 46 --date 2026-10-22 --time 14:00 --end-time 16:00'
        h.payloads[old_cmd] = seat_payload()
        h.payloads[new_cmd] = {'success': True, 'area': {'id': '46', 'name': '第一自习室'}, 'target_date': '2026-10-22', 'time_window': '14:00-16:00',
            'seats': [{'no': '011', 'status': '1'}], 'cli': {'resolved_tool': 'library_query'}}
        old_task = asyncio.create_task(h.tool.call({'command': old_cmd}, h.session, 1))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            new = await h.tool.call({'command': new_cmd}, h.session, 2)
            assert (await h.presenter.call({'cards': [{'ref': new['display_ref']}]}, h.session, 2))['success']
            await h.listener.present(h.context(2))
        finally:
            release.set()
        old = await old_task
        receipt = await h.presenter.call({'cards': [{'ref': old['display_ref']}]}, h.session, 1)
        assert not receipt['success'] and receipt['error_code'] == 'request_superseded'
        state = maps.states(h.plugin)[('bot', 'person', 'alice', 'alice')]
        assert state['area']['area_id'] == '46' and state['window'] == ('2026-10-22', '14:00', '16:00')
    asyncio.run(run())


def test_runtime_restart_during_a_prepared_map_has_an_explicit_fallback(harness):
    async def run():
        h = harness
        command = 'library seats --area-id 30 --date 2026-10-21 --time 08:00 --end-time 23:00'
        h.payloads[command] = seat_payload()
        result = await h.tool.call({'command': command}, h.session, 1)
        assert (await h.presenter.call({'cards': [{'ref': result['display_ref']}]}, h.session, 1))['success']
        h.listener.plugin = SimpleNamespace(plugin_runtime_handler=h.plugin.plugin_runtime_handler)
        ctx = h.context(1); ctx.event.response_text = '已展示。'
        await h.listener.present(ctx)
        assert ctx.event.reply and '已过期' in ctx.event.reply[0]['text']
        assert '已展示' not in ctx.event.reply[0]['text']
    asyncio.run(run())


def electricity_harness(harness, monkeypatch, tmp_path, query, workers=1):
    from campus_core import electricity_client
    from campus_core.atomic_io import atomic_write_json
    from henu_plugin.electricity_queue import ElectricityQueue
    from henu_plugin.hardened_service import HardenedHenuPluginService

    path = tmp_path / "operator.json"
    atomic_write_json(path, {"user_id": "operator", "payProId": "project"})
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(path))
    monkeypatch.setattr(electricity_client, "query_saved", query)
    service = HardenedHenuPluginService(tmp_path)
    service.electricity_queue = ElectricityQueue(workers=workers)
    harness.plugin.service = service
    harness.plugin.send_message = AsyncMock()
    counter = 0

    async def call(user, command):
        nonlocal counter
        counter += 1
        harness.variables[counter] = {"henu_sender_id": user, "henu_launcher_id": user, "henu_launcher_type": "person"}
        session = Session(launcher_type=LauncherTypes.PERSON, launcher_id=user, sender_id=user)
        return await harness.tool.call({"command": command}, session, counter)
    return service, call


def reading(room):
    return [{"campus": "示例校区", "building": "东苑26栋", "room": room,
             "meter": "lighting", "quantity": 12, "unit": "度"}]


def test_queued_rooms_run_in_order_and_deliver_after_turn(harness, monkeypatch, tmp_path):
    from threading import Event
    from campus_core import electricity_client as ec
    from henu_plugin.storage_adapter import PluginStorageAdapter

    started, release = Event(), Event()
    rooms = []
    def query(path, address, **kwargs):
        rooms.append(address.number)
        if address.number == "101":
            started.set()
            assert release.wait(5)
        if address.number == "102":
            raise ec.ElectricityTimeout("超时")
        return reading(address.number)

    service, call = electricity_harness(harness, monkeypatch, tmp_path, query)
    monkeypatch.setattr(PluginStorageAdapter, "_shared_temp_dir", tmp_path)
    service._tool_dispatch["schedule_query"] = lambda params: week_payload()

    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 101照明"))
        assert await asyncio.to_thread(started.wait, 2)
        try:
            second = await call("乙", "electricity 东苑26 102照明")
            third = await call("丙", "electricity 东苑26 103照明")
            duplicate = await call("丙", "electricity 东苑26栋103室照明")
            assert [r["ahead"] for r in (second, third, duplicate)] == [1, 2, 2]
            assert "前面还有 2 笔" in third["reply_text"]
            harness.plugin.get_plugin_storage.assert_not_awaited()
            schedule = await asyncio.wait_for(call("丙", "schedule week"), 1)
            assert schedule["success"] and schedule["cli"]["resolved_tool"] == "schedule_query"
            assert rooms == ["101"]
        finally:
            release.set()
        assert "101室" in (await first)["reply_text"]
        await asyncio.gather(*service.electricity_queue.tasks)
        sent = harness.plugin.send_message.call_args_list
        assert rooms == ["101", "102", "103"]
        assert len(sent) == 2
        by_route = {(bot, kind, user): body.root[0].text for (bot, kind, user, body), _ in sent}
        assert "电费-102-" in by_route["bot", "person", "乙"]
        assert "103室" in by_route["bot", "person", "丙"]
        assert "刚查过" in (await call("丙", "electricity 东苑26 103照明"))["reply_text"]
        assert (await call("丙", "electricity 东苑26 104照明"))["success"]

    asyncio.run(run())


def test_twenty_people_share_one_read(harness, monkeypatch, tmp_path):
    from threading import Event
    started, release = Event(), Event()
    def query(path, address, **kwargs):
        started.set()
        assert release.wait(5)
        return reading(address.number)
    school = Mock(side_effect=query)
    service, call = electricity_harness(harness, monkeypatch, tmp_path, school)
    async def run():
        command = "electricity 东苑26 101照明"
        first = asyncio.create_task(call("甲", command))
        assert await asyncio.to_thread(started.wait, 2)
        try:
            receipts = await asyncio.gather(*(call(str(i), command) for i in range(1, 20)))
            assert all(r["queued"] for r in receipts)
        finally:
            release.set()
        assert "12 度" in (await first)["reply_text"]
        await asyncio.gather(*service.electricity_queue.tasks)
        assert school.call_count == 1
        sent = harness.plugin.send_message.call_args_list
        assert sorted(c.args[2] for c in sent) == sorted(str(i) for i in range(1, 20))
        assert all("12 度" in c.args[3].root[0].text for c in sent)
    asyncio.run(run())


def test_rejected_send_does_not_delay_another_private_reply(harness, monkeypatch, tmp_path):
    from threading import Event

    started, release = Event(), Event()
    sends = []
    other_received = asyncio.Event()

    def school(path, address, **kwargs):
        if address.number == "101":
            started.set()
            assert release.wait(4)
        return reading(address.number)

    async def send(bot, kind, user, text):
        sends.append(user)
        if user == "丙":
            other_received.set()
        if user == "乙" and sends.count("乙") == 1:
            await asyncio.wait_for(other_received.wait(), 1)
            raise ConnectionRefusedError("QQ did not accept connection")

    service, call = electricity_harness(harness, monkeypatch, tmp_path, school)
    harness.plugin.send_message.side_effect = send

    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 101照明"))
        assert await asyncio.to_thread(started.wait, 1)
        try:
            assert (await call("乙", "electricity 东苑26 102照明"))["queued"]
            assert (await call("丙", "electricity 东苑26 103照明"))["queued"]
        finally:
            release.set()
        assert "101室" in (await first)["reply_text"]
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    assert sorted(sends) == ["丙", "乙", "乙"]


def test_timeout_keeps_slot_and_waiting_has_own_budget(harness, monkeypatch, tmp_path):
    from threading import Event
    from henu_plugin import service as service_module
    import os
    import time
    timeout = 20.0 if os.getenv("HENU_TEST_ELECTRICITY_REAL_WAIT") == "1" else 0.1
    release = Event()
    def query(path, address, deadline, **kwargs):
        if address.number == "101":
            assert release.wait(2 * timeout + 5)
        else:
            assert deadline - time.monotonic() > timeout / 3
        return reading(address.number)
    monkeypatch.setattr(service_module, "_ELECTRICITY_QUERY_SECONDS", timeout)
    service, call = electricity_harness(harness, monkeypatch, tmp_path, query)
    async def run():
        expired = await call("甲", "electricity 东苑26 101")
        assert expired["error_code"] == "electricity_timeout"
        next_room = await call("乙", "electricity 东苑26 102")
        assert next_room["queued"]
        await asyncio.sleep(timeout + 0.05)
        harness.plugin.send_message.assert_not_awaited()
        release.set()
        await asyncio.gather(*service.electricity_queue.tasks)
        assert "102室" in harness.plugin.send_message.await_args.args[3].root[0].text
    asyncio.run(run())


@pytest.mark.parametrize(("text", "kind", "sender"), [
    ("电费 示例苑12 101照明", "person", "alice"),
    ("帮我查示例苑12栋101室电量", "person", "alice"),
    ("帮我查示例苑12栋101室电量", "group", "alice"),
    ("电费 示例苑12 101照明", "person", ""),
    ("帮我查示例苑12栋101室电量，再看看课表", "person", "alice"),
])
def test_electricity_normal_message_reaches_model(harness, monkeypatch, tmp_path,
                                                               text, kind, sender):
    from langbot_plugin.api.entities import events

    from campus_core import electricity_client
    from components.event_listener.identity_capture_safe import SafeIdentityCaptureListener
    from henu_plugin import service as service_module
    from henu_plugin.hardened_service import HardenedHenuPluginService

    query = Mock(return_value=[{"campus": "示例", "building": "示例苑12栋", "room": "101",
                               "floor": "1层", "meter": "lighting", "quantity": 12, "unit": "度"}])
    monkeypatch.setattr(electricity_client, "query_saved", query)
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(tmp_path / "electricity.json"))

    async def run():
        harness.plugin.service = HardenedHenuPluginService(tmp_path)
        listener = SafeIdentityCaptureListener()
        listener.plugin = harness.plugin
        await listener.initialize()
        ctx = harness.context(1, text, sender)
        ctx.event.text_message = text
        ctx.event.launcher_type = kind
        ctx.event.launcher_id = "alice" if kind == "person" else "group"
        event_type = events.PersonNormalMessageReceived if kind == "person" else events.GroupNormalMessageReceived
        for handle in listener.registered_handlers[event_type]:
            await handle(ctx)
            if ctx.prevent_postorder.called:
                break
        harness.plugin.get_plugin_storage.assert_not_awaited()
        harness.plugin.set_plugin_storage.assert_not_awaited()
        ctx.prevent_default.assert_not_called()
        ctx.reply.assert_not_called()
        query.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(("status", "reason", "failure_step"), [
    (429, "限制请求频率", "pay"),
    (500, "服务内部故障", "pay"),
    (502, "网关收到无效的后端响应", "redirect"),
    (503, "服务暂不可用", "pay"),
    (504, "网关等待后端响应超时", "verify"),
    (599, "上游服务出错", "pay"),
    (None, "未收到 HTTP 状态码", "pay"),
    (None, "未收到 HTTP 状态码", "verify"),
    (200, "未返回可用会话", "pay"),
])
def test_electricity_exchange_failure_reaches_qq_and_cli_without_token_rotation(
        harness, monkeypatch, tmp_path, capsys, status, reason, failure_step):
    import io
    import sys

    import httpx

    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    from components.event_listener.identity_capture_safe import SafeIdentityCaptureListener
    from henu_plugin import service as service_module
    from henu_plugin.hardened_service import HardenedHenuPluginService

    path = tmp_path / "electricity.json"
    saved = {
        "cookie": "SESSION=synthetic-old", "referer": ec.ORIGIN + "/CloudPayment/bill/selectPayProject.do",
        "schoolcode": "school", "payProId": "project", "businesstype": "electricity",
        "session_id": "synthetic-session", "login_token": "synthetic-token", "user_id": "synthetic-user",
        "login_name": "synthetic-name", "device_id": "synthetic-device",
    }
    atomic_write_json(path, saved)
    before = path.read_bytes()
    stages = []
    def handle(request):
        if request.url.path == "/CloudPayment/user/checkRoomCount.do":
            if "SESSION=fresh" not in request.headers["Cookie"]:
                return httpx.Response(200, json={"returncode": "-600", "returnmsg": "idserial为空"})
            stage = "verify"
        else:
            stage = "redirect" if request.url.path == "/confirmed" else "pay"
        stages.append(stage)
        if stage == failure_step:
            if status is None:
                raise httpx.ReadTimeout("synthetic-private", request=request)
            return httpx.Response(status, text="synthetic-private")
        if stage == "pay":
            return httpx.Response(302, headers={"Location": "/confirmed", "Set-Cookie": "SESSION=fresh; Path=/"})
        assert stage == "redirect"
        return httpx.Response(200)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    refresh = Mock(side_effect=RuntimeError("synthetic-private"))
    monkeypatch.setattr(ec, "login_and_refresh", refresh)
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(path))
    harness.plugin.service = HardenedHenuPluginService(tmp_path)

    async def run():
        result = await harness.tool.call({"command": "electricity 示例苑12 101照明"}, harness.session, 1)
        return result["reply_text"]

    qq_text = asyncio.run(run())
    monkeypatch.setattr(sys, "stdin", io.StringIO("示例苑12 101照明"))
    assert ec.main(["--context", str(path)]) == 1
    cli_text = capsys.readouterr().err
    assert path.read_bytes() == before
    refresh.assert_not_called()
    assert stages == {"pay": ["pay"], "redirect": ["pay", "redirect"],
                      "verify": ["pay", "redirect", "verify"]}[failure_step] * 2
    for text in (qq_text, cli_text):
        assert "刷新电费登录态" in text and reason in text and "稍后再试" in text
        if status is not None:
            assert f"HTTP {status}" in text
        assert "synthetic-" not in text


def test_restart_sends_saved_result_and_resumes_waiting_room(harness, monkeypatch, tmp_path):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies

    school = Mock(side_effect=lambda path, address, **kwargs: reading(address.number))
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    scope, journal = saved_scope(path), PendingReplies(path)
    journal.add(scope, parse_meter_text("东苑26 101照明"), ("bot-a", "甲"))
    ticket = journal.add(scope, parse_meter_text("东苑26 102照明"), ("bot-b", "乙"))
    journal.remember(ticket, {"success": True, "reply_text": "102室，剩余 6 度"})
    failed = False
    sent = {}
    async def deliver(bot, kind, user, chain):
        nonlocal failed
        if user == "甲" and not failed:
            failed = True
            raise ConnectionRefusedError("QQ did not accept connection")
        sent[bot, kind, user] = chain.root[0].text
    harness.plugin.send_message.side_effect = deliver

    async def run():
        await service.recover_electricity(harness.plugin)
        await asyncio.gather(*service.electricity_queue.tasks)
    asyncio.run(run())
    assert failed and school.call_count == 1 and journal.pending() == []
    assert "101室" in sent["bot-a", "person", "甲"]
    assert "6 度" in sent["bot-b", "person", "乙"]
    assert journal.path.stat().st_mode & 0o777 == 0o600


def test_private_choices_only_reuse_that_users_selected_room(harness, monkeypatch, tmp_path):
    from campus_core.electricity_client import ElectricityLookupError
    from campus_core.electricity_meter import LookupCandidate, parse_meter_text
    returned = []
    def query(path, address, **kwargs):
        returned.append(address)
        if address.place == "错苑":
            raise ElectricityLookupError("你想查哪间？", (
                LookupCandidate("示例", "东苑26", "101", "东苑26 101照明 --floor 1"),
                LookupCandidate("示例", "东苑26", "102", "东苑26 102照明 --floor 2")))
        return reading(address.number)
    _, call = electricity_harness(harness, monkeypatch, tmp_path, query)
    async def run():
        bad = await call("甲", "electricity 错苑26 100照明")
        assert "2. 电费 东苑26 102照明 --floor 2" in bad["reply_text"]
        await harness.listener.present(harness.context(1, sender="甲"))
        assert "当前私聊没有这个候选" in (await call("乙", "electricity select 2"))["reply_text"]
        assert "102室" in (await call("甲", "electricity select 2"))["reply_text"]
    asyncio.run(run())
    assert returned == [parse_meter_text("错苑26 100照明"), parse_meter_text("东苑26 102照明 --floor 2")]


@pytest.mark.parametrize("schedule_first", [False, True])
def test_model_double_calls_both_tools_and_shows_both_cards(harness, monkeypatch, tmp_path, schedule_first):
    """The assistant plays the LLM. The real QQ tools and HTTP client consume fixtures."""
    import httpx
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json
    from henu_plugin.hardened_service import HardenedHenuPluginService
    from henu_plugin.storage_adapter import PluginStorageAdapter

    fixture = tmp_path / "operator.json"
    atomic_write_json(fixture, {
        "cookie": "SESSION=fixture", "referer": ec.ORIGIN + "/CloudPayment/bill/selectPayProject.do",
        "schoolcode": "sample", "payProId": "sample", "businesstype": "electricity",
        "directory": [{"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
                       "rooms": [{"id": "air", "name": "638房间"}, {"id": "lamp", "name": "26638房间"}]}]})
    school_requests = []
    def school(request):
        assert request.url.path.endswith("/getRoomState.do")
        meter = request.url.params["roomverify"]
        school_requests.append(meter)
        return httpx.Response(200, json={"returncode": "100", "quantityunit": "度",
                                         "quantity": {"air": "42.18", "lamp": "12.35"}[meter]})
    client = httpx.Client
    monkeypatch.setattr(ec, "_http_client", lambda deadline: client(transport=httpx.MockTransport(school)))
    monkeypatch.setattr(PluginStorageAdapter, "_shared_temp_dir", tmp_path)
    monkeypatch.setenv("HENU_ELECTRICITY_CONTEXT", str(fixture))
    service = HardenedHenuPluginService(tmp_path)
    harness.plugin.service = service
    service._tool_dispatch["schedule_query"] = lambda p: {
        "success": True, "date": p["target_date"], "week_filter_applied": True,
        "day_schedule": [{"course": "数据结构", "period": "第1–2节"}], "reply_text": "明天有数据结构。"}

    async def run():
        commands = ["electricity 东苑26 638", "schedule day --date 2026-12-03"]
        if schedule_first:
            commands.reverse()
        cards = []
        for command in commands:
            result = await harness.tool.call({"command": command}, harness.session, 1)
            assert result["success"], result
            cards.append({"ref": result["display_ref"]})
        assert (await harness.presenter.call({"cards": cards}, harness.session, 1))["success"]
        ctx = harness.context(1)
        await harness.listener.present(ctx)
        reply = ctx.event.reply[0]["text"]
        assert all(item in reply for item in ["42.18", "12.35", "数据结构"])
        group = Session(launcher_type=LauncherTypes.GROUP, launcher_id="群", sender_id="甲")
        denied = await harness.tool.call({"command": commands[1 if schedule_first else 0]}, group, 2)
        assert denied["error_code"] == "private_reply_required"
    asyncio.run(run())
    assert sorted(school_requests) == ["air", "lamp"]

def test_repeat_of_inline_request_creates_one_recoverable_ticket(harness, monkeypatch, tmp_path):
    from threading import Event
    from henu_plugin.electricity_replies import PendingReplies
    started, release = Event(), Event()
    def school(path, address, **kwargs):
        started.set()
        assert release.wait(4)
        return reading(address.number)
    service, call = electricity_harness(harness, monkeypatch, tmp_path, school)
    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 101照明"))
        assert await asyncio.to_thread(started.wait, 1)
        try:
            duplicate = await call("甲", "electricity 东苑26 101照明")
            assert duplicate["queued"] and (await first)["queued"]
            journal = PendingReplies(tmp_path / "operator.json")
            assert len(journal.pending()) == 1
        finally:
            release.set()
        await asyncio.gather(*service.electricity_queue.tasks)
        harness.plugin.send_message.assert_awaited_once()
        assert journal.pending() == []
    asyncio.run(run())


def test_recovery_waits_for_journal_and_candidates_wait_for_qq(harness, monkeypatch, tmp_path):
    from campus_core import electricity_client as ec
    from henu_plugin.electricity_replies import PendingReplies

    service, _ = electricity_harness(harness, monkeypatch, tmp_path, Mock())
    path = tmp_path / "operator.json"
    scope, journal = ec.saved_scope(path), PendingReplies(path)
    target = ("bot", "甲")
    ticket = journal.add(scope, ec.parse_meter_text("东苑26 101"), target)
    new = [{"command_text": "东苑26 102"}]
    previous = [{"command_text": "东苑26 101"}]
    result = {"candidates": new, "reply_text": "请选择宿舍"}
    journal.remember(ticket, result)
    journal.path.chmod(0o644)

    async def run():
        first_send = asyncio.Event()
        async def send(*args):
            if not first_send.is_set():
                first_send.set()
                raise ConnectionRefusedError("QQ did not accept connection")
        harness.plugin.send_message.side_effect = send
        key = (target, path, scope)
        service.electricity_choices.set(key, previous)
        with journal.connect() as db:
            db.execute("BEGIN EXCLUSIVE")
            await service.recover_electricity(harness.plugin)
            assert service.electricity_queue.tasks
        await asyncio.wait_for(first_send.wait(), 3)
        assert service.electricity_choices.get(key) == previous
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)
        assert service.electricity_choices.get(key) == new
    asyncio.run(run())
    assert not journal.pending() and journal.path.stat().st_mode & 0o777 == 0o600


def test_select_uses_only_the_card_actually_shown(harness, monkeypatch, tmp_path):
    from campus_core.electricity_client import ElectricityLookupError
    from campus_core.electricity_meter import LookupCandidate
    seen = []
    def query(path, address, **kwargs):
        seen.append(address.number)
        if address.place == "错苑":
            candidate = LookupCandidate("金明", "东苑26", address.number, f"东苑26 {address.number}照明")
            raise ElectricityLookupError("请选择宿舍", (candidate,))
        return reading(address.number)
    electricity_harness(harness, monkeypatch, tmp_path, query)
    async def run():
        async def call(command, turn=1):
            return await harness.tool.call({"command": "electricity " + command}, harness.session, turn)
        first = await call("错苑26 101")
        second = await call("错苑26 102")
        selected = await harness.presenter.call({"cards": [{"ref": first["display_ref"]}]}, harness.session, 1)
        assert selected["success"] and first["display_ref"] != second["display_ref"]
        ctx = harness.context(1)
        await harness.listener.present(ctx)
        text = ctx.event.reply[0]["text"]
        assert "101" in text and "102" not in text
        assert "101室" in (await call("select 1", 2))["reply_text"]
    asyncio.run(run())
    assert seen == ["101", "102", "101"]


def test_equivalent_live_addresses_send_one_result_and_clear_both_tickets(harness, monkeypatch, tmp_path):
    from threading import Event
    from henu_plugin.electricity_replies import PendingReplies
    started, release = Event(), Event()
    meter = Mock(return_value=12)
    def query(path, address, read_meter, **kwargs):
        if address.number == "101":
            started.set()
            assert release.wait(4)
            return reading("101")
        assert read_meter("official-lamp", meter) == 12
        return reading("638")
    service, call = electricity_harness(harness, monkeypatch, tmp_path, query)
    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 101"))
        assert await asyncio.to_thread(started.wait, 2)
        try:
            assert (await call("乙", "electricity 东苑26 638照明"))["queued"]
            assert (await call("乙", "electricity 东苑26638照明"))["queued"]
        finally:
            release.set()
        await first
        await asyncio.gather(*service.electricity_queue.tasks)
        assert PendingReplies(tmp_path / "operator.json").pending() == []
    asyncio.run(run())
    assert meter.call_count == 1
    harness.plugin.send_message.assert_awaited_once()


def test_restart_retires_duplicate_pending_tickets(harness, monkeypatch, tmp_path):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies
    query = Mock(side_effect=lambda *a, **kw: reading("101"))
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, query)
    path = tmp_path / "operator.json"
    book = PendingReplies(path)
    for _ in range(2):
        book.add(saved_scope(path), parse_meter_text("东苑26 101"), ("bot", "甲"))
    async def run():
        for _ in range(2):
            await service.recover_electricity(harness.plugin)
            await asyncio.gather(*service.electricity_queue.tasks)
    asyncio.run(run())
    harness.plugin.send_message.assert_awaited_once()
    assert query.call_count == 1 and book.pending() == []


def test_restart_sends_one_matching_saved_legacy_reading(harness, monkeypatch, tmp_path):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies
    school = Mock()
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    book = PendingReplies(path)
    result = {"success": True, "reply_text": "东苑26栋 638室 照明：剩余 12 度"}
    for text in ("东苑26 638照明", "东苑26638照明"):
        book.remember(book.add(saved_scope(path), parse_meter_text(text), ("bot", "甲")), result)
    async def run():
        await service.recover_electricity(harness.plugin)
        await asyncio.gather(*service.electricity_queue.tasks)
    asyncio.run(run())
    assert not book.pending()
    school.assert_not_called()
    harness.plugin.send_message.assert_awaited_once()


def test_locked_queue_registration_keeps_other_chat_turns_responsive(harness, monkeypatch, tmp_path):
    from threading import Event
    from henu_plugin.electricity_replies import PendingReplies

    started, release = Event(), Event()

    def school(path, address, **kwargs):
        started.set()
        assert release.wait(5)
        return reading(address.number)

    service, call = electricity_harness(harness, monkeypatch, tmp_path, school)
    journal = PendingReplies(tmp_path / "operator.json")

    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 101"))
        assert await asyncio.to_thread(started.wait, 1)
        try:
            with journal.connect() as db:
                db.execute("BEGIN EXCLUSIVE")
                requests = [asyncio.create_task(call(f"同学{i}", "electricity 东苑26 101")) for i in range(10)]
                await asyncio.sleep(0.02)
                assert any(not request.done() for request in requests)
                responses = await asyncio.gather(*requests)
                assert all(reply.get("error_code") == "electricity_busy" and not reply.get("queued") for reply in responses)
            accepted = await call("乙", "electricity 东苑26 101")
            assert accepted["queued"]
        finally:
            release.set()
        await first
        await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    assert journal.pending() == []
    harness.plugin.send_message.assert_awaited_once()


def test_bad_saved_replies_are_quarantined_and_good_reply_still_sends(harness, monkeypatch, tmp_path, caplog):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies

    school = Mock()
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    journal, scope = PendingReplies(path), saved_scope(path)
    address = parse_meter_text("东苑26 101")
    invalid_json = journal.add(scope, address, ("bot", "甲"))
    invalid_route = journal.add(scope, address, ("bot", "乙"))
    good = journal.add(scope, address, ("bot", "丙"))
    journal.remember(good, {"success": True, "reply_text": "照明：剩余 12 度"})
    with journal.connect() as db:
        db.execute("UPDATE replies SET result=? WHERE id=?", ("broken-json", invalid_json))
        db.execute("UPDATE replies SET sender=? WHERE id=?", (b"\xff", invalid_route))

    async def run():
        for _ in range(2):
            await service.recover_electricity(harness.plugin)
            await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    with journal.connect() as db:
        quarantine = db.execute("SELECT id, feedback FROM quarantined_replies ORDER BY id").fetchall()
        assert db.execute("SELECT id FROM replies ORDER BY id").fetchall() == [(invalid_json,), (invalid_route,)]
    assert [ticket for ticket, _ in quarantine] == [invalid_json, invalid_route]
    assert all(caplog.text.count(feedback) == 1 for _, feedback in quarantine)
    assert "broken-json" not in caplog.text
    assert harness.plugin.send_message.await_args.args[2] == "丙"
    harness.plugin.send_message.assert_awaited_once()
    school.assert_not_called()


def test_permanent_journal_failure_does_not_schedule_recovery_loop(harness, monkeypatch, tmp_path):
    from henu_plugin.electricity_replies import PendingReplies

    service, _ = electricity_harness(harness, monkeypatch, tmp_path, Mock())
    journal = PendingReplies(tmp_path / "operator.json")
    journal.path.write_text("not a SQLite database", encoding="utf-8")

    async def run():
        await service.recover_electricity(harness.plugin)
        assert not service.electricity_queue.tasks

    asyncio.run(run())
    harness.plugin.send_message.assert_not_awaited()


@pytest.mark.parametrize("same_person", [False, True])
def test_two_inline_aliases_only_show_one_shared_read_per_person(harness, monkeypatch, tmp_path, same_person):
    from threading import Barrier

    admitted, meter = Barrier(2), Mock(return_value=12)

    def school(path, address, read_meter, **kwargs):
        admitted.wait(2)
        assert read_meter("official-lamp", meter) == 12
        return reading("638")

    _, call = electricity_harness(harness, monkeypatch, tmp_path, school, workers=2)

    async def run():
        users = ["甲", "甲" if same_person else "乙"]
        results = await asyncio.gather(
            call(users[0], "electricity 东苑26 638照明"),
            call(users[1], "electricity 东苑26638照明"),
        )
        delivered = []
        for index, (user, result) in enumerate(zip(users, results), 1):
            ctx = harness.context(index, sender=user)
            ctx.event.response_text = result["reply_text"]
            await harness.listener.present(ctx)
            if "剩余 12 度" in ctx.event.reply[0]["text"]:
                delivered.append(user)
        assert delivered == (["甲"] if same_person else users)

    asyncio.run(run())
    meter.assert_called_once()


@pytest.fixture
def meter_http_harness(harness, monkeypatch, tmp_path):
    import httpx
    from campus_core import electricity_client as ec
    from campus_core.atomic_io import atomic_write_json

    def install(respond, workers=2):
        service, call = electricity_harness(harness, monkeypatch, tmp_path, ec.query_saved, workers=workers)
        atomic_write_json(tmp_path / "operator.json", {
            "cookie": "SESSION=fixture", "referer": ec.ORIGIN + "/CloudPayment/bill/selectPayProject.do",
            "schoolcode": "school", "payProId": "project", "businesstype": "electricity",
            "directory": [{"campus": "金明校区", "building": "东苑26号公寓", "floor": "6层",
                           "rooms": [{"id": "air", "name": "638房间"},
                                     {"id": "lamp", "name": "26638房间"}]}]})
        monkeypatch.setattr(ec, "_http_client", lambda _: httpx.Client(transport=httpx.MockTransport(respond)))
        return service, call

    return install


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("same_person", [True, False])
@pytest.mark.parametrize("double_first", [False, True])
@pytest.mark.parametrize("air_fails", [False, True])
def test_single_and_double_queries_get_full_replies_for_their_questions(
    harness, meter_http_harness, monkeypatch, workers, same_person, double_first, air_fails,
):
    from threading import Event
    import httpx
    from campus_core import electricity_client as ec

    lamp_started, second_started, release_lamp, release_second = Event(), Event(), Event(), Event()
    reads = []

    def school(request):
        meter = request.url.params["roomverify"]
        reads.append(meter)
        if meter == "lamp":
            lamp_started.set()
            assert release_lamp.wait(4)
        elif air_fails:
            return httpx.Response(503)
        return httpx.Response(200, json={
            "returncode": "100", "quantity": {"air": "74", "lamp": "36"}[meter], "quantityunit": "度"})

    service, call = meter_http_harness(school, workers=workers)
    lamp_user, both_user = "甲", "甲" if same_person else "乙"
    single = (lamp_user, "electricity 东苑26 638照明")
    double = (both_user, "electricity 东苑26638")
    first, second = (double, single) if double_first else (single, double)
    query_saved = ec.query_saved

    def query(path, address, **kwargs):
        last = (address.meter == "lighting") == double_first
        if last:
            second_started.set()
        result = query_saved(path, address, **kwargs)
        if last:
            assert release_second.wait(4)
        return result

    monkeypatch.setattr(ec, "query_saved", query)

    async def run():
        initial = asyncio.create_task(call(*first))
        try:
            assert await asyncio.to_thread(lamp_started.wait, 1)
            followup = asyncio.create_task(call(*second))
            if workers == 1:
                assert (await asyncio.wait_for(asyncio.shield(followup), 1))["queued"]
            else:
                assert await asyncio.to_thread(second_started.wait, 1)
            release_lamp.set()
            initial_result = await asyncio.wait_for(initial, 2)
        finally:
            release_lamp.set()
            release_second.set()
        followup_result = await followup
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)
        immediate = [(first[0], initial_result["reply_text"]), (second[0], followup_result["reply_text"])]
        sent = [(call.args[2], call.args[3].root[0].text) for call in harness.plugin.send_message.await_args_list]
        assert len(sent) == (workers == 1)
        if workers == 1:
            assert followup_result["queued"]
        answers = [immediate[0], sent[0] if sent else immediate[1]]
        single_answer, double_answer = reversed(answers) if double_first else answers
        assert single_answer[0] == lamp_user and "照明：剩余 36 度" in single_answer[1]
        assert "空调：" not in single_answer[1]
        assert double_answer[0] == both_user and "照明：剩余 36 度" in double_answer[1]
        air_answer = next(line for line in double_answer[1].splitlines() if line.startswith("空调："))
        assert ("HTTP 503" if air_fails else "剩余 74 度") in air_answer

    asyncio.run(run())
    assert sorted(reads) == ["air", "lamp"]


def test_double_alias_in_the_same_round_and_a_later_equal_reading(meter_http_harness, monkeypatch):
    from threading import Event
    import httpx
    from campus_core import electricity_client as ec

    lamp_started, repeated_air, release = Event(), Event(), Event()
    reads = []

    def school(request):
        meter = request.url.params["roomverify"]
        reads.append(meter)
        if meter == "lamp":
            lamp_started.set()
            assert release.wait(4)
        elif reads.count("air") == 2:
            repeated_air.set()
        return httpx.Response(200, json={
            "returncode": "100", "quantity": {"air": "74", "lamp": "36"}[meter], "quantityunit": "度"})

    service, call = meter_http_harness(school)
    # Without a local directory, the two spellings start separate jobs before
    # the school directory resolves them to the same room and meter set.
    monkeypatch.setattr(ec, "meter_job_key", lambda context, address: address)

    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 638"))
        try:
            assert await asyncio.to_thread(lamp_started.wait, 1)
            second = asyncio.create_task(call("甲", "electricity 东苑26638空调和照明"))
            assert await asyncio.to_thread(repeated_air.wait, 1)
        finally:
            release.set()
        results = await asyncio.gather(first, second)
        texts = [result["reply_text"] for result in results if result["success"]]
        assert len(texts) == 1 and "照明：剩余 36 度" in texts[0] and "空调：剩余 74 度" in texts[0]
        assert sorted(reads) == ["air", "air", "lamp"]
        service.electricity_queue.cooldown.clear()
        later = await call("甲", "electricity 东苑26 638")
        assert later["success"] and later["reply_text"] == texts[0]

    asyncio.run(run())
    assert reads[-2:] == ["air", "lamp"]


def test_expired_query_keeps_finished_meter_and_occupies_slot_until_worker_exits(
    meter_http_harness, monkeypatch,
):
    from threading import Event
    import httpx
    from henu_plugin import service as service_module

    reading_lamp, release = Event(), Event()
    monkeypatch.setattr(service_module, "_ELECTRICITY_QUERY_SECONDS", 0.2)
    reads = []

    def school(request):
        meter = request.url.params["roomverify"]
        reads.append(meter)
        if meter == "air":
            return httpx.Response(200, json={"returncode": "100", "quantity": "74", "quantityunit": "度"})
        reading_lamp.set()
        assert release.wait(4)
        raise httpx.ReadTimeout("fixture", request=request)

    service, call = meter_http_harness(school, workers=1)

    async def run():
        both = asyncio.create_task(call("甲", "electricity 东苑26 638"))
        try:
            assert await asyncio.to_thread(reading_lamp.wait, 1)
            result = await asyncio.wait_for(both, 1)
            assert result["success"] and "空调：剩余 74 度" in result["reply_text"]
            assert "照明：" in result["reply_text"] and "超时" in result["reply_text"]
            assert len(service.electricity_queue.running) == 1
        finally:
            release.set()
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)
        assert not service.electricity_queue.running

    asyncio.run(run())
    assert reads == ["air", "lamp"]


@pytest.mark.parametrize("air_fails", [False, True])
def test_restart_sends_each_legacy_question_in_full(harness, monkeypatch, tmp_path, air_fails):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies

    school = Mock()
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    journal, scope = PendingReplies(path), saved_scope(path)
    target = ("bot", "甲")
    single = journal.add(scope, parse_meter_text("东苑26 638照明"), target)
    both = journal.add(scope, parse_meter_text("东苑26 638"), target)
    journal.remember(single, {"success": True, "reply_text": "照明：剩余 36 度", "_meter_reads": ["old-lamp"]})
    air_answer = "空调：学校接口 HTTP 503" if air_fails else "空调：剩余 74 度"
    journal.remember(both, {"success": True, "reply_text": f"638室\n{air_answer}\n照明：剩余 36 度",
                            "_meter_reads": ["old-lamp"] if air_fails else ["old-lamp", "new-air"],
                            "_meter_read_lines": {"old-lamp": 2} if air_fails else {"old-lamp": 2, "new-air": 1}})

    async def run():
        await service.recover_electricity(harness.plugin)
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    text = "\n".join(sent.args[3].root[0].text for sent in harness.plugin.send_message.await_args_list)
    assert text.count("照明：剩余 36 度") == 2
    assert text.count(air_answer) == 1
    assert not journal.pending()
    school.assert_not_called()


@pytest.mark.parametrize("saved_result", [None, {"_meter_reads": ["old-read-id"]}, {"_answer_id": "new-answer-id"}])
def test_two_instances_claim_the_same_reply_once(harness, monkeypatch, tmp_path, saved_result):
    from threading import Barrier
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies
    from henu_plugin.hardened_service import HardenedHenuPluginService

    school = Mock(return_value=reading("101"))
    first, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    second = HardenedHenuPluginService(tmp_path)
    path = tmp_path / "operator.json"
    journal = PendingReplies(path)
    ticket = journal.add(saved_scope(path), parse_meter_text("东苑26 101"), ("bot", "甲"))
    if saved_result:
        journal.remember(ticket, {"success": True, "reply_text": "12 度", **saved_result})
    else:
        assert journal.claim_reads([ticket], "previous-process", seconds=-1)[ticket]
    original = PendingReplies.pending
    both_started = Barrier(2)

    def pending(self):
        rows = original(self)
        both_started.wait(2)
        return rows

    monkeypatch.setattr(PendingReplies, "pending", pending)

    async def run():
        await asyncio.gather(first.recover_electricity(harness.plugin), second.recover_electricity(harness.plugin))
        while tasks := first.electricity_queue.tasks | second.electricity_queue.tasks:
            await asyncio.gather(*tasks)

    asyncio.run(run())
    harness.plugin.send_message.assert_awaited_once()
    assert school.call_count == (saved_result is None)
    assert not original(journal)


@pytest.mark.parametrize("same_person", [False, True])
def test_waiting_queue_skips_ticket_already_processed_by_another_instance(
    harness, monkeypatch, tmp_path, same_person,
):
    from threading import Event
    from henu_plugin.hardened_service import HardenedHenuPluginService

    started, release = Event(), Event()
    rooms = []

    def school(path, address, **kwargs):
        rooms.append(address.number)
        if address.number == "101":
            started.set()
            assert release.wait(4)
        return reading(address.number)

    original, call = electricity_harness(harness, monkeypatch, tmp_path, school)
    restarted = HardenedHenuPluginService(tmp_path)
    users = ["乙", "乙" if same_person else "丙"]

    async def run():
        first = asyncio.create_task(call("甲", "electricity 东苑26 101"))
        assert await asyncio.to_thread(started.wait, 1)
        try:
            responses = await asyncio.gather(*(call(user, "electricity 东苑26 102") for user in users))
            assert all(response["queued"] for response in responses)
            await restarted.recover_electricity(harness.plugin)
            while restarted.electricity_queue.tasks:
                await asyncio.gather(*restarted.electricity_queue.tasks)
            assert rooms == ["101", "102"]
        finally:
            release.set()
        assert "101室" in (await first)["reply_text"]
        while original.electricity_queue.tasks:
            await asyncio.gather(*original.electricity_queue.tasks)

    asyncio.run(run())
    assert rooms == ["101", "102"]
    sent = [(call.args[2], call.args[3].root[0].text) for call in harness.plugin.send_message.await_args_list]
    assert sorted(recipient for recipient, _ in sent) == sorted(set(users))
    assert all("102室" in text for _, text in sent)


def test_two_column_read_lease_survives_migration_and_expired_ticket_recovers(
    harness, monkeypatch, tmp_path,
):
    import sqlite3
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies

    school = Mock(return_value=reading("102"))
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    journal = PendingReplies(path)
    ticket = journal.add(saved_scope(path), parse_meter_text("东苑26 102"), ("bot", "甲"))
    with sqlite3.connect(journal.path) as db:
        db.execute("DROP TABLE reply_read_leases")
        db.execute("CREATE TABLE reply_read_leases (ticket INTEGER PRIMARY KEY, expires INTEGER NOT NULL)")
        db.execute("INSERT INTO reply_read_leases VALUES (?, unixepoch()+60)", (ticket,))
        original_lease = db.execute("SELECT ticket, expires FROM reply_read_leases").fetchone()

    assert journal.claim_reads([ticket], "new-process")[ticket] is False
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT ticket, expires, reader FROM reply_read_leases").fetchone() == (*original_lease, None)
        db.execute("UPDATE reply_read_leases SET expires=unixepoch()-1 WHERE ticket=?", (ticket,))

    async def run():
        await service.recover_electricity(harness.plugin)
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    school.assert_called_once()
    harness.plugin.send_message.assert_awaited_once()
    assert not journal.pending()


def test_qq_disconnect_after_acceptance_is_kept_as_uncertain(harness, monkeypatch, tmp_path, caplog):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies
    from henu_plugin.hardened_service import HardenedHenuPluginService

    school = Mock()
    first, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    journal = PendingReplies(path)
    ticket = journal.add(saved_scope(path), parse_meter_text("东苑26 101"), ("bot", "甲"))
    journal.remember(ticket, {"success": True, "reply_text": "12 度", "_meter_reads": ["old-read-id"]})
    accepted = []

    async def send(*args):
        accepted.append(args[2])
        raise ConnectionResetError("synthetic failure after acceptance")

    harness.plugin.send_message.side_effect = send

    async def run():
        for service in (first, HardenedHenuPluginService(tmp_path)):
            await service.recover_electricity(harness.plugin)
            while service.electricity_queue.tasks:
                await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    assert accepted == ["甲"]
    with journal.connect() as db:
        (state, feedback), = db.execute("SELECT state, feedback FROM reply_claims").fetchall()
        assert db.execute("SELECT id FROM replies").fetchall() == [(ticket,)]
        assert db.execute("SELECT receipt FROM delivered").fetchall() == []
    assert state == "uncertain" and feedback in caplog.text and "QQ 回信送达待确认" in caplog.text
    school.assert_not_called()


@pytest.mark.parametrize("state", ["rejected", "uncertain", "delivered"])
def test_restart_honors_a_ticket_linked_to_an_old_receipt(harness, monkeypatch, tmp_path, state):
    import hashlib
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies

    school = Mock()
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    journal, scope, target = PendingReplies(path), saved_scope(path), ("bot", "甲")
    address = parse_meter_text("东苑26 101照明")
    ticket = journal.add(scope, address, target)
    reads = ["old-read-id"]
    receipt = hashlib.sha256(repr((scope, target, reads)).encode()).hexdigest()
    journal.remember(ticket, {"success": True, "reply_text": "照明：剩余 36 度", "_meter_reads": reads})
    with journal.connect() as db:
        db.execute("INSERT INTO reply_receipts VALUES (?,?)", (ticket, receipt))
        if state == "uncertain":
            db.execute("INSERT INTO reply_claims VALUES (?, 'uncertain', '旧反馈号', unixepoch())", (receipt,))
        elif state == "delivered":
            db.execute("INSERT INTO delivered VALUES (?,unixepoch())", (receipt,))

    async def run():
        await service.recover_electricity(harness.plugin)
        while service.electricity_queue.tasks:
            await asyncio.gather(*service.electricity_queue.tasks)

    asyncio.run(run())
    assert harness.plugin.send_message.await_count == (state == "rejected")
    assert not journal.pending()
    with journal.connect() as db:
        assert db.execute("SELECT id FROM replies").fetchall() == ([(ticket,)] if state == "uncertain" else [])
    school.assert_not_called()


@pytest.mark.parametrize(("schedule_first", "select_schedule"), [(None, False), (True, False), (False, False), (False, True)])
def test_unselected_official_room_list_replaces_copied_model_options(
    harness, monkeypatch, tmp_path, schedule_first, select_schedule,
):
    from campus_core.electricity_client import ElectricityLookupError
    from campus_core.electricity_meter import LookupCandidate
    from henu_plugin.storage_adapter import PluginStorageAdapter

    def school(path, address, **kwargs):
        if address.number == "100":
            raise ElectricityLookupError("请选择宿舍", (
                LookupCandidate("金明", "东苑26", "101", "东苑26 101照明 --floor 1"),
                LookupCandidate("金明", "东苑26", "102", "东苑26 102照明 --floor 2"),
            ))
        return reading(address.number)

    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    monkeypatch.setattr(PluginStorageAdapter, "_shared_temp_dir", tmp_path)
    service._tool_dispatch["schedule_query"] = lambda params: week_payload()

    async def run():
        async def tool(command):
            return await harness.tool.call({"command": command}, harness.session, 1)

        if schedule_first is True:
            assert (await tool("schedule week"))["success"]
        options = await tool("electricity 东苑26 100照明")
        if schedule_first is False:
            schedule = await tool("schedule week")
            assert schedule["success"]
        if select_schedule:
            plan = {"cards": [{"ref": schedule["display_ref"]}],
                    "note": "明天有数据结构。\n" + options["reply_text"]}
            assert (await harness.presenter.call(plan, harness.session, 1))["success"]

        ctx = harness.context(1)
        copied = options["reply_text"].replace("电费 东苑26 102照明 --floor 2", "`电费 东苑26 102照明 --floor 2`")
        ctx.event.response_text = copied if schedule_first is None else "明天有数据结构。\n\n" + copied
        await harness.listener.present(ctx)
        replies = [call.args[0].root[0].text for call in ctx.reply.call_args_list] + [ctx.event.reply[0]["text"]]

        assert sum(reply.count("电费 东苑26 101照明 --floor 1") for reply in replies) == 1
        assert sum(reply.count("电费 东苑26 102照明 --floor 2") for reply in replies) == 1
        assert "宿舍电费" in replies[-1] and "回复编号" in replies[-1]
        if schedule_first is None:
            assert len(replies) == 1
        elif select_schedule:
            assert "本周课表" in "\n".join(replies) and "明天有数据结构" in "\n".join(replies)
        else:
            assert len(replies) == 2 and "明天有数据结构" in replies[0]
        selected = await harness.tool.call({"command": "electricity select 2"}, harness.session, 2)
        assert "102室" in selected["reply_text"]

    asyncio.run(run())


@pytest.mark.parametrize("legacy", [False, True])
def test_interrupted_reply_claim_stays_uncertain_after_restart(harness, monkeypatch, tmp_path, legacy):
    from campus_core.electricity_client import parse_meter_text, saved_scope
    from henu_plugin.electricity_replies import PendingReplies

    school = Mock()
    service, _ = electricity_harness(harness, monkeypatch, tmp_path, school)
    path = tmp_path / "operator.json"
    journal = PendingReplies(path)
    ticket = journal.add(saved_scope(path), parse_meter_text("东苑26 101"), ("bot", "甲"))
    result = {"success": True, "reply_text": "照明：剩余 12 度"}
    receipt = f"ticket:{ticket}"
    assert journal.claim_reply(ticket, receipt, result)
    with journal.connect() as db:
        if legacy:
            db.execute("UPDATE reply_claims SET state='sending', feedback=NULL")
        original_feedback, = db.execute("SELECT feedback FROM reply_claims WHERE receipt=?", (receipt,)).fetchone()

    async def run():
        for _ in range(2):
            await service.recover_electricity(harness.plugin)
            assert not service.electricity_queue.tasks

    asyncio.run(run())
    with journal.connect() as db:
        state, feedback = db.execute("SELECT state, feedback FROM reply_claims WHERE receipt=?", (receipt,)).fetchone()
    assert state == "uncertain" and feedback.startswith("电费-303-")
    assert legacy or feedback == original_feedback
    harness.plugin.send_message.assert_not_awaited()
    school.assert_not_called()
