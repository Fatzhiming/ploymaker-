import asyncio
import logging
import time
from typing import List, Dict, Optional
from decimal import Decimal

from ..config.settings import settings
from ..config.db import db
from ..models.user import UserActivity, UserPosition
from .order_manager import OrderManager
from ..utils.fetch_data import fetch_data
from ..utils.blockchain import get_my_balance

logger = logging.getLogger(__name__)

# 聚合类型
class AggregatedTrade:
    def __init__(self, first_trade: UserActivity):
        self.user_address = "" # 将在外部设置或我们需要携带它
        self.condition_id = first_trade.conditionId
        self.asset = first_trade.asset
        self.side = first_trade.side
        self.slug = first_trade.slug
        self.trades: List[UserActivity] = [first_trade]
        self.total_usdc_size = first_trade.usdcSize or 0.0
        self.weighted_price_sum = (first_trade.usdcSize or 0.0) * (first_trade.price or 0.0)
        self.first_trade_time = time.time()
        
    @property
    def average_price(self) -> float:
        if self.total_usdc_size == 0: return 0.0
        return self.weighted_price_sum / self.total_usdc_size

    def add_trade(self, trade: UserActivity):
        self.trades.append(trade)
        size = trade.usdcSize or 0.0
        self.total_usdc_size += size
        self.weighted_price_sum += size * (trade.price or 0.0)

class TradeExecutor:
    def __init__(self, order_manager: OrderManager):
        self.order_manager = order_manager
        self.is_running = False
        self.aggregation_buffer: Dict[str, AggregatedTrade] = {}
        
    async def start(self):
        self.is_running = True
        logger.info(f"交易执行器已启动，为 {len(settings.USER_ADDRESSES)} 个交易者服务")
        if settings.TRADE_AGGREGATION_ENABLED:
            logger.info(f"聚合已启用: {settings.TRADE_AGGREGATION_WINDOW_SECONDS} 秒窗口")

        while self.is_running:
            try:
                trades = await self._read_temp_trades()
                
                if settings.TRADE_AGGREGATION_ENABLED:
                    await self._process_with_aggregation(trades)
                else:
                    if trades:
                        logger.info(f"⚡ {len(trades)} 笔新交易待跟单")
                        await self._do_trading(trades)
                
                await asyncio.sleep(0.3)
            except Exception as e:
                logger.error(f"执行器循环错误: {e}")
                await asyncio.sleep(1.0)

    def stop(self):
        self.is_running = False
        logger.info("交易执行器正在停止...")

    async def _read_temp_trades(self) -> List[dict]:
        """从所有用户集合读取未处理的交易
        
        注意：始终从真实交易者集合读取以获取要跟随的实际交易。
        """
        all_trades = []
        current_time = time.time()

        for address in settings.USER_ADDRESSES:
            # 从集合读取（我们在跟随真实交易者）
            collection = db.get_activity_collection(address)
            
            # 查找 bot=False 且 botExcutedTime=0 的交易
            cursor = collection.find({
                "type": "TRADE",
                "bot": False,
                "botExcutedTime": 0
            })

            async for doc in cursor:
                
                # 检查交易是否过期
                trade_timestamp = doc.get("timestamp", 0)
                if isinstance(trade_timestamp, str):
                    trade_timestamp = int(trade_timestamp)

                age_seconds = current_time - trade_timestamp

                # 如果超过过期时间，标记为已处理并跳过
                if age_seconds > settings.TRADE_EXPIRE_SECONDS:
                    logger.warning(
                        f"⏰ 交易已过期 ({age_seconds:.0f}秒，限制: {settings.TRADE_EXPIRE_SECONDS}秒): "
                        f"{doc.get('side')} {doc.get('asset', 'N/A')[:20]}..."
                    )
                    # 更新数据库状态为已跳过
                    await collection.update_one(
                        {"_id": doc["_id"]},
                        {"$set": {"botExcutedTime": -1}}
                    )
                    continue

                # 将用户地址注入到 doc/对象中，以便我们知道它属于谁
                doc['user_address'] = address
                # 转换为 Pydantic 模型
                trade = UserActivity(**doc)
                # 我们将原始地址附加到对象上以方便使用（猴子补丁或包装器）
                trade.proxyWallet = address # 如果需要，临时在此存储交易者地址

                # 包装在持有地址的结构中，或只使用 dict/tuple
                all_trades.append({"trade": trade, "address": address})

        return all_trades

    async def _process_with_aggregation(self, trade_items: List[dict]):
        # 1. 将新交易添加到缓冲区
        current_time = time.time()
        
        for item in trade_items:
            trade: UserActivity = item['trade']
            address = item['address']
            
            # 键: user:asset:side
            key = f"{address}:{trade.asset}:{trade.side}"
            
            # 逻辑：只聚合低于阈值的买入？
            # TypeScript 逻辑："只聚合低于最小阈值的买入交易"
            is_small_buy = trade.side == "BUY" and (trade.usdcSize or 0) < 1.0 # 最小总 USD 常量
            
            if is_small_buy:
                if key not in self.aggregation_buffer:
                    agg = AggregatedTrade(trade)
                    agg.user_address = address
                    self.aggregation_buffer[key] = agg
                else:
                    self.aggregation_buffer[key].add_trade(trade)
            else:
                # 立即执行
                logger.info("⚡ 立即交易 (超过阈值)")
                await self._do_trading([item])

        # 2. 检查缓冲区中准备好的聚合
        ready_keys = []
        window = settings.TRADE_AGGREGATION_WINDOW_SECONDS
        
        for key, agg in self.aggregation_buffer.items():
            elapsed = current_time - agg.first_trade_time
            if elapsed >= window:
                ready_keys.append(key)

        for key in ready_keys:
            agg = self.aggregation_buffer.pop(key)
            
            if agg.total_usdc_size >= 1.0: # 阈值
                logger.info(f"⚡ 聚合交易就绪: {len(agg.trades)} 笔交易, ${agg.total_usdc_size:.2f}")
                
                # 创建合成交易
                synthetic_trade = agg.trades[0].model_copy()
                synthetic_trade.usdcSize = agg.total_usdc_size
                synthetic_trade.price = agg.average_price
                
                # 执行合成交易并捕获执行结果
                # 暂不标记原始交易为已处理；
                # 我们将在知道执行总数后进行按比例回填
                results = await self._do_trading([{"trade": synthetic_trade, "address": agg.user_address}])
                exec_result = results[0] if results and len(results) > 0 else None

                # 如果执行成功，用分配的 myBoughtSize 回填原始聚合交易
                collection = db.get_activity_collection(agg.user_address)
                # 创建 agg_id 用于幂等性和跟踪
                agg_id = f"agg_{int(time.time()*1000)}"
                if exec_result and isinstance(exec_result, dict) and exec_result.get("total_bought", 0) > 0:
                    exec_result['agg_id'] = agg_id
                    total_bought = float(exec_result.get("total_bought", 0))
                    total_usdc = float(agg.total_usdc_size or 0.0)
                    for t in agg.trades:
                        try:
                            part_usdc = float(getattr(t, "usdcSize", t.usdcSize if hasattr(t, "usdcSize") else 0) or 0)
                        except Exception:
                            part_usdc = 0.0

                        if total_usdc > 0:
                            proportion = part_usdc / total_usdc
                        else:
                            proportion = 1.0 / max(len(agg.trades), 1)

                        assigned = total_bought * proportion
                        try:
                            assigned_val = float(assigned)
                        except Exception:
                            assigned_val = 0.0

                        # 准备更新文档
                        update_doc = {
                            "myBoughtSize": assigned_val,
                            "bot": True,
                            "botExcutedTime": exec_result.get("botExcutedTime", 1),
                            "aggId": agg_id
                        }

                        # 幂等更新：仅在 myBoughtSize 缺失/为零或已由同一 agg 分配时设置
                        filter_query = {
                            "_id": t.id,
                            "$or": [
                                {"myBoughtSize": {"$exists": False}},
                                {"myBoughtSize": 0},
                                {"aggId": agg_id}
                            ]
                        }
                        set_doc = {"$set": update_doc}
                        
                        # 瞬态失败的重试循环
                        for attempt in range(3):
                            try:
                                res = await collection.update_one(filter_query, set_doc)
                                # 如果匹配或修改，视为成功
                                if getattr(res, "matched_count", 0) > 0 or getattr(res, "modified_count", 0) > 0 or getattr(res, "upserted_id", None):
                                    break
                            except Exception as e:
                                logger.debug(f"回填更新尝试 {attempt+1} 失败，ID {t.id}: {e}")
                                await asyncio.sleep(0.5)
                else:
                    # 执行未产生购买数量（丢弃/跳过）-> 相应标记原始交易
                    for t in agg.trades:
                        update_doc = {"bot": True, "botExcutedTime": -1, "aggId": agg_id}
                            
                        filter_query = {"_id": t.id, "$or": [{"botExcutedTime": {"$exists": False}}, {"botExcutedTime": -2}]}
                        set_doc = {"$set": update_doc}
                        
                        for attempt in range(3):
                            try:
                                res = await collection.update_one(filter_query, set_doc)
                                if getattr(res, "matched_count", 0) > 0 or getattr(res, "modified_count", 0) > 0 or getattr(res, "upserted_id", None):
                                    break
                            except Exception as e:
                                logger.debug(f"跳过标记更新尝试 {attempt+1} 失败，ID {t.id}: {e}")
                                await asyncio.sleep(0.5)
            else:
                logger.info(f"丢弃聚合交易 (金额过小: ${agg.total_usdc_size:.2f})")
                # 标记为已处理以跳过（使用 botExcutedTime=-1 表示已跳过）
                collection = db.get_activity_collection(agg.user_address)
                for t in agg.trades:
                    update_doc = {"bot": True, "botExcutedTime": -1}
                    await collection.update_one(
                        {"_id": t.id},
                        {"$set": update_doc}
                    )

    async def _do_trading(self, items: List[dict]):
        results = []
        for item in items:
            trade: UserActivity = item['trade']
            address = item['address']

            # 标记交易为处理中
            collection = db.get_activity_collection(address)
            if trade.id:
                update_doc = {"botExcutedTime": 1}
                await collection.update_one(
                    {"_id": trade.id},
                    {"$set": update_doc}
                )

            logger.info(f"--- 处理交易: {trade.side} {trade.asset} ---")

            # 获取持仓
            my_positions_data = await fetch_data(f"https://data-api.polymarket.com/positions?user={settings.PROXY_WALLET}")
            user_positions_data = await fetch_data(f"https://data-api.polymarket.com/positions?user={address}")
            
            # 找到相关持仓
            my_pos = next((p for p in my_positions_data if p.get('conditionId') == trade.conditionId), None)
            user_pos = next((p for p in user_positions_data if p.get('conditionId') == trade.conditionId), None)
            
            # 转换为模型
            my_pos_model = UserPosition(**my_pos) if my_pos else None
            user_pos_model = UserPosition(**user_pos) if user_pos else None
            
            # 获取余额
            my_balance = await get_my_balance(settings.PROXY_WALLET)
            user_balance = sum(p.get('currentValue', 0) for p in user_positions_data)

            # 执行
            condition = "buy" if trade.side == "BUY" else "sell"
            # 待办: 如果需要处理 'merge' 检测（通常是不同的事件类型或逻辑）

            try:
                result = await self.order_manager.post_order(
                    condition=condition,
                    my_position=my_pos_model,
                    user_position=user_pos_model,
                    trade=trade,
                    my_balance=my_balance,
                    user_balance=user_balance,
                    trader_address=address
                )
                results.append(result)
            except Exception as e:
                logger.error(f"post_order 执行时出错: {e}")
                results.append(None)

        return results
