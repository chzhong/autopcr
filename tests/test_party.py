import unittest
from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from autopcr.core.pcrclient import pcrclient
from autopcr.db.database import db
from autopcr.model.error import AbortError, SkipError
from autopcr.module.modules.unit import set_my_party, set_my_party2
from autopcr.util.party import normalize_party_label, parse_party_command, party_label_id, parse_party_member


LABELS = ('无', '冒险', '活动', '竞技场', '行会', '地下城', '露娜之塔', '好友对战',
          '训练场', '次元断层', '斗技场', '深域关卡', '深渊讨伐战')
NICKNAMES = '黑猫 白猫 春黑 吃货 水吃 春吃 雪菲 白菲 水菲 春妈 普妈 蝶妈'.split()


class PartyCommandTest(unittest.TestCase):
    def test_header_and_preservation_of_blank_lines(self):
        team_text = '\r\n一王:自动 黑猫\r\n\r\nSKIP 任意正文\r\n'
        for selector in ('所有', '主号', ' 次号'):
            with self.subTest(selector=selector):
                arguments = '3 1 PJJC 拉满\r\n' + team_text
                command = parse_party_command('一键编队' + selector + ' ' + arguments, arguments.split())
                self.assertEqual((command.tab, command.slot, command.label, command.to_max), (3, 1, '竞技场', True))
                self.assertEqual(command.teams_text, team_text)

    def test_legacy_inline_and_ocr_commands(self):
        for arguments, expected in (
            ('1 1 拉满 一王 黑猫\n\n二王 白猫', '一王 黑猫\n\n二王 白猫'),
            ('1 1\n队伍0 黑猫 白猫\n队伍1 春黑', '队伍0 黑猫 白猫\n队伍1 春黑'),
            ('\n\n一王 黑猫', '\n一王 黑猫'),
            ('1 1 黑猫', '黑猫'),
        ):
            with self.subTest(arguments=arguments):
                command = parse_party_command('一键编队 ' + arguments, arguments.split())
                self.assertEqual(command.teams_text, expected)
                self.assertEqual((command.tab, command.slot, command.label), (1, 1, '自动'))

    def test_rejects_invalid_header(self):
        for arguments in ('6 1', '1 21', '3 1 不存在的标签'):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                parse_party_command('一键编队 ' + arguments + '\n一王 黑猫', (arguments + ' 一王 黑猫').split())

    def test_aliases_and_auto_priority(self):
        for label, aliases in {'行会': ('会战', '公会战', '工会战'), '竞技场': ('jjc', 'PJJC'),
                               '深渊讨伐战': ('深渊', '讨伐战'), '深域关卡': ('深域',)}.items():
            for alias in aliases:
                self.assertEqual(normalize_party_label(alias), label)
        for title, label in {
            '一王活动': 4, 'd5': 4, '临时队': 4, '防守活动': 3, '进攻一队': 3, '盲打一队': 3,
            '1号前哨': 12, 'EX 左': 12, '斗1': 10, '斗技场活动': 10, 'SP+': 2, '活动首领': 2,
            '火 2-10': 11, '水（道中）': 11, '暗道中': 11, '主线': 1,
        }.items():
            with self.subTest(title=title):
                self.assertEqual(party_label_id('自动', title), label)


class PartyModuleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(type(db), 'unit_to_pure_memory', {}))
        patches.enter_context(patch.object(type(db), 'deck_sort_unit', lambda _, units: units))
        self.request = AsyncMock()
        self.rarity = AsyncMock()
        units = {parse_party_member(name)[0]: SimpleNamespace(unit_rarity=5, battle_rarity=5)
                 for name in NICKNAMES}
        self.client = SimpleNamespace(data=SimpleNamespace(unit=units), request=self.request,
                                      unit_change_rarity=self.rarity)
        self.client.set_my_party = partial(pcrclient.set_my_party, self.client)
        self.client.clear_my_party = partial(pcrclient.clear_my_party, self.client)

    @staticmethod
    def module(text, legacy=False, **config):
        config['set_my_party_text' if legacy else 'set_my_party_text2'] = text
        cls = set_my_party if legacy else set_my_party2
        return cls(SimpleNamespace(id='party-test', get_config=config.get))

    def requests(self):
        return [call.args[0] for call in self.request.await_args_list]

    async def test_user_example_edits_only_expected_slots(self):
        module = self.module('一王 黑猫 白猫 春黑\nSKIP 乱写\n二王 吃货 水吃 春吃\n\n'
                             '三王 雪菲 白菲 水菲\nCLEAR\n四王 春妈 普妈 蝶妈\nRESET 5', tab_start_num2=3)
        await module.do_task(self.client)
        requests = self.requests()
        self.assertEqual([(req.tab_number, req.party_number) for req in requests],
                         [(3, slot) for slot in (1, 3, 5, 6, 7, 8, 9, 10, 11, 12)])
        self.assertEqual([req.party_name for req in requests if req.party_label_type == 4],
                         ['一王', '二王', '三王', '四王'])
        for req in requests:
            if req.party_label_type == 0:
                self.assertEqual(req.party_name, f'队伍{req.party_number}')
                self.assertEqual([getattr(req, f'unit_id_{i}') for i in range(1, 6)], [0] * 5)

    async def test_every_label_is_serialized_and_override_keeps_only_title(self):
        text = '\n'.join(f'测试{index}：{label} 黑猫' for index, label in enumerate(LABELS))
        module = self.module(text, set_my_party2_label='竞技场')
        await module.do_task(self.client)
        self.assertEqual([req.party_label_type for req in self.requests()], list(range(len(LABELS))))
        self.assertEqual([req.party_name for req in self.requests()], [f'测试{i}' for i in range(len(LABELS))])
        config = module.get_config_instance('set_my_party2_label')
        self.assertEqual((config.default, config.candidates), ('自动', [*LABELS, '自动']))

    async def test_default_detects_label_and_explicit_clan_setting_is_kept(self):
        await self.module('防守 黑猫\n临时队 黑猫').do_task(self.client)
        await self.module('防守 黑猫', set_my_party2_label='行会').do_task(self.client)
        self.assertEqual([req.party_label_type for req in self.requests()], [3, 4, 4])

    async def test_default_alias_auto_override_stars_and_cross_tab_reset(self):
        module = self.module('\n队伍:自动 3黑猫\nRESET 2\n盲打 黑猫', party_start_num2=19,
                             set_my_party2_label='PJJC', set_my_party2_to_max=True)
        with patch.object(module, '_promote_party_units', new_callable=AsyncMock) as promote:
            await module.do_task(self.client)
        requests = self.requests()
        self.assertEqual([(r.tab_number, r.party_number, r.party_label_type) for r in requests],
                         [(1, 20, 4), (2, 1, 0), (2, 2, 0), (2, 3, 3)])
        self.assertEqual(requests[0].change_rarity_unit_list[0].battle_rarity, 3)
        self.rarity.assert_awaited_once()
        promote.assert_awaited_once_with(self.client, {parse_party_member('黑猫')[0]})

    async def test_invalid_batch_performs_no_writes(self):
        for text, error, config in (
            ('一王 3黑猫\nCLEAR 2', '超出队伍上限', {'tab_start_num2': 5, 'party_start_num2': 20}),
            ('一王 3黑猫\n队伍:未知 白猫', '第 2 行.*未知', {}),
            ('一王 3黑猫\n队伍 不存在的角色', '未知昵称', {}),
            ('一王 3黑猫\nRESET 0', '正整数', {}),
            ('一王 3黑猫\nCLEAR 2 多余', '正整数', {}),
            ('一王 3黑猫', '初始面板', {'tab_start_num2': 6}),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(AbortError, error):
                await self.module(text, **config).do_task(self.client)
        self.request.assert_not_awaited()
        self.rarity.assert_not_awaited()

    async def test_all_skips_and_standalone_legacy_format(self):
        with self.assertRaises(SkipError):
            await self.module('\nSKIP 未知昵称').do_task(self.client)
        self.request.assert_not_awaited()
        await self.module('旧版队伍\n106001 黑猫 1 5', legacy=True).do_task(self.client)
        request, = self.requests()
        self.assertEqual((request.party_label_type, request.party_name, request.unit_id_1), (4, '旧版队伍', 106001))
