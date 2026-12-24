"""Configuration loader for MyPools (.env without external dependencies)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import os

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
DEFAULT_COST_BASIS_PATH = PROJECT_ROOT / "data" / "positions_cost_basis.json"


def load_dotenv_file(env_path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        values[key] = val
    return values


@dataclass
class AppConfig:
    wallet_address: str = ""
    base_rpc_url: str = ""
    usd_inflation_rate_annual: float = 2.8
    investment_start_date: str = ""
    refresh_interval_seconds: int = 300
    uniswap_v4_token_ids: list[int] = field(default_factory=list)
    etherscan_api_key: str = ""
    alchemy_api_key: str = ""
    include_closed_positions: bool = False
    env_path: Path = DEFAULT_ENV_PATH
    cost_basis_path: Path = DEFAULT_COST_BASIS_PATH

    @property
    def is_wallet_configured(self) -> bool:
        w = self.wallet_address.strip()
        return len(w) == 42 and w.startswith("0x") and not w.lower().startswith("0xseu")

    @property
    def default_start_timestamp(self) -> int | None:
        raw = self.investment_start_date.strip()
        if not raw:
            return None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                continue
        return None


def load_config(env_path: Path = DEFAULT_ENV_PATH) -> AppConfig:
    file_vals = load_dotenv_file(env_path)

    def get(key: str, default: str = "") -> str:
        return file_vals.get(key, os.environ.get(key, default)).strip()

    v4_ids: list[int] = []
    raw_v4 = get("UNISWAP_V4_TOKEN_IDS", "")
    if raw_v4:
        for part in raw_v4.split(","):
            part = part.strip()
            if part.isdigit():
                v4_ids.append(int(part))

    try:
        inflation = float(get("USD_INFLATION_RATE_ANNUAL", "2.8") or "2.8")
    except ValueError:
        inflation = 2.8

    try:
        refresh = max(30, int(get("REFRESH_INTERVAL_SECONDS", "300") or "300"))
    except ValueError:
        refresh = 300

    include_closed = get("INCLUDE_CLOSED_POSITIONS", "false").lower() in ("1", "true", "yes", "sim")

    return AppConfig(
        wallet_address=get("WALLET_ADDRESS", ""),
        base_rpc_url=get("BASE_RPC_URL", ""),
        usd_inflation_rate_annual=inflation,
        investment_start_date=get("INVESTMENT_START_DATE", ""),
        refresh_interval_seconds=refresh,
        uniswap_v4_token_ids=v4_ids,
        etherscan_api_key=get("ETHERSCAN_API_KEY", "") or get("BASESCAN_API_KEY", ""),
        alchemy_api_key=get("ALCHEMY_API_KEY", ""),
        include_closed_positions=include_closed,
        env_path=env_path,
        cost_basis_path=DEFAULT_COST_BASIS_PATH,
    )
