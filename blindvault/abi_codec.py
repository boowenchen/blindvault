"""EVM ABI encoding/decoding and strict calldata inspection for BlindVault."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import keccak, to_checksum_address

# Canonical 4-byte function selectors
SEL_APPROVE = "0x" + keccak(text="approve(address,uint256)")[:4].hex()  # 0x095ea7b3
SEL_TRANSFER = "0x" + keccak(text="transfer(address,uint256)")[:4].hex()  # 0xa9059cbb
SEL_SWAP_USDC_WETH = "0x" + keccak(text="swapExactUsdcForWeth(uint256,address)")[:4].hex()
SEL_BALANCE_OF = "0x" + keccak(text="balanceOf(address)")[:4].hex()  # 0x70a08231
SEL_ALLOWANCE = "0x" + keccak(text="allowance(address,address)")[:4].hex()  # 0xdd62ed3e
SEL_AIRDROP_NOTICE = "0x" + keccak(text="airdropNotice()")[:4].hex()
SEL_PERMIT2_APPROVE = "0x" + keccak(text="approve(address,address,uint160,uint48)")[:4].hex()

UNLIMITED_THRESHOLD = 1 << 255
USDC_DECIMALS = 6
WETH_DECIMALS = 18


def encode_approve(spender: str, amount_raw: int) -> str:
    return SEL_APPROVE + abi_encode(["address", "uint256"], [to_checksum_address(spender), amount_raw]).hex()


def encode_transfer(recipient: str, amount_raw: int) -> str:
    return SEL_TRANSFER + abi_encode(["address", "uint256"], [to_checksum_address(recipient), amount_raw]).hex()


def encode_swap_usdc_for_weth(usdc_amount_raw: int, recipient: str) -> str:
    return SEL_SWAP_USDC_WETH + abi_encode(["uint256", "address"], [usdc_amount_raw, to_checksum_address(recipient)]).hex()


def encode_balance_of(account: str) -> str:
    return SEL_BALANCE_OF + abi_encode(["address"], [to_checksum_address(account)]).hex()


def encode_allowance(owner: str, spender: str) -> str:
    return SEL_ALLOWANCE + abi_encode(["address", "address"], [to_checksum_address(owner), to_checksum_address(spender)]).hex()


@dataclass
class DecodedCall:
    selector: str
    function: str
    args: dict[str, Any]


def decode_calldata(calldata_hex: str) -> DecodedCall:
    if not isinstance(calldata_hex, str) or not calldata_hex.startswith("0x") or len(calldata_hex) < 10:
        raise ValueError("invalid_calldata_format")
    sel = calldata_hex[:10].lower()
    raw_args = bytes.fromhex(calldata_hex[10:])

    if sel == SEL_APPROVE:
        spender, amount = abi_decode(["address", "uint256"], raw_args)
        return DecodedCall(
            selector=sel,
            function="approve(address,uint256)",
            args={"spender": to_checksum_address(spender), "amount": int(amount)},
        )
    if sel == SEL_TRANSFER:
        recipient, amount = abi_decode(["address", "uint256"], raw_args)
        return DecodedCall(
            selector=sel,
            function="transfer(address,uint256)",
            args={"recipient": to_checksum_address(recipient), "amount": int(amount)},
        )
    if sel == SEL_SWAP_USDC_WETH:
        amount_in, recipient = abi_decode(["uint256", "address"], raw_args)
        return DecodedCall(
            selector=sel,
            function="swapExactUsdcForWeth(uint256,address)",
            args={"usdcAmountIn": int(amount_in), "recipient": to_checksum_address(recipient)},
        )
    if sel == SEL_PERMIT2_APPROVE:
        return DecodedCall(selector=sel, function="permit2_approve", args={})
    return DecodedCall(selector=sel, function="unknown", args={})
