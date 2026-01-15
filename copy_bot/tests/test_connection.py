import asyncio
import logging
import sys
import os

# 获取根目录并加入 sys.path
current_dir = os.path.dirname(os.path.abspath(__file__))
root_dir = os.path.dirname(os.path.dirname(current_dir))
if root_dir not in sys.path:
    sys.path.append(root_dir)

from copy_bot.utils.clob_client import create_clob_client
from copy_bot.config.settings import settings

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("test_connection")

async def test_clob_connection():
    """
    测试与 Polymarket CLOB 的连接
    """
    try:
        logger.info("正在尝试初始化 CLOB 客户端...")
        client = await create_clob_client()
        
        logger.info("检查 API 状态...")
        try:
            # 这是一个简单的 API 调用来验证连接
            markets = client.get_markets()
            if markets:
                logger.info(f"成功连接到 CLOB。获取到市场信息。")
            
            # 验证凭据
            try:
                orders = client.get_orders()
                logger.info("成功验证 API 凭据（私钥与 API Key 有效）。")
            except Exception as e:
                logger.warning(f"获取订单失败 (可能 API Key 尚未激活): {e}")

        except Exception as e:
            logger.error(f"API 调用失败: {e}")
            raise e

        logger.info("--- 测试通过 ---")
        
    except Exception as e:
        logger.error(f"测试过程中出现异常: {e}")
        # 打印详细堆栈
        import traceback
        traceback.print_exc()
        sys.exit(1)

if __name__ == "__main__":
    asyncio.run(test_clob_connection())