#!/usr/bin/env python3
"""Send one bounded text task to the isolated local PS5LM Relay adapter."""

import argparse
import json
import os
import sys
import time


MAX_TASK_BYTES = 4096


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true", help="run one synthetic delegation check")
    mode.add_argument("--coding", action="store_true", help="allow a bounded code response")
    args = parser.parse_args()
    if args.smoke:
        task = 'Compute 7 times 6. Reply only with a JSON object whose single key is "answer".'
    else:
        try:
            task = sys.stdin.buffer.read(MAX_TASK_BYTES + 1).decode("utf-8")
        except UnicodeError:
            print(json.dumps({"status": "fail", "error": "task must be UTF-8"}))
            return 2
        if not task.strip() or len(task.encode("utf-8")) > MAX_TASK_BYTES:
            print(json.dumps({"status": "fail", "error": "task must contain 1–4096 UTF-8 bytes"}))
            return 2

    os.environ["HERMES_RELAY_LOCAL_MAX_OUTPUT_TOKENS"] = "768" if args.coding else "96"
    os.environ.setdefault("HERMES_RELAY_LOCAL_REQUEST_TIMEOUT_SECONDS", "45" if args.coding else "25")
    os.environ.setdefault("HERMES_RELAY_LOCAL_AGENT_DEADLINE_SECONDS", "55" if args.coding else "35")
    from relay.local_hermes import report_isolated

    started = time.monotonic()
    try:
        response = report_isolated(task)
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"status": "fail", "error": str(exc)}))
        return 1
    passed = True
    if args.smoke:
        try:
            answer = json.loads(response)
            passed = (
                isinstance(answer, dict) and set(answer) == {"answer"}
                and type(answer["answer"]) is int and answer["answer"] == 42
            )
        except ValueError:
            passed = False
    usage = {key: response.usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
             if type(response.usage.get(key)) is int}
    print(json.dumps({"status": "pass" if passed else "fail", "result": str(response),
                      "usage": usage, "seconds": round(time.monotonic() - started, 2)}))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
