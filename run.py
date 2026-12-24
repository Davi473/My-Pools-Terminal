#!/usr/bin/env python3
"""Entry point for MyPools Terminal (Uniswap V3 & V4 on Base)."""

from __future__ import annotations

import argparse
import sys

from mypools.config import load_config
from mypools.tui import render_json, render_once, run_tui


def main() -> int:
    parser = argparse.ArgumentParser(
        description="MyPools Terminal — Dashboard interativo de pools Uniswap V3 & V4 na Base"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Exibir o dashboard uma única vez no terminal e sair",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Imprimir o resumo completo do portfólio em JSON e sair",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Sobrescrever o intervalo de atualização automática (em segundos, mín. 30)",
    )
    args = parser.parse_args()

    if args.json:
        return render_json(load_config())

    if args.once:
        return render_once(load_config())

    interval = max(30, args.interval) if args.interval is not None else None
    return run_tui(interval_override=interval)


if __name__ == "__main__":
    sys.exit(main())
