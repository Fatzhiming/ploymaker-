import asyncio
import logging
from rich.console import Console
from rich.table import Table
from ..config.settings import settings
from ..utils.fetch_data import fetch_data

console = Console()

async def check_pnl():
    wallet = settings.PROXY_WALLET
    console.print(f"[bold cyan]🔍 详细盈亏差异检查[/bold cyan]")
    console.print(f"钱包: [yellow]{wallet}[/yellow]\n")

    try:
        # 1. 获取持仓
        positions = await fetch_data(f"https://data-api.polymarket.com/positions?user={wallet}")
        console.print(f"获取到持仓: {len(positions)}\n")

        open_pos = [p for p in positions if float(p.get('size', 0)) > 0]
        closed_pos = [p for p in positions if float(p.get('size', 0)) == 0]

        # 2. 开放持仓表格
        console.print("[bold green]📈 开放持仓:[/bold green]")
        table = Table(show_header=True, header_style="bold magenta")
        table.add_column("市场")
        table.add_column("数量", justify="right")
        table.add_column("价值", justify="right")
        table.add_column("未实现盈亏", justify="right")
        table.add_column("已实现盈亏", justify="right")

        total_open_val = 0.0
        total_unrealized = 0.0
        total_open_realized = 0.0

        for p in open_pos:
            size = float(p.get('size', 0))
            curr_val = float(p.get('currentValue', 0))
            cash_pnl = float(p.get('cashPnl', 0))
            real_pnl = float(p.get('realizedPnl', 0))
            
            total_open_val += curr_val
            total_unrealized += cash_pnl
            total_open_realized += real_pnl

            table.add_row(
                p.get('title', '未知')[:30] + "...",
                f"{size:.2f}",
                f"${curr_val:.2f}",
                f"${cash_pnl:.2f}",
                f"${real_pnl:.2f}"
            )
        
        console.print(table)
        console.print(f"   合计: 价值 ${total_open_val:.2f} | 未实现盈亏 ${total_unrealized:.2f} | 已实现盈亏 ${total_open_realized:.2f}\n")

        # 3. 总体统计
        console.print("[bold]📊 总体统计:[/bold]")
        total_closed_realized = sum(float(p.get('realizedPnl', 0)) for p in closed_pos)
        total_realized = total_open_realized + total_closed_realized
        
        console.print(f"   • 开放已实现:   ${total_open_realized:.2f}")
        console.print(f"   • 已平仓已实现: ${total_closed_realized:.2f}")
        console.print(f"   • 未实现:       ${total_unrealized:.2f}")
        console.print(f"   [bold green]💰 总已实现利润: ${total_realized:.2f}[/bold green]")

    except Exception as e:
        console.print(f"[bold red]❌ 错误:[/bold red] {e}")

if __name__ == "__main__":
    asyncio.run(check_pnl())
