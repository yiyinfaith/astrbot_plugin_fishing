"""1.0.0 规则调整的回归测试：刷钱漏洞、区域门槛、通行证续期、自动钓鱼效率等。"""

import asyncio
import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import astrbot_stub

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PASS_NAME = "前往神秘海域的通行证"


def run(coro):
    return asyncio.run(coro)


class GameRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.plugin, _ = astrbot_stub.load_plugin(Path(cls.tmp.name), {})
        cls.plugin.fishing_service.stop_auto_fishing_task()
        cls.templates = cls.plugin.item_template_repo
        cls.inventory = cls.plugin.inventory_repo

    @classmethod
    def tearDownClass(cls):
        run(cls.plugin.terminate())
        cls.tmp.cleanup()

    _next_uid = 2000

    def new_user(self, coins=0):
        GameRuleTests._next_uid += 1
        uid = str(GameRuleTests._next_uid)
        self.plugin.user_service.register(uid, f"玩家{uid}")
        user = self.plugin.user_repo.get_by_id(uid)
        user.coins = coins
        self.plugin.user_repo.update(user)
        return uid

    def coins(self, uid):
        return self.plugin.user_repo.get_by_id(uid).coins

    def shop_item(self, name):
        for item in self.plugin.shop_repo.get_shop_items(1):
            if item["name"] == name:
                return item["item_id"]
        raise AssertionError(name)

    def template_id(self, getter, name, field):
        return next(getattr(t, field) for t in getter() if t.name == name)

    def give_and_equip_rod(self, uid, name):
        rod_id = self.template_id(self.templates.get_all_rods, name, "rod_id")
        self.plugin.user_service.add_item_to_user_inventory(uid, "rod", rod_id, 1)
        instance = max(self.inventory.get_user_rod_instances(uid), key=lambda r: r.rod_instance_id)
        result = self.plugin.inventory_service.equip_item(uid, instance.rod_instance_id, "rod")
        self.assertTrue(result["success"], result)

    def pass_count(self, uid):
        pass_id = self.template_id(self.templates.get_all_items, PASS_NAME, "item_id")
        return self.inventory.get_user_item_inventory(uid).get(pass_id, 0)

    # 1. 买鱼竿再卖给系统不能赚钱
    def test_shop_rod_resale_is_not_profitable(self):
        uid = self.new_user(coins=5000)
        result = self.plugin.shop_service.purchase_item(uid, self.shop_item("新手木竿"), 10)
        self.assertTrue(result["success"], result)
        self.assertEqual(self.coins(uid), 4500)
        # 送的那根已装备，不会被一起卖掉
        self.plugin.inventory_service.sell_all_rods(uid)
        self.assertEqual(self.coins(uid), 4750)

    # 2. 卡池的金币奖励低于单抽价格，每日补给池有内容
    def test_gacha_coin_rewards_are_below_cost(self):
        for pool in self.plugin.gacha_repo.get_all_pools():
            items = self.plugin.gacha_repo.get_pool_items(pool.gacha_pool_id)
            self.assertTrue(items, pool.name)
            for item in items:
                if item.item_type == "coins" and pool.cost_coins:
                    self.assertLess(item.quantity, pool.cost_coins, pool.name)

    def test_daily_supply_is_once_per_day_without_draw_history(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import date
        from unittest.mock import patch

        uid = self.new_user()
        gacha = self.plugin.gacha_service
        pool_id = gacha.get_daily_free_pool().gacha_pool_id
        with patch(f"{PLUGIN_DIR.name}.core.services.gacha_service.get_today", return_value=date(2026, 11, 18)):
            self.assertFalse(gacha.perform_draw(uid, pool_id, 10)["success"])
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: gacha.perform_draw(uid, pool_id), range(2)))
            self.assertEqual(sum(result["success"] for result in results), 1)
        with patch(f"{PLUGIN_DIR.name}.core.services.gacha_service.get_today", return_value=date(2026, 11, 19)):
            with patch.object(gacha, "_grant_reward", side_effect=RuntimeError("reward failed")):
                with self.assertRaisesRegex(RuntimeError, "reward failed"):
                    gacha.perform_draw(uid, pool_id)
            self.assertTrue(gacha.perform_draw(uid, pool_id)["success"])
        with sqlite3.connect(self.plugin.gacha_repo.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT gacha_pool_id, claim_date FROM daily_supply_claims WHERE user_id = ?", (uid,)).fetchall(),
                [(pool_id, "2026-11-19")],
            )

    def test_sign_in_rolls_back_and_only_one_concurrent_claim_credits_coins(self):
        uid = self.new_user(coins=100)
        user_service = self.plugin.user_service
        with patch.object(self.plugin.log_repo, "add_check_in", side_effect=RuntimeError("check-in failed")):
            with self.assertRaisesRegex(RuntimeError, "check-in failed"):
                user_service.daily_sign_in(uid)
        self.assertEqual(self.coins(uid), 100)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(user_service.daily_sign_in, (uid, uid)))
        success, = [result for result in results if result["success"]]
        self.assertEqual(self.coins(uid), 100 + success["coins_reward"] + success["bonus_coins"])

    def test_paid_draw_rolls_back_currency_and_previously_granted_rewards(self):
        uid = self.new_user(coins=100_000)
        pool = next(pool for pool in self.plugin.gacha_repo.get_all_pools() if pool.cost_coins)
        gacha = self.plugin.gacha_service
        original = gacha._grant_reward
        grants = 0

        def fail_after_first(*args):
            nonlocal grants
            grants += 1
            if grants == 2:
                raise RuntimeError("reward failed")
            return original(*args)

        before = self.plugin.user_service.get_user_inventory_for_admin(uid)
        with patch.object(gacha, "_grant_reward", side_effect=fail_after_first):
            with self.assertRaisesRegex(RuntimeError, "reward failed"):
                gacha.perform_draw(uid, pool.gacha_pool_id, 10)
        self.assertEqual(grants, 2)
        self.assertEqual(self.coins(uid), 100_000)
        self.assertEqual(self.plugin.user_service.get_user_inventory_for_admin(uid), before)

    def test_shop_rolls_back_items_coins_and_stock_on_record_failure(self):
        uid = self.new_user(coins=1000)
        item_id = self.shop_item("新手木竿")
        shop = self.plugin.shop_repo
        stock_sold = shop.get_shop_item_by_id(item_id)["stock_sold"]
        with patch.object(shop, "add_purchase_record", side_effect=RuntimeError("record failed")):
            with self.assertRaisesRegex(RuntimeError, "record failed"):
                self.plugin.shop_service.purchase_item(uid, item_id, 2)
        self.assertEqual(self.coins(uid), 1000)
        self.assertEqual(len(self.inventory.get_user_rod_instances(uid)), 1)
        self.assertEqual(shop.get_shop_item_by_id(item_id)["stock_sold"], stock_sold)

    def test_shop_combines_coin_choice_and_both_fish_qualities_and_grants_all_equipment(self):
        uid = self.new_user(coins=1000)
        fish_id = self.templates.get_all_fish()[0].fish_id
        rod_id = self.templates.get_all_rods()[0].rod_id
        shop = self.plugin.shop_repo
        offer_id = shop.create_shop_item(1, {"name": "品质兑换测试"})["item_id"]
        self.addCleanup(shop.delete_shop_item, offer_id)
        for row in (
            {"cost_type": "fish", "cost_item_id": fish_id, "cost_amount": 1, "quality_level": 0},
            {"cost_type": "fish", "cost_item_id": fish_id, "cost_amount": 1, "quality_level": 1},
            {"cost_type": "coins", "cost_amount": 10, "group_id": 1, "cost_relation": "or"},
            {"cost_type": "rod", "cost_item_id": rod_id, "cost_amount": 1, "group_id": 1, "cost_relation": "or"},
        ):
            shop.add_item_cost(offer_id, row)
        shop.add_item_reward(offer_id, {"reward_type": "rod", "reward_item_id": rod_id, "reward_quantity": 2})
        self.inventory.add_fish_to_inventory(uid, fish_id, 1, 0)
        self.inventory.add_fish_to_aquarium(uid, fish_id, 1, 1)
        result = self.plugin.shop_service.purchase_item(uid, offer_id)
        self.assertTrue(result["success"], result)
        self.assertEqual(self.coins(uid), 990)
        self.assertEqual(len(self.inventory.get_user_rod_instances(uid)), 3)
        self.assertEqual(self.inventory.get_fish_inventory(uid), [])
        self.assertEqual(self.inventory.get_aquarium_inventory(uid), [])

    def test_shop_can_choose_a_fish_exchange_to_make_room_in_full_aquarium(self):
        uid = self.new_user(coins=100)
        source, reward = self.templates.get_all_fish()[:2]
        user = self.plugin.user_repo.get_by_id(uid)
        user.aquarium_capacity = 1
        self.plugin.user_repo.update(user)
        self.inventory.add_fish_to_aquarium(uid, source.fish_id, 1)
        shop = self.plugin.shop_repo
        offer = shop.create_shop_item(1, {"name": "容量兑换测试"})["item_id"]
        self.addCleanup(shop.delete_shop_item, offer)
        shop.add_item_cost(offer, {"cost_type": "coins", "cost_amount": 10, "group_id": 1, "cost_relation": "or"})
        shop.add_item_cost(offer, {"cost_type": "fish", "cost_item_id": source.fish_id, "cost_amount": 1, "group_id": 1, "cost_relation": "or"})
        shop.add_item_reward(offer, {"reward_type": "fish", "reward_item_id": reward.fish_id, "reward_quantity": 1})
        result = self.plugin.shop_service.purchase_item(uid, offer)
        self.assertTrue(result["success"], result)
        self.assertEqual(self.coins(uid), 100)
        fish, = self.inventory.get_aquarium_inventory(uid)
        self.assertEqual((fish.fish_id, fish.quantity), (reward.fish_id, 1))

    def test_market_failure_rolls_back_then_only_one_buyer_can_settle(self):
        seller = self.new_user(coins=100)
        buyers = [self.new_user(coins=100) for _ in range(2)]
        item = self.templates.get_all_items()[0]
        self.inventory.update_item_quantity(seller, item.item_id, 1)
        service = self.plugin.market_service
        self.assertTrue(service.put_item_on_sale(seller, "item", item.item_id, 50)["success"])
        seller_after_fee = 100 - int(50 * service.config["market"]["listing_tax_rate"])
        listing = next(row for row in self.plugin.market_repo.get_all_listings()[0] if row.user_id == seller)
        with patch.object(self.plugin.market_repo, "remove_listing", side_effect=RuntimeError("listing failed")):
            with self.assertRaisesRegex(RuntimeError, "listing failed"):
                service.buy_market_item(buyers[0], listing.market_id)
        self.assertEqual(self.coins(seller), seller_after_fee)
        self.assertEqual([self.coins(buyer) for buyer in buyers], [100, 100])
        self.assertEqual(self.inventory.get_user_item_inventory(buyers[0]), {})
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda buyer: service.buy_market_item(buyer, listing.market_id), buyers))
        self.assertEqual(sum(bool(result["success"]) for result in results), 1)
        self.assertEqual(self.coins(seller), seller_after_fee + 50)
        self.assertEqual(sorted(self.coins(buyer) for buyer in buyers), [50, 100])
        self.assertEqual(sum(self.inventory.get_user_item_inventory(buyer).get(item.item_id, 0) for buyer in buyers), 1)

    def test_market_expiration_prevents_purchase_and_returns_inventory(self):
        from datetime import timedelta
        from importlib import import_module

        market_module = import_module(f"{PLUGIN_DIR.name}.core.services.market_service")
        seller = self.new_user(coins=100)
        buyer = self.new_user(coins=100)
        item = self.templates.get_all_items()[0]
        self.inventory.update_item_quantity(seller, item.item_id, 1)
        service = self.plugin.market_service
        with patch.object(market_module, "get_now", return_value=market_module.get_now() - timedelta(days=6)):
            self.assertTrue(service.put_item_on_sale(seller, "item", item.item_id, 50)["success"])
        listing = next(row for row in self.plugin.market_repo.get_all_listings()[0] if row.user_id == seller)
        result = service.buy_market_item(buyer, listing.market_id)
        self.assertFalse(result["success"])
        self.assertIn("过期", result["message"])
        self.assertEqual(self.coins(buyer), 100)
        self.assertEqual(self.inventory.get_user_item_inventory(seller)[item.item_id], 1)
        self.assertIsNone(self.plugin.market_repo.get_listing_by_id(listing.market_id))

    def test_aquarium_transfer_does_not_lose_fish_and_respects_pond_capacity(self):
        uid = self.new_user()
        fish = self.templates.get_all_fish()[0]
        user = self.plugin.user_repo.get_by_id(uid)
        user.fish_pond_capacity = 2
        self.plugin.user_repo.update(user)
        self.inventory.add_fish_to_inventory(uid, fish.fish_id, 2, 1)
        service = self.plugin.aquarium_service
        with patch.object(self.inventory, "add_fish_to_aquarium", side_effect=RuntimeError("transfer failed")):
            with self.assertRaisesRegex(RuntimeError, "transfer failed"):
                service.add_fish_to_aquarium(uid, fish.fish_id, 1, 1)
        self.assertEqual(self.inventory.get_fish_inventory(uid)[0].quantity, 2)
        self.assertTrue(service.add_fish_to_aquarium(uid, fish.fish_id, 1, 1)["success"])
        self.inventory.add_fish_to_inventory(uid, fish.fish_id, 1, 0)
        self.assertFalse(service.remove_fish_from_aquarium(uid, fish.fish_id, 1, 1)["success"])
        self.assertEqual(self.inventory.get_aquarium_inventory(uid)[0].quantity, 1)

    def test_manual_and_auto_cast_share_cooldown_and_charge_first_disposable_bait(self):
        uid = self.new_user(coins=100)
        bait = next(bait for bait in self.templates.get_all_baits() if not bait.duration_minutes and not bait.required_rod_rarity)
        self.inventory.update_bait_quantity(uid, bait.bait_id, 2)
        self.plugin.user_repo.set_auto_fishing_enabled(uid, True)
        with patch(f"{PLUGIN_DIR.name}.core.services.fishing_service.random.random", return_value=0.9999):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda auto: self.plugin.fishing_service.go_fish(uid, auto=auto), (False, True)))
        self.assertEqual(sum("fishing_cost" in result for result in results), 1)
        self.assertEqual(self.coins(uid), 90)
        self.assertEqual(self.inventory.get_user_bait_inventory(uid)[bait.bait_id], 1)

    def test_multiple_catches_update_pokedex_count_and_total_weight(self):
        from importlib import import_module

        get_now = import_module(f"{PLUGIN_DIR.name}.core.utils").get_now
        uid = self.new_user(coins=100)
        fish = self.templates.get_all_fish()[0]
        self.assertTrue(self.inventory.settle_fishing_catch(
            user_id=uid, fish_id=fish.fish_id, total_catches=3, quality_level=0,
            weight=100, earned_value=fish.base_value * 3, fishing_cost=10,
            fish_pond_capacity=480, timestamp=get_now(),
        ))
        user = self.plugin.user_repo.get_by_id(uid)
        stat = self.plugin.log_repo.get_user_fish_stat(uid, fish.fish_id)
        self.assertEqual((user.total_fishing_count, user.total_weight_caught), (3, 300))
        self.assertEqual((stat.total_caught, stat.total_weight, stat.max_weight, stat.min_weight), (3, 300, 100, 100))

    # 无消耗的拟饵挂上后一直生效，不扣数量
    def test_permanent_lure_is_not_consumed(self):
        uid = self.new_user(coins=1000)
        self.give_and_equip_rod(uid, "竹制鱼竿")
        lure = next(b for b in self.templates.get_all_baits() if b.name == "亮片拟饵")
        self.assertFalse(lure.is_consumable)
        self.assertEqual(lure.cost, 2000)
        self.inventory.update_bait_quantity(uid, lure.bait_id, 1)
        # 没挂鱼饵时自动选中拟饵，同样不扣
        self.assertIn("fishing_cost", self.plugin.fishing_service.go_fish(uid))
        self.assertTrue(self.plugin.inventory_service.use_bait(uid, lure.bait_id)["success"])
        for _ in range(5):
            self.assertIn("fishing_cost", self.plugin.fishing_service.go_fish(uid))
        self.assertEqual(self.inventory.get_user_bait_inventory(uid)[lure.bait_id], 1)
        self.assertEqual(self.plugin.user_repo.get_by_id(uid).current_bait_id, lure.bait_id)

    # 鱼塘满了先放生价值最低的鱼，包括刚钓到的
    def test_full_pond_releases_cheapest_fish_first(self):
        from importlib import import_module

        get_now = import_module(f"{PLUGIN_DIR.name}.core.utils").get_now
        uid = self.new_user(coins=100)
        fishes = sorted(self.templates.get_all_fish(), key=lambda f: f.base_value)
        cheap, mid, dear = fishes[0], fishes[len(fishes) // 2], fishes[-1]
        self.assertLess(cheap.base_value, mid.base_value)
        self.assertLess(mid.base_value, dear.base_value)
        self.inventory.add_fish_to_inventory(uid, dear.fish_id, 2, 0)
        self.inventory.add_fish_to_inventory(uid, cheap.fish_id, 1, 0)

        def settle(fish):
            return self.inventory.settle_fishing_catch(
                user_id=uid, fish_id=fish.fish_id, total_catches=1, quality_level=0, weight=10,
                earned_value=0, fishing_cost=0, fish_pond_capacity=3, timestamp=get_now(),
            )

        def pond():
            return {(f.fish_id, f.quality_level): f.quantity for f in self.inventory.get_fish_inventory(uid)}

        released = settle(mid)["released"]
        self.assertEqual([(r["fish_id"], r["quantity"]) for r in released], [(cheap.fish_id, 1)])
        self.assertEqual(pond(), {(dear.fish_id, 0): 2, (mid.fish_id, 0): 1})
        # 刚钓到的最便宜，就放生刚钓到的
        released = settle(cheap)["released"]
        self.assertEqual([(r["fish_id"], r["quantity"]) for r in released], [(cheap.fish_id, 1)])
        self.assertEqual(pond(), {(dear.fish_id, 0): 2, (mid.fish_id, 0): 1})

    # 自动钓鱼遇到需要玩家处理的情况会推送提醒；鱼塘满了只提醒一次
    def test_auto_fishing_pushes_notices_to_player(self):
        fs = self.plugin.fishing_service
        sent = []
        old_notifier = fs._notifier
        fs.register_notifier(lambda user_id, message: sent.append((user_id, message)))
        try:
            broke = self.new_user(coins=0)
            self.plugin.user_repo.set_auto_fishing_enabled(broke, True)
            fs._process_auto_fishing_user(broke)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], broke)
            self.assertIn("自动钓鱼已关闭", sent[0][1])
            self.assertFalse(self.plugin.user_repo.get_by_id(broke).auto_fishing_enabled)

            sent.clear()
            uid = self.new_user(coins=100000)
            user = self.plugin.user_repo.get_by_id(uid)
            user.fish_pond_capacity = 1
            self.plugin.user_repo.update(user)
            dear = max(self.templates.get_all_fish(), key=lambda f: f.base_value)
            self.inventory.add_fish_to_inventory(uid, dear.fish_id, 1, 0)
            self.plugin.user_repo.set_auto_fishing_enabled(uid, True)
            with patch.object(fs, "get_cooldown_seconds", return_value=0), \
                    patch(f"{PLUGIN_DIR.name}.core.services.fishing_service.random.random", return_value=0.0):
                for _ in range(3):
                    fs._process_auto_fishing_user(uid)
            pond_notices = [m for _, m in sent if "鱼塘满了" in m]
            self.assertEqual(len(pond_notices), 1, sent)
            self.assertEqual(self.inventory.get_fish_inventory(uid)[0].fish_id, dear.fish_id)
        finally:
            fs.register_notifier(old_notifier)

    # 开启自动钓鱼时记下会话，提醒发回这个会话，群里会 @ 玩家
    def test_auto_fishing_notice_goes_to_session_where_it_was_enabled(self):
        uid = self.new_user(coins=100)
        origin = "qq:GroupMessage:123"

        class Event:
            message_str = "自动钓鱼"
            unified_msg_origin = origin

            def get_sender_id(self):
                return uid

            def plain_result(self, text):
                return text

        reply = run(self._collect(self.plugin.fishing_handlers.auto_fish(Event())))[0]
        self.assertIn("在这里提醒你", reply)
        self.assertEqual(self.plugin.user_repo.get_notify_origin(uid), origin)

        async def push_from_worker_thread():
            self.plugin._loop = asyncio.get_running_loop()
            await asyncio.to_thread(self.plugin._push_to_player, uid, "鱼竿坏了")
            for _ in range(50):
                await asyncio.sleep(0.01)
                if getattr(self.plugin.context, "sent_messages", None):
                    break

        run(push_from_worker_thread())
        self.assertEqual(self.plugin.context.sent_messages[-1], (origin, [("at", uid), ("text", " 鱼竿坏了")]))

    # 过期的效果记录（如每天一条的区域通行证）会被清理
    def test_expired_buffs_are_cleaned_up(self):
        from datetime import timedelta
        from importlib import import_module

        UserBuff = import_module(f"{PLUGIN_DIR.name}.core.domain.models").UserBuff
        get_now = import_module(f"{PLUGIN_DIR.name}.core.utils").get_now
        uid = self.new_user()
        now = get_now().replace(tzinfo=None)
        for buff_type, expires in (("ZONE_PASS:3", now - timedelta(days=2)), ("ZONE_PASS:3", now + timedelta(hours=1))):
            self.plugin.buff_repo.add(UserBuff(id=None, user_id=uid, buff_type=buff_type, payload=None,
                                               started_at=now - timedelta(days=3), expires_at=expires))
        self.plugin.fishing_service.cleanup_expired_buffs(force=True)
        with self.plugin.database.get_connection() as conn:
            rows = conn.execute("SELECT expires_at FROM user_buffs WHERE user_id = ?", (uid,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(self.plugin.buff_repo.get_active_by_user_and_type(uid, "ZONE_PASS:3"))

    def test_electric_fishing_preserves_high_quality_and_total_fish_count(self):
        victim = self.new_user(coins=100)
        thief = self.new_user(coins=100)
        fish = next(fish for fish in self.templates.get_all_fish() if fish.rarity < 5)
        self.inventory.add_fish_to_inventory(victim, fish.fish_id, 100, 1)
        with patch(f"{PLUGIN_DIR.name}.core.services.game_mechanics_service.random.random", return_value=0.1):
            result = self.plugin.game_mechanics_service.electric_fish(thief, victim)
        self.assertTrue(result["success"], result)
        caught, = self.inventory.get_fish_inventory(thief)
        remaining, = self.inventory.get_fish_inventory(victim)
        self.assertEqual((caught.quality_level, remaining.quality_level), (1, 1))
        self.assertEqual(caught.quantity + remaining.quantity, 100)

    def test_open_all_money_bags_keeps_invalid_stack_and_consumes_working_ones(self):
        uid = self.new_user(coins=100)
        bag = next(item for item in self.templates.get_all_items() if item.effect_type == "ADD_COINS")
        self.inventory.update_item_quantity(uid, bag.item_id, 2)
        getter = self.templates.get_item_by_id
        with patch.object(self.templates, "get_item_by_id", side_effect=lambda item_id: replace(getter(item_id), effect_payload="[]")):
            failed = self.plugin.inventory_service.open_all_money_bags(uid)
        self.assertFalse(failed["success"])
        self.assertEqual(self.inventory.get_user_item_inventory(uid)[bag.item_id], 2)
        self.assertEqual(self.coins(uid), 100)
        success = self.plugin.inventory_service.open_all_money_bags(uid)
        self.assertEqual(success["opened_bags"], 2)
        self.assertEqual(self.coins(uid), 100 + success["total_gained"])
        self.assertNotIn(bag.item_id, self.inventory.get_user_item_inventory(uid))

    def test_cast_item_only_consumes_for_casts_that_could_take_place(self):
        uid = self.new_user(coins=10)
        item = next(item for item in self.templates.get_all_items() if item.effect_type == "RESET_FISHING_COOLDOWN")
        self.inventory.update_item_quantity(uid, item.item_id, 2)
        with patch(f"{PLUGIN_DIR.name}.core.services.fishing_service.random.random", return_value=0.9999):
            result = self.plugin.inventory_service.use_item(uid, item.item_id, 2)
        self.assertEqual(result["quantity_used"], 1)
        self.assertEqual(self.inventory.get_user_item_inventory(uid)[item.item_id], 1)
        self.assertEqual(self.coins(uid), 0)

    def test_refinement_prefers_unrestricted_shield_and_keeps_main_equipment(self):
        uid = self.new_user(coins=1_000_000)
        template = next(rod for rod in self.templates.get_all_rods() if rod.rarity == 3)
        target = self.inventory.add_rod_instance(uid, template.rod_id, template.durability, 6)
        self.inventory.add_rod_instance(uid, template.rod_id, template.durability)
        shields = [item for item in self.templates.get_all_items() if item.effect_type == "REFINE_DESTRUCTION_SHIELD"]
        limited = next(item for item in shields if "max_rarity" in item.effect_payload and '"keep"' in item.effect_payload)
        unlimited = next(item for item in shields if "max_rarity" not in item.effect_payload and '"keep"' in item.effect_payload)
        self.inventory.update_item_quantity(uid, limited.item_id, 1)
        self.inventory.update_item_quantity(uid, unlimited.item_id, 1)
        original = self.templates.get_all_items

        def templates_with_null_limit():
            return [
                replace(item, effect_payload='{"mode":"keep","max_rarity":null}')
                if item.item_id == unlimited.item_id else item
                for item in original()
            ]

        service = self.plugin.inventory_service
        with (
            patch.object(self.templates, "get_all_items", side_effect=templates_with_null_limit),
            patch.object(service, "_determine_failure_type", return_value="destruction"),
            patch(f"{PLUGIN_DIR.name}.core.services.inventory_service.random.random", return_value=0.9999),
        ):
            result = service.refine(uid, target.rod_instance_id, "rod")
        self.assertTrue(result["failed"])
        self.assertFalse(result["destroyed"])
        self.assertEqual(self.inventory.get_user_rod_instance_by_id(uid, target.rod_instance_id).refine_level, 6)
        self.assertEqual(self.inventory.get_user_item_inventory(uid).get(limited.item_id), 1)
        self.assertNotIn(unlimited.item_id, self.inventory.get_user_item_inventory(uid))

    # 3. 区域二要 2 星鱼竿，区域三要 3 星鱼竿和通行证
    def test_zone_gates(self):
        service = self.plugin.fishing_service
        uid = self.new_user(coins=100000)
        result = service.set_user_fishing_zone(uid, 2)
        self.assertFalse(result["success"])
        self.assertIn("2 星", result["message"])
        self.give_and_equip_rod(uid, "竹制鱼竿")
        self.assertTrue(service.set_user_fishing_zone(uid, 2)["success"])

        self.assertIn("3 星", service.set_user_fishing_zone(uid, 3)["message"])
        self.give_and_equip_rod(uid, "碳素纤维竿")
        self.assertIn("通行证", service.set_user_fishing_zone(uid, 3)["message"])
        self.assertTrue(self.plugin.shop_service.purchase_item(uid, self.shop_item(PASS_NAME), 2)["success"])
        self.assertEqual(self.coins(uid), 96000)
        # 进入时不消耗
        self.assertTrue(service.set_user_fishing_zone(uid, 3)["success"])
        self.assertEqual(self.pass_count(uid), 2)
        self.assertFalse(service.set_user_fishing_zone(uid, 3)["success"])

    # 3. 通行证在当天第一次钓鱼时消耗，当天有效；没有通行证这一竿不钓也不扣钱
    def test_pass_is_used_once_per_day(self):
        service = self.plugin.fishing_service
        uid = self.new_user(coins=100000)
        self.give_and_equip_rod(uid, "碳素纤维竿")
        self.plugin.shop_service.purchase_item(uid, self.shop_item(PASS_NAME), 1)
        self.assertTrue(service.set_user_fishing_zone(uid, 3)["success"])

        first = service.go_fish(uid)
        self.assertIn("已使用 1 个", "".join(first.get("notices", [])))
        self.assertEqual(self.pass_count(uid), 0)
        for _ in range(3):
            self.assertFalse(service.go_fish(uid).get("zone_requirement_failed"))
        self.assertEqual(self.pass_count(uid), 0)

        # 到了第二天：标记过期，背包里没有通行证
        with self.plugin.buff_repo._get_connection() as conn:
            conn.execute("UPDATE user_buffs SET expires_at = '2000-01-01 00:00:00' WHERE user_id = ?", (uid,))
            conn.commit()
        coins = self.coins(uid)
        blocked = service.go_fish(uid)
        self.assertTrue(blocked["zone_requirement_failed"])
        self.assertEqual(self.coins(uid), coins)

        # 自动钓鱼遇到这种情况会回到新手港湾继续钓
        user = self.plugin.user_repo.get_by_id(uid)
        user.last_fishing_time = None
        user.auto_fishing_enabled = True
        self.plugin.user_repo.update(user)
        service._process_auto_fishing_user(uid)
        self.assertEqual(self.plugin.user_repo.get_by_id(uid).fishing_zone_id, 1)

    # 10. 新手木竿永久耐久，注册时免费送并装备
    def test_starter_rod(self):
        uid = self.new_user()
        rods = self.inventory.get_user_rod_instances(uid)
        self.assertEqual(len(rods), 1)
        self.assertTrue(rods[0].is_equipped)
        self.assertIsNone(rods[0].current_durability)
        self.assertEqual(self.inventory.get_user_equipped_rod(uid).rod_instance_id, rods[0].rod_instance_id)

    # 4. 区域三有 6 星以上的概率，星级越高越难出
    def test_zone_three_can_yield_mythic_fish(self):
        zone = self.inventory.get_zone_by_id(3)
        dist = zone.configs["rarity_distribution"]
        self.assertEqual(len(dist), 6)
        self.assertGreater(dist[5], 0)
        self.assertAlmostEqual(sum(dist), 1.0)
        picks = [self.plugin.fishing_service._get_random_high_rarity(zone) for _ in range(4000)]
        self.assertGreater(picks.count(6), picks.count(7))
        self.assertGreater(picks.count(7), picks.count(8))
        self.assertGreater(picks.count(8), 0)

    # 5. 没有稀有鱼配额
    def test_no_rare_fish_quota(self):
        with self.inventory._connection_manager.get_connection() as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(fishing_zones)")}
        self.assertNotIn("daily_rare_fish_quota", columns)
        self.assertNotIn("rare_fish_caught_today", columns)
        uid = self.new_user(coins=1000)
        result = self.plugin.fishing_service.go_fish(uid)
        self.assertNotIn("zone_requirement_failed", result)
        self.assertIn("message" if not result["success"] else "fish", result)

    # 6 与 12. 自动钓鱼按效率放慢；冷却倍率来自饰品属性而不是名字
    def test_cooldowns(self):
        service = self.plugin.fishing_service
        uid = self.new_user()
        self.assertEqual(service.get_cooldown_seconds(uid), 180)
        self.assertEqual(service.get_cooldown_seconds(uid, auto=True), 360)
        heart = self.template_id(self.templates.get_all_accessories, "海洋之心", "accessory_id")
        self.plugin.user_service.add_item_to_user_inventory(uid, "accessory", heart, 1)
        instance = self.inventory.get_user_accessory_instances(uid)[0]
        self.plugin.inventory_service.equip_item(uid, instance.accessory_instance_id, "accessory")
        self.assertEqual(service.get_cooldown_seconds(uid), 90)
        self.assertEqual(service.get_cooldown_seconds(uid, auto=True), 180)

    def test_sign_in(self):
        uid = self.new_user()
        result = self.plugin.user_service.daily_sign_in(uid)
        self.assertTrue(result["success"], result)
        self.assertIn("每日补给", result["message"])
        self.assertGreaterEqual(self.coins(uid), 100)

    # 8. 没有商品的商店默认关闭
    def test_empty_shops_are_closed(self):
        for shop in self.plugin.shop_repo.get_all_shops():
            has_items = bool(self.plugin.shop_repo.get_shop_items(shop["shop_id"]))
            self.assertEqual(bool(shop["is_active"]), has_items, shop["name"])

    # 9. 电鱼失败的罚款有上限
    def test_electric_fish_penalty_is_capped(self):
        mechanics = self.plugin.game_mechanics_service
        thief, victim = self.new_user(coins=1_000_000), self.new_user()
        self.inventory.add_fish_to_inventory(victim, 1, 150)
        mechanics.config["electric_fish"]["base_success_rate"] = 0.0
        try:
            result = mechanics.electric_fish(thief, victim)
        finally:
            mechanics.config["electric_fish"]["base_success_rate"] = 0.6
        self.assertFalse(result["success"])
        self.assertGreaterEqual(self.coins(thief), 1_000_000 - 5000)

    # 审计：装备类商品一次最多买 100 件，避免长时间占住数据库
    def test_equipment_purchase_is_capped(self):
        uid = self.new_user(coins=1_000_000)
        offer = self.shop_item("新手木竿")
        self.assertFalse(self.plugin.shop_service.purchase_item(uid, offer, 101)["success"])
        self.assertTrue(self.plugin.shop_service.purchase_item(uid, offer, 100)["success"])

    # 审计：重复签到要有回复；参数里的数字过大不会让指令没反应
    def test_command_replies(self):
        uid = self.new_user()

        class Event:
            def __init__(self, text):
                self.message_str = text

            def get_sender_id(self):
                return uid

            def plain_result(self, text):
                return text

        async def say(method, text):
            return [r async for r in getattr(self.plugin, method)(Event(text))]

        self.assertIn("签到成功", run(say("sign_in", "钓鱼签到"))[0])
        self.assertIn("已经签到过了", run(say("sign_in", "钓鱼签到"))[0])
        self.assertIn("数字太大", run(say("view_gacha_pool", "钓鱼卡池 99999999999999999999"))[0])

    # 审计：商店详情的限时显示按 UTC+8 解释，与购买校验一致
    def test_shop_detail_shows_time_window_in_utc8(self):
        uid = self.new_user()
        shop = self.plugin.shop_repo
        offer = shop.create_shop_item(1, {
            "name": "限时显示测试",
            "start_time": "2020-01-01T00:00:00Z",
            "end_time": "2099-01-01 08:00:00",
        })["item_id"]
        self.addCleanup(shop.delete_shop_item, offer)
        shop.add_item_cost(offer, {"cost_type": "coins", "cost_amount": 10})
        shop.add_item_reward(offer, {"reward_type": "bait", "reward_item_id": self.templates.get_all_baits()[0].bait_id, "reward_quantity": 1})

        class Event:
            message_str = "钓鱼商店 1"

            def get_sender_id(self):
                return uid

            def plain_result(self, text):
                return text

        text = "\n".join(run(self._collect(self.plugin.shop(Event()))))
        self.assertIn("限时显示测试", text)
        self.assertIn("开始: 01-01 08:00", text)
        self.assertNotIn("未开始", text)
        self.assertIn("结束: 01-01 08:00", text)
        self.assertNotIn("已结束", text)

    def test_timezone_setting_drives_all_time_checks(self):
        from datetime import datetime, timedelta
        utils = __import__(type(self.plugin.shop_service).__module__.rsplit(".", 2)[0] + ".utils", fromlist=["x"])
        self.addCleanup(utils.set_timezone, "Asia/Shanghai")
        self.assertEqual(utils.get_now().utcoffset(), timedelta(hours=8))
        moment = datetime(2030, 1, 1)
        self.assertEqual(utils.resolve_timezone("asia/shanghai").utcoffset(moment), timedelta(hours=8))
        self.assertEqual(utils.resolve_timezone("UTC+9").utcoffset(moment), timedelta(hours=9))
        self.assertEqual(utils.resolve_timezone("-05:30").utcoffset(moment), -timedelta(hours=5, minutes=30))
        self.assertIsNone(utils.resolve_timezone("火星/基地"))
        self.assertFalse(utils.set_timezone("火星/基地"))
        self.assertEqual(utils.get_now().utcoffset(), timedelta(hours=8))

        self.assertTrue(utils.set_timezone("UTC-5"))
        self.assertEqual(utils.get_now().utcoffset(), timedelta(hours=-5))
        parsed = self.plugin.shop_service._parse_datetime("2030-01-01 00:00")
        self.assertEqual(parsed.utcoffset(), timedelta(hours=-5))

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        plugin, _ = astrbot_stub.load_plugin(Path(tmp.name), {"game": {"timezone": "Asia/Tokyo"}})
        plugin.fishing_service.stop_auto_fishing_task()
        self.addCleanup(lambda: run(plugin.terminate()))
        self.assertEqual(utils.get_now().utcoffset(), timedelta(hours=9))

    # 审计：钓鱼商店购买 要校验商品确实属于所填的商店
    def test_shop_purchase_checks_the_given_shop_id(self):
        uid = self.new_user(coins=1000)
        shop = self.plugin.shop_repo
        offer = shop.create_shop_item(1, {"name": "商店校验测试"})["item_id"]
        self.addCleanup(shop.delete_shop_item, offer)
        shop.add_item_cost(offer, {"cost_type": "coins", "cost_amount": 10})
        shop.add_item_reward(offer, {"reward_type": "bait", "reward_item_id": self.templates.get_all_baits()[0].bait_id, "reward_quantity": 1})

        class Event:
            def __init__(self, text):
                self.message_str = text

            def get_sender_id(self):
                return uid

            def plain_result(self, text):
                return text

        other_shop = max(s["shop_id"] for s in shop.get_all_shops()) + 1
        reply = run(self._collect(self.plugin.buy_in_shop(Event(f"钓鱼商店购买 {other_shop} {offer}"))))[0]
        self.assertIn("没有此商品", reply)
        self.assertEqual(self.coins(uid), 1000)
        reply = run(self._collect(self.plugin.buy_in_shop(Event(f"钓鱼商店购买 1 {offer}"))))[0]
        self.assertEqual(self.coins(uid), 990, reply)

    def test_state_and_forwarded_backpack_render_their_information(self):
        from importlib import import_module
        from unittest.mock import AsyncMock, patch

        from PIL import ImageDraw

        uid = self.new_user()
        rod = next(rod for rod in self.templates.get_all_rods() if rod.name == "新手木竿")
        accessory = self.templates.get_all_accessories()[0]
        bait = next(bait for bait in self.templates.get_all_baits() if bait.name == "普通蚯蚓")
        item = self.templates.get_all_items()[0]
        for kind, item_id, quantity in (
            ("rod", rod.rod_id, 12), ("accessory", accessory.accessory_id, 1),
            ("bait", bait.bait_id, 5), ("item", item.item_id, 3),
        ):
            self.assertTrue(self.plugin.user_service.add_item_to_user_inventory(uid, kind, item_id, quantity)["success"])
        owned_accessory = self.inventory.get_user_accessory_instances(uid)[0]
        self.assertTrue(self.plugin.inventory_service.equip_item(uid, owned_accessory.accessory_instance_id, "accessory")["success"])
        self.assertTrue(self.plugin.inventory_service.use_bait(uid, bait.bait_id)["success"])

        class Event:
            def __init__(self, text):
                self.message_str = text

            def get_sender_id(self):
                return uid

            def get_self_id(self):
                return "123456"

            def get_platform_name(self):
                return "aiocqhttp"

            def plain_result(self, text):
                return text

            def chain_result(self, elements):
                return elements

        async def say(method, text):
            return [result async for result in method(Event(text))][0]

        text_calls = []
        draw_text = ImageDraw.ImageDraw.text

        def record_text(draw, xy, text, *args, **kwargs):
            text_calls.append(text)
            return draw_text(draw, xy, text, *args, **kwargs)

        state_draw = import_module(f"{PLUGIN_DIR.name}.draw.state")
        inventory_handlers = import_module(f"{PLUGIN_DIR.name}.handlers.inventory_handlers")
        with (
            patch.object(state_draw, "get_user_avatar", AsyncMock(return_value=None)),
            patch.object(inventory_handlers, "get_user_avatar", AsyncMock(return_value=None)),
            patch.object(ImageDraw.ImageDraw, "text", record_text),
        ):
            result = run(say(self.plugin.state, "钓鱼状态"))
            self.assertTrue(result[0].args[0].startswith(b"\x89PNG"))
            for expected in ("新手木竿", accessory.name, bait.name, "0 / 480", "下一档 1,000 条 · 20,000 金币"):
                self.assertIn(expected, "\n".join(text_calls))

            text_calls.clear()
            result = run(say(self.plugin.user_backpack, "钓鱼背包"))
            self.assertEqual(len(result), 1)
            nodes = result[0].args[0]
            self.assertEqual(len(nodes), 2)
            for node in nodes:
                self.assertEqual(node.kwargs["uin"], "123456")
                self.assertTrue(node.kwargs["content"][0].args[0].startswith(b"\x89PNG"))
            for expected in (accessory.name, f"ID: B{bait.bait_id}", f"ID: D{item.item_id}"):
                self.assertIn(expected, "\n".join(text_calls))
            for rod in self.plugin.inventory_service.get_user_rod_inventory(uid)["rods"]:
                self.assertIn(f"ID: {rod['display_code']}", text_calls)
            self.assertNotIn("页", "\n".join(text_calls))
            self.assertIn("查看全部物品", run(say(self.plugin.user_backpack, "钓鱼背包 2")))

    # 审计：指令写回玩家数据时不覆盖后台线程同时做的原子更新
    def test_user_update_keeps_concurrent_changes(self):
        from datetime import datetime
        uid = self.new_user(coins=1000)
        stale = self.plugin.user_repo.get_by_id(uid)
        # 后台自动钓鱼在这期间扣了一竿的钱
        fished_at = datetime(2030, 1, 1, 12, 0, 0)
        self.assertTrue(self.plugin.user_repo.record_failed_fishing(uid, 10, fished_at))
        stale.coins += 100
        stale.nickname = "新名字"
        self.plugin.user_repo.update(stale)
        fresh = self.plugin.user_repo.get_by_id(uid)
        self.assertEqual(fresh.coins, 1090)
        self.assertEqual(fresh.nickname, "新名字")
        self.assertEqual(fresh.last_fishing_time.replace(tzinfo=None), fished_at)
        # 同一个对象再次写回不会重复加钱
        self.plugin.user_repo.update(stale)
        self.assertEqual(self.plugin.user_repo.get_by_id(uid).coins, 1090)
        self.assertGreaterEqual(self.plugin.user_repo.get_by_id(uid).max_coins, 1090)

    # 审计：每日补给池发的道具都能用
    def test_daily_supply_items_can_be_used(self):
        uid = self.new_user(coins=10000)
        free_pool = self.plugin.gacha_service.get_daily_free_pool()
        pool = self.plugin.gacha_repo.get_pool_by_id(free_pool.gacha_pool_id)
        item_ids = [i.item_id for i in pool.items if i.item_type == "item"]
        self.assertTrue(item_ids)
        for item_id in item_ids:
            self.inventory.add_item_to_user(uid, item_id, 1)
            result = self.plugin.inventory_service.use_item(uid, item_id, 1)
            self.assertTrue(result["success"], result)
            self.assertEqual(self.inventory.get_user_item_inventory(uid).get(item_id, 0), 0)

    # 审计：面板移除鱼时按所选品质扣除
    def test_admin_removes_fish_of_selected_quality(self):
        uid = self.new_user()
        self.inventory.add_fish_to_inventory(uid, 1, 5, 1)
        self.inventory.add_fish_to_inventory(uid, 1, 1, 0)
        api = self.plugin.admin_api
        body = {"user_id": uid, "item_type": "fish", "item_id": 1, "quantity": 2, "quality_level": 1}
        run(api.call(api.user_inventory_remove, {}, body))
        held = {f.quality_level: f.quantity for f in self.inventory.get_fish_inventory(uid)}
        self.assertEqual(held, {0: 1, 1: 3})
        with self.assertRaises(Exception):
            run(api.call(api.user_inventory_remove, {}, {**body, "quantity": 9}))
        self.assertEqual({f.quality_level: f.quantity for f in self.inventory.get_fish_inventory(uid)}, held)

    # 审计：不支持合并转发的平台分成几张图发送，每张都不超出 Telegram 的尺寸限制
    def test_backpack_without_forward_is_split_into_images(self):
        from importlib import import_module
        from io import BytesIO
        from unittest.mock import AsyncMock, patch

        from PIL import Image

        uid = self.new_user()
        rod_id = self.template_id(self.templates.get_all_rods, "碳素纤维竿", "rod_id")
        self.plugin.user_service.add_item_to_user_inventory(uid, "rod", rod_id, 70)

        class Event:
            message_str = "钓鱼背包"

            def get_sender_id(self):
                return uid

            def get_platform_name(self):
                return "telegram"

            def chain_result(self, elements):
                return elements

        handlers = import_module(f"{PLUGIN_DIR.name}.handlers.inventory_handlers")
        with patch.object(handlers, "get_user_avatar", AsyncMock(return_value=None)):
            results = run(self._collect(handlers.user_backpack(self.plugin, Event())))
        self.assertGreater(len(results), 1)
        for chain in results:
            width, height = Image.open(BytesIO(chain[0].args[0])).size
            self.assertLessEqual(width + height, 10000)

    @staticmethod
    async def _collect(gen):
        return [r async for r in gen]

    # 审计：精炼说明里的指令都真实存在
    def test_refine_help_uses_real_commands(self):
        from importlib import import_module

        class Event:
            def plain_result(self, text):
                return text

        handlers = import_module(f"{PLUGIN_DIR.name}.handlers.inventory_handlers")
        text = run(self._collect(handlers.refine_help(self.plugin, Event())))[0]
        for wrong in ("/精炼鱼竿", "/精炼饰品", "出售所有会"):
            self.assertNotIn(wrong, text)
        self.assertIn("/钓鱼精炼 R", text)

    # 审计：图鉴页码超出范围时显示最近的一页
    def test_pokedex_page_is_clamped(self):
        from importlib import import_module
        from unittest.mock import AsyncMock, patch

        uid = self.new_user(coins=1000)
        with patch(f"{PLUGIN_DIR.name}.core.services.fishing_service.random.random", return_value=0.0):
            self.assertTrue(self.plugin.fishing_service.go_fish(uid)["success"])
        pages = []

        class Event:
            def __init__(self, text):
                self.message_str = text

            def get_sender_id(self):
                return uid

            def plain_result(self, text):
                return text

            def image_result(self, path):
                return path

        module = import_module(f"{PLUGIN_DIR.name}.handlers.fishing_handlers")
        draw = AsyncMock(side_effect=lambda *a, **k: pages.append(k["page"]))
        with patch.object(module, "draw_pokedex", draw):
            for text in ("钓鱼图鉴 0", "钓鱼图鉴 99999999999999999999", "钓鱼图鉴"):
                run(self._collect(self.plugin.fishing_handlers.fish_pokedex(Event(text))))
        self.assertEqual(pages, [1, 1, 1])

    # 10. 除了新手木竿，内置鱼竿都有耐久
    def test_rod_durability(self):
        for rod in self.templates.get_all_rods():
            if rod.name == "新手木竿":
                self.assertIsNone(rod.durability)
            else:
                self.assertGreater(rod.durability or 0, 0, rod.name)


class UpgradeMigrationTests(unittest.TestCase):
    """已有的 1.0.0 库升级后内置内容换成新数值，管理员改过的不动。"""

    def setUp(self):
        astrbot_stub.install(Path(tempfile.mkdtemp()))
        import importlib
        import sys
        sys.path.insert(0, str(PLUGIN_DIR.parent))
        self.migration = importlib.import_module(f"{PLUGIN_DIR.name}.core.database.migration")
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Path(self.tmp.name) / "fish.db"
        self.migrations_dir = PLUGIN_DIR / "core" / "database" / "migrations"

    def tearDown(self):
        self.tmp.cleanup()

    def test_upgrade_from_first_schema(self):
        only_first = Path(self.tmp.name) / "m1"
        only_first.mkdir()
        shutil.copy(self.migrations_dir / "001_initial_schema.py", only_first)
        self.migration.run_migrations(str(self.db), str(only_first))

        conn = sqlite3.connect(self.db)
        conn.executescript(f"""
            INSERT INTO rods (rod_id, name, rarity, source, durability) VALUES (1, '新手木竿', 1, 'shop', NULL),
                (5, '海神之赐', 5, 'gacha', NULL), (6, '自定义竿', 2, 'shop', NULL);
            INSERT INTO users (user_id, nickname) VALUES ('u', 'u'), ('v', 'v');
            INSERT INTO user_rods (user_id, rod_id, refine_level) VALUES ('u', 1, 2), ('u', 5, 10);
            INSERT INTO items (item_id, name, rarity, effect_description) VALUES (5, '{PASS_NAME}', 5, '进入特定钓鱼区域时自动消耗。');
            INSERT INTO items (item_id, name, rarity, is_consumable, effect_type) VALUES (2, '幸运药水', 3, 0, 'RARE_FISH_BOOST');
            INSERT INTO baits (bait_id, name, rarity) VALUES (1, '普通蚯蚓', 1);
            INSERT INTO baits (bait_id, name, rarity, cost, is_consumable) VALUES (5, '亮片拟饵', 2, 50, 0), (12, '大师拟饵', 4, 3000, 0);
            INSERT INTO accessories (accessory_id, name, rarity) VALUES (4, '海洋之心', 5);
            INSERT INTO gacha_pools (gacha_pool_id, name, cost_coins) VALUES (1, '稀有鱼竿池', 5000), (2, '珍贵饰品池', 10000), (3, '每日补给池', 0);
            INSERT INTO gacha_pool_items (gacha_pool_id, item_type, item_id, quantity, weight) VALUES
                (1, 'coins', 0, 10000, 57), (2, 'coins', 0, 15000, 80);
            INSERT INTO shops (shop_id, name) VALUES (1, '海鸥港杂货铺'), (2, '七海珍宝阁');
            INSERT INTO shop_items (item_id, shop_id, name) VALUES (90, 1, '亮片拟饵'), (91, 1, '大师拟饵');
            INSERT INTO shop_item_costs (item_id, cost_type, cost_amount) VALUES (90, 'coins', 50), (91, 'coins', 3000);
            INSERT INTO shop_item_rewards (item_id, reward_type, reward_item_id) VALUES (90, 'bait', 5), (91, 'bait', 12);
        """)
        conn.commit()
        conn.close()

        self.migration.run_migrations(str(self.db), str(self.migrations_dir))
        conn = sqlite3.connect(self.db)
        q = lambda sql, *a: conn.execute(sql, a).fetchall()
        self.assertEqual(q("SELECT version FROM schema_version")[0][0], 5)
        self.assertEqual(q("SELECT is_consumable FROM items WHERE name = '幸运药水'")[0][0], 1)
        # 无消耗拟饵涨价，管理员改过价格的不动
        self.assertEqual(dict(q("SELECT name, cost FROM baits WHERE is_consumable = 0")), {"亮片拟饵": 2000, "大师拟饵": 3000})
        self.assertEqual(dict(q("SELECT item_id, cost_amount FROM shop_item_costs WHERE item_id IN (90, 91)")), {90: 2000, 91: 3000})
        self.assertEqual(q("SELECT description FROM fishing_zones WHERE id = 1")[0][0], "以1～2星鱼为主，偶尔能钓到3星鱼，4星鱼概率很低。")
        self.assertEqual(q("SELECT COUNT(*) FROM user_notify_targets")[0][0], 0)
        self.assertEqual(dict(q("SELECT name, durability FROM rods")), {"新手木竿": None, "海神之赐": 3000, "自定义竿": None})
        self.assertEqual(sorted(q("SELECT rod_id, current_durability FROM user_rods WHERE user_id = 'u'")), [(1, None), (5, None)])
        self.assertEqual(q("SELECT quantity FROM gacha_pool_items WHERE gacha_pool_id = 1")[0][0], 2000)
        # 管理员改过的数量不动
        self.assertEqual(q("SELECT quantity FROM gacha_pool_items WHERE gacha_pool_id = 2")[0][0], 15000)
        self.assertEqual(len(q("SELECT 1 FROM gacha_pool_items WHERE gacha_pool_id = 3")), 2)
        self.assertEqual(q("SELECT cooldown_modifier FROM accessories WHERE name = '海洋之心'")[0][0], 0.5)
        self.assertEqual(q("SELECT is_active FROM shops WHERE shop_id = 2")[0][0], 0)
        offer = q("SELECT item_id FROM shop_items WHERE shop_id = 1 AND name = ?", PASS_NAME)
        self.assertEqual(len(offer), 1)
        self.assertEqual(q("SELECT cost_amount FROM shop_item_costs WHERE item_id = ?", offer[0][0])[0][0], 2000)
        zones = {r[0]: r[1:] for r in q("SELECT id, required_rod_rarity, requires_pass, required_item_id, configs, fishing_cost FROM fishing_zones")}
        self.assertEqual(zones[2][0], 2)
        self.assertEqual(zones[2][4], 50)
        self.assertEqual(zones[3][:3], (3, 1, 5))
        self.assertIn("0.48", zones[3][3])
        self.assertEqual(zones[3][4], 120)
        # 没有新手木竿的玩家补发一根并装备
        given = q("SELECT rod_instance_id, current_durability, is_equipped FROM user_rods WHERE user_id = 'v'")
        self.assertEqual([(g[1], g[2]) for g in given], [(None, 1)])
        self.assertEqual(q("SELECT equipped_rod_instance_id FROM users WHERE user_id = 'v'")[0][0], given[0][0])
        self.assertEqual(q("SELECT COUNT(*) FROM db_meta WHERE key = 'daily_reset_at'")[0][0], 0)
        conn.close()

    def test_database_from_1_0_0_is_upgraded_with_backup(self):
        old = Path(self.tmp.name) / "m100"
        old.mkdir()
        shutil.copy(PLUGIN_DIR / "tests" / "fixtures" / "schema_1_0_0.py", old / "001_initial_schema.py")
        for name in ("002_rule_adjustments.py", "003_economy_tuning.py"):
            shutil.copy(self.migrations_dir / name, old)
        self.migration.run_migrations(str(self.db), str(old))

        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT value FROM db_meta WHERE key = 'schema'").fetchone()[0], "fishing-1.0")
        conn.executescript("""
            INSERT INTO users (user_id, nickname, coins, premium_currency, current_title_id) VALUES ('u', '老玩家', 12345, 99, 1);
            INSERT INTO titles (title_id, name, description) VALUES (1, '钓鱼佬', '');
            INSERT INTO user_titles (user_id, title_id) VALUES ('u', 1);
            INSERT INTO fish (fish_id, name, rarity, base_value, min_weight, max_weight) VALUES (1, '小鱼', 1, 10, 1, 2);
            INSERT INTO user_fish_inventory (user_id, fish_id, quality_level, quantity) VALUES ('u', 1, 1, 7);
            INSERT INTO fishing_records (user_id, fish_id, weight, value) VALUES ('u', 1, 1, 10);
            INSERT INTO gacha_pools (gacha_pool_id, name, cost_coins, cost_premium_currency) VALUES
                (3, '每日补给池', 0, 0), (4, '钻石池', 0, 5), (5, '混合池', 100, 5);
            INSERT INTO gacha_pool_items (gacha_pool_id, item_type, item_id, quantity, weight) VALUES
                (3, 'coins', 0, 10, 1), (4, 'coins', 0, 10, 1), (5, 'coins', 0, 10, 1), (5, 'premium_currency', 0, 3, 1);
            INSERT INTO gacha_records (user_id, gacha_pool_id, item_type, item_id, item_name, timestamp) VALUES
                ('u', 3, 'coins', 0, '金币', '2026-11-16 09:00:00'), ('u', 3, 'coins', 0, '金币', '2026-11-17 21:00:00'),
                ('u', 5, 'coins', 0, '金币', '2026-11-17 21:00:00');
            INSERT INTO shops (shop_id, name) VALUES (9, '测试店');
            INSERT INTO shop_items (item_id, shop_id, name, is_active) VALUES (80, 9, '钻石礼包', 1), (81, 9, '金币礼包', 1);
            INSERT INTO shop_item_costs (item_id, cost_type, cost_amount) VALUES (80, 'premium', 10), (81, 'coins', 10);
        """)
        conn.commit()
        conn.close()

        self.migration.run_migrations(str(self.db), str(self.migrations_dir))
        backups = list(Path(self.tmp.name).glob("fish.db.bak-1.0.0-*"))
        self.assertEqual(len(backups), 1)
        conn = sqlite3.connect(self.db)
        q = lambda sql, *a: conn.execute(sql, a).fetchall()
        self.assertEqual(q("SELECT value FROM db_meta WHERE key = 'schema'")[0][0], "fishing-1.0.1")
        self.assertEqual(q("SELECT version FROM schema_version")[0][0], 5)
        tables = {r[0] for r in q("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse(tables & {"titles", "user_titles", "user_achievement_progress", "fishing_records", "gacha_records"})
        self.assertFalse({"premium_currency", "current_title_id"} & {r[1] for r in q("PRAGMA table_info(users)")})
        self.assertNotIn("cost_premium_currency", {r[1] for r in q("PRAGMA table_info(gacha_pools)")})
        self.assertNotIn("cost_premium", {r[1] for r in q("PRAGMA table_info(aquarium_upgrades)")})
        # 玩家数据保留
        self.assertEqual(q("SELECT nickname, coins FROM users"), [("老玩家", 12345)])
        self.assertEqual(q("SELECT quality_level, quantity FROM user_fish_inventory"), [(1, 7)])
        # 每日补给只留最近一次领取日期
        self.assertEqual(q("SELECT user_id, gacha_pool_id, claim_date FROM daily_supply_claims"), [("u", 3, "2026-11-17")])
        # 只收高级货币的卡池删除，其他卡池去掉高级货币奖励
        self.assertEqual([r[0] for r in q("SELECT gacha_pool_id FROM gacha_pools ORDER BY gacha_pool_id")], [3, 5])
        self.assertEqual(q("SELECT COUNT(*) FROM gacha_pool_items WHERE item_type = 'premium_currency'")[0][0], 0)
        self.assertEqual(dict(q("SELECT item_id, is_active FROM shop_items WHERE shop_id = 9")), {80: 0, 81: 1})
        self.assertEqual(q("SELECT COUNT(*) FROM shop_item_costs WHERE cost_type = 'premium'")[0][0], 0)
        conn.close()

        # 再次启动不会重复升级或备份
        self.migration.run_migrations(str(self.db), str(self.migrations_dir))
        self.assertEqual(len(list(Path(self.tmp.name).glob("fish.db.bak-*"))), 1)

        # 升级后的库能被插件正常加载使用
        data_root = Path(self.tmp.name) / "root"
        plugin_db = data_root / "plugin_data" / PLUGIN_DIR.name / "fish.db"
        plugin_db.parent.mkdir(parents=True)
        with sqlite3.connect(self.db) as src, sqlite3.connect(plugin_db) as dst:
            src.backup(dst)
        dst.close()
        src.close()
        import importlib
        main_module = importlib.import_module(f"{PLUGIN_DIR.name}.main")
        with patch.object(main_module.StarTools, "_root", data_root):
            plugin, _ = astrbot_stub.load_plugin(data_root, {})
        try:
            self.assertEqual(plugin.user_repo.get_by_id("u").coins, 12345)
            result = plugin.user_service.daily_sign_in("u")
            self.assertTrue(result["success"], result)
            pond = plugin.inventory_service.get_user_fish_pond("u")
            self.assertTrue(pond["success"], pond)
        finally:
            asyncio.run(plugin.terminate())


if __name__ == "__main__":
    unittest.main()
