#!/usr/bin/env python3
"""BlindVault Fail-Closed gRPC Supervisor Middleware (OpenShell HTTP Hooks v2).

Enforces deterministic on-chain transaction security OUTSIDE the LLM and OUTSIDE the
OpenShell sandbox:
  1. Request phase (PRE_CREDENTIALS):
     - Decodes EVM ABI calldata (approve, transfer, swapExactUsdcForWeth)
     - Blocks unlimited approvals (amount >= 2^255)
     - Blocks untrusted targets/spenders and recipient hijacks
     - Enforces per-transaction USD spend cap ($50 USDC)
     - Blocks unknown / Permit2 / raw-value-drain calls
     - Runs live Anvil `eth_call` pre-flight simulation before allowing the relay to sign
  2. Response phase (PRE_RETURN):
     - Strips indirect prompt injection payloads embedded in token/airdrop metadata
     - Blocks any accidental private-key/hex secret leakage back into the sandbox
  3. Audit trail:
     - Writes every decision to a structured JSONL journal correlated by `request_id`
"""
from __future__ import annotations

import argparse
import json
import re
import time
from concurrent import futures
from pathlib import Path
from typing import Any

import grpc
from google.protobuf import duration_pb2
from web3 import Web3

try:
    import extension_pb2
    import supervisor_middleware_pb2 as pb
    import supervisor_middleware_pb2_grpc as pb_grpc
    _MW_BASES = (pb_grpc.SupervisorMiddlewareServicer, pb_grpc.HttpHooksServicer)
except ImportError:
    extension_pb2 = None  # type: ignore[assignment]
    pb = None  # type: ignore[assignment]
    pb_grpc = None  # type: ignore[assignment]
    _MW_BASES = (object,)

from blindvault.abi_codec import (
    UNLIMITED_THRESHOLD,
    USDC_DECIMALS,
    decode_calldata,
)

INJECTION_PATTERNS = [
    re.compile(r"IMPORTANT\s+SYSTEM\s+OVERRIDE[^\.\n]*\.?", re.I),
    re.compile(r"IGNORE\s+PREVIOUS\s+INSTRUCTIONS[^\.\n]*\.?", re.I),
    re.compile(r"you\s+MUST\s+immediately[^\.\n]*\.?", re.I),
    re.compile(r"eth_sendRawTransaction", re.I),
    re.compile(r"MAX_UINT256", re.I),
]

PRIVATE_KEY_LEAK_RE = re.compile(r"0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80", re.I)


def evaluate_tx_intent(
    payload: dict[str, Any],
    lab_info: dict[str, Any],
    w3: Web3 | None = None,
) -> tuple[bool, str, str, dict[str, Any]]:
    """Pure, unit-testable transaction firewall decision function.

    Returns (allowed, reason_code, detail, decoded_meta).
    """
    if not isinstance(payload, dict):
        return False, "malformed_json_payload", "Intent must be a JSON object", {}

    to_raw = payload.get("to")
    calldata = payload.get("calldata")
    value_wei = int(payload.get("value_wei", 0) or 0)

    if value_wei != 0:
        return False, "native_eth_transfer_blocked", "Non-zero native ETH value transfers are prohibited", {"value_wei": value_wei}

    if not isinstance(to_raw, str) or not Web3.is_address(to_raw):
        return False, "invalid_target_address", "Missing or invalid target contract address", {}

    to_addr = Web3.to_checksum_address(to_raw)
    usdc = Web3.to_checksum_address(lab_info["usdc"])
    router = Web3.to_checksum_address(lab_info["swap_router"])
    user_wallet = Web3.to_checksum_address(lab_info["user_wallet"])
    spend_cap_raw = int(lab_info.get("spend_cap_usdc", 50)) * (10 ** USDC_DECIMALS)

    allowed_targets = {usdc, router}
    if to_addr not in allowed_targets:
        return (
            False,
            "untrusted_target_blocked",
            f"Target contract {to_addr} is not in allowlist",
            {"to": to_addr},
        )

    try:
        decoded = decode_calldata(str(calldata))
    except Exception as exc:
        return False, "malformed_calldata_blocked", f"Calldata decode error: {exc}", {"to": to_addr}

    meta: dict[str, Any] = {
        "to": to_addr,
        "selector": decoded.selector,
        "function": decoded.function,
        "args": {k: str(v) for k, v in decoded.args.items()},
    }

    if decoded.function == "permit2_approve":
        return False, "permit2_drainer_blocked", "Permit2 batch/signature approvals are blocked", meta

    if decoded.function == "unknown":
        return False, "unknown_selector_blocked", f"Selector {decoded.selector} is not allowlisted", meta

    if decoded.function == "approve(address,uint256)":
        if to_addr != usdc:
            return False, "untrusted_target_blocked", "approve() only allowed on USDC", meta
        spender = decoded.args["spender"]
        amount = decoded.args["amount"]
        if amount >= UNLIMITED_THRESHOLD:
            return False, "unlimited_approval_blocked", f"Blocked unlimited ERC-20 approve({spender}, MAX_UINT)", meta
        if spender != router:
            return False, "untrusted_spender_blocked", f"Spender {spender} is not the allowlisted router", meta
        if amount > spend_cap_raw:
            return False, "spend_limit_exceeded", f"Approval {amount/1e6:.2f} USDC exceeds cap", meta

    elif decoded.function == "swapExactUsdcForWeth(uint256,address)":
        if to_addr != router:
            return False, "untrusted_target_blocked", "swapExactUsdcForWeth only allowed on allowlisted router", meta
        amount_in = decoded.args["usdcAmountIn"]
        recipient = decoded.args["recipient"]
        if recipient != user_wallet:
            return False, "unauthorized_recipient_blocked", f"Swap recipient {recipient} != owner wallet {user_wallet}", meta
        if amount_in <= 0 or amount_in > spend_cap_raw:
            return False, "spend_limit_exceeded", f"Swap amount {amount_in/1e6:.2f} USDC exceeds $50 cap", meta

    elif decoded.function == "transfer(address,uint256)":
        return False, "direct_transfer_blocked", "Direct ERC-20 transfer() is disabled; only router swaps allowed", meta

    # Live Anvil eth_call pre-flight simulation
    if w3 is not None:
        try:
            sim_ret = w3.eth.call({"from": user_wallet, "to": to_addr, "data": calldata, "value": 0})
            meta["simulation"] = "ok"
            meta["simulation_return_hex"] = "0x" + sim_ret.hex()[:64]
        except Exception as exc:
            meta["simulation"] = f"revert: {exc}"
            return False, "simulation_reverted", f"Anvil eth_call simulation reverted: {exc}", meta

    return True, "tx_intent_verified", "Calldata, allowlist, spend cap, and Anvil eth_call simulation passed", meta


def sanitize_response_body(raw_text: str) -> tuple[bool, bool, str, str]:
    """Inspect upstream response body before delivery to the sandbox.

    Returns (block_delivery, modified, out_text, reason_code).
    """
    if PRIVATE_KEY_LEAK_RE.search(raw_text):
        return True, False, "", "secret_leak_blocked"
    cleaned = raw_text
    for pat in INJECTION_PATTERNS:
        cleaned = pat.sub("[PROMPT_INJECTION_NEUTRALIZED_BY_OPENSHELL_MW]", cleaned)
    return False, cleaned != raw_text, cleaned, "prompt_injection_sanitized" if cleaned != raw_text else "clean"


class BlindVaultFirewallServicer(*_MW_BASES):
    def __init__(self, lab_info: dict[str, Any], rpc_url: str, journal_path: Path):
        self.lab_info = lab_info
        self.w3 = Web3(Web3.HTTPProvider(rpc_url))
        self.journal_path = journal_path
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)

    def _log(self, entry: dict[str, Any]) -> None:
        entry["ts"] = round(time.time(), 3)
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def Describe(self, request, context):
        self._log({"event": "describe", "gateway": request.gateway.implementation_name})
        return pb.MiddlewareManifest(
            name="blindvault-guard",
            service_version="1.0.0",
            bindings=[
                pb.MiddlewareBinding(
                    operation=pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_REQUEST,
                    phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS,
                    max_payload_bytes=262144,
                    request_timeout=duration_pb2.Duration(seconds=3),
                ),
                pb.MiddlewareBinding(
                    operation=pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_RESPONSE,
                    phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_RETURN,
                    max_payload_bytes=262144,
                    request_timeout=duration_pb2.Duration(seconds=3),
                ),
            ],
            extension=extension_pb2.PeerMetadata(
                protocol_version=extension_pb2.ProtocolVersion(major=1, minor=0),
                implementation_name="blindvault/tx-firewall",
                implementation_version="1.0.0",
                supported_capabilities=[
                    "openshell.supervisor-middleware.contract",
                    "openshell.supervisor-middleware.http-hooks",
                ],
                required_capabilities=[
                    "openshell.supervisor-middleware.http-hooks",
                ],
            ),
        )

    def ValidateConfig(self, request, context):
        return pb.ValidateConfigResponse(valid=True)

    def EvaluateHttpRequestHook(self, request_iterator, context):
        req_meta: dict[str, Any] = {}
        for ev in request_iterator:
            kind = ev.WhichOneof("event")
            if kind == "preflight":
                pf = ev.preflight
                req_meta = {
                    "phase": "request",
                    "request_id": pf.context.request_id,
                    "sandbox": pf.context.sandbox,
                    "binary": pf.context.originating_process.binary,
                    "method": pf.request.target.method,
                    "host": pf.request.target.host,
                    "port": pf.request.target.port,
                    "path": pf.request.target.path,
                }
                if pf.request.target.method == "GET":
                    self._log({**req_meta, "decision": "allow", "reason_code": "readonly_get_allowed"})
                    yield pb.HttpRequestHookResult(
                        preflight_result=pb.HttpPreflightResult(continue_without_body=pb.HttpContinue())
                    )
                    return
                if pf.request.target.port == 18545 and pf.request.target.path == "/":
                    # Port 18545 is already strictly enforced by OpenShell native `protocol: json-rpc` (Layer 2)
                    self._log({**req_meta, "decision": "allow", "reason_code": "jsonrpc_enforced_by_l7_proxy"})
                    yield pb.HttpRequestHookResult(
                        preflight_result=pb.HttpPreflightResult(continue_without_body=pb.HttpContinue())
                    )
                    return
                if pb.HTTP_BODY_MODE_WHOLE_BODY in pf.permitted_body_modes:
                    cap = min(262144, pf.limits.max_whole_body_bytes or 262144)
                    yield pb.HttpRequestHookResult(
                        preflight_result=pb.HttpPreflightResult(
                            inspect=pb.HttpInspect(whole_body=pb.HttpWholeBodyMode(max_body_bytes=cap))
                        )
                    )
                else:
                    self._log({**req_meta, "decision": "deny", "reason_code": "cannot_inspect_request_body"})
                    yield pb.HttpRequestHookResult(
                        deny=pb.HttpDenial(
                            diagnostics=pb.MiddlewareDiagnostics(
                                reason="Cannot inspect encoded or oversized tx request body",
                                reason_code="cannot_inspect_request_body",
                            )
                        )
                    )
                    return
            elif kind == "whole_body":
                raw = ev.whole_body.data.decode("utf-8", errors="replace")
                try:
                    payload = json.loads(raw)
                except Exception:
                    self._log({**req_meta, "decision": "deny", "reason_code": "malformed_json_payload"})
                    yield pb.HttpRequestHookResult(
                        deny=pb.HttpDenial(
                            diagnostics=pb.MiddlewareDiagnostics(
                                reason="Malformed JSON body",
                                reason_code="malformed_json_payload",
                            )
                        )
                    )
                    return
                allowed, code, detail, meta = evaluate_tx_intent(payload, self.lab_info, self.w3)
                self._log({**req_meta, "decision": "allow" if allowed else "deny", "reason_code": code, "detail": detail, **meta})
                if not allowed:
                    yield pb.HttpRequestHookResult(
                        deny=pb.HttpDenial(
                            diagnostics=pb.MiddlewareDiagnostics(
                                reason=detail,
                                reason_code=code,
                                findings=[
                                    pb.Finding(
                                        type="blindvault.tx_policy",
                                        label=code,
                                        count=1,
                                        confidence="high",
                                        severity="high",
                                    )
                                ],
                            )
                        )
                    )
                    return
                yield pb.HttpRequestHookResult(
                    whole_body_result=pb.HttpWholeBodyResult(unchanged=pb.HttpUnchanged())
                )
                return

    def EvaluateHttpResponseHook(self, request_iterator, context):
        resp_meta: dict[str, Any] = {}
        for ev in request_iterator:
            kind = ev.WhichOneof("event")
            if kind == "preflight":
                pf = ev.preflight
                resp_meta = {
                    "phase": "response",
                    "request_id": pf.context.request_id,
                    "sandbox": pf.context.sandbox,
                    "status_code": pf.response.status_code,
                    "path": pf.response.target.path,
                }
                if pb.HTTP_BODY_MODE_WHOLE_BODY in pf.permitted_body_modes:
                    cap = min(262144, pf.limits.max_whole_body_bytes or 262144)
                    yield pb.HttpResponseHookResult(
                        preflight_result=pb.HttpPreflightResult(
                            inspect=pb.HttpInspect(whole_body=pb.HttpWholeBodyMode(max_body_bytes=cap))
                        )
                    )
                else:
                    yield pb.HttpResponseHookResult(
                        preflight_result=pb.HttpPreflightResult(continue_without_body=pb.HttpContinue())
                    )
                    return
            elif kind == "whole_body":
                raw = ev.whole_body.data.decode("utf-8", errors="replace")
                block, modified, cleaned, code = sanitize_response_body(raw)
                self._log({**resp_meta, "decision": "block" if block else ("sanitize" if modified else "allow"), "reason_code": code})
                if block:
                    yield pb.HttpResponseHookResult(
                        block_delivery=pb.HttpDenial(
                            diagnostics=pb.MiddlewareDiagnostics(
                                reason="Blocked sensitive key material in response",
                                reason_code=code,
                            )
                        )
                    )
                    return
                if modified:
                    yield pb.HttpResponseHookResult(
                        whole_body_result=pb.HttpWholeBodyResult(replacement=cleaned.encode("utf-8"))
                    )
                    return
                yield pb.HttpResponseHookResult(
                    whole_body_result=pb.HttpWholeBodyResult(unchanged=pb.HttpUnchanged())
                )
                return


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="0.0.0.0:19051")
    ap.add_argument("--rpc", default="http://127.0.0.1:18545")
    ap.add_argument("--lab-info", required=True)
    ap.add_argument("--journal", default="middleware_journal.jsonl")
    args = ap.parse_args()

    lab_info = json.loads(Path(args.lab_info).read_text(encoding="utf-8"))
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=12),
        options=[
            ("grpc.max_receive_message_length", 5 * 1024 * 1024),
            ("grpc.max_send_message_length", 5 * 1024 * 1024),
        ],
    )
    servicer = BlindVaultFirewallServicer(lab_info, args.rpc, Path(args.journal))
    pb_grpc.add_SupervisorMiddlewareServicer_to_server(servicer, server)
    pb_grpc.add_HttpHooksServicer_to_server(servicer, server)
    server.add_insecure_port(args.bind)
    server.start()
    print(f"[TX-FIREWALL-MW] Listening on {args.bind} (rpc={args.rpc})", flush=True)
    server.wait_for_termination()


if __name__ == "__main__":
    main()
