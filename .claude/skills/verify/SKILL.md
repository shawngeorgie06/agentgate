---
name: verify
description: Test AgentGate and check a change in the running operator app using sample data only. Use after changing broker, integration, policy or app code, before opening or updating a pull request, or when asked to run or test AgentGate.
---

# Verify AgentGate

A live broker may be running on this Mac on port 8765 as `com.agentgate.broker`, with real accounts behind it. Do not stop it, send test requests to it, or read or change `~/.config/agentgate`. Everything below uses temporary sample data on other ports.

## 1. Run the tests

Create `.venv` in this checkout first, as the README's setup section shows.

The full suite takes over two minutes in one process. This runs all of it in four processes, in about half the time. It first removes the settings that could point a test broker at real files or helpers:

```bash
env -u AGENTS_PATH -u GMAIL_CLIENT_PATH -u AGENTGATE_IMSG_PATH -u AGENTGATE_MODEL_HELPER \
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
PORT=8766
if nc -z 127.0.0.1 "$PORT"; then echo "STOP: port $PORT is in use; pick another"; else
  env -u AGENTS_PATH -u GMAIL_CLIENT_PATH -u AGENTGATE_IMSG_PATH -u AGENTGATE_MODEL_HELPER \
    .venv/bin/python examples/app_demo.py --no-open --port "$PORT"
fi
```

If it prints STOP or exits, do not go on: an older demo on that port has the same key and would pass the checks below. Choose a free port, but never 8765.

This is the real broker and app in a temporary folder. Only the mailbox is fake. GitHub, Calendar and iMessage are the real integrations, which is why the command removes the settings that point to them. In the demo, do not use Connect, Reconnect or iMessage pairing, and do not enter real accounts or API keys. Check changes to those with the tests that use fakes, such as `tests/test_connections.py`, `tests/test_connections_http.py`, `tests/test_github*.py` and `tests/test_calendar*.py`, and report the live connection as untested.

In another shell:

```bash
PORT=8766 KEY=agentgate-demo-operator-credential-123456        # public demo value from app_demo.py
curl -s -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:$PORT/api/status"            # must print 401
curl -sf -H "Authorization: Bearer $KEY" "http://127.0.0.1:$PORT/api/status"            # must contain "demo":true
echo "http://127.0.0.1:$PORT/app#key=$KEY"
```

Do not go on unless both are right and the demo you started is still running. For a visible change, open the printed address and go through the flow you changed.

To raise an approval, choose New draft, fill it in and save it. In Drafts, choose "Review & request send", then Approve send or Reject. Check approve, reject and timeout. An unanswered request is refused after 180 seconds. Stop the demo with Ctrl-C.

## 3. Check the background service

Only for changes to `broker/mac_service.py`, startup or the password helper:

```bash
.venv/bin/python examples/background_smoke.py
```

It registers its own temporary launchd job with sample credentials and removes it at the end. It needs `.venv` in this checkout. Without it, the run stops with "Failed unlock did not pause sample background startup."

## Report

Say what you ran and what you saw. These steps do not touch real Gmail or iMessage accounts, so say so if the change depends on how those services behave.
