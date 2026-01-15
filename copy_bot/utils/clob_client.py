import asyncio
import logging
from py_clob_client.client import ClobClient
from py_clob_client.constants import POLYGON
from py_clob_client.clob_types import ApiCreds
from eth_account import Account
from web3 import Web3
from ..config.settings import settings

logger = logging.getLogger(__name__)

async def detect_wallet_type(address: str, rpc_url: str) -> str:
    """
    检测钱包类型：EOA、Gnosis Safe 或 Polymarket Proxy
    返回: 'eoa', 'gnosis_safe', 'poly_proxy'
    """
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={'timeout': 10}))

        # 首先检查是否是合约
        code = w3.eth.get_code(Web3.to_checksum_address(address))
        if len(code) == 0 or code.hex() == '0x':
            return 'eoa'  # 外部拥有账户地址

        # 检查是否是 EIP-1167 最小代理合约（Polymarket 代理）
        # 最小代理字节码以 363d3d373d3d3d363d73 开头
        if code.hex().startswith('363d3d373d3d3d363d73'):
            logger.debug(f"检测到 Polymarket 代理合约: {address}")
            return 'poly_proxy'

        # 检查是否实现 Gnosis Safe 的标准接口
        gnosis_safe_selectors = {
            '0x8da5cb5b': 'getOwners()',
            '0xe75235b8': 'getThreshold()',
            '0xaffed0e0': 'nonce()',
            '0x6c19e783': 'VERSION()',
        }

        checksum_address = Web3.to_checksum_address(address)

        # 尝试调用 Gnosis Safe 的标准函数
        for selector, func_name in gnosis_safe_selectors.items():
            try:
                result = w3.eth.call({
                    'to': checksum_address,
                    'data': selector
                })

                # 如果调用成功且返回数据，说明是 Gnosis Safe
                if len(result) > 0:
                    logger.debug(f"检测到 Gnosis Safe 函数 {func_name} 存在")
                    return 'gnosis_safe'

            except Exception as e:
                logger.debug(f"Gnosis Safe 函数 {func_name} 调用失败: {e}")
                continue

        # 如果是合约但不是已知类型，默认当作 EOA 处理
        logger.warning(f"未知合约类型: {address}，当作 EOA 处理")
        return 'eoa'

    except Exception as e:
        logger.warning(f"无法检测钱包类型 (RPC 连接失败): {e}")
        logger.info(f"假设为 EOA 钱包继续...")
        return 'eoa'

# 保持向后兼容
async def is_gnosis_safe(address: str, rpc_url: str) -> bool:
    """向后兼容函数"""
    return await detect_wallet_type(address, rpc_url) == 'gnosis_safe'

async def create_clob_client() -> ClobClient:
    """
    初始化 Polymarket CLOB 客户端
    即使 RPC 失败也能继续工作
    """
    host = settings.CLOB_HTTP_URL
    chain_id = POLYGON  # 137

    # 初始化 Web3 账号
    account = Account.from_key(settings.PRIVATE_KEY)

    # 检测钱包类型（支持多种代理类型）
    wallet_type = 'eoa'  # 默认 EOA
    proxy_address = None

    try:
        wallet_type = await detect_wallet_type(settings.PROXY_WALLET, settings.RPC_URL)
        if wallet_type in ['gnosis_safe', 'poly_proxy']:
            proxy_address = settings.PROXY_WALLET
    except Exception as e:
        logger.warning(f"钱包类型检测失败，使用默认 EOA 模式: {e}")
        wallet_type = 'eoa'

    # 映射钱包类型到签名类型
    signature_type_map = {
        'eoa': 0,          # 外部拥有账户
        'poly_proxy': 1,   # Polymarket 代理
        'gnosis_safe': 2   # Gnosis Safe 多签钱包
    }
    signature_type = signature_type_map.get(wallet_type, 0)

    logger.info(f"使用钱包: {account.address}")
    logger.info(f"代理钱包类型检测: {wallet_type.upper()}")
    if wallet_type == 'gnosis_safe':
        logger.info(f"代理地址: {proxy_address}")
        logger.info(f"✅ Gnosis Safe 模式: signature_type={signature_type} + funder={proxy_address[:10]}...")
    elif wallet_type == 'poly_proxy':
        logger.info(f"代理地址: {proxy_address}")
        logger.info(f"✅ Polymarket 代理模式: signature_type={signature_type} + funder={proxy_address[:10]}...")

    # 1. 初始客户端（用于获取/创建 API Key）
    # 根据 py_clob_client 源码:
    # 外部拥有账户 = 0, Polymarket 代理 = 1, Gnosis Safe 多签 = 2
    # 对于代理合约，需要设置相应的 signature_type
    init_kwargs = {
        "host": host,
        "key": settings.PRIVATE_KEY,
        "chain_id": chain_id,
        "signature_type": signature_type
    }

    # 对于代理钱包（包括 POLY_PROXY 和 Gnosis Safe），必须设置 funder 参数
    if wallet_type in ['gnosis_safe', 'poly_proxy']:
        init_kwargs["funder"] = proxy_address

    client = ClobClient(**init_kwargs)

    # 2. 获取或创建 API 凭证（带重试）
    creds = None
    max_retries = 3
    retry_delay = 2  # 秒

    for attempt in range(max_retries):
        try:
            # 注意: Python SDK 的方法名与 JS 略有不同
            creds = client.create_api_key()
            logger.debug("创建新的 API 密钥")
            break
        except Exception as e:
            logger.debug(f"创建 API 密钥失败 (尝试 {attempt + 1}/{max_retries}): {e}")
            if attempt < max_retries - 1:
                logger.info(f"等待 {retry_delay} 秒后重试...")
                await asyncio.sleep(retry_delay)
                retry_delay *= 2  # 指数退避
            else:
                # 最后一次尝试使用 derive
                try:
                    logger.debug("尝试使用 derive_api_key...")
                    creds = client.derive_api_key()
                    logger.debug("使用 derived API 密钥")
                    break
                except Exception as e2:
                    logger.error(f"获取 API 凭证失败 (已重试 {max_retries} 次): {e2}")
                    raise

    # 3. 重新初始化带有凭据的客户端
    # 根据钱包类型设置签名参数
    final_kwargs = {
        "host": host,
        "key": settings.PRIVATE_KEY,
        "chain_id": chain_id,
        "creds": creds,
        "signature_type": signature_type
    }

    # 对于代理钱包（包括 POLY_PROXY 和 Gnosis Safe），必须设置 funder 参数
    if wallet_type in ['gnosis_safe', 'poly_proxy']:
        final_kwargs["funder"] = proxy_address

    client = ClobClient(**final_kwargs)

    return client
