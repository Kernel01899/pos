import time
from typing import List

from .agents import Equity, Executor, Logger, RugCheck, Scanner, Sizer
from .config import Config
from .models import Decision, Position


class Engine:
    def __init__(self, source, cfg: Config = None, log_path: str = "logs/decisions.jsonl"):
        self.cfg = cfg or Config()
        self.source = source
        self.scanner, self.rug = Scanner(self.cfg), RugCheck(self.cfg)
        self.sizer, self.executor = Sizer(self.cfg), Executor(self.cfg)
        self.logger = Logger(log_path)
        self.equity = Equity(self.cfg.start_balance)
        self.positions: List[Position] = []
        self.counts = {"checked": 0, "filtered": 0, "skipped": 0}
        self.lines: List[str] = []

    def _log(self, agent, action, symbol, reason, **data):
        line = self.logger.write(Decision(time.time(), agent, action, symbol, reason, data))
        self.lines.append(line)
        print(line)

    def _manage_positions(self, now: float):
        prices = self.source.prices(self.positions)
        for p in list(self.positions):
            price = prices.get(p.address)
            if price is None:
                continue
            why = self.executor.exit_reason(p, price, now)
            if why:
                cash, pnl = self.executor.close(p, price)
                self.equity.cash += cash
                self.equity.record_close(pnl)
                self.positions.remove(p)
                self._log("Executor", "EXIT", p.symbol, f"{why}, pnl ${pnl:+.2f}", pnl=pnl)

    def tick(self, now: float = None):
        now = now or time.time()
        self._manage_positions(now)
        held = {p.address for p in self.positions}
        for c in self.source.scan():
            if c.address in held:
                continue
            self.counts["checked"] += 1
            flag = self.scanner.flag(c)
            if not flag.ok:
                continue  # scanner noise is counted but not logged line by line
            self._log("Scanner", "SCAN", c.symbol, flag.reason)
            rug = self.rug.check(c)
            if not rug.ok:
                self.counts["filtered"] += 1
                self._log("RugCheck", "FILTER", c.symbol, rug.reason)
                continue
            value = self.equity.value(self.positions, {p.address: p.entry_price for p in self.positions})
            size = self.sizer.size(value, self.equity.cash, len(self.positions))
            if not size.ok:
                self.counts["skipped"] += 1
                self._log("Sizer", "SKIP", c.symbol, size.reason)
                continue
            usd = float(size.reason)
            pos = self.executor.open(c, usd, flag.reason)
            if pos is None:
                self.counts["skipped"] += 1
                self._log("Executor", "SKIP", c.symbol, "estimated slippage above cap")
                continue
            self.equity.cash -= usd
            self.positions.append(pos)
            self._log("Executor", "ENTER", c.symbol,
                      f"size ${usd:.2f}, fill {pos.entry_price:.6g}, {pos.entry_reason}")

    def summary(self) -> str:
        e = self.equity
        total = e.value(self.positions, self.source.prices(self.positions))
        c = self.counts
        return (f"balance ${total:,.2f} (start ${e.start:,.2f}, {total / e.start - 1:+.1%}) | "
                f"{e.trades} closed, {e.wins}W/{e.losses}L, hit {e.hit_rate:.0%} | "
                f"open {len(self.positions)} | checked {c['checked']}, "
                f"filtered {c['filtered']}, skipped {c['skipped']} | "
                f"PAPER TRADING: slippage and fees modeled, no real orders")

    def run(self, ticks: int = 0):
        n = 0
        while ticks == 0 or n < ticks:
            try:
                self.tick()
            except Exception as ex:  # network hiccups must not kill the loop
                print(f"tick failed: {type(ex).__name__}: {ex}")
            print(self.summary())
            n += 1
            if ticks == 0 or n < ticks:
                time.sleep(self.cfg.tick_seconds)
