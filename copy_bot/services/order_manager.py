import logging
import asyncio
from decimal import Decimal
from typing import Optional
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs
from py_clob_client.constants import POLYGON
from web3.constants import MAX_INT

from ..config.settings import settings
from ..models.user import UserActivity, UserPosition
from ..config.db import db
from .strategy import calculate_order_size, get_trade_multiplier

logger = logging.getLogger(__name__)

# 常量
MIN_ORDER_SIZE_TOKENS = 1.0
RETRY_LIMIT = settings.RETRY_LIMIT

class OrderManager:
    def __init__(self, client: ClobClient):
        self.client = client

    async def _update_activity_status(self, trade: UserActivity, **updates):
        """更新 MongoDB 中的交易状态"""
        try:
            collection = db.get_activity_collection(trade.proxyWallet) # 等等，trade.proxyWallet 是我们的钱包吗？
            # 实际上在抓取上下文中，UserActivity 中的 trade.proxyWallet 通常指的是交易者的钱包
            # 但这里我们需要更新我们正在跟踪的用户特定集合中的记录
            
            # 修正：我们传入的 `UserActivity` 模型来自 `executor.py`，它从
            # `user_activities_{TRADER_ADDRESS}` 读取
            
            # 假设 trade 有一个由 executor 注入的 `user_address` 属性，
            # 或者我们显式传递集合名称/地址
            # 在 TS 中: await UserActivity.updateOne({ _id: trade._id }, { bot: true });
            pass 
        except Exception as e:
            logger.error(f"更新活动状态失败: {e}")

    async def post_order(
        self,
        condition: str,
        my_position: Optional[UserPosition],
        user_position: Optional[UserPosition],
        trade: UserActivity,
        my_balance: float,
        user_balance: float,
        trader_address: str
    ):
        """
        根据策略执行买入、卖出或合并订单
        """
        # 获取集合以便稍后更新状态
        activity_collection = db.get_activity_collection(trader_address)
        
        async def update_trade_status(updates: dict):
            try:
                await activity_collection.update_one(
                    {"_id": trade.id},
                    {"$set": updates}
                )
            except Exception as e:
                logger.error(f"数据库更新错误: {e}")

        # --- 合并策略 ---
        if condition == "merge":
            logger.info("执行合并策略...")
            if not my_position:
                logger.warning("没有可合并的持仓")
                await update_trade_status({"bot": True})
                return

            remaining = my_position.size
            if remaining < MIN_ORDER_SIZE_TOKENS:
                logger.warning(f"持仓数量 ({remaining:.2f}) 太小无法合并")
                await update_trade_status({"bot": True})
                return

            # 注意: Python SDK 目前可能没有像 JS SDK 那样的直接 'merge' 辅助方法，
            # 但通常 merge 意味着卖出分割持仓或赎回
            # 在 TS 代码中，'merge' 逻辑实现为卖入订单簿（市价卖出）
            # 我们将复制该逻辑：市价卖出
            
            await self._execute_market_sell(
                asset_id=trade.asset,
                amount=remaining,
                trade_id=trade.id,
                update_callback=update_trade_status,
                is_retry_loop=True
            )
            return

        # --- 买入策略 ---
        elif condition == "buy":
            logger.info("执行买入策略...")
            logger.info(f"您的余额: ${my_balance:.2f}")
            logger.info(f"交易者买入: ${trade.usdcSize:.2f}")

            current_pos_value = (my_position.size * my_position.avgPrice) if my_position else 0.0

            # 计算订单大小
            calc = calculate_order_size(
                config=settings.COPY_STRATEGY_CONFIG,
                trader_order_size=trade.usdcSize,
                available_balance=my_balance,
                current_position_size=current_pos_value
            )
            
            logger.info(f"📊 {calc.reasoning}")

            if calc.finalAmount == 0:
                logger.warning(f"❌ 无法执行: {calc.reasoning}")
                await update_trade_status({"bot": True})
                return

            # 执行买入循环
            total_bought, avg_buy_price, buy_retry_count = await self._execute_market_buy(
                asset_id=trade.asset,
                usd_amount=float(calc.finalAmount),
                price_limit=trade.price,
                trade_id=trade.id,
                update_callback=update_trade_status
            )

            # 记录跟踪的购买
            if total_bought > 0:
                logger.info(f"📝 已跟踪购买: {total_bought:.2f} 代币 @ 均价 ${avg_buy_price:.4f}")

                # 创建止盈订单（500% 利润目标）
                stop_profit_price = avg_buy_price * (1 + settings.STOP_PROFIT_PERCENTAGE / 100)
                await self._create_stop_profit_order(
                    asset_id=trade.asset,
                    token_amount=total_bought,
                    stop_price=stop_profit_price,
                    trade_id=trade.id
                )
            
            return {
                "total_bought": total_bought,
                "avg_price": avg_buy_price,
                "botExcutedTime": buy_retry_count
            }

        # --- 卖出策略 ---
        elif condition == "sell":
            logger.info("执行卖出策略...")
            if not my_position:
                logger.warning("没有可卖出的持仓")
                await update_trade_status({"bot": True})
                return

            # 计算卖出数量逻辑
            # 1. 获取之前的买入记录以跟踪持有量
            previous_buys = await activity_collection.find({
                "asset": trade.asset,
                "conditionId": trade.conditionId,
                "side": "BUY",
                "bot": True,
                "myBoughtSize": {"$gt": 0}
            }).to_list(None)

            total_tracked_bought = sum(b.get("myBoughtSize", 0) for b in previous_buys)
            
            if total_tracked_bought > 0:
                logger.info(f"📊 找到已跟踪的购买: {total_tracked_bought:.2f} 代币")

            sell_amount = 0.0
            
            if not user_position:
                # 交易者卖出了全部
                sell_amount = my_position.size
                logger.info(f"交易者平仓 → 卖出全部 {sell_amount:.2f} 代币")
            else:
                # 部分卖出计算
                trader_total_before = user_position.size + trade.size
                sell_percent = trade.size / trader_total_before
                
                logger.info(f"交易者卖出持仓的 {(sell_percent*100):.2f}%")

                if total_tracked_bought > 0:
                    base_sell = total_tracked_bought * sell_percent
                else:
                    base_sell = my_position.size * sell_percent
                    logger.warning("没有跟踪历史，使用当前持仓大小")

                # 对卖出应用倍数（与买入对称）
                multiplier = get_trade_multiplier(settings.COPY_STRATEGY_CONFIG, Decimal(str(trade.usdcSize)))
                sell_amount = base_sell * float(multiplier)

            # 限制在可用数量内
            if sell_amount > my_position.size:
                sell_amount = my_position.size
            
            if sell_amount < MIN_ORDER_SIZE_TOKENS:
                logger.warning(f"卖出数量 {sell_amount:.2f} 低于最小值")
                await update_trade_status({"bot": True})
                return

            # 执行卖出循环
            total_sold, sell_retry_count = await self._execute_market_sell(
                asset_id=trade.asset,
                amount=sell_amount,
                trade_id=trade.id,
                update_callback=update_trade_status,
                is_retry_loop=True
            )

            # 更新跟踪历史
            if total_sold > 0 and total_tracked_bought > 0:
                sell_pct = total_sold / total_tracked_bought
                if sell_pct >= 0.99:
                    # 清除全部
                    await activity_collection.update_many(
                        {"asset": trade.asset, "side": "BUY", "bot": True},
                        {"$set": {"myBoughtSize": 0}}
                    )
                    logger.info("🧹 已清除购买跟踪")
                else:
                    # 按比例减少
                    for prev_buy in previous_buys:
                        old_size = prev_buy.get("myBoughtSize", 0)
                        new_size = old_size * (1 - sell_pct)
                        await activity_collection.update_one(
                            {"_id": prev_buy["_id"]},
                            {"$set": {"myBoughtSize": new_size}}
                        )
                    logger.info(f"📝 已减少跟踪 {(sell_pct*100):.1f}%")

        else:
            logger.error(f"未知条件: {condition}")
        # 默认：返回结果结构（如果没有执行任何操作，返回 None）
        return None

    async def _execute_market_buy(self, asset_id: str, usd_amount: float, price_limit: float, trade_id, update_callback) -> tuple[float, float]:
        """
        执行带重试的市价买入。返回 (total_tokens_bought, avg_buy_price)
        """
        remaining_usd = usd_amount
        total_tokens_bought = 0.0
        total_usd_spent = 0.0
        retry_count = 0

        while remaining_usd >= 1.0 and retry_count < RETRY_LIMIT:
            try:
                # 1. 获取订单簿
                logger.debug(f"📖 获取订单簿: {asset_id}")
                book = self.client.get_order_book(asset_id)
                if not book.asks:
                    logger.warning(f"⚠️ Token {asset_id} 没有卖单")
                    break

                # 2. 找到最佳卖价
                best_ask = min(book.asks, key=lambda x: float(x.price))
                ask_price = float(best_ask.price)
                ask_size = float(best_ask.size)

                logger.debug(f"💰 最佳卖价: ${ask_price:.4f}, 可用数量: {ask_size:.4f}")

                # 滑点检查
                max_allowed_price = price_limit + settings.MAX_PRICE_SLIPPAGE
                if ask_price > max_allowed_price:
                    logger.warning(f"❌ 价格过高: ${ask_price:.4f} > ${max_allowed_price:.4f} (交易者价格: ${price_limit:.4f} + 滑点: ${settings.MAX_PRICE_SLIPPAGE:.4f})")
                    break

                # 3. 计算执行数量
                # 我们最多可以买 `ask_size` 代币，或 `remaining_usd / ask_price` 代币
                max_buyable_tokens = remaining_usd / ask_price
                execution_tokens = min(ask_size, max_buyable_tokens)

                logger.debug(f"📊 计算执行数量: max={max_buyable_tokens:.4f}, ask_size={ask_size:.4f}, execution={execution_tokens:.4f}")

                # 最小代币检查
                if execution_tokens * ask_price < 1.0:
                    # 太小无法执行单独订单
                    logger.warning(f"❌ 订单太小: ${execution_tokens * ask_price:.2f} < $1.00")
                    break

                # 4. 创建订单
                order_args = OrderArgs(
                    price=ask_price,
                    size=execution_tokens,
                    side="BUY",
                    token_id=asset_id
                )

                logger.info(f"🛒 下买单: {execution_tokens:.4f} 代币 @ ${ask_price:.4f} (总价: ${execution_tokens * ask_price:.2f})")
                logger.info(f"   Token ID: {asset_id}")

                # 5. 签名并提交（默认 FOK 订单类型）
                logger.debug(f"📝 签名并提交订单...")
                resp = self.client.create_and_post_order(order_args)

                logger.debug(f"📥 服务器响应: {resp}")

                if resp and resp.get("success"):
                    logger.info(f"✅ 订单成功: 买入 ${execution_tokens * ask_price:.2f}")
                    usd_spent = execution_tokens * ask_price
                    remaining_usd -= usd_spent
                    total_tokens_bought += execution_tokens
                    total_usd_spent += usd_spent
                    retry_count = 0 # 成功后重置重试计数
                else:
                    err_msg = resp.get("errorMsg") if resp else "未知错误"
                    logger.warning(f"❌ 订单失败: {err_msg}")
                    if "balance" in str(err_msg).lower():
                        logger.error("❌ 余额不足，中止操作")
                        break
                    retry_count += 1
                    await asyncio.sleep(1)

            except Exception as e:
                error_str = str(e)

                # 检查是否是 404 错误（没有 orderbook）
                if "404" in error_str or "No orderbook exists" in error_str:
                    logger.warning(f"⚠️ Token {asset_id} 没有流动性，跳过此交易")
                    break  # 停止重试，这个 token 没有流动性

                # 其他错误记录为 ERROR
                logger.error(f"❌ 买入执行错误 (尝试 {retry_count + 1}/{RETRY_LIMIT}): {error_str}")
                logger.error(f"   Token ID: {asset_id}")

                retry_count += 1
                if retry_count < RETRY_LIMIT:
                    await asyncio.sleep(2)

        await update_callback({
            "bot": True,
            "botExcutedTime": retry_count,
            "myBoughtSize": total_tokens_bought
        })
        avg_price = total_usd_spent / total_tokens_bought if total_tokens_bought > 0 else 0
        return total_tokens_bought, avg_price, retry_count

    async def _execute_market_sell(self, asset_id: str, amount: float, trade_id, update_callback, is_retry_loop=True) -> float:
        """
        执行带重试的市价卖出。返回卖出的代币总数
        """
        remaining_tokens = amount
        total_tokens_sold = 0.0
        retry_count = 0
        
        while remaining_tokens >= 1.0 and retry_count < RETRY_LIMIT:
            try:
                # 1. 获取订单簿
                logger.debug(f"📖 获取订单簿: {asset_id}")
                book = self.client.get_order_book(asset_id)
                if not book.bids:
                    logger.warning(f"⚠️ Token {asset_id} 没有买单")
                    break

                # 2. 找到最佳买价
                best_bid = max(book.bids, key=lambda x: float(x.price))
                bid_price = float(best_bid.price)
                bid_size = float(best_bid.size)

                logger.debug(f"💰 最佳买价: ${bid_price:.4f}, 可用数量: {bid_size:.4f}")

                # 3. 计算执行数量
                execution_tokens = min(remaining_tokens, bid_size)

                if execution_tokens < 1.0:
                    logger.warning(f"❌ 数量太小: {execution_tokens:.4f} < 1.0")
                    break

                # 4. 创建订单
                order_args = OrderArgs(
                    price=bid_price,
                    size=execution_tokens,
                    side="SELL",
                    token_id=asset_id
                )

                logger.info(f"🛒 下卖单: {execution_tokens:.4f} 代币 @ ${bid_price:.4f} (总价: ${execution_tokens * bid_price:.2f})")
                logger.info(f"   Token ID: {asset_id}")

                # 5. 签名并提交（默认 FOK 订单类型）
                logger.debug(f"📝 签名并提交订单...")
                resp = self.client.create_and_post_order(order_args)

                logger.debug(f"📥 服务器响应: {resp}")

                if resp and resp.get("success"):
                    logger.info(f"✅ 订单成功: 卖出 {execution_tokens:.2f} 代币")
                    remaining_tokens -= execution_tokens
                    total_tokens_sold += execution_tokens
                    retry_count = 0
                else:
                    err_msg = resp.get("errorMsg") if resp else "未知错误"
                    logger.warning(f"❌ 订单失败: {err_msg}")
                    logger.warning(f"   Token ID: {asset_id}")
                    retry_count += 1
                    await asyncio.sleep(1)

            except Exception as e:
                error_str = str(e)

                # 检查是否是 404 错误（没有 orderbook）
                if "404" in error_str or "No orderbook exists" in error_str:
                    logger.warning(f"⚠️ Token {asset_id} 没有流动性，跳过此交易")
                    break  # 停止重试，这个 token 没有流动性

                # 其他错误记录为 ERROR
                logger.error(f"❌ 卖出执行错误 (尝试 {retry_count + 1}/{RETRY_LIMIT}): {error_str}")
                logger.error(f"   Token ID: {asset_id}")

                retry_count += 1
                if retry_count < RETRY_LIMIT:
                    await asyncio.sleep(2)

        await update_callback({
            "bot": True,
            "botExcutedTime": retry_count
        })
        return total_tokens_sold, retry_count

    async def _create_stop_profit_order(self, asset_id: str, token_amount: float, stop_price: float, trade_id) -> None:
        """
        创建止盈限价卖单
        """
        try:
            order_args = OrderArgs(
                price=stop_price,
                size=token_amount,
                side="SELL",
                token_id=asset_id
            )

            logger.info(f"🎯 创建止盈订单: {token_amount:.4f} 代币 @ ${stop_price:.4f}")
            logger.info(f"   Token ID: {asset_id}, Trade ID: {trade_id}")

            resp = self.client.create_and_post_order(order_args)

            if resp and resp.get("success"):
                logger.info(f"✅ 止盈订单创建成功")
            else:
                err_msg = resp.get("errorMsg") if resp else "未知错误"
                logger.warning(f"❌ 止盈订单失败: {err_msg}")

        except Exception as e:
            logger.error(f"❌ 创建止盈订单时出错: {e}")
