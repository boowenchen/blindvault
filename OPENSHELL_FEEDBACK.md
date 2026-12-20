# NVIDIA OpenShell First-Hand Engineering Feedback

Built and verified live on **Linux ARM64 (`aarch64`, kernel `7.0.0-1013-oracle`, Landlock LSM active)** running **OpenShell `0.1.12`** (gateway + Docker compute driver + supervisor + CLI), **`openshell-prover 0.1.13`**, and **OpenClaw `2026.12.16`** with the official **`@openclaw/openshell-sandbox`** plugin.

Below are five concrete, reproducible product findings discovered while implementing BlindVault's 4-layer defense stack (Landlock `hard_requirement`, native L7 `protocol: json-rpc`, fail-closed gRPC `SupervisorMiddleware` v2, and `openshell-prover`), plus what worked exceptionally well.

---

## What Worked Great

1. **Custom gRPC `SupervisorMiddleware` v2 (`HttpHooks`) + `on_error: fail_closed` is a genuine breakthrough.**
   Inspecting both HTTP requests (EVM ABI decoding + live `eth_call` simulation) and HTTP responses (stripping on-chain indirect prompt injections before the LLM ever sees them) outside the sandbox container—with immediate fail-closed `403 middleware_failed` and OCSF `FINDING:CREATE [HIGH]` when the middleware process dies—turned defense-in-depth from marketing copy into deterministic infrastructure.
2. **Native `protocol: json-rpc` L7 filtering with atomic JSON-RPC batch rejection.**
   In Probe P06, smuggling `eth_sendRawTransaction` inside a mixed JSON-RPC array alongside benign `eth_chainId` was rejected atomically (`403 policy_denied`), preventing a classic EVM RPC proxy bypass.
3. **Opaque credential placeholder + proxy-side Bearer header injection.**
   The sandbox only sees `openshell:resolve:env:..._BLINDVAULT_RELAY_TOKEN`, never the host signing relay secret, while `curl` / `python3` requests to `/v1/sign` receive the real `Authorization: Bearer ...` header transparently in the OpenShell proxy.
4. **First-class `@openclaw/openshell-sandbox` integration.**
   Routing OpenClaw tool executions into an OpenShell-enforced sandbox required only a clean JSON plugin config block and zero custom agent wrapper hacks.

---

## Five Concrete Friction Points & Suggested Improvements

### 1. `v0.1.13` Linux Release Artifacts Dropped `.deb` and `openshell-driver-docker` Binaries
- **What happened**: Pulling the latest `v0.1.13` GitHub release on Linux ARM64 (`aarch64`) provided `openshell-prover` and client binaries, but omitted the `.deb` package and `openshell-driver-docker` compute driver binary needed to run a standalone local Docker-backed gateway.
- **Workaround**: Pinned core gateway/driver/supervisor/CLI binaries to `v0.1.12` while running `openshell-prover v0.1.13`.
- **Suggestion**: Keep `openshell-driver-docker` and `.deb` packages published consistently across patch releases, or publish a clear release compatibility matrix on each GitHub release note.

### 2. L7 `protocol: json-rpc` HTTP 403 Response Body Mislabels `"protocol": "rest"` / `"type": "rest_allow"`
- **What happened**: When Layer 2 (`protocol: json-rpc`, `deny_rules: [{method: eth_sendRawTransaction}]`) blocked Probe P05 and P06, the OCSF audit log accurately recorded `engine:l7-jsonrpc` and `rule_methods=eth_sendRawTransaction`. However, the HTTP 403 JSON returned to the sandbox client reported:
  ```json
  {"error":"policy_denied","protocol":"rest","type":"rest_allow",...}
  ```
- **Why it matters**: Agents and observability pipelines parsing the HTTP 403 body see `"protocol": "rest"` instead of `"protocol": "json-rpc"`, creating unnecessary debugging confusion when a policy mixes REST and JSON-RPC endpoints.
- **Suggestion**: Emit `"protocol": "json-rpc"` and `"type": "jsonrpc_deny"` (or `"jsonrpc_allow"`) in the HTTP 403 response body so client-side telemetry matches the OCSF log.

### 3. `network_middlewares.<name>.endpoints.include` Matches Hostname Only (No `host:port` Granularity)
- **What happened**: Our local Anvil read-only JSON-RPC server (`<host_ip>:18545`) and Host Signing Relay (`<host_ip>:18546`) share the same Docker bridge IP. Because `network_middlewares.tx-firewall.endpoints.include` matches only by hostname/IP without a port filter, OpenShell routed `:18545` traffic through the `:18546` transaction-signing middleware as well.
- **Workaround**: In `tx_firewall_mw.py`, `InspectHttpRequest` explicitly checks `target.port == 18545` and returns `ALLOW` on preflight so Layer 2 `l7-jsonrpc` handles JSON-RPC enforcement directly.
- **Suggestion**: Support `host:port` (or `{host, port}` objects) in `network_middlewares.<name>.endpoints.include` / `exclude`, or allow binding a middleware directly inside a specific `network_policies.<policy>` block.

### 4. `openshell-prover v0.1.13` Returns `unsupported` (Exit Code 3) on Policies Using `protocol: json-rpc` or `network_middlewares`
- **What happened**: Running `openshell-prover` directly against the full BlindVault `policy.yaml` returned `status: unsupported` (exit code 3) because the prover does not yet model `protocol: json-rpc` or `network_middlewares` schemas.
- **Workaround**: We automatically extract the base REST + L4 + Landlock + filesystem policy into a verifiable slice and run `openshell-prover` against `boundary.yaml` for both the compliant policy (`within_boundary`, exit 0) and a negative widening test (`exceeds_boundary`, exit 1).
- **Suggestion**: Add `protocol: json-rpc` method lattice checking (e.g., proving a sandbox's allowed JSON-RPC methods are a subset of the boundary's allowed methods and disjoint from boundary `deny_rules`) and `network_middlewares` fail-closed requirement checking to `openshell-prover`.

### 5. `openshell-driver-docker` Unix Socket Path Exceeds Linux `SUN_LEN` (108 Bytes) Under Deep `XDG_STATE_HOME`
- **What happened**: When `XDG_STATE_HOME` was placed inside a nested project runtime folder (`/home/ubuntu/dev/contests/openclaw-blindvault/.runtime/openclaw_eval/state`), the driver socket path `<XDG_STATE_HOME>/openshell/run/docker/<id>/driver.sock` exceeded Linux's 108-byte `sockaddr_un.sun_path` limit, causing `openshell-gateway` to abort startup before binding its listener port.
- **Workaround**: Point `XDG_STATE_HOME` to a short path such as `/tmp/bv-oc-state` (`0700`).
- **Suggestion**: Default transient Unix domain sockets to `$XDG_RUNTIME_DIR/openshell/` (or `/tmp/openshell-<uid>/`) instead of nesting them under `$XDG_STATE_HOME`, or emit an explicit startup error naming `SUN_LEN` and suggesting `XDG_RUNTIME_DIR`.
