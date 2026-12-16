"""Data sources. LiveSource uses the public DexScreener API (read-only)."""
import json
import random
import time
import urllib.request
from typing import Dict, List

from .models import Candidate

BASE = "https://api.dexscreener.com"


def _get(path: str):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "paper-trading-bot/0.1"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def _to_candidate(p: dict) -> Candidate | None:
    try:
        price = float(p.get("priceUsd") or 0)
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        if price <= 0 or liq <= 0:
            return None
        tx = (p.get("txns") or {}).get("m5") or {}
        vol = p.get("volume") or {}
        created = p.get("pairCreatedAt")
        age = (time.time() * 1000 - created) / 60000 if created else 1e9
        return Candidate(
            symbol=p["baseToken"]["symbol"],
            address=p["baseToken"]["address"],
            chain=p["chainId"],
            price=price,
            liquidity_usd=liq,
            volume_5m=float(vol.get("m5") or 0),
            volume_1h=float(vol.get("h1") or 0),
            buys_5m=int(tx.get("buys") or 0),
            sells_5m=int(tx.get("sells") or 0),
            age_min=age,
            fdv=float(p.get("fdv") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


class LiveSource:
    name = "dexscreener"

    def _tokens(self, chain: str, addrs: List[str]) -> List[Candidate]:
        out: Dict[str, Candidate] = {}
        for i in range(0, len(addrs), 30):
            chunk = ",".join(addrs[i:i + 30])
            for p in _get(f"/tokens/v1/{chain}/{chunk}"):
                c = _to_candidate(p)
                # keep the most liquid pair per token
                if c and (c.address not in out or c.liquidity_usd > out[c.address].liquidity_usd):
                    out[c.address] = c
        return list(out.values())

    def scan(self) -> List[Candidate]:
        profiles = _get("/token-profiles/latest/v1")
        by_chain: Dict[str, List[str]] = {}
        for p in profiles:
            by_chain.setdefault(p["chainId"], []).append(p["tokenAddress"])
        found: List[Candidate] = []
        for chain, addrs in by_chain.items():
            found += self._tokens(chain, addrs)
        return found

    def prices(self, positions) -> Dict[str, float]:
        by_chain: Dict[str, List[str]] = {}
        for p in positions:
            by_chain.setdefault(p.chain, []).append(p.address)
        out = {}
        for chain, addrs in by_chain.items():
            for c in self._tokens(chain, addrs):
                out[c.address] = c.price
        return out


class SimulatedSource:
    """Offline random-walk market, handy for demos and tests. Not predictive."""
    name = "simulated"

    def __init__(self, seed: int = 7, n: int = 12):
        self.rng = random.Random(seed)
        self.tokens: Dict[str, Candidate] = {}
        for i in range(n):
            self._new(i)

    def _new(self, i: int):
        r = self.rng
        liq = r.choice([4_000, 9_000, 20_000, 45_000, 120_000])
        v1h = liq * r.uniform(0.2, 1.5)
        spike = r.choice([0.8, 1.0, 1.5, 3.5, 5.0])
        buys, sells = r.randint(10, 90), r.randint(5, 70)
        c = Candidate(
            symbol=f"SIM{i}", address=f"sim{i}", chain="sim",
            price=r.uniform(0.0001, 0.05), liquidity_usd=liq,
            volume_5m=v1h / 12 * spike, volume_1h=v1h,
            buys_5m=buys, sells_5m=sells, age_min=r.uniform(1, 600),
            fdv=liq * r.uniform(5, 400),
        )
        self.tokens[c.address] = c

    def _step(self):
        for c in self.tokens.values():
            c.price *= max(0.2, 1 + self.rng.gauss(0.001, 0.035))
            c.age_min += 0.33
            c.buys_5m = max(0, c.buys_5m + self.rng.randint(-8, 8))
            c.sells_5m = max(0, c.sells_5m + self.rng.randint(-8, 8))

    def scan(self) -> List[Candidate]:
        self._step()
        return [Candidate(**vars(c)) for c in self.tokens.values()]

    def prices(self, positions) -> Dict[str, float]:
        return {p.address: self.tokens[p.address].price for p in positions if p.address in self.tokens}
