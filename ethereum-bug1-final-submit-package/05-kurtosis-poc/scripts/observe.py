#!/usr/bin/env python3
"""Bug 1 observer: subscribe to proposer_preferences SSE events on N beacon APIs.

Run this BEFORE inject_race.py, one terminal per run, and keep the JSONL
output as evidence. Success signal for the bug: the SAME node emits
proposer_preferences events for BOTH fee_recipients (0xAA.. and 0xBB..)
for the same (proposal_slot, dependent_root), or different nodes emit
different single values for the same key (cache divergence).

Endpoint: GET /eth/v1/events?topics=proposer_preferences,head
(beacon-APIs #608; Prysm >= v7.1.5. Lighthouse Gloas builds: verify topic
name in your build; if unsupported, fall back to client logs -- README s.7.)
"""
import argparse
import json
import sys
import threading
import time

import requests


def watch(base, label, out, stop_at):
    url = base.rstrip("/") + "/eth/v1/events?topics=proposer_preferences,head"
    print(json.dumps({"ts": time.time(), "event": "subscribe",
                      "node": label, "url": url}), flush=True)
    try:
        with requests.get(url, stream=True, timeout=(5, None),
                          headers={"Accept": "text/event-stream"}) as r:
            print(json.dumps({"ts": time.time(), "event": "http",
                              "node": label, "status": r.status_code}),
                  flush=True)
            event_type = None
            for raw in r.iter_lines(decode_unicode=True):
                if time.time() > stop_at:
                    return
                if raw is None or raw == "":
                    event_type = None
                    continue
                if raw.startswith("event:"):
                    event_type = raw[6:].strip()
                elif raw.startswith("data:"):
                    data = raw[5:].strip()
                    rec = {"ts": time.time(), "node": label,
                           "event_type": event_type, "data_raw": data}
                    try:
                        rec["data"] = json.loads(data)
                    except json.JSONDecodeError:
                        pass
                    line = json.dumps(rec)
                    print(line, flush=True)
                    if out:
                        with open(out, "a") as f:
                            f.write(line + "\n")
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ts": time.time(), "event": "error",
                          "node": label, "error": str(e)}), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--beacon", action="append", required=True,
                    help="beacon API URL; repeat for each node, "
                         "optionally label=url")
    ap.add_argument("--seconds", type=int, default=600)
    ap.add_argument("--out", default=None, help="append JSONL evidence here")
    args = ap.parse_args()

    stop_at = time.time() + args.seconds
    threads = []
    for i, item in enumerate(args.beacon):
        if "=" in item and not item.startswith("http"):
            label, url = item.split("=", 1)
        else:
            label, url = f"node{i + 1}", item
        t = threading.Thread(target=watch, args=(url, label, args.out, stop_at),
                             daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=args.seconds + 5)
    print(json.dumps({"ts": time.time(), "event": "observer_done"}), flush=True)


if __name__ == "__main__":
    main()
