import asyncio
import logging
import sys
import os
from datetime import datetime, timedelta
from typing import List, Optional

import platform

from rich.console import Console
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.live import Live
from rich.align import Align
from rich.columns import Columns
from rich import box

# Windows Unicode 兼容性处理
IS_WINDOWS = platform.system() == 'Windows'

def safe_emoji(emoji: str, fallback: str = '') -> str:
    """在非 Windows 系统返回 emoji，在 Windows 上返回备用文本"""
    return fallback if IS_WINDOWS else emoji

# 定义安全的 emoji 常量
EMOJI_CHECK = safe_emoji('✅', '[OK]')
EMOJI_REFRESH = safe_emoji('🔄', '[REFRESH]')
EMOJI_WARNING = safe_emoji('⚠️', '[WARN]')
EMOJI_ANTENNA = safe_emoji('📡', '[WS]')
EMOJI_SUCCESS = safe_emoji('✅', 'SUCCESS')
EMOJI_INFO = safe_emoji('ℹ️', 'INFO')
EMOJI_ERROR = safe_emoji('❌', 'ERROR')
EMOJI_WAIT = safe_emoji('⏳', 'WAIT')

# 处理直接执行和模块执行
if __name__ == "__main__" and __package__ is None:
    # 脚本直接运行 (python copy_bot/main.py)
    # 将当前目录添加到路径并使用绝对导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    import copy_bot.config.settings as settings_module
    import copy_bot.config.db as db_module
    import copy_bot.utils.clob_client as clob_client_module
    import copy_bot.utils.fetch_data as fetch_data_module
    import copy_bot.utils.blockchain as blockchain_module
    import copy_bot.services.order_manager as order_manager_module
    import copy_bot.services.executor as executor_module
    import copy_bot.services.ws_monitor as ws_monitor_module
    settings = settings_module.settings
    db = db_module.db
    create_clob_client = clob_client_module.create_clob_client
    fetch_data = fetch_data_module.fetch_data
    get_my_balance = blockchain_module.get_my_balance
    OrderManager = order_manager_module.OrderManager
    TradeExecutor = executor_module.TradeExecutor
    start_websocket_monitor = ws_monitor_module.start_websocket_monitor
    stop_websocket_monitor = ws_monitor_module.stop_websocket_monitor
else:
    # 脚本作为模块运行 (python -m copy_bot.main)
    # 照常使用相对导入
    from .config.settings import settings
    from .config.db import db
    from .utils.clob_client import create_clob_client
    from .utils.fetch_data import fetch_data
    from .utils.blockchain import get_my_balance
    from .services.order_manager import OrderManager
    from .services.executor import TradeExecutor
    from .services.ws_monitor import start_websocket_monitor, stop_websocket_monitor

# 配置日志到文件（不影响终端UI）
logging.basicConfig(
    level="INFO",
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("bot.log", encoding="utf-8"),
    ]
)
logger = logging.getLogger("copy_bot")

# 禁用 httpx 和 httpcore 的 INFO 日志
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

console = Console()

class BotMonitor:
    """Bot 监控状态管理类"""
    def __init__(self, executor: TradeExecutor, client=None):
        self.executor = executor
        self.client = client
        self.current_view = 1  # 1=持仓, 2=订单, 3=统计, 4=日志
        self.last_update = datetime.now()
        self.running = True
        self.balance = 0.0
        self.positions = []
        self.orders = []
        self.stats = {}
        self.start_time = datetime.now()
        self.prev_prices: dict = {}

    

    async def update_data(self):
        """更新所有数据"""
        try:
            logger.info(f"{EMOJI_REFRESH} 开始刷新监控数据...")

            # 1. 获取余额
            self.balance = await get_my_balance(settings.PROXY_WALLET)
            logger.info(f"{EMOJI_CHECK} 余额更新: ${self.balance:.2f}")

            # 2. 获取持仓
            positions_data = await fetch_data(
                f"https://data-api.polymarket.com/positions?user={settings.PROXY_WALLET}"
            )
            all_positions = positions_data if positions_data else []

            # 过滤掉已结束且未赎回的持仓（currentValue=0 表示已结算但未赎回）
            self.positions = [p for p in all_positions if p.get('currentValue', 0) > 0]

            # 为每个持仓获取实时价格（使用订单簿数据）
            logger.info(f"🔄 开始更新订单簿价格，共 {len(self.positions)} 个持仓")
            if self.client:
                # 并发获取所有订单簿价格
                asset_ids = [p.get('asset') for p in self.positions if p.get('asset')]
                if asset_ids:
                    logger.debug(f"📊 并发获取 {len(asset_ids)} 个订单簿价格")

                    # 创建并发任务
                    tasks = [get_orderbook_price(self.client, asset_id) for asset_id in asset_ids]
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    # 处理结果
                    updated_count = 0
                    failed_count = 0

                    for position, asset_id, result in zip(self.positions, asset_ids, results):
                        if isinstance(result, float) and result > 0:
                            old_price = position.get('curPrice', 0)

                            # 价格验证：避免极端变化（超过50%或低于-50%）
                            price_change_ratio = (result - old_price) / old_price if old_price > 0 else 0
                            if abs(price_change_ratio) > 0.5:
                                logger.warning(f"⚠️ 价格变化过大 {asset_id}: ${old_price:.4f} → ${result:.4f} ({price_change_ratio:+.1%})")
                                # 仍然使用新价格，但记录警告
                                position['curPrice'] = result
                                position['currentValue'] = position.get('size', 0) * result
                                updated_count += 1
                                logger.info(f"⚠️ 强制更新价格 {asset_id}: ${old_price:.4f} → ${result:.4f} ({price_change_ratio:+.1%})")
                            else:
                                position['curPrice'] = result
                                position['currentValue'] = position.get('size', 0) * result
                                updated_count += 1
                                if abs(price_change_ratio) > 0.01:  # 只记录有意义的变化
                                    logger.info(f"✅ 更新价格 {asset_id}: ${old_price:.4f} → ${result:.4f} ({price_change_ratio:+.1%})")
                        else:
                            failed_count += 1
                            logger.debug(f"❌ 获取订单簿价格失败: {asset_id}")

                    logger.info(f"📊 订单簿价格更新完成: {updated_count} 成功, {failed_count} 失败")
                else:
                    logger.debug("⚠️ 没有有效的asset_id")
            else:
                logger.warning("❌ 客户端未初始化，无法获取订单簿价格")

            # 统计已结束但未赎回的持仓数量
            closed_positions = len(all_positions) - len(self.positions)
            if closed_positions > 0:
                logger.info(f"{EMOJI_WARNING} 有 {closed_positions} 个已结束但未赎回的持仓（已过滤）")

            logger.info(f"{EMOJI_CHECK} 持仓更新: {len(self.positions)} 个活跃持仓")

            # 3. 获取最近订单（从数据库）
            self.orders = await self.fetch_recent_orders()
            logger.info(f"{EMOJI_CHECK} 订单更新: {len(self.orders)} 笔")

            # 4. 计算统计
            self.stats = await self.calculate_stats()
            successful = self.stats.get('successful_orders', 0)
            actual_value = self.stats.get('actual_traded_value', 0)
            logger.info(f"{EMOJI_CHECK} 统计更新: 跟单成功 {successful} 次, 成交金额 ${actual_value:.2f}")

            self.last_update = datetime.now()
            logger.info("✅ 监控数据刷新完成")
        except Exception as e:
            logger.error(f"❌ 数据更新失败: {e}")

    async def fetch_recent_orders(self, limit: int = 50) -> List[dict]:
        """从数据库获取最近订单"""
        all_orders = []
        for address in settings.USER_ADDRESSES:
            collection = db.get_activity_collection(address)
            # 获取所有订单，包括 bot 处理的和未处理的（为了显示历史）
            cursor = collection.find({}).sort("timestamp", -1).limit(limit)
            async for doc in cursor:
                doc['trader'] = address
                # 将类数字字段规范化为正确的数字类型以避免字符串问题
                for num_field in ('myBoughtSize', 'price', 'usdcSize', 'size'):
                    if num_field in doc and doc[num_field] is not None:
                        try:
                            doc[num_field] = float(doc[num_field])
                        except Exception:
                            # 如果无法转换则保持原样
                            pass
                if 'botExcutedTime' in doc and doc['botExcutedTime'] is not None:
                    try:
                        doc['botExcutedTime'] = int(doc['botExcutedTime'])
                    except Exception:
                        pass
                all_orders.append(doc)

        # 按时间排序
        all_orders.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
        self.orders = all_orders[:limit]
        return self.orders

    async def calculate_stats(self) -> dict:
        """计算统计信息"""
        # 辅助函数：稳健的数字转换
        def _to_float(v):
            try:
                return float(v or 0)
            except Exception:
                return 0.0

        # 只统计已执行（非跳过）的 bot 订单；botExcutedTime == -1 表示已跳过/过期，不计入统计分母
        all_flagged_bot_orders = [o for o in self.orders if o.get('bot') == True]
        bot_orders = [o for o in all_flagged_bot_orders if o.get('botExcutedTime', 0) != -1]
        total_orders = len(bot_orders)

        # 成功订单：myBoughtSize > 0 且 botExcutedTime != -1（-1 表示跳过/过期）
        successful_orders = len([
            o for o in bot_orders
            if _to_float(o.get('myBoughtSize', 0)) > 0 and o.get('botExcutedTime', 0) != -1
        ])
        success_rate = (successful_orders / total_orders * 100) if total_orders > 0 else 0

        # bot 实际交易额（成功执行的订单）
        actual_traded_value = sum(
            _to_float(o.get('myBoughtSize', 0)) * _to_float(o.get('price', 0))
            for o in bot_orders
            if _to_float(o.get('myBoughtSize', 0)) > 0 and o.get('botExcutedTime', 0) != -1
        )

        # 按交易者分组统计
        trader_stats = {}
        # 使用 all_flagged_bot_orders 计算每个交易者的总数（以便报告尝试的跟单）
        for order in all_flagged_bot_orders:
            trader = order.get('trader', '')
            if trader not in trader_stats:
                trader_stats[trader] = {'count': 0, 'success': 0, 'actual_value': 0.0}

            trader_stats[trader]['count'] += 1
            myb = _to_float(order.get('myBoughtSize', 0))
            price = _to_float(order.get('price', 0))
            if myb > 0 and order.get('botExcutedTime', 0) != -1:
                trader_stats[trader]['success'] += 1
                # 统计实际交易额
                trader_stats[trader]['actual_value'] += myb * price

        return {
            'total_orders': total_orders,
            'successful_orders': successful_orders,
            'success_rate': success_rate,
            'trader_stats': trader_stats,
            'actual_traded_value': actual_traded_value,  # bot 实际成交金额
        }


def format_address(address: str) -> str:
    """格式化地址显示"""
    if len(address) > 12:
        return f"{address[:6]}...{address[-4:]}"
    return address

def format_timestamp(timestamp) -> str:
    """格式化时间戳"""
    if isinstance(timestamp, (int, float)):
        dt = datetime.fromtimestamp(timestamp)
    elif isinstance(timestamp, str):
        dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    else:
        return "未知"

    now = datetime.now()
    diff = now - dt

    if diff < timedelta(minutes=1):
        return "刚刚"
    elif diff < timedelta(hours=1):
        return f"{diff.seconds // 60}分钟前"
    elif diff < timedelta(days=1):
        return f"{diff.seconds // 3600}小时前"
    else:
        return dt.strftime("%m-%d %H:%M")

async def get_orderbook_price(client, asset_id: str, max_retries: int = 2) -> Optional[float]:
    """从订单簿获取实时价格 - 增强版"""
    for attempt in range(max_retries):
        try:
            book = client.get_order_book(asset_id)
            if book.asks and book.bids:
                # 使用最佳买价和卖价的中间价
                best_bid = float(max(book.bids, key=lambda x: float(x.price)).price)
                best_ask = float(min(book.asks, key=lambda x: float(x.price)).price)
                mid_price = (best_bid + best_ask) / 2

                # 验证价格合理性
                if mid_price <= 0:
                    logger.warning(f"⚠️ 无效价格 {asset_id[:20]}...: ${mid_price:.4f}")
                    return None

                return mid_price
            elif book.asks:
                # 只有卖单，使用最佳卖价
                best_ask = float(min(book.asks, key=lambda x: float(x.price)).price)
                logger.debug(f"📊 只有卖单 {asset_id[:20]}...: ${best_ask:.4f}")
                return best_ask if best_ask > 0 else None
            elif book.bids:
                # 只有买单，使用最佳买价
                best_bid = float(max(book.bids, key=lambda x: float(x.price)).price)
                logger.debug(f"📊 只有买单 {asset_id[:20]}...: ${best_bid:.4f}")
                return best_bid if best_bid > 0 else None
            else:
                logger.debug(f"⚠️ 订单簿为空 {asset_id[:20]}...")
                return None

        except Exception as e:
            error_msg = str(e)
            if "404" in error_msg or "No orderbook exists" in error_msg:
                logger.debug(f"⚠️ 合约无订单簿 {asset_id[:20]}...")
                return None
            elif attempt < max_retries - 1:
                logger.debug(f"⚠️ 重试订单簿获取 {asset_id[:20]}... (尝试 {attempt + 1})")
                await asyncio.sleep(0.5)
            else:
                logger.warning(f"❌ 获取订单簿价格失败 {asset_id[:20]}...: {error_msg}")

    return None

def calculate_pnl(position: dict) -> tuple:
    """计算持仓盈亏"""
    current_value = position.get('currentValue', 0)
    total_cost = position.get('costBasis', position.get('initialValue', 0))

    if total_cost == 0:
        return 0.0, 0.0

    pnl = current_value - total_cost
    pnl_percent = (pnl / total_cost) * 100

    return pnl, pnl_percent

def create_left_panel(monitor: BotMonitor) -> Panel:
    """左侧摘要面板"""
    # 账户信息
    account_table = Table(show_header=False, box=None, pad_edge=False)
    account_table.add_column("标签", style="cyan")
    account_table.add_column("数值", justify="right")
    account_table.add_row("钱包地址", format_address(settings.PROXY_WALLET))
    account_table.add_row("USDC余额", f"[green]${monitor.balance:.2f}[/green]")
    account_table.add_row("可用余额", f"${monitor.balance:.2f}")

    # 持仓概览
    position_count = len(monitor.positions)
    total_value = sum(p.get('currentValue', 0) for p in monitor.positions)
    total_pnl = sum(calculate_pnl(p)[0] for p in monitor.positions)

    avg_pnl_percent = (total_pnl / (total_value - total_pnl) * 100) if (total_value - total_pnl) > 0 else 0

    position_table = Table(show_header=False, box=None, pad_edge=False)
    position_table.add_column("标签", style="cyan")
    position_table.add_column("数值", justify="right")
    position_table.add_row("持仓数量", f"[bold]{position_count}[/bold]")
    position_table.add_row("总价值", f"${total_value:.2f}")
    pnl_color = "green" if total_pnl >= 0 else "red"
    pnl_symbol = "+" if total_pnl >= 0 else ""
    position_table.add_row("未实现盈亏", f"[{pnl_color}]{pnl_symbol}${total_pnl:.2f} ({pnl_symbol}{avg_pnl_percent:.1f}%)[/{pnl_color}]")

    # 跟单统计
    stats = monitor.stats
    stats_table = Table(show_header=False, box=None, pad_edge=False)
    stats_table.add_column("标签", style="cyan")
    stats_table.add_column("数值", justify="right")

    # 实盘模式：显示跟单统计
    # 只显示成功次数
    successful = stats.get('successful_orders', 0)
    stats_table.add_row("跟单成功", f"[bold]{successful}[/bold]次")

    success_rate = stats.get('success_rate', 0)
    sr_color = "green" if success_rate >= 90 else "yellow" if success_rate >= 70 else "red"
    stats_table.add_row("成功率", f"[{sr_color}]{success_rate:.1f}%[/{sr_color}]")

    # 显示bot实际交易额
    actual_value = stats.get('actual_traded_value', 0)
    stats_table.add_row("成交金额", f"${actual_value:.2f}")

    # 系统状态
    uptime = datetime.now() - monitor.start_time
    hours, remainder = divmod(int(uptime.total_seconds()), 3600)
    minutes, _ = divmod(remainder, 60)
    uptime_str = f"{hours:02d}:{minutes:02d}"

    system_table = Table(show_header=False, box=None, pad_edge=False)
    system_table.add_column("标签", style="cyan")
    system_table.add_column("数值", justify="right")

    is_running = monitor.executor.is_running
    status = "[green]● 运行中[/green]" if is_running else "[red]● 已停止[/red]"
    system_table.add_row("运行时间", uptime_str)
    last_update_str = format_timestamp(monitor.last_update)
    system_table.add_row("最后更新", f"[green]{last_update_str}[/green]")
    system_table.add_row("Bot状态", status)
    

    # 组装左侧面板
    # 根据模式设置面板标题
    account_title = "📊 账户"
    stats_title = "📈 统计"
    
    top_row = Columns([
        Panel(account_table, title=account_title, border_style="blue"),
        Panel(position_table, title="💼 持仓", border_style="blue"),
    ])

    bottom_row = Columns([
        Panel(stats_table, title=stats_title, border_style="blue"),
        Panel(system_table, title="⚙️  状态", border_style="blue"),
    ])

    left_content = Layout()
    left_content.split_column(
        Layout(top_row),
        Layout(bottom_row)
    )

    return Panel(left_content, title="📋 摘要", border_style="bold blue")

def create_position_view(monitor: BotMonitor) -> Panel:
    """视图1: 持仓详情"""
    table = Table(show_header=True, header_style="bold magenta", box=box.ROUNDED)
    table.add_column("排名", style="cyan", width=4)
    table.add_column("市场", style="cyan", no_wrap=False)
    table.add_column("数量", justify="right", width=8)
    table.add_column("均价", justify="right", width=8)
    table.add_column("现价", justify="right", width=8)
    table.add_column("价值", justify="right", width=10)
    table.add_column("盈亏", justify="right", width=10)
    table.add_column("盈亏%", justify="right", width=8)

    # 按价值排序
    sorted_positions = sorted(monitor.positions, key=lambda x: x.get('currentValue', 0), reverse=True)

    for idx, pos in enumerate(sorted_positions, 1):
        # 获取市场名称 - API返回的是title字段
        market_name = pos.get('title', pos.get('slug', pos.get('conditionId', '')[:20]))
        if len(market_name) > 30:
            market_name = market_name[:27] + "..."

        # 排名标记
        rank = ""
        if idx == 1:
            rank = "🥇"
        elif idx == 2:
            rank = "🥈"
        elif idx == 3:
            rank = "🥉"
        else:
            rank = f"{idx:2d}"

        # 修正字段映射: size, avgPrice, curPrice, currentValue
        size = pos.get('size', 0)
        avg_price = pos.get('avgPrice', 0)
        current_price = pos.get('curPrice', 0)
        value = pos.get('currentValue', 0)

        pnl, pnl_percent = calculate_pnl(pos)

        # 格式化
        pnl_color = "green" if pnl >= 0 else "red"
        pnl_symbol = "+" if pnl >= 0 else ""
        pnl_str = f"[{pnl_color}]{pnl_symbol}${pnl:.2f}[/{pnl_color}]"
        pnl_percent_str = f"[{pnl_color}]{pnl_symbol}{pnl_percent:.1f}%[/{pnl_color}]"

        table.add_row(
            rank,
            market_name,
            f"{size:.2f}",
            f"${avg_price:.4f}" if avg_price else "N/A",
            f"${current_price:.4f}" if current_price else "N/A",
            f"${value:.2f}",
            pnl_str,
            pnl_percent_str
        )

    return Panel(table, title="💼 持仓详情 (按1)", border_style="cyan")

def create_order_view(monitor: BotMonitor) -> Panel:
    """视图2: 订单历史"""
    table = Table(show_header=True, header_style="bold magenta", box=box.ROUNDED)
    table.add_column("时间", style="cyan", width=8)
    table.add_column("市场", no_wrap=False)
    table.add_column("方向", justify="center", width=6)
    table.add_column("数量", justify="right", width=10)
    table.add_column("价格", justify="right", width=8)
    table.add_column("状态", justify="center", width=6)

    for order in monitor.orders[:50]:
        timestamp = format_timestamp(order.get('timestamp', 0))

        # 市场名称
        asset_id = order.get('asset', '')[:20]
        market_name = order.get('question', asset_id)
        if len(market_name) > 25:
            market_name = market_name[:22] + "..."

        # 方向
        side = order.get('side', 'BUY')
        side_str = "[green]BUY[/green]" if side == 'BUY' else "[red]SELL[/red]"

        # 数量和价格
        size = order.get('myBoughtSize', order.get('size', 0))
        price = order.get('price', 0)

        # 状态
        bought_size = order.get('myBoughtSize', 0)
        if bought_size > 0:
            status = "[green]✅[/green]"
        elif order.get('botExcutedTime', 0) == -1:
            status = "[yellow]⏳[/yellow]"
        else:
            status = "[red]❌[/red]"

        table.add_row(
            timestamp,
            market_name,
            side_str,
            f"{size:.2f}" if size else "N/A",
            f"${price:.4f}" if price else "N/A",
            status
        )

    return Panel(table, title="📜 订单历史 (按2) - [最近50笔]", border_style="cyan")

def create_stats_view(monitor: BotMonitor) -> Panel:
    """视图3: 跟单统计"""
    table = Table(show_header=True, header_style="bold magenta", box=box.ROUNDED)
    table.add_column("交易者", style="cyan")
    table.add_column("跟单次数", justify="right")
    table.add_column("成功率", justify="right")
    table.add_column("实际交易额", justify="right")

    trader_stats = monitor.stats.get('trader_stats', {})

    for trader, stats in trader_stats.items():
        trader_addr = format_address(trader)
        count = stats['count']
        success = stats['success']
        success_rate = (success / count * 100) if count > 0 else 0
        actual_value = stats.get('actual_value', 0)

        sr_color = "green" if success_rate >= 90 else "yellow" if success_rate >= 70 else "red"
        success_str = f"[{sr_color}]{success_rate:.1f}%[/{sr_color}]"

        table.add_row(
            trader_addr,
            f"{success}/{count}",  # 显示 成功/总数
            success_str,
            f"[green]${actual_value:.2f}[/green]"
        )

    return Panel(table, title="📊 跟单统计 (按3) - 按交易者分组", border_style="cyan")

def create_log_view(monitor: BotMonitor) -> Panel:
    """视图4: 实时日志"""
    # 从最近的订单生成日志
    logs = []
    for order in monitor.orders[:20]:
        timestamp = format_timestamp(order.get('timestamp', 0))

        side = order.get('side', '')
        asset = order.get('asset', '')[:15]

        if order.get('myBoughtSize', 0) > 0:
            size = order.get('myBoughtSize', 0)
            logs.append(f"[{timestamp}] [INFO] ✅ Order successful: {side} {size:.2f} {asset}")
        elif order.get('botExcutedTime', 0) == -1:
            logs.append(f"[{timestamp}] [WARN] ⏳ Order expired: {side} {asset}")
        else:
            logs.append(f"[{timestamp}] [ERROR] ❌ Order failed: {side} {asset}")

    log_text = "\n".join(logs) if logs else "暂无日志"

    return Panel(log_text, title="📋 实时日志 (按4) - [最新20条]", border_style="cyan", height=20)

def create_right_panel(monitor: BotMonitor) -> Panel:
    """根据当前视图创建右侧面板"""
    if monitor.current_view == 1:
        return create_position_view(monitor)
    elif monitor.current_view == 2:
        return create_order_view(monitor)
    elif monitor.current_view == 3:
        return create_stats_view(monitor)
    else:
        return create_log_view(monitor)

async def input_thread(monitor: BotMonitor):
    """输入处理线程 - 跨平台兼容"""
    import platform

    if platform.system() == 'Windows':
        # Windows 版本：使用简单的循环，用户可以通过 Ctrl+C 退出程序
        logger.info("Windows 模式：使用 Ctrl+C 退出，界面切换功能已禁用")
        try:
            while monitor.running:
                await asyncio.sleep(1)  # 简单的循环，等待 Ctrl+C
        except KeyboardInterrupt:
            monitor.running = False
            monitor.executor.stop()
    else:
        # Unix/Linux 版本：使用原始的 tty 终端处理
        import tty
        import termios
        import select

        # 保存终端设置
        old_settings = termios.tcgetattr(sys.stdin)

        try:
            tty.setcbreak(sys.stdin.fileno())

            while monitor.running:
                # 非阻塞读取
                if select.select([sys.stdin], [], [], 0)[0]:
                    char = sys.stdin.read(1)

                    if char == 'q':
                        monitor.running = False
                        monitor.executor.stop()
                        break
                    elif char in '1234':
                        monitor.current_view = int(char)

                await asyncio.sleep(0.1)
        finally:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_settings)

async def main():
    if not settings:
        logger.error("加载配置失败，正在退出...")
        return

    # 显示当前交易模式
    mode_str = "[LIVE]"
    mode_color = "red"
    
    console.print(f"\n[bold {mode_color}]{'='*60}[/bold {mode_color}]")
    console.print(f"[bold {mode_color}]  交易模式: {mode_str}[/bold {mode_color}]")
    console.print(f"[{mode_color}]  实盘模式 - 将执行真实交易！请谨慎操作！[/{mode_color}]")
    console.print(f"[bold {mode_color}]{'='*60}[/bold {mode_color}]\n")
    
    logger.info(f"Bot 启动 - 交易模式: {mode_str}")

    # 1. Connect Database
    await db.connect()

    # 2. Initialize Client
    try:
        clob_client = await create_clob_client()
        logger.info("✅ CLOB客户端初始化成功")
    except Exception as e:
        logger.error(f"CLOB客户端初始化失败: {e}")
        return

    # 3. Initialize Services
    order_manager = OrderManager(clob_client)
    executor = TradeExecutor(order_manager)

    # 4. Initialize Monitor
    monitor = BotMonitor(executor, clob_client)

    # 5. Get API credentials for WebSocket
    api_creds = {}
    creds = None
    if hasattr(clob_client, 'creds') and clob_client.creds:
        creds = clob_client.creds
    elif hasattr(clob_client, '_creds') and clob_client._creds:
        creds = clob_client._creds
    elif hasattr(clob_client, 'key') and clob_client.key:
        creds = clob_client.key

    if creds:
        if isinstance(creds, dict):
            api_creds = {
                "key": creds.get("api_key") or creds.get("key", ""),
                "secret": creds.get("api_secret") or creds.get("secret", ""),
                "passphrase": creds.get("passphrase", "")
            }
        else:
            api_creds = {
                "key": getattr(creds, "api_key", "") or getattr(creds, "key", ""),
                "secret": getattr(creds, "api_secret", "") or getattr(creds, "secret", ""),
                "passphrase": getattr(creds, "passphrase", "")
            }
        logger.info(f"✅ API凭证已加载 (key: {api_creds['key'][:10]}...)")

    # 6. Create layout
    body = Layout()
    body.split_row(
        Layout(name="left", size=50),
        Layout(name="right")
    )

    full_layout = Layout()

    # 标题
    header_text = Text()
    header_text.append("🤖 Polymarket Copy Trading Bot - 监控面板 ", style="bold cyan")
    header_text.append("[LIVE]", style="bold red")
    
    header = Panel(
        Align.center(header_text),
        style="on blue",
        border_style="blue"
    )

    # 页脚 - 跨平台兼容
    import platform
    if platform.system() == 'Windows':
        footer_text = (
            "[cyan]界面切换: Windows下不可用[/cyan]  |  "
            "[cyan]自动刷新: 5秒[/cyan]  |  "
            "[cyan]按[/cyan] [bold]Ctrl+C[/bold]退出"
        )
    else:
        footer_text = (
            "[cyan]按[/cyan] [bold]1[/bold]持仓 [bold]2[/bold]订单 [bold]3[/bold]统计 [bold]4[/bold]日志  |  "
            "[cyan]自动刷新: 5秒[/cyan]  |  "
            "[cyan]按[/cyan] [bold]q[/bold]退出"
        )

    footer = Panel(
        footer_text,
        style="on black",
        border_style="white"
    )

    full_layout.split_column(
        Layout(header, size=3),
        body,
        Layout(footer, size=3)
    )

    # 7. Load initial data
    console.print("[cyan]正在初始化...[/cyan]")
    await monitor.update_data()

    # 8. Start background tasks
    ws_monitor_task = asyncio.create_task(start_websocket_monitor(api_creds))
    executor_task = asyncio.create_task(executor.start())
    input_task = asyncio.create_task(input_thread(monitor))

    console.print("\n[bold green]✓ Bot 已启动，按 q 退出[/bold green]\n")
    await asyncio.sleep(1)

    # 9. Main UI loop
    with Live(full_layout, console=console, screen=True, refresh_per_second=1):
        while monitor.running:
            try:
                # 每 5 秒更新数据和界面
                await monitor.update_data()

                body["left"].update(create_left_panel(monitor))
                body["right"].update(create_right_panel(monitor))

                await asyncio.sleep(5)
            except Exception as e:
                logger.error(f"UI更新错误: {e}")
                break

    # 10. Cleanup
    input_task.cancel()
    ws_monitor_task.cancel()
    executor_task.cancel()

    try:
        await asyncio.gather(input_task, ws_monitor_task, executor_task, return_exceptions=True)
    except:
        pass

    await stop_websocket_monitor()
    await db.close()
    console.print("\n[yellow]✓ Bot 已停止[/yellow]")
    logger.info("关闭完成。")

def run_with_hot_reload():
    """开发模式 - 支持热重载"""
    import subprocess
    import time
    from pathlib import Path
    
    try:
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
    except ImportError:
        print("❌ 热重载需要 watchdog 库，请先安装: pip install watchdog")
        sys.exit(1)
    
    class FileChangeHandler(FileSystemEventHandler):
        """监控文件变化并触发重启"""
        
        def __init__(self, restart_callback, watch_extensions=None):
            self.restart_callback = restart_callback
            self.last_restart = 0
            self.debounce_seconds = 1
            self.watch_extensions = watch_extensions or ['.py']
        
        def _should_trigger(self, event):
            """检查是否应该触发重启"""
            if event.is_directory:
                return False
            
            file_path = event.src_path
            file_name = os.path.basename(file_path)
            
            # 检查是否是 .env 文件或指定扩展名的文件
            is_env_file = file_name == '.env'
            is_watched_ext = any(file_path.endswith(ext) for ext in self.watch_extensions)
            
            if not (is_env_file or is_watched_ext):
                return False
            
            # 忽略 __pycache__ 目录和临时文件
            # 注意：.env 文件已经在上面被特殊处理，所以这里不会过滤掉它
            if '__pycache__' in file_path or file_name.endswith('~'):
                return False
            # 忽略以 . 开头的文件，但排除 .env
            if file_name.startswith('.') and not is_env_file:
                return False
            
            # 防抖处理
            current_time = time.time()
            if current_time - self.last_restart < self.debounce_seconds:
                return False
            
            self.last_restart = current_time
            return True
        
        def _handle_change(self, event, event_type):
            """处理文件变化"""
            if self._should_trigger(event):
                print(f"\n🔄 检测到文件变化 ({event_type}): {event.src_path}")
                self.restart_callback()
        
        def on_modified(self, event):
            self._handle_change(event, "modified")
        
        def on_created(self, event):
            self._handle_change(event, "created")
        
        def on_moved(self, event):
            # 处理重命名/移动事件（某些编辑器保存时会触发）
            if hasattr(event, 'dest_path'):
                # 创建一个模拟事件来检查目标路径
                class FakeEvent:
                    def __init__(self, path, is_dir):
                        self.src_path = path
                        self.is_directory = is_dir
                fake_event = FakeEvent(event.dest_path, event.is_directory)
                self._handle_change(fake_event, "moved")
    
    class DevRunner:
        """开发模式运行器"""
        
        def __init__(self):
            self.process = None
            self.observer = None
            self.running = True
        
        def start_bot(self):
            if self.process:
                self.stop_bot()
            
            print("\n🚀 启动 Copy Bot...")
            # 设置环境变量标记子进程，防止子进程也启动热重载
            env = os.environ.copy()
            env["COPYBOT_SUBPROCESS"] = "1"
            self.process = subprocess.Popen(
                [sys.executable, "-m", "copy_bot.main"],
                cwd=Path(__file__).parent.parent,
                env=env,
            )
        
        def stop_bot(self):
            if self.process:
                print("\n⏹️  停止 Copy Bot...")
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                self.process = None
        
        def restart_bot(self):
            print("\n🔄 重启 Copy Bot...")
            self.stop_bot()
            time.sleep(0.5)
            self.start_bot()
        
        def run(self):
            print("=" * 60)
            print("🔧 开发模式 - 热重载已启用")
            print("   监控目录: copy_bot/ (*.py)")
            print("   监控文件: .env")
            print("   按 Ctrl+C 退出")
            print("=" * 60)
            
            # 设置文件监控
            watch_path = Path(__file__).parent
            root_path = Path(__file__).parent.parent
            
            handler = FileChangeHandler(self.restart_bot, watch_extensions=['.py'])
            self.observer = Observer()
            self.observer.schedule(handler, str(watch_path), recursive=True)
            self.observer.schedule(handler, str(root_path), recursive=False)  # 监控 .env
            self.observer.start()
            
            # 启动 bot
            self.start_bot()
            
            try:
                while self.running:
                    if self.process and self.process.poll() is not None:
                        print("\n⚠️  Bot 进程已退出，3秒后重启...")
                        time.sleep(3)
                        self.start_bot()
                    time.sleep(0.5)
            except KeyboardInterrupt:
                print("\n\n👋 收到退出信号...")
            finally:
                self.running = False
                self.stop_bot()
                if self.observer:
                    self.observer.stop()
                    self.observer.join()
                print("✅ 开发模式已退出")
    
    runner = DevRunner()
    runner.run()


if __name__ == "__main__":
    # 检查是否是子进程（由热重载启动）
    is_subprocess = os.environ.get("COPYBOT_SUBPROCESS") == "1"
    
    import argparse
    parser = argparse.ArgumentParser(description="Polymarket Copy Trading Bot")
    parser.add_argument("--no-reload", action="store_true", help="禁用热重载")
    args = parser.parse_args()
    
    # 子进程或明确禁用热重载时，直接运行
    if is_subprocess or args.no_reload:
        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            pass
    else:
        # 主进程启用热重载
        run_with_hot_reload()
