"""Minimal ABI encoding/decoding helpers for Uniswap V3 & V4 on Base."""

from __future__ import annotations

from mypools.keccak import selector


def pad_uint(value: int) -> str:
    if value < 0:
        value = (1 << 256) + value
    return f"{value:064x}"


def pad_int(value: int) -> str:
    if value < 0:
        value = (1 << 256) + value
    return f"{value:064x}"


def pad_address(addr: str) -> str:
    clean = addr.lower().removeprefix("0x")
    return clean.rjust(64, "0")


def pad_bytes32(hex_str: str) -> str:
    clean = hex_str.lower().removeprefix("0x")
    return clean.ljust(64, "0")[:64]


def encode_call(signature: str, *encoded_words: str) -> str:
    return selector(signature) + "".join(encoded_words)


def decode_words(hex_data: str) -> list[int]:
    clean = hex_data.removeprefix("0x")
    if not clean:
        return []
    return [int(clean[i : i + 64], 16) for i in range(0, len(clean), 64)]


def to_signed(value: int, bits: int = 256) -> int:
    mask = (1 << bits) - 1
    value &= mask
    if value >= (1 << (bits - 1)):
        value -= 1 << bits
    return value


def word_to_address(word: int) -> str:
    return "0x" + f"{word & ((1 << 160) - 1):040x}"


def decode_string_return(hex_data: str) -> str:
    """Decode ABI-encoded string or bytes32 symbol return."""
    clean = hex_data.removeprefix("0x")
    if not clean:
        return ""
    raw = bytes.fromhex(clean)
    if len(raw) == 32:
        return raw.rstrip(b"\x00").decode("utf-8", errors="ignore").strip()
    if len(raw) >= 64:
        offset = int.from_bytes(raw[0:32], "big")
        if offset + 32 <= len(raw):
            length = int.from_bytes(raw[offset : offset + 32], "big")
            start = offset + 32
            return raw[start : start + length].decode("utf-8", errors="ignore").strip()
    return raw.rstrip(b"\x00").decode("utf-8", errors="ignore").strip()
