from dataclasses import dataclass


@dataclass
class Config:
    start_balance: float = 141.30
    # Scanner
    min_volume_spike: float = 3.0
    min_buy_ratio: float = 0.55
    # Rug check (proxies: DexScreener has no holder/LP-lock data)
    min_liquidity_usd: float = 15_000
    min_age_min: float = 2
    max_age_min: float = 24 * 60
    max_fdv_to_liquidity: float = 200
    min_txns_5m: int = 20
    # Sizer
    equity_fraction: float = 0.10     # never a fixed ticket: % of current equity
    max_open_positions: int = 3
    # Executor
    fee_pct: float = 0.003            # 0.3% per swap
    max_slippage_pct: float = 0.02    # skip if estimated slippage is above this
    stop_loss_pct: float = 0.10
    reward_multiple: float = 2.0      # take profit at 2R
    max_hold_min: float = 120
    # Engine
    tick_seconds: float = 20
