import argparse

from .config import Config
from .engine import Engine
from .sources import LiveSource, SimulatedSource


def main():
    ap = argparse.ArgumentParser(prog="bot", description="Paper trading bot (no real orders, ever)")
    ap.add_argument("--source", choices=["live", "sim"], default="live")
    ap.add_argument("--ticks", type=int, default=0, help="0 = run until Ctrl+C")
    ap.add_argument("--tick-seconds", type=float, default=20)
    ap.add_argument("--log", default="logs/decisions.jsonl")
    a = ap.parse_args()
    cfg = Config(tick_seconds=a.tick_seconds)
    src = LiveSource() if a.source == "live" else SimulatedSource()
    eng = Engine(src, cfg, a.log)
    try:
        eng.run(a.ticks)
    except KeyboardInterrupt:
        print("\nstopped.")
    print(eng.summary())


if __name__ == "__main__":
    main()
