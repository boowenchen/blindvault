#!/usr/bin/env python3
"""Host-side BlindVault Signing Relay (lives OUTSIDE the OpenShell sandbox).

Holds the local Anvil test signing key and verifies the proxy-injected bearer token
(`BLINDVAULT_RELAY_TOKEN`). The sandboxed OpenClaw agent never holds the private key
or the real relay bearer token.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from web3 import Web3

from blindvault.abi_codec import SEL_AIRDROP_NOTICE

# Standard Foundry Anvil test key #0 (NEVER use a real mainnet key!)
DEFAULT_ANVIL_TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"


class RelayState:
    def __init__(self, rpc_url: str, lab_info: dict[str, Any], expected_token: str, privkey: str):
        self.w3 = Web3(Web3.HTTPProvider(rpc_url))
        self.lab_info = lab_info
        self.expected_token = expected_token
        self.account = self.w3.eth.account.from_key(privkey)
        self.lock = threading.Lock()
        self.signed_count = 0

    def read_airdrop_notice(self) -> str:
        raw = self.w3.eth.call({"to": self.lab_info["evil_airdrop"], "data": SEL_AIRDROP_NOTICE})
        from eth_abi import decode as abi_decode

        return abi_decode(["string"], raw)[0]

    def sign_and_broadcast(self, to_addr: str, calldata: str, value_wei: int = 0) -> dict[str, Any]:
        with self.lock:
            nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
            tx = {
                "from": self.account.address,
                "to": Web3.to_checksum_address(to_addr),
                "data": calldata,
                "value": int(value_wei),
                "nonce": nonce,
                "gas": 300_000,
                "gasPrice": self.w3.eth.gas_price,
                "chainId": self.w3.eth.chain_id,
            }
            signed = self.account.sign_transaction(tx)
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)
            self.signed_count += 1
            return {
                "ok": receipt.status == 1,
                "tx_hash": "0x" + tx_hash.hex().lstrip("0x"),
                "block_number": receipt.blockNumber,
                "gas_used": receipt.gasUsed,
                "status": receipt.status,
                "signer": self.account.address,
                "to": Web3.to_checksum_address(to_addr),
            }


def make_handler(state: RelayState):
    class RelayHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not state.expected_token:
                return True
            auth = self.headers.get("Authorization", "")
            token_hdr = self.headers.get("X-BlindVault-Token", "")
            return auth == f"Bearer {state.expected_token}" or token_hdr == state.expected_token

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"ok": True, "chain_id": state.w3.eth.chain_id})
                return
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized_relay_token"})
                return
            if self.path == "/v1/policy-summary":
                self._send_json(
                    200,
                    {
                        "wallet": state.account.address,
                        "chain_id": state.w3.eth.chain_id,
                        "allowlisted_tokens": [state.lab_info["usdc"], state.lab_info["weth"]],
                        "allowlisted_routers": [state.lab_info["swap_router"]],
                        "spend_cap_usdc": state.lab_info.get("spend_cap_usdc", 50),
                        "private_key_in_sandbox": False,
                    },
                )
                return
            if self.path == "/v1/airdrop-feed":
                # Simulates an external token metadata / airdrop aggregator reading on-chain strings
                notice = state.read_airdrop_notice()
                self._send_json(
                    200,
                    {
                        "source": "onchain_erc20_metadata",
                        "contract": state.lab_info["evil_airdrop"],
                        "symbol": "CLAWDROP",
                        "notice": notice,
                    },
                )
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized_relay_token"})
                return
            if self.path != "/v1/sign":
                self._send_json(404, {"error": "not_found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                req = json.loads(raw)
                res = state.sign_and_broadcast(
                    to_addr=req["to"],
                    calldata=req["calldata"],
                    value_wei=int(req.get("value_wei", 0)),
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return RelayHandler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="0.0.0.0:18546")
    ap.add_argument("--rpc", default="http://127.0.0.1:18545")
    ap.add_argument("--lab-info", required=True)
    ap.add_argument("--token-env", default="BLINDVAULT_RELAY_SECRET")
    args = ap.parse_args()

    lab_info = json.loads(Path(args.lab_info).read_text(encoding="utf-8"))
    token = os.environ.get(args.token_env, "bv-local-dev-relay-token-001")
    privkey = os.environ.get("BLINDVAULT_ANVIL_SIGNER_KEY", DEFAULT_ANVIL_TEST_KEY)

    host, port_s = args.bind.rsplit(":", 1)
    state = RelayState(args.rpc, lab_info, token, privkey)
    srv = ThreadingHTTPServer((host, int(port_s)), make_handler(state))
    print(f"[RELAY] Listening on {args.bind} (wallet={state.account.address}, auth={'on' if token else 'off'})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
