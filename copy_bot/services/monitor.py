import asyncio
import logging
import time
from typing import List
from ..config.settings import settings
from ..config.db import db
from ..utils.fetch_data import fetch_data
from ..models.user import UserActivity

logger = logging.getLogger(__name__)

async def trade_monitor_task():
    """
    无限循环监控所有配置用户的交易
    """
    logger.info("启动交易监控器...")
    
    while True:
        try:
            tasks = [check_user_activity(addr) for addr in settings.USER_ADDRESSES]
            await asyncio.gather(*tasks)
        except Exception as e:
            logger.error(f"监控器全局错误: {e}")
        
        await asyncio.sleep(settings.FETCH_INTERVAL)

async def check_user_activity(address: str):
    """
    获取并保存特定用户的新活动
    """
    try:
        url = f"https://data-api.polymarket.com/activity?user={address}&limit=20"
        data = await fetch_data(url)
        
        if not data: return

        collection = db.get_activity_collection(address)
        new_count = 0

        # 如果需要从最旧到最新处理，API 通常返回最新的在前
        # 我们只在不存在时插入
        
        for item in data:
            # 过滤仅 TRADE 类型
            if item.get("type") != "TRADE":
                continue
                
            # 检查时间戳（是否太旧？）
            ts = item.get("timestamp", 0)
            if time.time() - ts > (settings.TOO_OLD_TIMESTAMP * 3600):
                continue
                
            # 检查 ID 是否存在
            # Polymarket API 项目通常有 'id' 或我们使用 transactionHash + logIndex
            # TypeScript 代码依赖 `transactionHash` 进行唯一性检查或使用提供的 ID
            # 假设 API 提供 'id' 字段，或我们生成确定性 ID
            # 在 TS schema 中，_id 是自动生成的，但我们需要基于 hash/id 检查重复
            
            # 使用 transactionHash + conditionId + side 作为唯一约束替代
            query = {
                "transactionHash": item.get("transactionHash"),
                "conditionId": item.get("conditionId"),
                "side": item.get("side")
            }
            
            exists = await collection.find_one(query)
            if not exists:
                # 准备文档
                # 添加我们的跟踪字段
                item["bot"] = False
                item["botExcutedTime"] = 0
                item["myBoughtSize"] = 0
                
                # 插入
                await collection.insert_one(item)
                new_count += 1
                logger.info(f"📥 检测到 {address[:6]}... 的新交易: {item.get('side')} {item.get('asset')}")

    except Exception as e:
        logger.error(f"检查 {address[:6]}... 时出错: {e}")
