import asyncio
import logging
import sys
import os
from datetime import datetime
from collections import defaultdict

# 调整路径以从 copy_bot 导入
current_dir = os.path.dirname(os.path.abspath(__file__))
root_dir = os.path.dirname(os.path.dirname(current_dir))
if root_dir not in sys.path:
    sys.path.append(root_dir)

from copy_bot.config.settings import settings
from copy_bot.utils.fetch_data import fetch_data

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(message)s'
)
logger = logging.getLogger("check_trader_stats")

async def fetch_recent_activity(address: str, max_records: int = 1000):
    limit = 100
    offset = 0
    all_trades = []
    
    logger.info(f"  ⏳ 正在获取 {address} 的最近 {max_records} 笔交易...")
    
    while len(all_trades) < max_records:
        url = f"https://data-api.polymarket.com/activity?user={address}&limit={limit}&offset={offset}&type=TRADE"
        try:
            data = await fetch_data(url)
            if not data:
                break
                
            trades = [t for t in data if t.get('type') == 'TRADE']
            all_trades.extend(trades)
            
            # 显示进度
            print(f"\r  已获取 {len(all_trades)} 笔交易...", end="", flush=True)
            
            if len(data) < limit:
                break
            offset += limit
            # 遵守速率限制
            await asyncio.sleep(0.1)
            
        except Exception as e:
            logger.error(f"\n  ❌ 获取偏移量 {offset} 的页面时出错: {e}")
            break
            
    # 如果获取超过限制则截断
    if len(all_trades) > max_records:
        all_trades = all_trades[:max_records]

    print("") # 进度后换行
    return all_trades

def analyze_history(trades):
    if not trades:
        return None

    # 按时间戳升序排序（最旧的在前）
    trades.sort(key=lambda x: x.get('timestamp', 0))
    
    # 按资产跟踪持仓
    # 资产 -> { shares, cost_basis, realized_pnl, trades }
    positions = defaultdict(lambda: {'shares': 0.0, 'cost_basis': 0.0, 'realized_pnl': 0.0, 'trades_count': 0})
    
    for t in trades:
        asset = t.get('asset')
        side = t.get('side')
        
        # 安全的浮点数转换
        try:
            size = float(t.get('size', 0))
            # usdcSize 是交易的总 USDC 价值
            usdc_size = float(t.get('usdcSize', 0))
        except (ValueError, TypeError):
            continue
            
        if size <= 0: continue

        # 计算此交易的每股价格
        price = usdc_size / size if size > 0 else 0
        
        pos = positions[asset]
        pos['trades_count'] += 1
        
        if side == 'BUY':
            # 更新加权平均成本
            current_value = pos['shares'] * pos['cost_basis']
            new_value = current_value + usdc_size
            pos['shares'] += size
            pos['cost_basis'] = new_value / pos['shares'] if pos['shares'] > 0 else 0
            
        elif side == 'SELL':
            # 已实现盈亏 = (卖出价格 - 平均入场价格) * 卖出数量
            # 简化: (总卖出价值) - (成本基础 * 卖出数量)
            cost_of_sold_shares = pos['cost_basis'] * size
            pnl = usdc_size - cost_of_sold_shares
            
            pos['realized_pnl'] += pnl
            pos['shares'] -= size
            
            # 处理舍入误差或超卖（现货不应发生，但 API 数据可能有差异）
            if pos['shares'] < 1e-9:
                pos['shares'] = 0
                pos['cost_basis'] = 0 # 如果完全平仓则重置成本基础

    # 汇总结果
    winning_assets = 0
    losing_assets = 0
    break_even_assets = 0
    total_profit = 0.0
    total_loss = 0.0
    
    # 我们将"盈利"定义为资产的正已实现盈亏
    # 注意：这不考虑未平仓持仓的未实现盈亏
    
    for asset, data in positions.items():
        r_pnl = data['realized_pnl']
        
        # 过滤掉非常小的灰尘盈亏
        if r_pnl > 0.01:
            winning_assets += 1
            total_profit += r_pnl
        elif r_pnl < -0.01:
            losing_assets += 1
            total_loss += abs(r_pnl)
        else:
            break_even_assets += 1

    total_closed_assets = winning_assets + losing_assets
    win_rate = (winning_assets / total_closed_assets * 100) if total_closed_assets > 0 else 0
    pnl_ratio = (total_profit / total_loss) if total_loss > 0 else float('inf')
    net_pnl = total_profit - total_loss

    # 交易规模分析
    usdc_sizes = []
    for t in trades:
        try:
            s = float(t.get('usdcSize', 0))
            if s > 0:
                usdc_sizes.append(s)
        except:
            continue
            
    if usdc_sizes:
        usdc_sizes.sort()
        min_trade = usdc_sizes[0]
        max_trade = usdc_sizes[-1]
        avg_trade = sum(usdc_sizes) / len(usdc_sizes)
        median_trade = usdc_sizes[len(usdc_sizes) // 2]
    else:
        min_trade = max_trade = avg_trade = median_trade = 0

    return {
        'total_trades': len(trades),
        'unique_assets': len(positions),
        'winning_assets': winning_assets,
        'losing_assets': losing_assets,
        'win_rate': win_rate,
        'total_profit': total_profit,
        'total_loss': total_loss,
        'pnl_ratio': pnl_ratio,
        'net_pnl': net_pnl,
        'positions': positions,
        'trade_stats': {
            'min': min_trade,
            'max': max_trade,
            'avg': avg_trade,
            'median': median_trade
        }
    }

async def get_trader_stats(address: str):
    logger.info(f"\n{'='*60}")
    logger.info(f"🔍 分析交易者: {address}")
    logger.info(f"{'='*60}")

    # 1. 获取持仓（当前）
    current_portfolio_value = 0.0
    try:
        positions_url = f"https://data-api.polymarket.com/positions?user={address}"
        logger.info(f"  正在获取当前持仓...")
        positions = await fetch_data(positions_url)
        
        open_positions = [p for p in positions if float(p.get('size', 0)) > 0]
        current_portfolio_value = sum(float(p.get('currentValue', 0)) for p in open_positions)
        
        logger.info(f"  ✅ 当前开放持仓: {len(open_positions)}")
        logger.info(f"  💰 当前投资组合价值: ${current_portfolio_value:.2f}")

    except Exception as e:
        logger.error(f"  ❌ 获取持仓失败: {e}")

    # 2. 获取历史记录并分析
    try:
        all_trades = await fetch_recent_activity(address, max_records=1000)
        stats = analyze_history(all_trades)
        
        if stats:
            logger.info("\n  📊 历史表现 (基于最近 1000 笔交易):")
            logger.info(f"  📅 获取的总交易数: {stats['total_trades']}")
            logger.info(f"  🎲 交易的唯一市场/资产: {stats['unique_assets']}")
            logger.info(f"  ------------------------------------------------")
            logger.info(f"  ✅ 盈利资产: {stats['winning_assets']}")
            logger.info(f"  ❌ 亏损资产: {stats['losing_assets']}")
            logger.info(f"  🎯 胜率:     {stats['win_rate']:.2f}%")
            logger.info(f"  ------------------------------------------------")
            logger.info(f"  📈 总利润:   ${stats['total_profit']:.2f}")
            logger.info(f"  📉 总亏损:   ${stats['total_loss']:.2f}")
            logger.info(f"  💵 净盈亏:   ${stats['net_pnl']:.2f}")
            
            ratio_str = f"{stats['pnl_ratio']:.2f}" if stats['pnl_ratio'] != float('inf') else "∞"
            logger.info(f"  ⚖️  盈亏比: {ratio_str}")
            logger.info(f"  ------------------------------------------------")
            
            ts = stats['trade_stats']
            logger.info(f"\n  💰 交易规模分析 (USDC):")
            logger.info(f"  🔹 最小交易:   ${ts['min']:.2f}")
            logger.info(f"  🔹 最大交易:   ${ts['max']:.2f}")
            logger.info(f"  🔹 平均交易:   ${ts['avg']:.2f}")
            logger.info(f"  🔹 中位数交易: ${ts['median']:.2f}")
            
            # 简单的启发式建议
            # 假设最小跟单交易规模为 $1
            min_safe_scale = 1.0 / ts['median'] if ts['median'] > 0 else 0
            # 如果他们有 $5000 敞口，我们需要 1/中位数 比例
            recommended_min_bankroll = current_portfolio_value * (1.0 / ts['median']) if ts['median'] > 0 else 0
            
            logger.info(f"  ------------------------------------------------")
            logger.info(f"  💡 估计跟单所需最低资金:")
            logger.info(f"     (假设每次跟单最低 $1)")
            logger.info(f"     基于中位数交易 (${ts['median']:.2f}): ~${max(50, recommended_min_bankroll * 1.5):.2f} (安全缓冲)") # 添加缓冲
            
        else:
            logger.info("  ⚠️ 未找到交易历史。")

    except Exception as e:
        logger.error(f"  ❌ 获取/分析历史失败: {e}")
        import traceback
        traceback.print_exc()

async def main():
    # 仅在有效时加载设置
    if settings is None:
        logger.error("设置无效。")
        return

    addresses = settings.USER_ADDRESSES
    if isinstance(addresses, str):
        addresses = [addresses]
    
    if not addresses:
        logger.warning("未在 .env 中配置 USER_ADDRESSES")
        return

    tasks = [get_trader_stats(addr) for addr in addresses]
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("脚本被用户中断。")
    except Exception as e:
        logger.error(f"意外错误: {e}")
