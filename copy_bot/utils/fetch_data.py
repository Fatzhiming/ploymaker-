import logging
import httpx
import asyncio
from typing import Any, Optional
from ..config.settings import settings

logger = logging.getLogger(__name__)

async def fetch_data(url: str, retries: int = settings.NETWORK_RETRY_LIMIT) -> Any:
    """
    从 URL 获取数据，支持自动重试和指数退避
    模拟 src/utils/fetchData.ts 的行为
    """
    timeout = settings.REQUEST_TIMEOUT_MS / 1000.0
    retry_delay = 1.0

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        # 强制 IPv4 行为通常由操作系统/DNS 处理，httpx 中显式强制
        # 需要自定义传输，暂时跳过，因为在 Python 环境中很少出现问题
        
        for attempt in range(1, retries + 1):
            try:
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                }
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                return response.json()
            except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPStatusError) as e:
                is_last_attempt = attempt == retries
                
                if not is_last_attempt:
                    delay = retry_delay * (2 ** (attempt - 1))
                    logger.warning(f"⚠️ 网络错误 (尝试 {attempt}/{retries})，{delay}秒后重试...")
                    await asyncio.sleep(delay)
                    continue
                
                logger.error(f"❌ 网络请求在 {retries} 次尝试后失败: {url}")
                raise e
            except Exception as e:
                logger.error(f"获取 {url} 时发生意外错误: {e}")
                raise e
