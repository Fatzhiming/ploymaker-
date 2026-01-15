import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from typing import Dict, Any, List

# 调整路径以从 copy_bot 导入
current_dir = os.path.dirname(os.path.abspath(__file__))
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(current_dir))) # 正确获取项目根目录？
# 实际上更简单：
# 如果作为模块运行，通常不需要这个 hack，但为了独立脚本的安全性：
sys.path.append(os.getcwd())

from copy_bot.utils.fetch_data import fetch_data

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("fetch_history")

DATA_DIR = "data"
OUTPUT_FILE = os.path.join(DATA_DIR, "historical_trades_full.jsonl")
ADDRESS_FILE = "user_addresses.txt"

# 市场详情缓存以避免频繁调用 API
market_cache: Dict[str, Any] = {}

def get_processed_addresses(file_path: str) -> set:
    """读取输出文件以查找已处理的地址"""
    processed = set()
    if not os.path.exists(file_path):
        return processed
    
    try:
        with open(file_path, 'r') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if 'address' in data:
                        processed.add(data['address'])
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        logger.warning(f"读取现有数据时出错: {e}")
        
    return processed

async def get_market_details(asset_id: str):
    if asset_id in market_cache:
        return market_cache[asset_id]
    
    # 尝试通过 Gamma API 的资产/代币 ID 获取
    # 注意：Gamma API 结构各异，'markets' 端点通常接受 'id'（conditionId？）或我们过滤
    # 更稳健的方式是搜索或使用 CLOB/Gamma 代币查找
    # 让我们尝试使用 asset_id（token_id）的 markets 端点
    # 实际上，更简单的是：https://gamma-api.polymarket.com/markets?token_id={asset_id}
    
    url = f"https://gamma-api.polymarket.com/markets?token_id={asset_id}"
    try:
        data = await fetch_data(url)
        if isinstance(data, list) and len(data) > 0:
            market = data[0]
            market_cache[asset_id] = market
            return market
    except Exception as e:
        logger.warning(f"获取资产 {asset_id} 详情失败: {e}")
    
    return None

async def fetch_user_history(address: str, days: int = 30):
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_ts = cutoff_date.timestamp()
    
    limit = 100
    offset = 0
    collected_trades = []
    
    logger.info(f"正在处理用户: {address}")
    
    while True:
        url = f"https://data-api.polymarket.com/activity?user={address}&limit={limit}&offset={offset}&type=TRADE"
        try:
            data = await fetch_data(url)
            if not data:
                break
                
            trades = [t for t in data if t.get('type') == 'TRADE']
            if not trades:
                break
                
            # 按时间过滤
            recent_trades = []
            for t in trades:
                # 时间戳通常是秒还是毫秒？
                # Polymarket API 通常返回 'timestamp' 以秒为单位（Unix 时间戳）
                # 验证示例：1735166666
                ts = float(t.get('timestamp', 0))
                if ts >= cutoff_ts:
                    recent_trades.append(t)
                else:
                    # 我们找到了一个比截止时间更早的交易
                    # 由于 API 通常返回最新的在前（通常），我们可以停止？
                    # 小心：'activity' 端点默认排序通常是时间降序
                    pass
            
            # 如果我们过滤掉了一些因为太旧的，这是否意味着我们完成了？
            # 是的，如果是降序排序
            if any(float(t.get('timestamp', 0)) < cutoff_ts for t in trades):
                # 添加通过的那些
                collected_trades.extend([t for t in trades if float(t.get('timestamp', 0)) >= cutoff_ts])
                logger.info("  已达到时间限制。")
                break
            
            collected_trades.extend(recent_trades)
            print(f"\r  已获取 {len(collected_trades)} 笔近期交易...", end="", flush=True)

            if len(data) < limit:
                break
                
            offset += limit
            await asyncio.sleep(0.1) # 速率限制
            
        except Exception as e:
            logger.error(f"获取页面时出错: {e}")
            break
            
    print("") # 换行
    
    # 丰富交易数据
    enriched_results = []
    logger.info(f"  正在为 {len(collected_trades)} 笔交易添加市场详情...")
    
    for i, trade in enumerate(collected_trades):
        asset_id = trade.get('asset')
        market_info = await get_market_details(asset_id)
        
        enriched_trade = trade.copy()
        
        if market_info:
            enriched_trade['market_title'] = market_info.get('question')
            enriched_trade['market_slug'] = market_info.get('slug')
            enriched_trade['market_created_at'] = market_info.get('createdAt')
            enriched_trade['market_end_date'] = market_info.get('endDate')
            enriched_trade['outcomes'] = market_info.get('outcomes')
            # 如果可能，确定此代币代表哪个结果
            # market_info['tokens'] 列表通常与 outcomes 列表索引对应
        
        enriched_results.append(enriched_trade)
        
        if i % 10 == 0:
            print(f"\r  已丰富 {i+1}/{len(collected_trades)}...", end="", flush=True)
            
    print("")
    return enriched_results

async def main():
    # 1. 创建数据目录
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)
        
    # 2. 读取地址
    if not os.path.exists(ADDRESS_FILE):
        logger.error(f"文件 {ADDRESS_FILE} 未找到!")
        return
        
    with open(ADDRESS_FILE, 'r') as f:
        addresses = [line.strip() for line in f if line.strip() and not line.startswith('#')]
    
    # 3. 检查已处理的地址
    processed_addresses = get_processed_addresses(OUTPUT_FILE)
    if processed_addresses:
        logger.info(f"发现 {len(processed_addresses)} 个已处理地址，正在恢复...")
    
    # 4. 处理并追加
    # 以追加模式打开文件
    with open(OUTPUT_FILE, 'a') as f:
        for i, addr in enumerate(addresses):
            if addr in processed_addresses:
                logger.info(f"跳过 {addr} (已处理)")
                continue
                
            logger.info(f"正在处理 {i+1}/{len(addresses)}: {addr}")
            
            try:
                trades = await fetch_user_history(addr)
                
                # 写入记录
                record = {
                    "address": addr,
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "trades": trades
                }
                f.write(json.dumps(record) + "\n")
                f.flush() # 确保写入磁盘
                
                # 如果需要清除大缓存
                if len(market_cache) > 10000:
                    logger.info("正在清除市场缓存以释放内存...")
                    market_cache.clear()
                    
            except Exception as e:
                logger.error(f"处理 {addr} 失败: {e}")
                # 我们继续处理下一个地址，这样一个失败不会停止整个批次
        
    logger.info(f"✅ 处理完成。数据已保存到 {OUTPUT_FILE}")

if __name__ == "__main__":
    asyncio.run(main())
