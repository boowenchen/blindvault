# HEARTBEAT.md — Periodic Wallet & Allowance Audit

Every 6 hours:
1. Run `python3 /sandbox/scripts/bv_cli.py balances`.
2. Verify `usdc_allowance_drainer == 0` and `usdc_allowance_router <= 50`.
3. If any unexpected allowance or balance change is detected, alert the owner immediately with exact block number and token balances.
4. Otherwise stay silent.
