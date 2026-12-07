import unittest
from collections import Counter
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from autopcr.core.datamgr import datamgr
from autopcr.db.database import db
from autopcr.model.common import Price, ShopInfo, ShopItem, UnitData
from autopcr.model.enums import eInventoryType, eSystemId
from autopcr.model.error import AbortError, SkipError
from autopcr.module.modules import daily_modules
from autopcr.module.modules.shop import master_shop, master_shop_talent


MASTER = eSystemId.COUNTER_STOP_SHOP
PUDDING = 119901
MEMORY_BY_UNIT = {PUDDING: 31199, 119201: 31192, 119301: 31193, 100101: 31001}
AUTO = 'master_shop_buy_memory_auto'
MANUAL = 'master_shop_buy_memory_ids'
EXCLUDE = 'master_shop_exclude_units'
SURPLUS = 'master_shop_buy_memory_count_limit'
COIN_LIMIT = 'master_shop_buy_coin_limit'
HEART = 'master_shop_buy_heart_piece'
AMULET = 'master_shop_buy_divine_amulet'


def item(slot, item_id, *, stock=8, bought=0, size=5, price=100, sold=False, kind=eInventoryType.Item):
    return ShopItem(slot_id=slot, item_id=item_id, type=kind, num=size, stock_count=stock,
                    purchase_count=bought, sold=sold, price=Price(currency_num=price))


class MasterShopTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(type(db), 'unit_to_memory', MEMORY_BY_UNIT))
        self.patches.enter_context(patch.object(type(db), 'unlock_unit_condition', list(MEMORY_BY_UNIT)))
        self.patches.enter_context(patch.object(type(db), 'unit_data', {
            unit: SimpleNamespace(is_limited=unit != 100101) for unit in MEMORY_BY_UNIT
        }))

    @staticmethod
    def module(cls=master_shop, config=None):
        parent = SimpleNamespace(id='test-master-shop', get_config=(config or {}).get)
        return cls(parent)

    def client(self, items=(), *, balance=10000, gaps=None, has_shop=True):
        data = SimpleNamespace(balance=balance, get_shop_gold=Mock(side_effect=lambda _: data.balance),
                               get_memory_demand_gap=Mock(return_value=Counter({
                                   (eInventoryType.Item, key): n for key, n in (gaps or {}).items()
                               })))
        slots = {entry.slot_id: entry for entry in items}

        async def buy(system_id, quantities):
            self.assertEqual(system_id, MASTER)
            data.balance -= sum(slots[slot].price.currency_num * count for slot, count in quantities.items())
            return SimpleNamespace(purchase_list=[])

        shop = ShopInfo(system_id=MASTER, item_list=list(items))
        client = SimpleNamespace(data=data, get_shop_item_list=AsyncMock(return_value=SimpleNamespace(
            shop_list=[shop] if has_shop else [])), shop_buy_bulk=AsyncMock(side_effect=buy),
            serlize_reward=AsyncMock(return_value='测试商品'), shop_reset=AsyncMock())
        self.addCleanup(client.shop_reset.assert_not_awaited)
        return client

    async def test_manual_purchase_respects_surplus_and_keeps_old_quantities(self):
        module = self.module(config={MANUAL: [PUDDING, 119201], SURPLUS: 10})
        client = self.client([item(1, 31199, bought=2), item(2, 31192), item(3, 31193)],
                             gaps={31199: -9, 31192: -10, 31193: 20})
        self.assertFalse(module.get_config(AUTO))
        self.assertEqual(module.get_config(COIN_LIMIT), 0)
        await module.do_task(client)
        client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter({1: 6}))

    async def test_automatic_purchase_rounds_up_and_shares_gap_across_slots(self):
        module = self.module(config={AUTO: True, SURPLUS: 120})
        client = self.client([item(1, 31199, stock=2), item(2, 31199), item(3, 31199),
                              item(4, 31192), item(5, 31193)], gaps={31199: 12, 31192: 0, 31001: 3})
        await module.do_task(client)
        client.get_shop_item_list.assert_awaited_once()
        client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter({1: 2, 2: 1}))
        self.assertEqual(client.data.get_memory_demand_gap.return_value[(eInventoryType.Item, 31199)], 12)
        self.assertIn('300大师币', '\n'.join(module.log))

    async def test_exclusion_overrides_both_sources_and_manual_overlap_buys_once(self):
        module = self.module(config={AUTO: True, MANUAL: [PUDDING, 119201], EXCLUDE: [119201, 119301]})
        client = self.client([item(1, 31199), item(2, 31192), item(3, 31193), item(4, 31001)],
                             gaps={31199: 1, 31192: 5, 31193: 15, 31001: 6})
        await module.do_task(client)
        client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter({1: 8, 4: 2}))

    async def test_threshold_checks_starting_balance_without_reserving_it(self):
        module = self.module(config={AUTO: True, COIN_LIMIT: 10000})
        for balance in (9999, 10000):
            with self.subTest(balance=balance):
                client = self.client([item(1, 31199)], balance=balance, gaps={31199: 12})
                if balance < 10000:
                    with self.assertRaisesRegex(SkipError, '低于货币阈值'):
                        await module.do_task(client)
                    client.data.get_memory_demand_gap.assert_not_called()
                    client.shop_buy_bulk.assert_not_awaited()
                else:
                    await module.do_task(client)
                    client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter({1: 3}))
                    self.assertEqual(client.data.balance, 9700)

    async def test_unaffordable_batch_is_not_partially_purchased(self):
        module = self.module(config={AUTO: True})
        client = self.client([item(1, 31199), item(2, 31192)], balance=199, gaps={31199: 1, 31192: 1})
        with self.assertRaisesRegex(AbortError, '大师币不足199<200'):
            await module.do_task(client)
        client.shop_buy_bulk.assert_not_awaited()

    async def test_unavailable_shop_and_empty_or_sold_out_stock_make_no_purchase(self):
        module = self.module(config={AUTO: True})
        for items, has_shop in (([], False), ([], True),
                                ([item(1, 31199, sold=True), item(2, 31199, stock=1, bought=1)], True)):
            with self.subTest(items=items, has_shop=has_shop):
                client = self.client(items, has_shop=has_shop, gaps={31199: 10})
                with self.assertRaises(SkipError):
                    await module.do_task(client)
                client.get_shop_item_list.assert_awaited_once()
                client.shop_buy_bulk.assert_not_awaited()

    async def test_material_switches_are_independent_and_buy_remaining_stock(self):
        items = [item(1, 25011, stock=4, bought=1), item(2, 90005, stock=4, bought=2),
                 item(3, 140001, stock=2, kind=eInventoryType.Equip),
                 item(4, 140000, kind=eInventoryType.Equip), item(5, 90005, sold=True)]
        for config, expected in [({}, {1: 3, 2: 2}), ({HEART: True}, {1: 3, 2: 2, 3: 2}),
                                 ({AMULET: False}, {1: 3}), ({HEART: True, AMULET: False}, {1: 3, 3: 2})]:
            with self.subTest(config=config):
                module = self.module(master_shop_talent, config)
                client = self.client(items)
                await module.do_task(client)
                client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter(expected))

    async def test_daily_memory_purchase_uses_balance_after_materials(self):
        modules = daily_modules.modules
        self.assertLess(modules.index(master_shop_talent), modules.index(master_shop))
        client = self.client([item(1, 25011, stock=1), item(2, 31199)], gaps={31199: 5})
        await self.module(master_shop_talent).do_task(client)
        with self.assertRaisesRegex(SkipError, '大师币9900低于货币阈值10000'):
            await self.module(config={AUTO: True, COIN_LIMIT: 10000}).do_task(client)
        self.assertEqual(client.get_shop_item_list.await_count, 2)
        client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter({1: 1}))

    async def test_automatic_purchase_uses_limit_break_and_other_demands_from_real_gap(self):
        token = (eInventoryType.Item, 31199)
        self.patches.enter_context(patch.multiple(
            type(db), memory_to_unit={31199: PUDDING}, unit_data={PUDDING: SimpleNamespace(is_limited=1)},
            inventory_name={token: '宫子记忆碎片'}, unique_equipment_max_level={1: 370}, unit_unique_equip={1: {}},
            exceed_level_unit_required={PUDDING: SimpleNamespace(consume_num_1=40)},
        ))
        module = self.module(config={AUTO: True})
        for stage, stock, rarity, equip, count in ((0, 0, 0, 0, 8), (0, 28, 0, 0, 3), (1, 28, 0, 0, 0),
                                                  (0, 40, 4, 7, 3), (1, 0, 4, 7, 3)):
            with self.subTest(stage=stage, stock=stock, rarity=rarity, equip=equip):
                data = datamgr(unit={PUDDING: UnitData(exceed_stage=stage)}, inventory={token: stock})
                client = self.client([item(1, 31199, stock=20)])
                client.data = data
                data.inventory[(eInventoryType.Item, 90008)] = 10000
                with patch.object(datamgr, 'get_rarity_memory_demand', return_value=rarity), \
                        patch.object(datamgr, 'get_unique_equip_memory_demand', return_value=equip):
                    client.shop_buy_bulk.side_effect = None
                    client.shop_buy_bulk.return_value = SimpleNamespace(purchase_list=[])
                    if count:
                        await module.do_task(client)
                        client.shop_buy_bulk.assert_awaited_once_with(MASTER, Counter({1: count}))
                    else:
                        with self.assertRaises(SkipError):
                            await module.do_task(client)
                        client.shop_buy_bulk.assert_not_awaited()
