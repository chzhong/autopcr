from abc import abstractmethod
from collections import Counter
from dataclasses import dataclass
from typing import Iterator, List, Tuple

from ...model.common import ShopInfo, ShopItem
from ...model.custom import ItemType
from ..modulebase import *
from ..config import *
from ...core.pcrclient import pcrclient
from ...model.error import *
from ...db.database import db
from ...model.enums import *
from .sync_growth import build_sync_growth_plan

class shop_buyer(Module):
    def _get_count(self, name: str, key: str) -> int:
        if name not in self.buy_kind():
            return -999999
        return self.get_config(key)
    def _exp_count(self):
        return self._get_count('经验药水', 'shop_buy_exp_count_limit')
    def _equip_count(self):
        return self._get_count('装备', 'shop_buy_equip_count_limit')
    def _equip_raw_ore_count(self):
        return self._get_count('原矿', 'shop_buy_equip_raw_ore_count_limit')
    def _equip_upper_count(self):
        return self._get_count('强化石', 'shop_buy_equip_upper_count_limit')
    def _unit_memory_count(self):
        return self._get_count('记忆碎片', 'shop_buy_memory_count_limit')

    @abstractmethod
    def coin_limit(self) -> int: ...
    @abstractmethod
    def system_id(self) -> eSystemId: ...
    @abstractmethod
    def reset_count(self) -> int: ...
    @abstractmethod
    def buy_kind(self) -> List[str]: ...

    def require_equip_units_fav(self) -> bool:
        return False

    def require_equip_units_rank(self) -> str:
        return '所有'

    async def _get_shop(self, client: pcrclient):
        res = await client.get_shop_item_list()
        for shop in res.shop_list:
            if shop.system_id == self.system_id().value:
                return shop
        raise SkipError("商店未开启")

    async def do_task(self, client: pcrclient):
        lmt = self.coin_limit()
        reset_cnt = self.reset_count()

        shop_content = await self._get_shop(client)

        prev = client.data.get_shop_gold(shop_content.system_id)
        old_reset_cnt = shop_content.reset_count
        result = []

        while True:
            opt: Dict[Union[int, str], int] = {
                '所有': 1,
                '最高': db.equip_max_rank,
                '次高': db.equip_max_rank - 1,
                '次次高': db.equip_max_rank - 2,
            }
            equip_demand_gap = client.data.get_equip_demand_gap(like_unit_only=self.require_equip_units_fav(), start_rank=opt[self.require_equip_units_rank()])

            memory_demand_gap = client.data.get_memory_demand_gap()

            gold = client.data.get_shop_gold(shop_content.system_id)
            if gold < lmt:
                raise SkipError(f"商店货币{gold}不足{lmt}，将不进行购买")

            target = [
                (item.slot_id, item.price.currency_num) for item in shop_content.item_list if not item.sold and
                    (
                        (db.is_exp_upper((item.type, item.item_id)) and client.data.get_inventory((item.type, item.item_id)) < self._exp_count()) or
                        (db.is_equip_upper((item.type, item.item_id)) and client.data.get_inventory((item.type, item.item_id)) < self._equip_upper_count()) or
                        (db.is_equip_raw_ore((item.type, item.item_id)) and client.data.get_inventory((item.type, item.item_id)) < self._equip_raw_ore_count()) or
                        (db.is_equip((item.type, item.item_id)) and -equip_demand_gap[(item.type, item.item_id)] < self._equip_count()) or
                        (db.is_unit_memory((item.type, item.item_id)) and -memory_demand_gap[(item.type, item.item_id)] < self._unit_memory_count())
                    )
            ]

            if len(target) == 0 and all(-it >= self._equip_count() for it in equip_demand_gap.values()):
                self._log(f'商店物品全部盈余，停止购买')
                break

            slots_to_buy = [item[0] for item in target]
            cost_gold = sum([item[1] for item in target])

            if cost_gold > gold: # 货币不足
                self._log(f"商店货币{gold}不足购买需求的{cost_gold}，停止购买")
                break
            
            if slots_to_buy:
                res = await client.shop_buy_item(shop_content.system_id, slots_to_buy)
                gold -= cost_gold
                result.extend(res.purchase_list)
            # else: # 无商品购买还需要重置吗
            #     break

            if shop_content.reset_count >= reset_cnt:
                self._log(f"商店已重置{shop_content.reset_count}次，停止购买")
                break
            
            if gold < shop_content.reset_cost:
                self._log(f"商店货币{gold}不足重置{shop_content.reset_cost}，停止购买")
                break
            await client.shop_reset(shop_content.system_id)
            shop_content = await self._get_shop(client)

        cost_gold = prev - client.data.get_shop_gold(shop_content.system_id)
        if cost_gold == 0:
            raise SkipError("无对应商品购买")
        else:
            self._log(f"花费了{cost_gold}货币，重置了{shop_content.reset_count - old_reset_cnt}次，购买了:")
            msg = await client.serialize_reward_summary(result)
            self._log(msg)

@singlechoice('shop_buy_exp_count_limit', "经验药水储备", 999000, [1000, 10000, 100000, 500000, 999000])
@singlechoice('shop_buy_equip_upper_count_limit', "强化石储备", 999000, [1000, 10000, 100000, 500000, 999000])
@singlechoice('normal_shop_buy_coin_limit', "货币阈值", 5000000, [0, 5000000, 10000000, 20000000])
@inttype('normal_shop_reset_count', "重置次数(<=20)", 0, [i for i in range(21)])
@multichoice("normal_shop_buy_kind", "购买种类", ['经验药水', '强化石'], ['经验药水', '强化石'])
@description('')
@name('通用商店购买')
@default(False)
class normal_shop(shop_buyer):
    def coin_limit(self) -> int: return self.get_config('normal_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.NORMAL_SHOP
    def reset_count(self) -> int: return self.get_config('normal_shop_reset_count')
    def buy_kind(self) -> List[str]: return self.get_config('normal_shop_buy_kind')

@singlechoice('limit_shop_buy_coin_limit', "货币阈值", 5000000, [0, 5000000, 10000000, 20000000])
@multichoice("limit_shop_buy_kind", "购买种类", ['经验药水', '装备', '原矿'], ['经验药水', '装备', '原矿'])
@description('此项购买不使用最大值')
@name('限定商店购买')
@default(False)
class limit_shop(shop_buyer):
    def _exp_count(self): return 999000 if "经验药水" in self.get_config('limit_shop_buy_kind') else 0
    def _equip_count(self): return 999000 if "装备" in self.get_config('limit_shop_buy_kind') else -999000
    def _equip_raw_ore_count(self): return 999000 if "原矿" in self.get_config('limit_shop_buy_kind') else 0
    def coin_limit(self) -> int: return self.get_config('limit_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.LIMITED_SHOP
    def reset_count(self) -> int: return 0
    def buy_kind(self) -> List[str]: return self.get_config('limit_shop_buy_kind')

@singlechoice('underground_shop_buy_memory_count_limit', "记忆碎片盈余值", 0, [0, 10, 20, 120, 270, 9900])
@singlechoice('underground_shop_buy_equip_count_limit', "装备盈余值", 0, [0, 20, 50, 100, 200, 500, 9900])
@singlechoice('underground_shop_buy_coin_limit', "货币阈值", 10000, [0, 10000, 50000, 100000, 200000])
@singlechoice("underground_shop_buy_equip_consider_unit_rank", "角色起始品级", "所有", ["所有", "最高", "次高", "次次高"])
@booltype("underground_shop_buy_equip_consider_unit_fav", "收藏角色", False) 
@inttype('underground_shop_reset_count', "重置次数(<=200)", 0, [i for i in range(201)])
@multichoice("underground_shop_buy_kind", "购买种类", ['记忆碎片', '装备'], ['记忆碎片', '装备'])
@name('地下城商店购买')
@description('根据需求购买装备和记忆碎片，可设置需求角色的品级和收藏角色')
@default(False)
class underground_shop(shop_buyer):
    def _equip_count(self):
        return self._get_count('装备', 'underground_shop_buy_equip_count_limit')
    def _unit_memory_count(self):
        return self._get_count('记忆碎片', 'underground_shop_buy_memory_count_limit')
    def coin_limit(self) -> int: return self.get_config('underground_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.EXPEDITION_SHOP
    def reset_count(self) -> int: return self.get_config('underground_shop_reset_count')
    def buy_kind(self) -> List[str]: return self.get_config('underground_shop_buy_kind')
    def require_equip_units_fav(self) -> bool: return self.get_config('underground_shop_buy_equip_consider_unit_fav')
    def require_equip_units_rank(self) -> str: return self.get_config('underground_shop_buy_equip_consider_unit_rank')


@dataclass
class SyncGrowthEquipGroup:
    items: Tuple[ItemType, ...]
    target_count: int


class sync_growth_shop_buyer(shop_buyer):
    def _unit_memory_count(self):
        return -999999

    def _get_sync_growth_equip_targets(self, client: pcrclient) -> List[SyncGrowthEquipGroup]:
        _, _, steps = build_sync_growth_plan(client)
        demand_groups = Counter()
        for step in steps:
            for group in step.candidate_groups:
                if group.demand > 0:
                    demand_groups[tuple(group.items)] += group.demand

        return [
            SyncGrowthEquipGroup(items, target_count)
            for items, target_count in demand_groups.items()
        ]

    def _get_group_inventory(self, client: pcrclient, group: SyncGrowthEquipGroup) -> int:
        return sum(client.data.get_inventory(item) for item in group.items)

    def _log_sync_growth_targets(self, equip_groups: List[SyncGrowthEquipGroup], client: pcrclient):
        if not equip_groups:
            return
        for idx, group in enumerate(equip_groups, start=1):
            current = self._get_group_inventory(client, group)
            if current >= group.target_count:
                continue
            names = "，".join(
                f"{db.get_inventory_name_san(item)}{client.data.get_inventory(item)}"
                for item in group.items
            )
            self._log(
                f"同步器候选购装{idx}：{names}；合计{current}/{group.target_count}，缺口{group.target_count - current}"
            )

    async def do_task(self, client: pcrclient):
        lmt = self.coin_limit()
        reset_cnt = self.reset_count()

        shop_content = await self._get_shop(client)

        prev = client.data.get_shop_gold(shop_content.system_id)
        old_reset_cnt = shop_content.reset_count
        result = []
        equip_groups = self._get_sync_growth_equip_targets(client)
        self._log_sync_growth_targets(equip_groups, client)

        while True:
            gold = client.data.get_shop_gold(shop_content.system_id)
            if gold < lmt:
                raise SkipError(f"商店货币{gold}不足{lmt}，将不进行购买")

            target = [
                (item.slot_id, item.price.currency_num)
                for item in shop_content.item_list
                if not item.sold and db.is_equip((item.type, item.item_id)) and any(
                    (item.type, item.item_id) in group.items and
                    self._get_group_inventory(client, group) < group.target_count
                    for group in equip_groups
                )
            ]

            if len(target) == 0 and all(
                self._get_group_inventory(client, group) >= group.target_count
                for group in equip_groups
            ):
                self._log('当前已无同步器缺口装备需求，停止购买')
                break

            slots_to_buy = [item[0] for item in target]
            cost_gold = sum(item[1] for item in target)

            if cost_gold > gold:
                self._log(f"商店货币{gold}不足购买需求的{cost_gold}，停止购买")
                break

            if slots_to_buy:
                res = await client.shop_buy_item(shop_content.system_id, slots_to_buy)
                gold -= cost_gold
                result.extend(res.purchase_list)

            if shop_content.reset_count >= reset_cnt:
                self._log(f"商店已重置{shop_content.reset_count}次，停止购买")
                break

            if gold < shop_content.reset_cost:
                self._log(f"商店货币{gold}不足重置{shop_content.reset_cost}，停止购买")
                break

            await client.shop_reset(shop_content.system_id)
            shop_content = await self._get_shop(client)

        cost_gold = prev - client.data.get_shop_gold(shop_content.system_id)
        if cost_gold == 0:
            raise SkipError("无对应商品购买")
        else:
            self._log(f"花费了{cost_gold}货币，重置了{shop_content.reset_count - old_reset_cnt}次，购买了")
            msg = await client.serialize_reward_summary(result)
            self._log(msg)


@singlechoice('sync_growth_underground_shop_buy_coin_limit', "货币阈值", 10000, [0, 10000, 50000, 100000, 200000])
@inttype('sync_growth_underground_shop_reset_count', "重置次数(<=200)", 0, [i for i in range(201)])
@name('同步器地下城购装')
@description('按同步器满强化规划购买地下城商店装备，只在需要新拉角色时手动执行')
@default(False)
class sync_growth_underground_shop(sync_growth_shop_buyer):
    def coin_limit(self) -> int: return self.get_config('sync_growth_underground_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.EXPEDITION_SHOP
    def reset_count(self) -> int: return self.get_config('sync_growth_underground_shop_reset_count')
    def buy_kind(self) -> List[str]: return ['装备']

@singlechoice('jjc_shop_buy_memory_count_limit', "记忆碎片盈余值", 0, [0, 10, 20, 120, 270, 9900])
@singlechoice('jjc_shop_buy_equip_count_limit', "装备盈余值", 0, [0, 20, 50, 100, 200, 500, 9900])
@singlechoice('jjc_shop_buy_coin_limit', "货币阈值", 10000, [0, 10000, 50000, 100000, 200000])
@singlechoice("jjc_shop_buy_equip_consider_unit_rank", "角色起始品级", "所有", ["所有", "最高", "次高", "次次高"])
@booltype("jjc_shop_buy_equip_consider_unit_fav", "收藏角色", False) 
@inttype('jjc_shop_reset_count', "重置次数(<=20)", 0, [i for i in range(21)])
@multichoice("jjc_shop_buy_kind", "购买种类", ['记忆碎片', '装备'], ['记忆碎片', '装备'])
@name('jjc商店购买')
@description('根据需求购买装备和记忆碎片，可设置需求角色的品级和收藏角色')
@default(False)
class jjc_shop(shop_buyer):
    def _equip_count(self):
        return self._get_count('装备', 'jjc_shop_buy_equip_count_limit')
    def _unit_memory_count(self):
        return self._get_count('记忆碎片', 'jjc_shop_buy_memory_count_limit')
    def coin_limit(self) -> int: return self.get_config('jjc_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.ARENA_SHOP
    def reset_count(self) -> int: return self.get_config('jjc_shop_reset_count')
    def buy_kind(self) -> List[str]: return self.get_config('jjc_shop_buy_kind')
    def require_equip_units_fav(self) -> bool: return self.get_config('jjc_shop_buy_equip_consider_unit_fav')
    def require_equip_units_rank(self) -> str: return self.get_config('jjc_shop_buy_equip_consider_unit_rank')

@singlechoice('pjjc_shop_buy_memory_count_limit', "记忆碎片盈余值", 0, [0, 10, 20, 120, 270, 9900])
@singlechoice('pjjc_shop_buy_equip_count_limit', "装备盈余值", 0, [0, 20, 50, 100, 200, 500, 9900])
@singlechoice('pjjc_shop_buy_coin_limit', "货币阈值", 10000, [0, 10000, 50000, 100000, 200000])
@singlechoice("pjjc_shop_buy_equip_consider_unit_rank", "角色起始品级", "所有", ["所有", "最高", "次高", "次次高"])
@booltype("pjjc_shop_buy_equip_consider_unit_fav", "收藏角色", False) 
@inttype('pjjc_shop_reset_count', "重置次数(<=20)", 0, [i for i in range(21)])
@multichoice("pjjc_shop_buy_kind", "购买种类", ['记忆碎片', '装备'], ['记忆碎片', '装备'])
@name('pjjc商店购买')
@description('根据需求购买装备和记忆碎片，可设置需求角色的品级和收藏角色')
@default(False)
class pjjc_shop(shop_buyer):
    def _equip_count(self):
        return self._get_count('装备', 'pjjc_shop_buy_equip_count_limit')
    def _unit_memory_count(self):
        return self._get_count('记忆碎片', 'pjjc_shop_buy_memory_count_limit')
    def coin_limit(self) -> int: return self.get_config('pjjc_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.GRAND_ARENA_SHOP
    def reset_count(self) -> int: return self.get_config('pjjc_shop_reset_count')
    def buy_kind(self) -> List[str]: return self.get_config('pjjc_shop_buy_kind')
    def require_equip_units_fav(self) -> bool: return self.get_config('pjjc_shop_buy_equip_consider_unit_fav')
    def require_equip_units_rank(self) -> str: return self.get_config('pjjc_shop_buy_equip_consider_unit_rank')


@singlechoice('clanbattle_shop_buy_memory_count_limit', "记忆碎片盈余值", 0, [0, 10, 20, 120, 270, 9900])
@singlechoice('clanbattle_shop_buy_equip_count_limit', "装备盈余值", 0, [0, 20, 50, 100, 200, 500, 9900])
@singlechoice('clanbattle_shop_buy_coin_limit', "货币阈值", 10000, [0, 10000, 50000, 100000, 200000])
@singlechoice("clanbattle_shop_buy_equip_consider_unit_rank", "角色起始品级", "所有", ["所有", "最高", "次高", "次次高"])
@booltype("clanbattle_shop_buy_equip_consider_unit_fav", "收藏角色", False) 
@inttype('clanbattle_shop_reset_count', "重置次数(<=20)", 0, [i for i in range(21)])
@multichoice("clanbattle_shop_buy_kind", "购买种类", ['记忆碎片'], ['记忆碎片', '装备'])
@name('会战商店购买')
@description('根据需求购买装备和记忆碎片，可设置需求角色的品级和收藏角色')
@default(False)
class clanbattle_shop(shop_buyer):
    def _equip_count(self):
        return self._get_count('装备', 'clanbattle_shop_buy_equip_count_limit')
    def _unit_memory_count(self):
        return self._get_count('记忆碎片', 'clanbattle_shop_buy_memory_count_limit')
    def coin_limit(self) -> int: return self.get_config('clanbattle_shop_buy_coin_limit')
    def system_id(self) -> eSystemId: return eSystemId.CLAN_BATTLE_SHOP
    def reset_count(self) -> int: return self.get_config('clanbattle_shop_reset_count')
    def buy_kind(self) -> List[str]: return self.get_config('clanbattle_shop_buy_kind')
    def require_equip_units_fav(self) -> bool: return self.get_config('clanbattle_shop_buy_equip_consider_unit_fav')
    def require_equip_units_rank(self) -> str: return self.get_config('clanbattle_shop_buy_equip_consider_unit_rank')


class master_shop_buyer(Module):
    def coin_limit(self) -> int:
        return 0

    @staticmethod
    def available_items(shop: ShopInfo) -> Iterator[Tuple[ShopItem, int]]:
        for item in shop.item_list or []:
            remaining = (item.stock_count or 0) - (item.purchase_count or 0)
            if not item.sold and remaining > 0:
                yield item, remaining

    @abstractmethod
    def get_buy_items(self, shop: ShopInfo, client: pcrclient) -> Iterator[Tuple[ShopItem, int]]: ...

    async def do_task(self, client: pcrclient):
        shop_id = eSystemId.COUNTER_STOP_SHOP
        shops = {shop.system_id: shop for shop in (await client.get_shop_item_list()).shop_list}

        master_shop = shops.get(shop_id, None)
        if not master_shop:
            raise SkipError("大师店未开启")

        golds = client.data.get_shop_gold(shop_id)
        limit = self.coin_limit()
        if golds < limit:
            raise SkipError(f"大师币{golds}低于货币阈值{limit}，跳过购买")

        items = list(self.get_buy_items(master_shop, client))
        if not items:
            raise SkipError("大师币商店没有符合条件的可购商品")

        cost = sum(count * item.price.currency_num for item, count in items)
        if cost > golds:
            raise AbortError(f"大师币不足{golds}<{cost}")

        buy = Counter({item.slot_id: count for item, count in items})
        ret = await client.shop_buy_bulk(shop_id, buy)
        msg = await client.serlize_reward(ret.purchase_list)
        self._log(f"花费{cost}大师币购买了:\n{msg}")

@singlechoice('master_shop_buy_coin_limit', '货币阈值', 0, [0, 10000, 50000, 100000, 200000])
@UnitListConfig('master_shop_exclude_units', '排除角色')
@booltype('master_shop_buy_memory_auto', '自动按缺口购买', False)
@singlechoice('master_shop_buy_memory_count_limit', "记忆碎片盈余值", 0, [0, 10, 20, 40, 120])
@LimitUnitListConfig('master_shop_buy_memory_ids', "记忆碎片")
@description('手动选中的碎片在盈余不足时买完库存；自动按缺口只补足所需份数。排除角色优先。购买前大师币低于货币阈值时跳过。')
@name('记忆碎片购买')
@default(False)
class master_shop(master_shop_buyer):
    def coin_limit(self) -> int:
        return self.get_config('master_shop_buy_coin_limit')

    def get_buy_items(self, shop: ShopInfo, client: pcrclient) -> Iterator[Tuple[ShopItem, int]]:
        manual_units = self.get_config('master_shop_buy_memory_ids')
        auto = self.get_config('master_shop_buy_memory_auto')
        if not manual_units and not auto:
            return

        memory_by_unit = db.unit_to_memory
        excluded = {memory_by_unit[unit] for unit in self.get_config('master_shop_exclude_units')
                    if unit in memory_by_unit}
        gap = Counter(client.data.get_memory_demand_gap())
        surplus = self.get_config('master_shop_buy_memory_count_limit')
        manual = {memory_by_unit[unit] for unit in manual_units if unit in memory_by_unit
                  and -gap[(eInventoryType.Item, memory_by_unit[unit])] < surplus}

        for item, remaining in self.available_items(shop):
            token = (item.type, item.item_id)
            if not db.is_unit_memory(token) or item.item_id in excluded:
                continue
            if item.item_id in manual:
                yield item, remaining
            elif auto and gap[token] > 0 and (item.num or 0) > 0:
                # 每个货位按整份购买，下一货位只补尚未覆盖的缺口。
                count = min(remaining, (gap[token] + item.num - 1) // item.num)
                gap[token] -= count * item.num
                yield item, count

@booltype('master_shop_buy_heart_piece', '购买心碎', False)
@booltype('master_shop_buy_divine_amulet', '购买母猪石', True)
@description('购买大师币商店的属性材料，可额外购买公主之心碎片和女神的秘石')
@name('属性材料购买')
@default(True)
class master_shop_talent(master_shop_buyer):
    def get_buy_items(self, shop: ShopInfo, client: pcrclient) -> Iterator[Tuple[ShopItem, int]]:
        extra = set()
        if self.get_config('master_shop_buy_heart_piece'):
            extra.add(db.xinsui)
        if self.get_config('master_shop_buy_divine_amulet'):
            extra.add((eInventoryType.Item, 90005))
        for item, remaining in self.available_items(shop):
            token = (item.type, item.item_id)
            if db.is_talent_material(token) or token in extra:
                yield item, remaining


@description('购买探险商店中的白金扭蛋券购买')
@name('探险商店购买')
@default(True)
class travel_shop(Module):
    async def do_task(self, client: pcrclient):
        shop = await client.profile_picture_frame_shop_index()
        ticket = next((item for item in (shop.period_lineup_list or [])
                       if (item.reward_type, item.reward_id) == db.gacha_single_ticket), None)
        if not ticket or ticket.sold:
            raise SkipError('白金扭蛋券已售罄')

        stock_count = ticket.stock_count or 0
        purchase_count = ticket.purchase_count or 0
        coin = client.data.get_inventory((eInventoryType.Item, shop.currency_item_id)) or 0
        remaining_count = max(0, stock_count - purchase_count)
        buy_count = min(remaining_count, coin // ticket.price)
        if buy_count <= 0:
            raise SkipError(f'探险币{coin}不足购买一张白金扭蛋券所需的{ticket.price}')

        res = await client.profile_picture_frame_shop_buy(1, ticket.slot_id, buy_count)
        msg = await client.serialize_reward_summary(res.purchase_list)
        self._log(f'购买了{buy_count}张白金扭蛋券:\n{msg}')
