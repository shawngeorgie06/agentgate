---
name: verify
description: Test AgentGate and check a change in the running operator app using sample data only. Use after changing broker, integration, policy or app code, before opening or updating a pull request, or when asked to run or test AgentGate.
---

# Verify AgentGate

A live broker may be running on this Mac on port 8765 as `com.agentgate.broker`, with real accounts behind it. Do not stop it, send test requests to it, or read or change `~/.config/agentgate`. Everything below uses temporary sample data on other ports.

## 1. Run the tests

Create `.venv` in this checkout first, as the README's setup section shows.

The full suite takes over two minutes in one process. This runs all of it in four processes, in about half the time:

```bash
bash -c 'out=$(mktemp -d); pids=()
for i in 0 1 2 3; do
  ls tests/test_*.py | awk -v i=$i "NR%4==i" |
    xargs .venv/bin/python -m pytest -q -p no:cacheprovider >"$out/$i.log" 2>&1 & pids+=($!)
done
rc=0; for p in "${pids[@]}"; do wait "$p" || rc=1; done
tail -n 3 "$out"/*.log; echo "logs: $out"; exit $rc'
```

It exits with 1 if any part fails. Rerun a failing file on its own to see whether it still fails without the others running.

## 2. Use the operator app

```bash
.venv/bin/python examples/app_demo.py --no-open      # port 8766; change it with --port
```

This is the real broker and app with a fake mailbox, in a temporary folder. In another shell:

```bash
KEY=agentgate-demo-operator-credential-123456        # public demo value from app_demo.py
curl -s http://127.0.0.1:8766/api/status                                    # must be refused
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:8766/api/status    # "demo":true
```

Confirm `"demo":true` before you go on. For a visible change, open `http://127.0.0.1:8766/app#key=agentgate-demo-operator-credential-123456` and go through the flow you changed. For approvals, check deny and timeout as well as approve. Stop the demo with Ctrl-C.

## 3. Check the background service

Only for changes to `broker/mac_service.py`, startup or the password helper:

```bash
.venv/bin/python examples/background_smoke.py
```

It registers its own temporary launchd job with sample credentials and removes it at the end. It needs `.venv` in this checkout. Without it, the run stops with "Failed unlock did not pause sample background startup."

## Report

Say what you ran and what you saw. These steps do not touch real Gmail or iMessage accounts, so say so if the change depends on how those services behave.
