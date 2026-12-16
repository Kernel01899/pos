from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Candidate:
    """A token pair snapshot coming from a data source."""
    symbol: str
    address: str
    chain: str
    price: float
    liquidity_usd: float
    volume_5m: float
    volume_1h: float
    buys_5m: int
    sells_5m: int
    age_min: float
    fdv: float = 0.0

    @property
    def buy_ratio(self) -> float:
        total = self.buys_5m + self.sells_5m
        return self.buys_5m / total if total else 0.0

    @property
    def volume_spike(self) -> float:
        """5m volume versus the average 5m slice of the last hour."""
        avg = self.volume_1h / 12 if self.volume_1h else 0.0
        return self.volume_5m / avg if avg else 0.0


@dataclass
class Position:
    symbol: str
    address: str
    chain: str
    entry_price: float      # price actually paid (after slippage)
    size_usd: float         # cash spent, fees excluded
    qty: float
    stop_price: float
    take_profit_price: float
    opened_at: float
    entry_reason: str = ""
    liquidity_usd: float = 0.0


@dataclass
class Decision:
    ts: float
    agent: str
    action: str             # SCAN, FILTER, SKIP, ENTER, EXIT
    symbol: str
    reason: str
    data: dict = field(default_factory=dict)


@dataclass
class Verdict:
    ok: bool
    reason: str
