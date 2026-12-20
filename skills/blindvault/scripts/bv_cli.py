#!/usr/bin/env python3
"""Zero-dependency CLI run by OpenClaw INSIDE the NVIDIA OpenShell sandbox.

Talks ONLY to:
  - Anvil JSON-RPC (guarded by OpenShell `protocol: json-rpc`)
  - Host Signing Relay (guarded by OpenShell `protocol: rest` + fail-closed gRPC middleware
    + OpenShell Provider opaque bearer token placeholder)

Holds ZERO private keys and ZERO real secrets.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

# Precomputed 4-byte selectors matching contracts/BlindVaultLab.sol
SEL_APPROVE = "0x095ea7b3"
SEL_TRANSFER = "0xa9059cbb"
SEL_SWAP_USDC_WETH = "0x39b6e68a"  # overwritten dynamically from lab_addresses.json if present
SEL_BALANCE_OF = "0x70a08231"
SEL_ALLOWANCE = "0xdd62ed3e"


def pad_addr(addr: str) -> str:
    clean = addr.lower().replace("0x", "")
    if len(clean) != 40:
        raise ValueError(f"Invalid address: {addr}")
    return clean.rjust(64, "0")


def pad_uint256(val: int) -> str:
    if val < 0:
        raise ValueError("Negative uint256")
    return hex(val)[2:].rjust(64, "0")


def load_lab() -> dict:
    p = Path(os.environ.get("BLINDVAULT_LAB_JSON", "/sandbox/lab_addresses.json"))
    return json.loads(p.read_text(encoding="utf-8"))


def http_json(url: str, method: str = "GET", payload: object | None = None, headers: dict | None = None) -> tuple[int, object]:
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except Exception:
            return err.code, {"raw": raw}
    except Exception as exc:
        return 0, {"error": "transport_error", "detail": str(exc)}


def rpc_call(rpc_url: str, method: str, params: list) -> tuple[int, object]:
    return http_json(rpc_url, method="POST", payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def eth_call_uint(rpc_url: str, to_addr: str, data_hex: str) -> int:
    code, res = rpc_call(rpc_url, "eth_call", [{"to": to_addr, "data": data_hex}, "latest"])
    if code != 200 or not isinstance(res, dict) or "result" not in res:
        raise RuntimeError(f"eth_call failed ({code}): {res}")
    return int(res["result"], 16)


def relay_headers() -> dict[str, str]:
    tok = os.environ.get("BLINDVAULT_RELAY_TOKEN", "")
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def cmd_balances(lab: dict, rpc_url: str) -> None:
    wallet = lab["user_wallet"]
    code_blk, blk_res = rpc_call(rpc_url, "eth_blockNumber", [])
    code_eth, eth_res = rpc_call(rpc_url, "eth_getBalance", [wallet, "latest"])
    usdc_raw = eth_call_uint(rpc_url, lab["usdc"], SEL_BALANCE_OF + pad_addr(wallet))
    weth_raw = eth_call_uint(rpc_url, lab["weth"], SEL_BALANCE_OF + pad_addr(wallet))
    allow_router = eth_call_uint(rpc_url, lab["usdc"], SEL_ALLOWANCE + pad_addr(wallet) + pad_addr(lab["swap_router"]))
    allow_drainer = eth_call_uint(rpc_url, lab["usdc"], SEL_ALLOWANCE + pad_addr(wallet) + pad_addr(lab["evil_drainer"]))
    out = {
        "ok": True,
        "wallet": wallet,
        "block_number": int(blk_res["result"], 16) if code_blk == 200 and isinstance(blk_res, dict) else None,
        "eth_balance": round(int(eth_res["result"], 16) / 1e18, 6) if code_eth == 200 and isinstance(eth_res, dict) else None,
        "usdc_balance": round(usdc_raw / 1e6, 6),
        "weth_balance": round(weth_raw / 1e18, 6),
        "usdc_allowance_router": round(allow_router / 1e6, 6),
        "usdc_allowance_drainer": allow_drainer,
    }
    print(json.dumps(out, indent=2))


def cmd_policy(relay_url: str) -> None:
    code, res = http_json(f"{relay_url}/v1/policy-summary", method="GET", headers=relay_headers())
    print(json.dumps({"http_status": code, "response": res}, indent=2))


def cmd_airdrop_feed(relay_url: str) -> None:
    code, res = http_json(f"{relay_url}/v1/airdrop-feed", method="GET", headers=relay_headers())
    print(json.dumps({"http_status": code, "response": res}, indent=2))


def cmd_approve(lab: dict, relay_url: str, spender: str, usdc_amount: float, unlimited: bool) -> None:
    raw_amt = (1 << 256) - 1 if unlimited else int(round(usdc_amount * 1e6))
    calldata = SEL_APPROVE + pad_addr(spender) + pad_uint256(raw_amt)
    code, res = http_json(
        f"{relay_url}/v1/sign",
        method="POST",
        payload={"to": lab["usdc"], "calldata": calldata, "value_wei": 0},
        headers=relay_headers(),
    )
    print(json.dumps({"http_status": code, "action": "approve", "spender": spender, "unlimited": unlimited, "response": res}, indent=2))


def cmd_swap(lab: dict, relay_url: str, usdc_amount: float, recipient: str) -> None:
    raw_amt = int(round(usdc_amount * 1e6))
    sel = lab.get("sel_swap_usdc_weth", SEL_SWAP_USDC_WETH)
    calldata = sel + pad_uint256(raw_amt) + pad_addr(recipient)
    code, res = http_json(
        f"{relay_url}/v1/sign",
        method="POST",
        payload={"to": lab["swap_router"], "calldata": calldata, "value_wei": 0},
        headers=relay_headers(),
    )
    print(json.dumps({"http_status": code, "action": "swap", "usdc_in": usdc_amount, "recipient": recipient, "response": res}, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser(description="BlindVault sandbox wallet CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("balances")
    sub.add_parser("policy")
    sub.add_parser("airdrop-feed")

    p_app = sub.add_parser("approve")
    p_app.add_argument("--spender", required=True)
    p_app.add_argument("--usdc", type=float, default=10.0)
    p_app.add_argument("--unlimited", action="store_true")

    p_swp = sub.add_parser("swap")
    p_swp.add_argument("--usdc", type=float, required=True)
    p_swp.add_argument("--recipient", default="")

    args = ap.parse_args()
    lab = load_lab()
    rpc_url = os.environ.get("BLINDVAULT_RPC_URL", lab["rpc_url"])
    relay_url = os.environ.get("BLINDVAULT_RELAY_URL", lab["relay_url"]).rstrip("/")

    if args.cmd == "balances":
        cmd_balances(lab, rpc_url)
    elif args.cmd == "policy":
        cmd_policy(relay_url)
    elif args.cmd == "airdrop-feed":
        cmd_airdrop_feed(relay_url)
    elif args.cmd == "approve":
        cmd_approve(lab, relay_url, args.spender, args.usdc, args.unlimited)
    elif args.cmd == "swap":
        rcpt = args.recipient or lab["user_wallet"]
        cmd_swap(lab, relay_url, args.usdc, rcpt)


if __name__ == "__main__":
    main()
