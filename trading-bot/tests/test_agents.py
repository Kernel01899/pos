import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from bot.agents import Executor, RugCheck, Scanner
from bot.config import Config
from bot.engine import Engine
from bot.models import Candidate
from bot.sources import SimulatedSource


def cand(**kw):
    base = dict(symbol="T", address="a", chain="sim", price=1.0, liquidity_usd=50_000,
                volume_5m=12_000, volume_1h=36_000, buys_5m=60, sells_5m=30, age_min=30, fdv=500_000)
    base.update(kw)
    return Candidate(**base)


class AgentTests(unittest.TestCase):
    def test_scanner_requires_spike(self):
        self.assertTrue(Scanner(Config()).flag(cand()).ok)
        self.assertFalse(Scanner(Config()).flag(cand(volume_5m=3_000)).ok)

    def test_rug_blocks_low_liquidity_and_no_sells(self):
        r = RugCheck(Config())
        self.assertTrue(r.check(cand()).ok)
        self.assertFalse(r.check(cand(liquidity_usd=2_000)).ok)
        self.assertFalse(r.check(cand(sells_5m=0)).ok)
        self.assertFalse(r.check(cand(fdv=1e9)).ok)

    def test_executor_slippage_and_exits(self):
        ex = Executor(Config())
        p = ex.open(cand(), 10, "x")
        self.assertGreater(p.entry_price, 1.0)  # paid slippage
        self.assertIsNone(ex.open(cand(liquidity_usd=15_000), 1_000, "x"))  # too big for pool
        self.assertIn("stop", ex.exit_reason(p, p.stop_price * 0.99, p.opened_at))
        self.assertIn("take-profit", ex.exit_reason(p, p.take_profit_price, p.opened_at))
        cash, pnl = ex.close(p, p.entry_price)
        self.assertLess(pnl, 0)  # flat price still loses to fees + slippage

    def test_every_entry_has_reason_and_cash_balances(self):
        with tempfile.TemporaryDirectory() as d:
            e = Engine(SimulatedSource(seed=3), Config(), os.path.join(d, "log.jsonl"))
            for _ in range(60):
                e.tick()
            lines = open(e.logger.path).read().strip().splitlines()
            import json
            for ln in lines:
                rec = json.loads(ln)
                self.assertTrue(rec["reason"])
            self.assertGreaterEqual(e.equity.cash, 0)


if __name__ == "__main__":
    unittest.main()
