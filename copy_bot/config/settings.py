import os
import sys
from enum import Enum
from typing import List, Optional, Union
from pydantic import Field, validator, HttpUrl, AnyHttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict
from decimal import Decimal

# 从 .env 文件加载环境变量
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '../../.env'))



class CopyStrategy(str, Enum):
    PERCENTAGE = 'PERCENTAGE'
    FIXED = 'FIXED'
    ADAPTIVE = 'ADAPTIVE'

class MultiplierTier(BaseSettings):
    min_val: float
    max_val: Optional[float] = None
    multiplier: float

class CopyStrategyConfig(BaseSettings):
    strategy: CopyStrategy = CopyStrategy.PERCENTAGE
    copySize: float = 10.0
    adaptiveMinPercent: Optional[float] = None
    adaptiveMaxPercent: Optional[float] = None
    adaptiveThreshold: Optional[float] = 500.0
    tieredMultipliers: List[MultiplierTier] = []
    tradeMultiplier: float = 1.0
    maxOrderSizeUSD: float = 100.0
    minOrderSizeUSD: float = 5.0
    maxPositionSizeUSD: Optional[float] = None
    maxDailyVolumeUSD: Optional[float] = None

class Settings(BaseSettings):
    # 必需配置
    USER_ADDRESSES: Union[List[str], str]
    PROXY_WALLET: str
    PRIVATE_KEY: str
    CLOB_HTTP_URL: str = "https://clob.polymarket.com/"
    CLOB_WS_URL: str = "wss://ws-subscriptions-clob.polymarket.com/ws"
    
    # 时间和限制
    FETCH_INTERVAL: int = 1
    TOO_OLD_TIMESTAMP: int = 24  # 小时
    TRADE_EXPIRE_SECONDS: int = 600  # 秒 - 超过此时间的交易将被跳过
    RETRY_LIMIT: int = 3
    REQUEST_TIMEOUT_MS: int = 10000
    NETWORK_RETRY_LIMIT: int = 3
    
    # 聚合
    TRADE_AGGREGATION_ENABLED: bool = False
    TRADE_AGGREGATION_WINDOW_SECONDS: int = 300
    
    # 基础设施
    MONGO_URI: str
    RPC_URL: str
    USDC_CONTRACT_ADDRESS: str = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
    
    # 策略配置（内部）
    # 将从多个环境变量在 __init__ 中填充
    COPY_STRATEGY_CONFIG: Optional[CopyStrategyConfig] = None

    # 交易参数
    MAX_PRICE_SLIPPAGE: float = 0.05  # 最大价格滑点容忍度（例如 0.05 = 5 美分）
    STOP_PROFIT_PERCENTAGE: float = 500.0  # 止盈百分比（例如 500.0 = 500%）

    RESOLVED_HIGH: float = 0.99
    RESOLVED_LOW: float = 0.01
    ZERO_THRESHOLD: float = 0.0001

    model_config = SettingsConfigDict(env_file="../.env", extra="ignore")

    @validator("USER_ADDRESSES", pre=True)
    def parse_user_addresses(cls, v):
        if isinstance(v, str):
            import json
            v = v.strip()
            if v.startswith("[") and v.endswith("]"):
                return [addr.lower().strip() for addr in json.loads(v)]
            return [addr.lower().strip() for addr in v.split(",") if addr.strip()]
        return v



    @validator("PROXY_WALLET", "USDC_CONTRACT_ADDRESS")
    def validate_eth_address(cls, v):
        import re
        if not re.match(r"^0x[a-fA-F0-9]{40}$", v):
            raise ValueError(f"Invalid Ethereum address format: {v}")
        return v

    def __init__(self, **values):
        super().__init__(**values)
        self._build_strategy_config()

    def _build_strategy_config(self):
        # 实现 parseCopyStrategy 逻辑
        strategy_name = os.getenv("COPY_STRATEGY", "PERCENTAGE").upper()
        strategy = CopyStrategy[strategy_name] if strategy_name in CopyStrategy.__members__ else CopyStrategy.PERCENTAGE
        
        config = CopyStrategyConfig(
            strategy=strategy,
            copySize=float(os.getenv("COPY_SIZE", os.getenv("COPY_PERCENTAGE", "10.0"))),
            maxOrderSizeUSD=float(os.getenv("MAX_ORDER_SIZE_USD", "100.0")),
            minOrderSizeUSD=float(os.getenv("MIN_ORDER_SIZE_USD", "5.0")),
            maxPositionSizeUSD=float(os.getenv("MAX_POSITION_SIZE_USD")) if os.getenv("MAX_POSITION_SIZE_USD") else None,
            maxDailyVolumeUSD=float(os.getenv("MAX_DAILY_VOLUME_USD")) if os.getenv("MAX_DAILY_VOLUME_USD") else None,
            tradeMultiplier=float(os.getenv("TRADE_MULTIPLIER", "1.0"))
        )
        
        if strategy == CopyStrategy.ADAPTIVE:
            config.adaptiveMinPercent = float(os.getenv("ADAPTIVE_MIN_PERCENT", config.copySize))
            config.adaptiveMaxPercent = float(os.getenv("ADAPTIVE_MAX_PERCENT", config.copySize))
            config.adaptiveThreshold = float(os.getenv("ADAPTIVE_THRESHOLD_USD", "500.0"))
            
        # 解析分层倍数
        tiers_str = os.getenv("TIERED_MULTIPLIERS")
        if tiers_str:
            config.tieredMultipliers = self._parse_tiered_multipliers(tiers_str)
            
        self.COPY_STRATEGY_CONFIG = config

    def _parse_tiered_multipliers(self, tiers_str: str) -> List[MultiplierTier]:
        tiers = []
        for tier_def in tiers_str.split(","):
            if not tier_def.strip(): continue
            parts = tier_def.split(":")
            range_part, multiplier = parts[0], float(parts[1])
            if range_part.endswith("+"):
                min_v = float(range_part[:-1])
                tiers.append(MultiplierTier(min_val=min_v, max_val=None, multiplier=multiplier))
            else:
                min_v, max_v = map(float, range_part.split("-"))
                tiers.append(MultiplierTier(min_val=min_v, max_val=max_v, multiplier=multiplier))
        return sorted(tiers, key=lambda x: x.min_val)

# 全局设置实例
try:
    settings = Settings()
except Exception as e:
    import traceback
    print(f"\n❌ 配置错误: {e}")
    traceback.print_exc()
    # 强制退出，因为没有配置无法运行
    sys.exit(1)
