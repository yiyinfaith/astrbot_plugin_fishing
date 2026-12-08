import os
import time
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At
from ..draw.rank import draw_fishing_ranking
from ..utils import parse_target_user_id

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..main import FishingPlugin


async def ranking(plugin: "FishingPlugin", event: AstrMessageEvent):
    """
    查看排行榜。
    支持按不同标准排序，例如：/钓鱼排行榜 数量 或 /钓鱼排行榜 重量 或 /钓鱼排行榜 历史
    默认按金币排名。
    """
    args = event.message_str.split()
    ranking_type = "coins"

    if len(args) > 1:
        sort_key = args[1]
        if sort_key in ["数量", "钓获", "fish"]:
            ranking_type = "fish_count"
        elif sort_key in ["重量", "weight"]:
            ranking_type = "total_weight_caught"
        elif sort_key in ["历史", "最高", "max", "history", "历史最高"]:
            ranking_type = "max_coins"

    # 1. 从服务层获取排行榜数据
    user_data = plugin.user_service.get_leaderboard_data(sort_by=ranking_type).get(
        "leaderboard", []
    )

    if not user_data:
        yield event.plain_result("❌ 当前没有排行榜数据。")
        return

    # 2. 查询装备名称
    for user_dict in user_data:
        user_id = user_dict.get("user_id")

        # 如果（因为某些意外）没有 user_id，则跳过查询，使用默认值
        if not user_id:
            user_dict["fishing_rod"] = "无鱼竿"
            user_dict["accessory"] = "无饰品"
            user_dict["total_weight_caught"] = user_dict.get("total_weight_caught", 0)
            continue

        # 获取鱼竿名称
        rod_name = "无鱼竿"
        rod_instance = plugin.inventory_repo.get_user_equipped_rod(user_id)
        if rod_instance:
            rod_template = plugin.item_template_repo.get_rod_by_id(rod_instance.rod_id)
            if rod_template:
                rod_name = rod_template.name
        user_dict["fishing_rod"] = rod_name

        # 获取饰品名称
        accessory_name = "无饰品"
        accessory_instance = plugin.inventory_repo.get_user_equipped_accessory(user_id)
        if accessory_instance:
            accessory_template = plugin.item_template_repo.get_accessory_by_id(
                accessory_instance.accessory_id
            )
            if accessory_template:
                accessory_name = accessory_template.name
        user_dict["accessory"] = accessory_name

        # 确保重量字段存在，以防万一
        user_dict["total_weight_caught"] = user_dict.get("total_weight_caught", 0)

    # 3. 绘制并发送图片
    user_id_for_filename = plugin._get_effective_user_id(event)
    unique_id = getattr(
        event, "message_id", f"{user_id_for_filename}_{int(time.time())}"
    )
    # 安全化文件名，移除特殊字符
    from ..utils import sanitize_filename
    safe_unique_id = sanitize_filename(str(unique_id))
    output_path = os.path.join(plugin.tmp_dir, f"fishing_ranking_{safe_unique_id}.png")

    draw_fishing_ranking(user_data, output_path=output_path, ranking_type=ranking_type)
    yield event.image_result(output_path)


async def steal_fish(plugin: "FishingPlugin", event: AstrMessageEvent):
    """偷鱼功能"""
    user_id = plugin._get_effective_user_id(event)
    message_obj = event.message_obj
    target_id = None
    if hasattr(message_obj, "message"):
        for comp in message_obj.message:
            if isinstance(comp, At):
                if comp.qq != message_obj.self_id:
                    target_id = str(comp.qq)
                    break

    if target_id is None:
        parts = event.message_str.strip().split()
        if len(parts) >= 2:
            target_id = parts[1].strip()

    if not target_id:
        yield event.plain_result(
            "❌ 请指定偷鱼的用户！\n用法：/钓鱼偷鱼 @用户 或 /钓鱼偷鱼 用户ID"
        )
        return
    if str(target_id) == str(user_id):
        yield event.plain_result("不能偷自己的鱼哦！")
        return

    result = plugin.game_mechanics_service.steal_fish(user_id, target_id)
    if result:
        yield event.plain_result(result["message"])
    else:
        yield event.plain_result("❌ 出错啦！请稍后再试。")


async def electric_fish(plugin: "FishingPlugin", event: AstrMessageEvent):
    """电鱼功能"""
    # 检查电鱼功能是否启用
    electric_fish_config = plugin.game_config.get("electric_fish", {})
    if not electric_fish_config.get("enabled", True):
        yield event.plain_result("❌ 电鱼功能已被管理员禁用！")
        return
    
    user_id = plugin._get_effective_user_id(event)
    message_obj = event.message_obj
    target_id = None
    if hasattr(message_obj, "message"):
        for comp in message_obj.message:
            if isinstance(comp, At):
                # 排除机器人本身的id
                if comp.qq != message_obj.self_id:
                    target_id = str(comp.qq)
                    break

    if target_id is None:
        parts = event.message_str.strip().split()
        if len(parts) >= 2:
            target_id = parts[1].strip()

    if not target_id:
        yield event.plain_result("❌ 请指定电鱼的用户！\n用法：/钓鱼电鱼 @用户 或 /钓鱼电鱼 用户ID")
        return
    if str(target_id) == str(user_id):
        yield event.plain_result("不能电自己的鱼哦！")
        return

    result = plugin.game_mechanics_service.electric_fish(user_id, target_id)
    if result:
        yield event.plain_result(result["message"])
    else:
        yield event.plain_result("❌ 出错啦！请稍后再试。")


async def dispel_protection(plugin: "FishingPlugin", event: AstrMessageEvent):
    """使用驱灵香驱散目标的海灵守护"""
    user_id = plugin._get_effective_user_id(event)
    args = event.message_str.split()
    target_id, error_msg = parse_target_user_id(event, args, 1)

    if error_msg:
        yield event.plain_result(error_msg)
        return
    if not target_id:
        yield event.plain_result("请在消息中@要驱散守护的用户")
        return
    if str(target_id) == str(user_id):
        yield event.plain_result("不能对自己使用驱灵香哦！")
        return

    # 查找驱灵香道具
    all_items = plugin.item_template_repo.get_all_items()
    dispel_item = None
    for item in all_items:
        if item.effect_type == "STEAL_PROTECTION_REMOVAL":
            dispel_item = item
            break
    
    if not dispel_item:
        yield event.plain_result("❌ 系统错误：找不到驱灵香道具")
        return
    
    # 检查用户是否持有驱灵香
    item_inventory = plugin.inventory_repo.get_user_item_inventory(user_id)
    if item_inventory.get(dispel_item.item_id, 0) < 1:
        yield event.plain_result(f"❌ 你没有【{dispel_item.name}】道具！")
        return
    
    # 尝试驱散
    result = plugin.game_mechanics_service.dispel_steal_protection(target_id)
    
    if result.get("success"):
        # 成功驱散，消耗道具
        plugin.inventory_repo.decrease_item_quantity(user_id, dispel_item.item_id, 1)
        yield event.plain_result(f"✅ 使用了【{dispel_item.name}】！{result['message']}")
    else:
        yield event.plain_result(result["message"])
