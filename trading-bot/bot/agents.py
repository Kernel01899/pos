"""The six agents. Each one returns a decision with a written reason."""
import json
import os
import time
from typing import List, Optional

from .config import Config
from .models import Candidate, Decision, Position, Verdict


class Scanner:
    """Flags candidates. Never trades."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def flag(self, c: Candidate) -> Verdict:
        if c.volume_spike < self.cfg.min_volume_spike:
            return Verdict(False, f"volume spike {c.volume_spike:.1f}x < {self.cfg.min_volume_spike}x")
        if c.buy_ratio < self.cfg.min_buy_ratio:
            return Verdict(False, f"buys only {c.buy_ratio:.0%} of flow")
        return Verdict(True, f"volume {c.volume_spike:.1f}x in 5m, buys {c.buy_ratio:.0%} of flow")


class RugCheck:
    """Nothing executes before a pass. Uses market-data proxies only:
    DexScreener has no holder, LP-lock or honeypot data, so this is NOT a
    substitute for an on-chain honeypot simulation."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def check(self, c: Candidate) -> Verdict:
        k = self.cfg
        if c.liquidity_usd < k.min_liquidity_usd:
            return Verdict(False, f"liquidity ${c.liquidity_usd:,.0f} < ${k.min_liquidity_usd:,.0f}")
        if c.age_min < k.min_age_min:
            return Verdict(False, f"pair only {c.age_min:.1f}m old")
        if c.age_min > k.max_age_min:
            return Verdict(False, "pair older than 24h, not a new-pair setup")
        if c.sells_5m == 0 and c.buys_5m > 5:
            return Verdict(False, "no sells at all: honeypot pattern")
        if c.buys_5m + c.sells_5m < k.min_txns_5m:
            return Verdict(False, f"only {c.buys_5m + c.sells_5m} txns in 5m")
        if c.fdv and c.fdv / c.liquidity_usd > k.max_fdv_to_liquidity:
            return Verdict(False, f"FDV/liquidity {c.fdv / c.liquidity_usd:.0f}x: thin pool")
        return Verdict(True, "passed liquidity, age, flow and FDV checks")


class Sizer:
    """Sizes from account equity. Never a fixed ticket."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def size(self, equity: float, cash: float, open_n: int) -> Verdict:
        if open_n >= self.cfg.max_open_positions:
            return Verdict(False, f"{open_n} positions open (max {self.cfg.max_open_positions})")
        usd = min(equity * self.cfg.equity_fraction, cash)
        if usd < 1:
            return Verdict(False, "not enough cash")
        return Verdict(True, f"{usd:.2f}")  # parsed by the engine


class Executor:
    """Paper executor: models fees and liquidity-based slippage."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def slippage(self, size_usd: float, liquidity_usd: float) -> float:
        # constant-product style: price impact ~ size / (liquidity / 2)
        return size_usd / (liquidity_usd / 2)

    def open(self, c: Candidate, size_usd: float, reason: str) -> Optional[Position]:
        slip = self.slippage(size_usd, c.liquidity_usd)
        if slip > self.cfg.max_slippage_pct:
            return None
        fill = c.price * (1 + slip)
        qty = (size_usd * (1 - self.cfg.fee_pct)) / fill
        risk = fill * self.cfg.stop_loss_pct
        return Position(
            symbol=c.symbol, address=c.address, chain=c.chain, entry_price=fill,
            size_usd=size_usd, qty=qty, stop_price=fill - risk,
            take_profit_price=fill + risk * self.cfg.reward_multiple,
            opened_at=time.time(), entry_reason=reason, liquidity_usd=c.liquidity_usd,
        )

    def exit_reason(self, p: Position, price: float, now: float) -> Optional[str]:
        if price <= p.stop_price:
            return f"stop {self.cfg.stop_loss_pct:.0%} hit"
        if price >= p.take_profit_price:
            return f"take-profit {self.cfg.reward_multiple:g}R"
        if (now - p.opened_at) / 60 >= self.cfg.max_hold_min:
            return f"max hold {self.cfg.max_hold_min:g}m"
        return None

    def close(self, p: Position, price: float):
        """Returns (cash_back, pnl)."""
        slip = self.slippage(p.qty * price, p.liquidity_usd)
        fill = price * (1 - min(slip, 0.5))
        cash = p.qty * fill * (1 - self.cfg.fee_pct)
        return cash, cash - p.size_usd


class Logger:
    """No trade without a reason. Writes JSONL plus a readable tail."""

    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self.n = 0

    def write(self, d: Decision) -> str:
        self.n += 1
        with open(self.path, "a") as f:
            f.write(json.dumps(d.__dict__) + "\n")
        hhmm = time.strftime("%H:%M:%S", time.localtime(d.ts))
        return f"#{self.n:<3} {hhmm} {d.action:<6} {d.symbol:<8} {d.reason}"


class Equity:
    """Balance and equity curve; updates on every close."""

    def __init__(self, start: float):
        self.start = start
        self.cash = start
        self.curve: List[float] = [start]
        self.wins = 0
        self.losses = 0

    def value(self, positions, prices) -> float:
        return self.cash + sum(p.qty * prices.get(p.address, p.entry_price) for p in positions)

    def record_close(self, pnl: float):
        if pnl > 0:
            self.wins += 1
        else:
            self.losses += 1
        self.curve.append(self.cash)

    @property
    def trades(self) -> int:
        return self.wins + self.losses

    @property
    def hit_rate(self) -> float:
        return self.wins / self.trades if self.trades else 0.0
