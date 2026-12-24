"""Base mainnet JSON-RPC client with automatic fallback."""

from __future__ import annotations

from typing import Any
import requests

DEFAULT_BASE_RPCS = [
    "https://mainnet.base.org",
    "https://base-rpc.publicnode.com",
    "https://1rpc.io/base",
]


class RpcError(RuntimeError):
    pass


class BaseRpcClient:
    def __init__(self, primary_url: str | None = None, timeout: int = 12) -> None:
        urls: list[str] = []
        if primary_url and primary_url.strip():
            urls.append(primary_url.strip())
        for url in DEFAULT_BASE_RPCS:
            if url not in urls:
                urls.append(url)
        self.urls = urls
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json", "User-Agent": "MyPools/1.0"})
        self._req_id = 0

    def _call(self, method: str, params: list[Any]) -> Any:
        self._req_id += 1
        payload = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params}
        last_err: Exception | None = None
        for url in self.urls:
            try:
                resp = self._session.post(url, json=payload, timeout=self.timeout)
                resp.raise_for_status()
                body = resp.json()
                if "error" in body and body["error"]:
                    err_msg = body["error"].get("message", str(body["error"]))
                    # Contract revert errors shouldn't retry across RPCs
                    if "revert" in err_msg.lower() or "execution reverted" in err_msg.lower():
                        raise RpcError(err_msg)
                    last_err = RpcError(f"{url}: {err_msg}")
                    continue
                return body["result"]
            except RpcError:
                raise
            except Exception as exc:
                last_err = exc
                continue
        raise RpcError(f"Falha ao consultar Base RPC ({method}): {last_err}")

    def eth_call(self, to: str, data: str, sender: str | None = None) -> str:
        call_obj: dict[str, str] = {"to": to, "data": data}
        if sender:
            call_obj["from"] = sender
        return self._call("eth_call", [call_obj, "latest"])

    def block_number(self) -> int:
        return int(self._call("eth_blockNumber", []), 16)

    def get_block_timestamp(self, block_num: int) -> int:
        block = self._call("eth_getBlockByNumber", [hex(block_num), False])
        return int(block["timestamp"], 16)

    def get_logs(self, filter_obj: dict[str, Any]) -> list[dict[str, Any]]:
        return self._call("eth_getLogs", [filter_obj])
