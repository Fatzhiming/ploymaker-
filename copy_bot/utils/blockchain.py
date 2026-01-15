import asyncio
import time
from web3 import Web3
from ..config.settings import settings

# USDC 合约 ABI（最小化）
USDC_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "payable": False,
        "stateMutability": "view",
        "type": "function",
    }
]

# 余额缓存（避免频繁调用RPC）
_balance_cache = {
    "balance": 0.0,
    "timestamp": 0.0
}
_CACHE_TTL = 30  # 缓存有效期30秒

async def get_my_balance(address: str) -> float:
    """
    获取指定地址在 Polygon 上的 USDC 余额
    带缓存和重试逻辑以处理 RPC 速率限制
    """
    global _balance_cache

    # 检查缓存
    current_time = time.time()
    if (current_time - _balance_cache["timestamp"] < _CACHE_TTL
        and _balance_cache["balance"] > 0):
        return _balance_cache["balance"]

    # 从RPC获取余额（带重试）
    max_retries = 3
    retry_delay = 1

    for attempt in range(max_retries):
        try:
            w3 = Web3(Web3.HTTPProvider(settings.RPC_URL, request_kwargs={'timeout': 10}))
            contract = w3.eth.contract(address=settings.USDC_CONTRACT_ADDRESS, abi=USDC_ABI)

            # 标准 Web3 中调用是同步的
            balance_wei = contract.functions.balanceOf(Web3.to_checksum_address(address)).call()

            # USDC 有 6 位小数
            balance_usdc = balance_wei / 10**6

            # 更新缓存
            _balance_cache["balance"] = float(balance_usdc)
            _balance_cache["timestamp"] = current_time

            return float(balance_usdc)
        except Exception as e:
            error_str = str(e)
            # 429错误需要更长的等待时间
            if "429" in error_str or "Too Many Requests" in error_str:
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2  # 指数退避
            elif attempt < max_retries - 1:
                await asyncio.sleep(0.5)

    # 所有重试都失败，使用缓存的值（只要缓存存在）
    if "balance" in _balance_cache:
        print(f"⚠️  RPC调用失败，使用缓存的余额: ${_balance_cache['balance']:.2f}")
        return _balance_cache["balance"]

    print(f"❌ 无法获取余额（已重试{max_retries}次）")
    return 0.0
