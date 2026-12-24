"""Uniswap V3 & V4 on Base mainnet fetcher, liquidity math, IL and USD inflation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import requests

from mypools.abi import (
    decode_string_return,
    decode_words,
    encode_call,
    pad_address,
    pad_bytes32,
    pad_int,
    pad_uint,
    to_signed,
    word_to_address,
)
from mypools.config import AppConfig
from mypools.keccak import keccak256
from mypools.prices import ZERO_ADDRESS, PriceService
from mypools.rpc import BaseRpcClient, RpcError

# Official Base Mainnet (Chain ID 8453) Uniswap contracts
V3_POSITION_MANAGER = "0x03a520b32C04BF3bEEf7BEb72E919cf822Ed34f1"
V3_FACTORY = "0x33128a8fC17869897dcE68Ed026d694621f6FDfD"

V4_POOL_MANAGER = "0x498581fF718922c3f8e6A244956aF099B2652b2b"
V4_POSITION_MANAGER = "0x7C5f5A4bBd8fD63184577525326123b519429bDc"
V4_STATE_VIEW = "0xA3c0c9b65baD0b08107Aa264b0f3dB444b867A71"
V4_DYNAMIC_FEE_FLAG = 0x800000

MAX_UINT128 = (1 << 128) - 1
UINT256_MASK = (1 << 256) - 1
Q96 = 2**96
Q128 = 2**128

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
INCREASE_LIQUIDITY_TOPIC = "0x3067048beee31b25b2f1681f88dac838c8bba36af25bfb2b7cf7473a5847e35f"
DECREASE_LIQUIDITY_TOPIC = "0x26f6a048ee9138f2c0ce266f322cb99228e8d619ae2bff30c67f8dcf9d2377b4"


@dataclass
class TokenInfo:
    address: str
    symbol: str
    decimals: int


@dataclass
class PoolPosition:
    version: str  # "v3" or "v4"
    token_id: int
    token0: TokenInfo
    token1: TokenInfo
    fee_tier: int  # e.g. 500, 3000, 10000
    is_dynamic_fee: bool
    tick_lower: int
    tick_upper: int
    current_tick: int
    liquidity: int
    in_range: bool
    amount0: float
    amount1: float
    fees0: float
    fees1: float
    price0_usd: float
    price1_usd: float
    liquidity_usd: float
    fees_usd: float
    current_total_usd: float
    invested_usd: float
    hodl_usd: float
    impermanent_loss_usd: float
    impermanent_loss_pct: float
    usd_inflation_loss_usd: float
    usd_inflation_loss_pct: float
    net_real_pnl_usd: float
    entry_timestamp: int
    days_elapsed: float
    cost_basis_source: str

    @property
    def key(self) -> str:
        return f"{self.version}:{self.token_id}"

    @property
    def pair_label(self) -> str:
        return f"{self.token0.symbol}/{self.token1.symbol}"

    @property
    def fee_pct_label(self) -> str:
        if self.is_dynamic_fee and self.fee_tier == 0:
            return "Dinâmica"
        pct = self.fee_tier / 10000.0
        base = f"{pct:.2f}%" if pct >= 0.01 else f"{pct:.4f}%"
        return f"{base} (din.)" if self.is_dynamic_fee else base

    @property
    def uniswap_url(self) -> str:
        return f"https://app.uniswap.org/positions/{self.version}/base/{self.token_id}"


@dataclass
class PortfolioSummary:
    wallet_address: str
    updated_at: int
    positions: list[PoolPosition] = field(default_factory=list)
    total_invested_usd: float = 0.0
    total_liquidity_usd: float = 0.0
    total_fees_usd: float = 0.0
    total_current_usd: float = 0.0
    total_hodl_usd: float = 0.0
    total_il_usd: float = 0.0
    total_il_pct: float = 0.0
    total_inflation_loss_usd: float = 0.0
    total_inflation_loss_pct: float = 0.0
    total_net_real_pnl_usd: float = 0.0
    usd_inflation_rate_annual: float = 2.8
    v4_unindexed_count: int = 0
    warnings: list[str] = field(default_factory=list)


def get_amounts_for_liquidity(
    sqrt_price_x96: int,
    tick_lower: int,
    tick_upper: int,
    liquidity: int,
) -> tuple[float, float]:
    """Return raw (unscaled) token0 and token1 amounts for a concentrated liquidity position."""
    if liquidity <= 0 or sqrt_price_x96 <= 0:
        return 0.0, 0.0
    sqrt_p = sqrt_price_x96 / Q96
    sqrt_pa = 1.0001 ** (tick_lower / 2.0)
    sqrt_pb = 1.0001 ** (tick_upper / 2.0)
    if sqrt_pa > sqrt_pb:
        sqrt_pa, sqrt_pb = sqrt_pb, sqrt_pa

    if sqrt_p <= sqrt_pa:
        amount0 = liquidity * (1.0 / sqrt_pa - 1.0 / sqrt_pb)
        amount1 = 0.0
    elif sqrt_p >= sqrt_pb:
        amount0 = 0.0
        amount1 = liquidity * (sqrt_pb - sqrt_pa)
    else:
        amount0 = liquidity * (1.0 / sqrt_p - 1.0 / sqrt_pb)
        amount1 = liquidity * (sqrt_p - sqrt_pa)
    return max(0.0, amount0), max(0.0, amount1)


def compute_v4_pool_id(
    currency0: str,
    currency1: str,
    fee: int,
    tick_spacing: int,
    hooks: str,
) -> str:
    encoded = (
        pad_address(currency0)
        + pad_address(currency1)
        + pad_uint(fee)
        + pad_int(tick_spacing)
        + pad_address(hooks)
    )
    return "0x" + keccak256(bytes.fromhex(encoded)).hex()


class CostBasisStore:
    """Persists initial USD investment, initial token amounts, and entry date per position."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self._data = {}
        else:
            self._data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")

    def get(self, key: str) -> dict | None:
        return self._data.get(key)

    def set(self, key: str, record: dict) -> None:
        self._data[key] = record
        self.save()


class UniswapBaseTracker:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.rpc = BaseRpcClient(primary_url=config.base_rpc_url or None)
        self.prices = PriceService()
        self.cost_basis = CostBasisStore(config.cost_basis_path)
        self._token_cache: dict[str, TokenInfo] = {
            ZERO_ADDRESS: TokenInfo(ZERO_ADDRESS, "ETH", 18),
            "0x4200000000000000000000000000000000000006": TokenInfo(
                "0x4200000000000000000000000000000000000006", "WETH", 18
            ),
            "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": TokenInfo(
                "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "USDC", 6
            ),
            "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": TokenInfo(
                "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf", "cbBTC", 8
            ),
        }

    def get_token_info(self, address: str) -> TokenInfo:
        low = address.lower()
        if low in self._token_cache:
            return self._token_cache[low]

        symbol = low[:6] + "..." + low[-4:]
        decimals = 18
        try:
            res_sym = self.rpc.eth_call(low, encode_call("symbol()"))
            decoded = decode_string_return(res_sym)
            if decoded:
                symbol = decoded
        except Exception:
            pass
        try:
            res_dec = self.rpc.eth_call(low, encode_call("decimals()"))
            words = decode_words(res_dec)
            if words:
                decimals = int(words[0])
        except Exception:
            pass

        info = TokenInfo(low, symbol, decimals)
        self._token_cache[low] = info
        return info

    def _discover_v3_token_ids(self, wallet: str) -> list[int]:
        res = self.rpc.eth_call(V3_POSITION_MANAGER, encode_call("balanceOf(address)", pad_address(wallet)))
        words = decode_words(res)
        count = words[0] if words else 0
        token_ids: list[int] = []
        for idx in range(count):
            tid_hex = self.rpc.eth_call(
                V3_POSITION_MANAGER,
                encode_call("tokenOfOwnerByIndex(address,uint256)", pad_address(wallet), pad_uint(idx)),
            )
            tid_words = decode_words(tid_hex)
            if tid_words:
                token_ids.append(tid_words[0])
        return token_ids

    def _discover_v4_token_ids(self, wallet: str) -> tuple[list[int], int]:
        """Return (discovered_owned_v4_token_ids, missing_count_from_balanceOf)."""
        try:
            res = self.rpc.eth_call(V4_POSITION_MANAGER, encode_call("balanceOf(address)", pad_address(wallet)))
            words = decode_words(res)
            expected_balance = words[0] if words else 0
        except Exception:
            expected_balance = 0

        candidates: set[int] = set(self.config.uniswap_v4_token_ids)

        if expected_balance > 0 and len(candidates) < expected_balance:
            # Option 1: Alchemy NFT API (free tier)
            if self.config.alchemy_api_key:
                try:
                    url = (
                        f"https://base-mainnet.g.alchemy.com/nft/v3/{self.config.alchemy_api_key}"
                        f"/getNFTsForOwner?owner={wallet}&contractAddresses[]={V4_POSITION_MANAGER}&withMetadata=false"
                    )
                    resp = requests.get(url, timeout=10)
                    if resp.ok:
                        for nft in resp.json().get("ownedNfts", []):
                            tid_raw = str(nft.get("tokenId", ""))
                            if tid_raw.startswith("0x"):
                                candidates.add(int(tid_raw, 16))
                            elif tid_raw.isdigit():
                                candidates.add(int(tid_raw))
                except Exception:
                    pass

            # Option 2: Etherscan v2 API (Base chainid=8453)
            if self.config.etherscan_api_key and len(candidates) < expected_balance:
                try:
                    url = (
                        "https://api.etherscan.io/v2/api?chainid=8453&module=account&action=tokennfttx"
                        f"&address={wallet}&contractaddress={V4_POSITION_MANAGER}"
                        f"&apikey={self.config.etherscan_api_key}"
                    )
                    resp = requests.get(url, timeout=10)
                    if resp.ok:
                        data = resp.json()
                        if isinstance(data.get("result"), list):
                            for tx in data["result"]:
                                tid_raw = str(tx.get("tokenID", ""))
                                if tid_raw.isdigit():
                                    candidates.add(int(tid_raw))
                except Exception:
                    pass

            # Option 3: Quick recent-blocks RPC scan (~100k blocks)
            if len(candidates) < expected_balance:
                try:
                    latest = self.rpc.block_number()
                    padded_wallet = "0x" + pad_address(wallet)
                    step = 9000
                    for start in range(max(0, latest - 45000), latest + 1, step):
                        end = min(latest, start + step - 1)
                        try:
                            logs = self.rpc.get_logs(
                                {
                                    "address": V4_POSITION_MANAGER,
                                    "fromBlock": hex(start),
                                    "toBlock": hex(end),
                                    "topics": [TRANSFER_TOPIC, None, padded_wallet],
                                }
                            )
                            for log in logs:
                                topics = log.get("topics", [])
                                if len(topics) >= 4:
                                    candidates.add(int(topics[3], 16))
                        except Exception:
                            break
                except Exception:
                    pass

        owned: list[int] = []
        wallet_low = wallet.lower()
        for tid in sorted(candidates):
            try:
                owner_hex = self.rpc.eth_call(V4_POSITION_MANAGER, encode_call("ownerOf(uint256)", pad_uint(tid)))
                owner_words = decode_words(owner_hex)
                if owner_words and word_to_address(owner_words[0]).lower() == wallet_low:
                    owned.append(tid)
            except Exception:
                continue

        missing = max(0, expected_balance - len(owned))
        return owned, missing

    def _fetch_v3_raw(self, wallet: str, token_id: int) -> dict | None:
        pos_hex = self.rpc.eth_call(V3_POSITION_MANAGER, encode_call("positions(uint256)", pad_uint(token_id)))
        w = decode_words(pos_hex)
        if len(w) < 12:
            return None

        token0_addr = word_to_address(w[2])
        token1_addr = word_to_address(w[3])
        fee = int(w[4])
        tick_lower = to_signed(w[5], 24)
        tick_upper = to_signed(w[6], 24)
        liquidity = int(w[7])
        tokens_owed0 = int(w[10])
        tokens_owed1 = int(w[11])

        # Exact uncollected fees via static collect() call as owner
        fee0_raw = tokens_owed0
        fee1_raw = tokens_owed1
        try:
            collect_data = encode_call(
                "collect((uint256,address,uint128,uint128))",
                pad_uint(token_id),
                pad_address(wallet),
                pad_uint(MAX_UINT128),
                pad_uint(MAX_UINT128),
            )
            collect_hex = self.rpc.eth_call(V3_POSITION_MANAGER, collect_data, sender=wallet)
            cw = decode_words(collect_hex)
            if len(cw) >= 2:
                fee0_raw = int(cw[0])
                fee1_raw = int(cw[1])
        except Exception:
            pass

        if not self.config.include_closed_positions and liquidity == 0 and fee0_raw == 0 and fee1_raw == 0:
            return None

        pool_hex = self.rpc.eth_call(
            V3_FACTORY,
            encode_call("getPool(address,address,uint24)", pad_address(token0_addr), pad_address(token1_addr), pad_uint(fee)),
        )
        pool_words = decode_words(pool_hex)
        if not pool_words:
            return None
        pool_addr = word_to_address(pool_words[0])
        if pool_addr == ZERO_ADDRESS:
            return None

        slot0_hex = self.rpc.eth_call(pool_addr, encode_call("slot0()"))
        sw = decode_words(slot0_hex)
        if len(sw) < 2:
            return None
        sqrt_price_x96 = int(sw[0])
        current_tick = to_signed(sw[1], 24)
        lp_fee = int(sw[3]) if len(sw) >= 4 else 0
        is_dynamic_fee = fee == V4_DYNAMIC_FEE_FLAG
        effective_fee = lp_fee if is_dynamic_fee else fee

        return {
            "version": "v3",
            "token_id": token_id,
            "token0_addr": token0_addr,
            "token1_addr": token1_addr,
            "fee": fee,
            "tick_lower": tick_lower,
            "tick_upper": tick_upper,
            "current_tick": current_tick,
            "sqrt_price_x96": sqrt_price_x96,
            "liquidity": liquidity,
            "fee0_raw": fee0_raw,
            "fee1_raw": fee1_raw,
        }

    def _fetch_v4_raw(self, token_id: int) -> dict | None:
        info_hex = self.rpc.eth_call(
            V4_POSITION_MANAGER,
            encode_call("getPoolAndPositionInfo(uint256)", pad_uint(token_id)),
        )
        w = decode_words(info_hex)
        if len(w) < 6:
            return None

        currency0 = word_to_address(w[0])
        currency1 = word_to_address(w[1])
        fee = int(w[2])
        tick_spacing = to_signed(w[3], 24)
        hooks = word_to_address(w[4])
        packed_info = int(w[5])

        tick_lower = to_signed((packed_info >> 8) & 0xFFFFFF, 24)
        tick_upper = to_signed((packed_info >> 32) & 0xFFFFFF, 24)
        pool_id = compute_v4_pool_id(currency0, currency1, fee, tick_spacing, hooks)

        liq_hex = self.rpc.eth_call(
            V4_POSITION_MANAGER,
            encode_call("getPositionLiquidity(uint256)", pad_uint(token_id)),
        )
        liq_words = decode_words(liq_hex)
        liquidity = int(liq_words[0]) if liq_words else 0

        slot0_hex = self.rpc.eth_call(V4_STATE_VIEW, encode_call("getSlot0(bytes32)", pad_bytes32(pool_id)))
        sw = decode_words(slot0_hex)
        if len(sw) < 2:
            return None
        sqrt_price_x96 = int(sw[0])
        current_tick = to_signed(sw[1], 24)
        lp_fee = int(sw[3]) if len(sw) >= 4 else 0
        is_dynamic_fee = fee == V4_DYNAMIC_FEE_FLAG
        effective_fee = lp_fee if is_dynamic_fee else fee

        fee0_raw = 0
        fee1_raw = 0
        if liquidity > 0:
            try:
                pos_state_hex = self.rpc.eth_call(
                    V4_STATE_VIEW,
                    encode_call(
                        "getPositionInfo(bytes32,address,int24,int24,bytes32)",
                        pad_bytes32(pool_id),
                        pad_address(V4_POSITION_MANAGER),
                        pad_int(tick_lower),
                        pad_int(tick_upper),
                        pad_uint(token_id),
                    ),
                )
                ps = decode_words(pos_state_hex)
                fg_hex = self.rpc.eth_call(
                    V4_STATE_VIEW,
                    encode_call(
                        "getFeeGrowthInside(bytes32,int24,int24)",
                        pad_bytes32(pool_id),
                        pad_int(tick_lower),
                        pad_int(tick_upper),
                    ),
                )
                fg = decode_words(fg_hex)
                if len(ps) >= 3 and len(fg) >= 2:
                    pos_liq = int(ps[0]) or liquidity
                    delta0 = (fg[0] - ps[1]) & UINT256_MASK
                    delta1 = (fg[1] - ps[2]) & UINT256_MASK
                    fee0_raw = (delta0 * pos_liq) // Q128
                    fee1_raw = (delta1 * pos_liq) // Q128
            except Exception:
                pass

        if not self.config.include_closed_positions and liquidity == 0 and fee0_raw == 0 and fee1_raw == 0:
            return None

        return {
            "version": "v4",
            "token_id": token_id,
            "token0_addr": currency0,
            "token1_addr": currency1,
            "fee": effective_fee,
            "is_dynamic_fee": is_dynamic_fee,
            "tick_lower": tick_lower,
            "tick_upper": tick_upper,
            "current_tick": current_tick,
            "sqrt_price_x96": sqrt_price_x96,
            "liquidity": liquidity,
            "fee0_raw": fee0_raw,
            "fee1_raw": fee1_raw,
        }

    def _try_fetch_v3_onchain_cost_basis(
        self,
        token_id: int,
        token0: TokenInfo,
        token1: TokenInfo,
    ) -> dict | None:
        """If Etherscan v2 API key is configured, compute exact historical deposit USD & amounts."""
        if not self.config.etherscan_api_key:
            return None
        try:
            tid_topic = "0x" + pad_uint(token_id)
            url = (
                "https://api.etherscan.io/v2/api?chainid=8453&module=logs&action=getLogs"
                f"&address={V3_POSITION_MANAGER}&topic0={INCREASE_LIQUIDITY_TOPIC}&topic1={tid_topic}"
                f"&apikey={self.config.etherscan_api_key}"
            )
            resp = requests.get(url, timeout=10)
            if not resp.ok:
                return None
            logs = resp.json().get("result")
            if not isinstance(logs, list) or not logs:
                return None

            total_usd = 0.0
            total_amt0 = 0.0
            total_amt1 = 0.0
            first_ts = int(time.time())

            for log in logs:
                words = decode_words(log.get("data", ""))
                if len(words) < 3:
                    continue
                ts = int(log.get("timeStamp", "0x0"), 16)
                if ts > 0:
                    first_ts = min(first_ts, ts)
                amt0 = words[1] / (10**token0.decimals)
                amt1 = words[2] / (10**token1.decimals)
                p0 = self.prices.get_historical_price(token0.address, ts)
                p1 = self.prices.get_historical_price(token1.address, ts)
                total_amt0 += amt0
                total_amt1 += amt1
                total_usd += amt0 * p0 + amt1 * p1

            # Subtract DecreaseLiquidity withdrawals if any
            url_dec = (
                "https://api.etherscan.io/v2/api?chainid=8453&module=logs&action=getLogs"
                f"&address={V3_POSITION_MANAGER}&topic0={DECREASE_LIQUIDITY_TOPIC}&topic1={tid_topic}"
                f"&apikey={self.config.etherscan_api_key}"
            )
            resp_dec = requests.get(url_dec, timeout=10)
            if resp_dec.ok and isinstance(resp_dec.json().get("result"), list):
                for log in resp_dec.json()["result"]:
                    words = decode_words(log.get("data", ""))
                    if len(words) < 3:
                        continue
                    ts = int(log.get("timeStamp", "0x0"), 16)
                    amt0 = words[1] / (10**token0.decimals)
                    amt1 = words[2] / (10**token1.decimals)
                    p0 = self.prices.get_historical_price(token0.address, ts)
                    p1 = self.prices.get_historical_price(token1.address, ts)
                    total_amt0 = max(0.0, total_amt0 - amt0)
                    total_amt1 = max(0.0, total_amt1 - amt1)
                    total_usd = max(0.0, total_usd - (amt0 * p0 + amt1 * p1))

            if total_usd > 0:
                return {
                    "invested_usd": round(total_usd, 4),
                    "initial_amount0": total_amt0,
                    "initial_amount1": total_amt1,
                    "entry_timestamp": first_ts,
                    "entry_date": datetime.fromtimestamp(first_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
                    "source": "onchain_history",
                }
        except Exception:
            pass
        return None

    def _resolve_cost_basis(
        self,
        key: str,
        version: str,
        token_id: int,
        token0: TokenInfo,
        token1: TokenInfo,
        amount0_now: float,
        amount1_now: float,
        liquidity_usd_now: float,
        now_ts: int,
    ) -> dict:
        existing = self.cost_basis.get(key)
        if existing:
            # Allow user to edit entry_date in JSON and have it take precedence
            entry_ts = int(existing.get("entry_timestamp") or now_ts)
            if existing.get("entry_date"):
                for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
                    try:
                        entry_ts = int(
                            datetime.strptime(existing["entry_date"], fmt)
                            .replace(tzinfo=timezone.utc)
                            .timestamp()
                        )
                        break
                    except ValueError:
                        pass
            existing["entry_timestamp"] = entry_ts
            return existing

        # Try exact on-chain history first if API key available
        if version == "v3":
            hist = self._try_fetch_v3_onchain_cost_basis(token_id, token0, token1)
            if hist:
                self.cost_basis.set(key, hist)
                return hist

        # Otherwise create a first-seen baseline snapshot (user can edit in JSON anytime)
        entry_ts = self.config.default_start_timestamp or now_ts
        record = {
            "pair": f"{token0.symbol}/{token1.symbol}",
            "invested_usd": round(liquidity_usd_now, 4),
            "initial_amount0": amount0_now,
            "initial_amount1": amount1_now,
            "entry_timestamp": entry_ts,
            "entry_date": datetime.fromtimestamp(entry_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
            "source": "first_seen_snapshot",
            "note": "Você pode editar invested_usd, initial_amount0, initial_amount1 e entry_date (YYYY-MM-DD) para refletir o depósito original.",
        }
        self.cost_basis.set(key, record)
        return record

    def fetch_portfolio(self) -> PortfolioSummary:
        wallet = self.config.wallet_address.strip()
        now_ts = int(time.time())
        summary = PortfolioSummary(
            wallet_address=wallet,
            updated_at=now_ts,
            usd_inflation_rate_annual=self.config.usd_inflation_rate_annual,
        )

        if not self.config.is_wallet_configured:
            summary.warnings.append("Configure WALLET_ADDRESS no arquivo .env")
            return summary

        self.cost_basis.load()
        raw_positions: list[dict] = []

        # 1. Uniswap V3 on Base (100% automatic via RPC)
        try:
            v3_ids = self._discover_v3_token_ids(wallet)
            for tid in v3_ids:
                try:
                    raw = self._fetch_v3_raw(wallet, tid)
                    if raw:
                        raw_positions.append(raw)
                except Exception as exc:
                    summary.warnings.append(f"V3 #{tid}: {exc}")
        except RpcError as exc:
            summary.warnings.append(f"Erro RPC V3: {exc}")

        # 2. Uniswap V4 on Base
        try:
            v4_ids, missing_v4 = self._discover_v4_token_ids(wallet)
            summary.v4_unindexed_count = missing_v4
            if missing_v4 > 0:
                summary.warnings.append(
                    f"{missing_v4} posição(ões) V4 detectada(s) na carteira: adicione UNISWAP_V4_TOKEN_IDS ou ALCHEMY_API_KEY no .env"
                )
            for tid in v4_ids:
                try:
                    raw = self._fetch_v4_raw(tid)
                    if raw:
                        raw_positions.append(raw)
                except Exception as exc:
                    summary.warnings.append(f"V4 #{tid}: {exc}")
        except Exception as exc:
            summary.warnings.append(f"Erro RPC V4: {exc}")

        # 3. Fetch token metadata & current USD prices in one batch
        all_token_addrs: list[str] = []
        for raw in raw_positions:
            all_token_addrs.append(raw["token0_addr"])
            all_token_addrs.append(raw["token1_addr"])
        prices = self.prices.get_current_prices(all_token_addrs) if all_token_addrs else {}

        # 4. Build PoolPosition objects with IL & USD inflation math
        annual_inf = self.config.usd_inflation_rate_annual / 100.0
        for raw in raw_positions:
            t0 = self.get_token_info(raw["token0_addr"])
            t1 = self.get_token_info(raw["token1_addr"])
            p0 = prices.get(t0.address, 0.0)
            p1 = prices.get(t1.address, 0.0)

            amt0_raw, amt1_raw = get_amounts_for_liquidity(
                raw["sqrt_price_x96"],
                raw["tick_lower"],
                raw["tick_upper"],
                raw["liquidity"],
            )
            amt0 = amt0_raw / (10**t0.decimals)
            amt1 = amt1_raw / (10**t1.decimals)
            fee0 = raw["fee0_raw"] / (10**t0.decimals)
            fee1 = raw["fee1_raw"] / (10**t1.decimals)

            liq_usd = amt0 * p0 + amt1 * p1
            fees_usd = fee0 * p0 + fee1 * p1
            current_total_usd = liq_usd + fees_usd

            key = f"{raw['version']}:{raw['token_id']}"
            cb = self._resolve_cost_basis(
                key=key,
                version=raw["version"],
                token_id=raw["token_id"],
                token0=t0,
                token1=t1,
                amount0_now=amt0,
                amount1_now=amt1,
                liquidity_usd_now=liq_usd,
                now_ts=now_ts,
            )

            invested_usd = float(cb.get("invested_usd", liq_usd))
            init_amt0 = float(cb.get("initial_amount0", amt0))
            init_amt1 = float(cb.get("initial_amount1", amt1))
            entry_ts = int(cb.get("entry_timestamp", now_ts))
            days_elapsed = max(0.0, (now_ts - entry_ts) / 86400.0)

            hodl_usd = init_amt0 * p0 + init_amt1 * p1
            if hodl_usd > 0:
                il_usd = liq_usd - hodl_usd
                il_pct = (il_usd / hodl_usd) * 100.0
            else:
                il_usd = 0.0
                il_pct = 0.0

            inf_factor = ((1.0 + annual_inf) ** (days_elapsed / 365.25)) - 1.0
            inf_loss_usd = -(invested_usd * inf_factor)
            inf_loss_pct = -(inf_factor * 100.0)

            net_real_pnl = (current_total_usd - invested_usd) + inf_loss_usd

            in_range = raw["tick_lower"] <= raw["current_tick"] < raw["tick_upper"] and raw["liquidity"] > 0

            pos = PoolPosition(
                version=raw["version"],
                token_id=raw["token_id"],
                token0=t0,
                token1=t1,
                fee_tier=raw["fee"],
                is_dynamic_fee=bool(raw.get("is_dynamic_fee", False)),
                tick_lower=raw["tick_lower"],
                tick_upper=raw["tick_upper"],
                current_tick=raw["current_tick"],
                liquidity=raw["liquidity"],
                in_range=in_range,
                amount0=amt0,
                amount1=amt1,
                fees0=fee0,
                fees1=fee1,
                price0_usd=p0,
                price1_usd=p1,
                liquidity_usd=liq_usd,
                fees_usd=fees_usd,
                current_total_usd=current_total_usd,
                invested_usd=invested_usd,
                hodl_usd=hodl_usd,
                impermanent_loss_usd=il_usd,
                impermanent_loss_pct=il_pct,
                usd_inflation_loss_usd=inf_loss_usd,
                usd_inflation_loss_pct=inf_loss_pct,
                net_real_pnl_usd=net_real_pnl,
                entry_timestamp=entry_ts,
                days_elapsed=days_elapsed,
                cost_basis_source=str(cb.get("source", "manual")),
            )
            summary.positions.append(pos)

        summary.positions.sort(key=lambda p: p.current_total_usd, reverse=True)
        summary.total_invested_usd = sum(p.invested_usd for p in summary.positions)
        summary.total_liquidity_usd = sum(p.liquidity_usd for p in summary.positions)
        summary.total_fees_usd = sum(p.fees_usd for p in summary.positions)
        summary.total_current_usd = sum(p.current_total_usd for p in summary.positions)
        summary.total_hodl_usd = sum(p.hodl_usd for p in summary.positions)
        summary.total_il_usd = sum(p.impermanent_loss_usd for p in summary.positions)
        if summary.total_hodl_usd > 0:
            summary.total_il_pct = (summary.total_il_usd / summary.total_hodl_usd) * 100.0
        summary.total_inflation_loss_usd = sum(p.usd_inflation_loss_usd for p in summary.positions)
        if summary.total_invested_usd > 0:
            summary.total_inflation_loss_pct = (
                summary.total_inflation_loss_usd / summary.total_invested_usd
            ) * 100.0
        summary.total_net_real_pnl_usd = sum(p.net_real_pnl_usd for p in summary.positions)

        return summary
