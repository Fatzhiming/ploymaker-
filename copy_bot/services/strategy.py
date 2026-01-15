from decimal import Decimal, ROUND_DOWN
from typing import Optional, List, Tuple
from pydantic import BaseModel
from ..config.settings import CopyStrategyConfig, CopyStrategy, MultiplierTier

class OrderSizeCalculation(BaseModel):
    traderOrderSize: Decimal
    baseAmount: Decimal
    finalAmount: Decimal
    strategy: CopyStrategy
    cappedByMax: bool
    reducedByBalance: bool
    belowMinimum: bool
    reasoning: str

def lerp(a: Decimal, b: Decimal, t: Decimal) -> Decimal:
    """两个值之间的线性插值"""
    # 将 t 限制在 0 和 1 之间
    t = max(Decimal(0), min(Decimal(1), t))
    return a + (b - a) * t

def calculate_adaptive_percent(config: CopyStrategyConfig, trader_order_size: Decimal) -> Decimal:
    """
    根据交易者订单大小计算自适应百分比
    逻辑：
    - 大订单 (> 阈值): 缩小到 minPercent
    - 小订单 (< 阈值): 放大到 maxPercent
    """
    min_percent = Decimal(str(config.adaptiveMinPercent)) if config.adaptiveMinPercent is not None else Decimal(str(config.copySize))
    max_percent = Decimal(str(config.adaptiveMaxPercent)) if config.adaptiveMaxPercent is not None else Decimal(str(config.copySize))
    threshold = Decimal(str(config.adaptiveThreshold)) if config.adaptiveThreshold is not None else Decimal("500.0")
    base_copy_size = Decimal(str(config.copySize))

    if trader_order_size >= threshold:
        # 大订单: 缩小到 minPercent
        # 在阈值处 = copySize，超过阈值 -> minPercent
        # 实现与 TS 版本一致: min(1, size/threshold - 1)
        factor = min(Decimal(1), (trader_order_size / threshold) - Decimal(1))
        return lerp(base_copy_size, min_percent, factor)
    else:
        # 小订单: 放大到 maxPercent
        # 在 0 处 = maxPercent，在阈值处 = copySize
        factor = trader_order_size / threshold
        return lerp(max_percent, base_copy_size, factor)

def get_trade_multiplier(config: CopyStrategyConfig, trader_order_size: Decimal) -> Decimal:
    """获取给定交易大小的适当倍数"""
    # 如果配置了分层倍数则使用
    if config.tieredMultipliers:
        # 检查已排序的层级
        for tier in config.tieredMultipliers:
            tier_min = Decimal(str(tier.min_val))
            tier_max = Decimal(str(tier.max_val)) if tier.max_val is not None else None
            
            if trader_order_size >= tier_min:
                if tier_max is None or trader_order_size < tier_max:
                    return Decimal(str(tier.multiplier))
        
        # 如果没有匹配，回退到最后一个层级（与 TS 逻辑一致）
        return Decimal(str(config.tieredMultipliers[-1].multiplier))

    # 回退到单一倍数
    return Decimal(str(config.tradeMultiplier))

def calculate_order_size(
    config: CopyStrategyConfig,
    trader_order_size: float,
    available_balance: float,
    current_position_size: float = 0.0
) -> OrderSizeCalculation:
    """
    根据跟单策略计算订单大小
    所有输入都转换为 Decimal 以保证精度
    """
    # 将输入转换为 Decimal
    d_trader_size = Decimal(str(trader_order_size))
    d_balance = Decimal(str(available_balance))
    d_current_pos = Decimal(str(current_position_size))
    
    d_copy_size = Decimal(str(config.copySize))
    d_max_order = Decimal(str(config.maxOrderSizeUSD))
    d_min_order = Decimal(str(config.minOrderSizeUSD))
    d_max_pos = Decimal(str(config.maxPositionSizeUSD)) if config.maxPositionSizeUSD else None

    base_amount = Decimal(0)
    reasoning = ""

    # 步骤 1: 计算基础金额
    if config.strategy == CopyStrategy.PERCENTAGE:
        base_amount = d_trader_size * (d_copy_size / Decimal(100))
        reasoning = f"交易者 ${d_trader_size:.2f} 的 {d_copy_size}% = ${base_amount:.2f}"
    
    elif config.strategy == CopyStrategy.FIXED:
        base_amount = d_copy_size
        reasoning = f"固定金额: ${base_amount:.2f}"
    
    elif config.strategy == CopyStrategy.ADAPTIVE:
        adaptive_percent = calculate_adaptive_percent(config, d_trader_size)
        base_amount = d_trader_size * (adaptive_percent / Decimal(100))
        reasoning = f"交易者 ${d_trader_size:.2f} 的自适应 {adaptive_percent:.1f}% = ${base_amount:.2f}"
    
    else:
        raise ValueError(f"未知策略: {config.strategy}")

    # 步骤 1.5: 应用倍数
    multiplier = get_trade_multiplier(config, d_trader_size)
    final_amount = base_amount * multiplier
    
    if multiplier != Decimal(1):
        reasoning += f" → {multiplier}x 倍数: ${base_amount:.2f} → ${final_amount:.2f}"

    capped_by_max = False
    reduced_by_balance = False
    below_minimum = False

    # 步骤 2: 最大订单大小
    if final_amount > d_max_order:
        final_amount = d_max_order
        capped_by_max = True
        reasoning += f" → 限制在最大值 ${d_max_order}"

    # 步骤 3: 最大持仓大小
    if d_max_pos is not None:
        new_total_pos = d_current_pos + final_amount
        if new_total_pos > d_max_pos:
            allowed_amount = max(Decimal(0), d_max_pos - d_current_pos)
            final_amount = allowed_amount
            reasoning += f" → 减少以符合持仓限制"

    # 步骤 4: 检查最小值（提升逻辑）
    # 用户要求将小订单提升到最小大小
    if final_amount < d_min_order:
        # 检查是否因持仓限制而被限制到很小的值？
        # 如果持仓限制强制低于最小值，我们可能不应该交易，但让我们坚持简单的"提升"
        # 除非它是 0（意味着已满）
        if final_amount > 0 or (d_max_pos is None): 
             # 只有在有空间或没有限制时才提升
             # 实际上，如果 final_amount 因持仓限制为 0，我们不应该提升
             if d_max_pos is not None and final_amount == 0 and d_current_pos >= d_max_pos:
                 pass # 如果完全达到上限则不提升
             else:
                 final_amount = d_min_order
                 reasoning += f" → 提升到最小值 ${d_min_order}"

    # 步骤 5: 检查余额（99% 缓冲）
    max_affordable = d_balance * Decimal("0.99")
    if final_amount > max_affordable:
        final_amount = max_affordable
        reduced_by_balance = True
        reasoning += f" → 减少以符合余额 (${max_affordable:.2f})"

    # 最终步骤: 硬约束检查
    # 如果在所有调整后（包括提升到最小值），我们无法负担最小大小，或者
    # 余额约束再次将我们推到最小大小以下，我们必须跳过
    # 但是，如果我们因余额减少但仍高于最小值，我们应该继续
    if final_amount < d_min_order and not reduced_by_balance:
        below_minimum = True
        reasoning += f" → 余额/上限不足以达到最小值 ${d_min_order} (计算值: ${final_amount:.2f})"
        final_amount = Decimal(0)

    # 向下取整到 2 位小数（美分）
    final_amount = final_amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)

    return OrderSizeCalculation(
        traderOrderSize=d_trader_size,
        baseAmount=base_amount,
        finalAmount=final_amount,
        strategy=config.strategy,
        cappedByMax=capped_by_max,
        reducedByBalance=reduced_by_balance,
        belowMinimum=below_minimum,
        reasoning=reasoning
    )
