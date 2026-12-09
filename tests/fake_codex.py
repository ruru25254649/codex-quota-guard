#!/usr/bin/env python3
"""A stand-in for `codex app-server` that answers `account/rateLimits/read`.

FAKE_RATE_LIMITS  JSON result to return (an error when unset)
FAKE_CODEX_LOG    file that gets one line per start, with the CODEX_HOME it saw
"""
import json
import os
import sys

if os.environ.get("FAKE_CODEX_LOG"):
    with open(os.environ["FAKE_CODEX_LOG"], "a") as log:
        log.write(" ".join(sys.argv[1:]) + " " + os.environ.get("CODEX_HOME", "") + "\n")
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        print(json.dumps({"id": message["id"], "result": {"userAgent": "fake"}}), flush=True)
        print(json.dumps({"method": "configWarning", "params": {"summary": "noise"}}), flush=True)
    elif message.get("method") == "account/rateLimits/read":
        assert message["params"] == {"excludeResetCreditDetails": True}
        result = os.environ.get("FAKE_RATE_LIMITS")
        if result:
            print(json.dumps({"id": message["id"], "result": json.loads(result)}), flush=True)
        else:
            print(json.dumps({"id": message["id"], "error": {"code": -32600, "message": "not logged in"}}), flush=True)
