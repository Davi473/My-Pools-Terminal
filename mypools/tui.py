"""Interface interativa de terminal (TUI) e modo CLI para MyPools Terminal."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import termios
import threading
import time
import tty
import webbrowser

from rich import box
from rich.align import Align
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from mypools.config import AppConfig, load_config
from mypools.uniswap import PoolPosition, PortfolioSummary, UniswapBaseTracker

REFRESH_INTERVALS = [60, 300, 900, 1800]

SORT_MODES: list[tuple[str, str]] = [
    ("current_total_usd", "Valor Atual"),
    ("net_real_pnl_usd", "Resultado Real"),
    ("fees_usd", "Taxas"),
    ("impermanent_loss_usd", "IL"),
]


def fmt_usd(val: float, signed: bool = False) -> str:
    abs_val = abs(val)
    decimals = 4 if (0 < abs_val < 0.01) else 2
    if signed:
        sign = "+" if val > 0 else ("-" if val < 0 else "")
        return f"{sign}${abs_val:,.{decimals}f}"
    return f"${val:,.{decimals}f}"


def fmt_pct(val: float) -> str:
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    return f"{sign}{abs(val):.2f}%"


def fmt_amt(val: float) -> str:
    if val == 0:
        return "0"
    if abs(val) >= 1000:
        return f"{val:,.2f}"
    if abs(val) >= 1:
        return f"{val:,.4f}"
    return f"{val:.6f}"


def short_addr(addr: str) -> str:
    if len(addr) >= 12:
        return f"{addr[:6]}…{addr[-4:]}"
    return addr or "(não configurada)"


def fmt_countdown(seconds: float) -> str:
    secs = max(0, int(seconds))
    mins, rem = divmod(secs, 60)
    if mins > 0:
        return f"{mins}m {rem:02d}s"
    return f"{rem}s"


def signed_style(val: float, positive: str = "bold green", negative: str = "bold red") -> str:
    if val > 0:
        return positive
    if val < 0:
        return negative
    return "dim"


def render_range_bar(tick_lower: int, tick_upper: int, current_tick: int, width: int = 26) -> Text:
    """Renderiza uma barra visual mostrando a posição do tick atual no range."""
    bar = Text()
    if current_tick < tick_lower:
        bar.append("◀ ", style="bold red")
        bar.append("[" + "─" * width + "]", style="dim red")
        bar.append(" abaixo", style="red")
        return bar
    if current_tick >= tick_upper:
        bar.append("[" + "─" * width + "]", style="dim red")
        bar.append(" ▶ acima", style="bold red")
        return bar

    span = max(1, tick_upper - tick_lower)
    ratio = min(1.0, max(0.0, (current_tick - tick_lower) / span))
    pos = min(width - 1, max(0, int(round(ratio * (width - 1)))))
    left = "─" * pos
    right = "─" * (width - 1 - pos)
    bar.append("[", style="dim green")
    bar.append(left, style="green")
    bar.append("◆", style="bold bright_cyan")
    bar.append(right, style="green")
    bar.append("]", style="dim green")
    bar.append(f" {ratio * 100:.0f}%", style="dim")
    return bar


def sort_positions(positions: list[PoolPosition], sort_key: str) -> list[PoolPosition]:
    return sorted(positions, key=lambda p: getattr(p, sort_key, 0.0), reverse=True)


def _kpi_card(title: str, value: str, value_style: str, subtitle: str = "", sub_style: str = "dim") -> Panel:
    body = Text(justify="left")
    body.append(value, style=value_style)
    if subtitle:
        body.append("\n")
        body.append(subtitle, style=sub_style)
    return Panel(
        body,
        title=f"[bold]{title}[/bold]",
        title_align="left",
        border_style="bright_black",
        box=box.ROUNDED,
        padding=(0, 1),
    )


def build_dashboard(
    summary: PortfolioSummary | None,
    config: AppConfig,
    *,
    selected_index: int = 0,
    sort_key: str = "current_total_usd",
    fetching: bool = False,
    error: str | None = None,
    next_refresh_in: float | None = None,
    refresh_interval: int = 300,
    show_footer: bool = True,
    interactive: bool = True,
    status_message: str | None = None,
) -> Group:
    elements = []

    # ── Cabeçalho ─────────────────────────────────────────────────────────────
    header_grid = Table.grid(expand=True)
    header_grid.add_column(justify="left", ratio=3)
    header_grid.add_column(justify="right", ratio=2)

    left_header = Text()
    left_header.append("✦ MyPools Terminal", style="bold bright_cyan")
    left_header.append(" • Base (V3 & V4)\n", style="dim")
    left_header.append("Carteira: ", style="dim")
    left_header.append(
        config.wallet_address if config.is_wallet_configured else "(não configurada)",
        style="bold white" if config.is_wallet_configured else "bold yellow",
    )

    right_header = Text(justify="right")
    if fetching:
        right_header.append("⟳ Atualizando dados na Base…\n", style="bold cyan")
    elif error and summary is None:
        right_header.append("✖ Erro ao consultar RPC\n", style="bold red")
    elif summary is not None:
        ts = datetime.fromtimestamp(summary.updated_at).strftime("%H:%M:%S")
        right_header.append(f"● Atualizado às {ts}\n", style="green")
    else:
        right_header.append("… Aguardando leitura\n", style="dim")

    if next_refresh_in is not None:
        right_header.append(
            f"Auto-refresh: {refresh_interval // 60}m (próx. {fmt_countdown(next_refresh_in)})",
            style="dim",
        )
    else:
        right_header.append(f"Inflação USD: {config.usd_inflation_rate_annual:.1f}%/ano", style="dim")

    header_grid.add_row(left_header, right_header)
    elements.append(
        Panel(header_grid, border_style="cyan", box=box.ROUNDED, padding=(0, 1))
    )

    # ── Estados especiais (sem carteira / erro / carregando) ─────────────────
    if not config.is_wallet_configured:
        elements.append(
            Panel(
                Text.from_markup(
                    "[bold yellow]⚠ WALLET_ADDRESS não configurada.[/bold yellow]\n\n"
                    f"Edite o arquivo [cyan]{config.env_path}[/cyan] (ou pressione [bold]e[/bold] na TUI) "
                    "e informe sua chave pública EVM ([bold]0x...[/bold])."
                ),
                border_style="yellow",
                box=box.ROUNDED,
                padding=(1, 2),
            )
        )
    elif summary is None and error:
        elements.append(
            Panel(
                Text(f"⚠ {error}", style="bold red"),
                title="[bold red]Erro[/bold red]",
                border_style="red",
                box=box.ROUNDED,
                padding=(1, 2),
            )
        )
    elif summary is None:
        elements.append(
            Panel(
                Align.center(Text("Consultando posições Uniswap V3 & V4 na rede Base…", style="cyan")),
                border_style="bright_black",
                box=box.ROUNDED,
                padding=(2, 2),
            )
        )
    else:
        # ── Cards de Resumo Geral ─────────────────────────────────────────────
        diff_pct = (
            ((summary.total_current_usd - summary.total_invested_usd) / summary.total_invested_usd) * 100.0
            if summary.total_invested_usd > 0
            else 0.0
        )
        in_range_count = sum(1 for p in summary.positions if p.in_range)
        total_count = len(summary.positions)

        kpi_grid = Table.grid(expand=True, padding=(0, 1))
        kpi_grid.add_column(ratio=1)
        kpi_grid.add_column(ratio=1)
        kpi_grid.add_column(ratio=1)

        kpi_grid.add_row(
            _kpi_card(
                "💰 Investido",
                fmt_usd(summary.total_invested_usd),
                "bold white",
                f"{total_count} pool(s) · {in_range_count} no range",
            ),
            _kpi_card(
                "📊 Valor Atual",
                fmt_usd(summary.total_current_usd),
                "bold bright_white",
                f"{fmt_pct(diff_pct)} · Liq. {fmt_usd(summary.total_liquidity_usd)}",
                signed_style(diff_pct, "green", "red"),
            ),
            _kpi_card(
                "✨ Taxas",
                fmt_usd(summary.total_fees_usd, signed=True),
                "bold green" if summary.total_fees_usd > 0 else "dim",
                "Não coletadas",
            ),
        )
        kpi_grid.add_row(
            _kpi_card(
                "📉 Perda IL",
                fmt_usd(summary.total_il_usd, signed=True),
                signed_style(summary.total_il_usd),
                f"{fmt_pct(summary.total_il_pct)} vs HODL",
                signed_style(summary.total_il_pct, "green", "red"),
            ),
            _kpi_card(
                f"💸 Inflação ({summary.usd_inflation_rate_annual:.1f}%)",
                fmt_usd(summary.total_inflation_loss_usd, signed=True),
                "yellow" if summary.total_inflation_loss_usd < 0 else "dim",
                f"{fmt_pct(summary.total_inflation_loss_pct)} no período",
            ),
            _kpi_card(
                "🧾 Resultado Real",
                fmt_usd(summary.total_net_real_pnl_usd, signed=True),
                signed_style(summary.total_net_real_pnl_usd, "bold bright_green", "bold bright_red"),
                "Atual − Inv. − Infl.",
            ),
        )
        elements.append(kpi_grid)

        # ── Tabela de Pools Ativas ────────────────────────────────────────────
        sorted_pos = sort_positions(summary.positions, sort_key)
        sort_label = dict(SORT_MODES).get(sort_key, "Valor Atual")

        pos_table = Table(
            title=f"[bold]Pools Ativas ({len(sorted_pos)})[/bold]  [dim]Ordenado por: {sort_label}[/dim]",
            title_justify="left",
            box=box.SIMPLE_HEAVY,
            expand=True,
            header_style="bold bright_cyan",
            show_edge=False,
            padding=(0, 1),
            collapse_padding=True,
        )
        if interactive:
            pos_table.add_column("", width=1, no_wrap=True)
        pos_table.add_column("Pool", overflow="ellipsis", max_width=24, no_wrap=True)
        pos_table.add_column("Invest.", justify="right", no_wrap=True, overflow="ignore")
        pos_table.add_column("Atual" + ("▼" if sort_key == "current_total_usd" else ""), justify="right", no_wrap=True, overflow="ignore")
        pos_table.add_column("Taxas" + ("▼" if sort_key == "fees_usd" else ""), justify="right", no_wrap=True, overflow="ignore")
        pos_table.add_column("IL" + ("▼" if sort_key == "impermanent_loss_usd" else ""), justify="right", no_wrap=True, overflow="ignore")
        pos_table.add_column("Infl.", justify="right", no_wrap=True, overflow="ignore")
        pos_table.add_column("Real" + ("▼" if sort_key == "net_real_pnl_usd" else ""), justify="right", no_wrap=True, overflow="ignore")

        if not sorted_pos:
            empty_row = ["[dim]Nenhuma pool ativa encontrada na rede Base.[/dim]"] + [""] * 6
            if interactive:
                empty_row = [""] + empty_row
            pos_table.add_row(*empty_row)
        else:
            clamped_idx = max(0, min(selected_index, len(sorted_pos) - 1))
            for idx, pos in enumerate(sorted_pos):
                is_sel = interactive and idx == clamped_idx
                row_style = "on grey19" if is_sel else ""
                pool_txt = Text()
                pool_txt.append("● " if pos.in_range else "○ ", style="bold green" if pos.in_range else "bold red")
                pool_txt.append(f"[{pos.version.upper()}] ", style="cyan" if pos.version == "v4" else "magenta")
                pool_txt.append(pos.pair_label, style="bold white")
                pool_txt.append(f" ({pos.fee_pct_label})", style="dim")

                row = []
                if interactive:
                    row.append(Text("▸", style="bold bright_cyan") if is_sel else Text(" "))
                row.extend(
                    [
                        pool_txt,
                        fmt_usd(pos.invested_usd),
                        Text(fmt_usd(pos.current_total_usd), style="bold white"),
                        Text(fmt_usd(pos.fees_usd, signed=True), style="green" if pos.fees_usd > 0 else "dim"),
                        Text(
                            fmt_usd(pos.impermanent_loss_usd, signed=True),
                            style=signed_style(pos.impermanent_loss_usd, "green", "red"),
                        ),
                        Text(fmt_usd(pos.usd_inflation_loss_usd, signed=True), style="yellow" if pos.usd_inflation_loss_usd < 0 else "dim"),
                        Text(
                            fmt_usd(pos.net_real_pnl_usd, signed=True),
                            style=signed_style(pos.net_real_pnl_usd),
                        ),
                    ]
                )
                pos_table.add_row(*row, style=row_style)

        elements.append(Panel(pos_table, border_style="bright_black", box=box.ROUNDED, padding=(0, 1)))

        # ── Painel de Detalhes da Pool Selecionada ────────────────────────────
        if sorted_pos:
            sel = sorted_pos[max(0, min(selected_index, len(sorted_pos) - 1))]
            detail_grid = Table.grid(expand=True, padding=(0, 2))
            detail_grid.add_column(ratio=1)
            detail_grid.add_column(ratio=1)

            left_det = Text()
            left_det.append(f"NFT #{sel.token_id}", style="bold white")
            left_det.append(" · ", style="dim")
            left_det.append(
                "No range (ativa)" if sel.in_range else "Fora do range",
                style="bold green" if sel.in_range else "bold red",
            )
            left_det.append(f" · {sel.days_elapsed:.0f}d · origem: {sel.cost_basis_source}\n", style="dim")
            left_det.append("Saldo:   ", style="dim")
            left_det.append(
                f"{fmt_amt(sel.amount0)} {sel.token0.symbol} (${sel.price0_usd:,.4g}) + "
                f"{fmt_amt(sel.amount1)} {sel.token1.symbol} (${sel.price1_usd:,.4g})\n",
                style="white",
            )
            left_det.append("Taxas:   ", style="dim")
            left_det.append(
                f"{fmt_amt(sel.fees0)} {sel.token0.symbol} + {fmt_amt(sel.fees1)} {sel.token1.symbol} "
                f"({fmt_usd(sel.fees_usd, signed=True)})\n",
                style="green" if sel.fees_usd > 0 else "dim",
            )
            left_det.append("Uniswap: ", style="dim")
            left_det.append(sel.uniswap_url, style="underline cyan")

            right_det = Text()
            right_det.append("Range de preço (ticks):\n", style="dim")
            right_det.append_text(render_range_bar(sel.tick_lower, sel.tick_upper, sel.current_tick))
            right_det.append(
                f"\nTicks: [{sel.tick_lower} .. {sel.current_tick} .. {sel.tick_upper}]\n",
                style="dim",
            )
            right_det.append("HODL: ", style="dim")
            right_det.append(f"{fmt_usd(sel.hodl_usd)}  ", style="white")
            right_det.append("IL: ", style="dim")
            right_det.append(
                f"{fmt_usd(sel.impermanent_loss_usd, signed=True)} ({fmt_pct(sel.impermanent_loss_pct)})  ",
                style=signed_style(sel.impermanent_loss_usd, "green", "red"),
            )
            right_det.append("Real: ", style="dim")
            right_det.append(
                fmt_usd(sel.net_real_pnl_usd, signed=True),
                style=signed_style(sel.net_real_pnl_usd),
            )

            detail_grid.add_row(left_det, right_det)
            elements.append(
                Panel(
                    detail_grid,
                    title=f"[bold]Detalhes • [{sel.version.upper()}] {sel.pair_label} ({sel.fee_pct_label})[/bold]",
                    title_align="left",
                    border_style="blue",
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )

        # ── Avisos ────────────────────────────────────────────────────────────
        if summary.warnings:
            warn_text = Text()
            for idx, w in enumerate(summary.warnings):
                if idx > 0:
                    warn_text.append("\n")
                warn_text.append(f"⚠ {w}", style="yellow")
            elements.append(
                Panel(
                    warn_text,
                    title="[bold yellow]Avisos[/bold yellow]",
                    title_align="left",
                    border_style="yellow",
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )

    # ── Rodapé de Atalhos ─────────────────────────────────────────────────────
    if show_footer:
        footer = Text()
        shortcuts = [
            ("↑/↓", "Navegar"),
            ("r", "Atualizar"),
            ("s", "Ordenar"),
            ("i", "Intervalo"),
            ("e", ".env"),
            ("c", "Cost Basis"),
            ("o", "Uniswap"),
            ("q", "Sair"),
        ]
        for idx, (key, label) in enumerate(shortcuts):
            if idx > 0:
                footer.append("  ")
            footer.append(f"[{key}]", style="bold bright_cyan")
            footer.append(f" {label}", style="dim")
        if status_message:
            footer.append(f"   │  {status_message}", style="italic yellow")
        elements.append(Panel(footer, border_style="bright_black", box=box.ROUNDED, padding=(0, 1)))

    return Group(*elements)


def _open_in_terminal_editor(path: Path) -> None:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n" if path.suffix == ".json" else "", encoding="utf-8")
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        for candidate in ("nano", "vim", "vi"):
            if shutil.which(candidate):
                editor = candidate
                break
    if editor:
        subprocess.run([editor, str(path)], check=False)


def _read_key(timeout: float = 0.15) -> str | None:
    """Lê uma tecla sem bloquear (suporta setas ↑/↓)."""
    if not sys.stdin.isatty():
        time.sleep(timeout)
        return None
    rlist, _, _ = select.select([sys.stdin], [], [], timeout)
    if not rlist:
        return None
    ch = os.read(sys.stdin.fileno(), 1)
    if not ch:
        return None
    if ch == b"\x1b":
        # Possível sequência de escape (setas)
        r2, _, _ = select.select([sys.stdin], [], [], 0.02)
        if r2:
            seq = os.read(sys.stdin.fileno(), 2)
            if seq == b"[A":
                return "UP"
            if seq == b"[B":
                return "DOWN"
        return "ESC"
    return ch.decode("utf-8", errors="ignore")


def render_once(config: AppConfig) -> int:
    console = Console()
    if not config.is_wallet_configured:
        console.print(
            build_dashboard(None, config, show_footer=False, interactive=False)
        )
        return 1

    with console.status("[cyan]Consultando pools Uniswap V3 & V4 na rede Base…[/cyan]"):
        tracker = UniswapBaseTracker(config)
        summary = tracker.fetch_portfolio()

    console.print(
        build_dashboard(
            summary,
            config,
            show_footer=False,
            interactive=False,
            refresh_interval=config.refresh_interval_seconds,
        )
    )
    return 0


def render_json(config: AppConfig) -> int:
    if not config.is_wallet_configured:
        print(json.dumps({"error": "WALLET_ADDRESS não configurada no .env"}, ensure_ascii=False))
        return 1
    tracker = UniswapBaseTracker(config)
    summary = tracker.fetch_portfolio()
    print(json.dumps(asdict(summary), indent=2, ensure_ascii=False))
    return 0


def run_tui(interval_override: int | None = None) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return render_once(load_config())

    console = Console()
    config = load_config()
    refresh_interval = interval_override or config.refresh_interval_seconds

    state: dict = {
        "config": config,
        "summary": None,
        "fetching": False,
        "error": None,
        "selected_index": 0,
        "sort_idx": 0,
        "refresh_interval": refresh_interval,
        "last_fetch_started": 0.0,
        "status_message": None,
        "status_expires": 0.0,
    }
    lock = threading.Lock()

    def set_status(msg: str, duration: float = 3.5) -> None:
        with lock:
            state["status_message"] = msg
            state["status_expires"] = time.monotonic() + duration

    def trigger_fetch() -> None:
        with lock:
            if state["fetching"]:
                return
            state["fetching"] = True
            state["config"] = load_config()
            state["last_fetch_started"] = time.monotonic()
            cfg_snapshot = state["config"]

        def worker() -> None:
            try:
                tracker = UniswapBaseTracker(cfg_snapshot)
                summary = tracker.fetch_portfolio()
                with lock:
                    state["summary"] = summary
                    state["error"] = None
                    state["fetching"] = False
            except Exception as exc:
                with lock:
                    state["error"] = str(exc)
                    state["fetching"] = False

        threading.Thread(target=worker, daemon=True).start()

    def make_renderable() -> Group:
        now = time.monotonic()
        with lock:
            summary = state["summary"]
            cfg = state["config"]
            fetching = state["fetching"]
            error = state["error"]
            sel_idx = state["selected_index"]
            sort_key = SORT_MODES[state["sort_idx"]][0]
            interval = state["refresh_interval"]
            elapsed = now - state["last_fetch_started"]
            next_in = max(0.0, interval - elapsed)
            msg = state["status_message"] if now < state["status_expires"] else None

        return build_dashboard(
            summary,
            cfg,
            selected_index=sel_idx,
            sort_key=sort_key,
            fetching=fetching,
            error=error,
            next_refresh_in=next_in,
            refresh_interval=interval,
            show_footer=True,
            interactive=True,
            status_message=msg,
        )

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    trigger_fetch()

    try:
        tty.setcbreak(fd)
        with Live(make_renderable(), console=console, screen=True, auto_refresh=False) as live:
            while True:
                now = time.monotonic()
                with lock:
                    should_auto_refresh = (
                        not state["fetching"]
                        and (now - state["last_fetch_started"]) >= state["refresh_interval"]
                    )
                if should_auto_refresh:
                    trigger_fetch()

                live.update(make_renderable(), refresh=True)
                key = _read_key(timeout=0.15)
                if not key:
                    continue

                if key in ("q", "Q", "\x03"):
                    break
                elif key in ("r", "R"):
                    set_status("Atualizando pools na Base…")
                    trigger_fetch()
                elif key in ("UP", "k", "K"):
                    with lock:
                        if state["summary"] and state["summary"].positions:
                            state["selected_index"] = max(0, state["selected_index"] - 1)
                elif key in ("DOWN", "j", "J"):
                    with lock:
                        if state["summary"] and state["summary"].positions:
                            max_idx = len(state["summary"].positions) - 1
                            state["selected_index"] = min(max_idx, state["selected_index"] + 1)
                elif key in ("s", "S"):
                    with lock:
                        state["sort_idx"] = (state["sort_idx"] + 1) % len(SORT_MODES)
                        label = SORT_MODES[state["sort_idx"]][1]
                    set_status(f"Ordenação: {label}")
                elif key in ("i", "I"):
                    with lock:
                        cur = state["refresh_interval"]
                        next_vals = [v for v in REFRESH_INTERVALS if v > cur]
                        nxt = next_vals[0] if next_vals else REFRESH_INTERVALS[0]
                        state["refresh_interval"] = nxt
                    set_status(f"Intervalo de atualização: {nxt // 60} min")
                elif key in ("o", "O"):
                    url = None
                    with lock:
                        if state["summary"] and state["summary"].positions:
                            sort_key = SORT_MODES[state["sort_idx"]][0]
                            ordered = sort_positions(state["summary"].positions, sort_key)
                            idx = max(0, min(state["selected_index"], len(ordered) - 1))
                            url = ordered[idx].uniswap_url
                    if url:
                        webbrowser.open(url)
                        set_status("Abrindo posição na Uniswap…")
                elif key in ("e", "E", "c", "C"):
                    target_path = (
                        state["config"].env_path
                        if key.lower() == "e"
                        else state["config"].cost_basis_path
                    )
                    live.stop()
                    termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                    try:
                        _open_in_terminal_editor(target_path)
                    finally:
                        tty.setcbreak(fd)
                        live.start()
                    set_status(f"Recarregando após editar {target_path.name}…")
                    trigger_fetch()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    return 0
