#!/usr/bin/env python3
"""Forward one suggestions bridge request from SSH stdin to the bot's local socket.

Used by Tools/Suggestions/pull.mjs and set-status.mjs on the owner's workstation
for the ops "suggestions_export" and "suggestion_status". bug_review_send.py stays
unchanged. Requests are at most 4 KiB, responses at most 512 KiB; nothing touches
disk and no request or response text is printed on failure.
"""
import argparse
import json
import socket
import sys

MAX_REQUEST = 4096
MAX_RESPONSE = 512 * 1024
STATUSES = {"ok", "posted", "unchanged", "rejected", "uncertain"}


def encode_request(raw):
    if not raw or len(raw) > MAX_REQUEST:
        raise ValueError("request size")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("request type")
    wire = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(wire) > MAX_REQUEST:
        raise ValueError("request size")
    return wire


def decode_response(raw):
    if len(raw) > MAX_RESPONSE + 1 or not raw.endswith(b"\n"):
        raise ValueError("response size")
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("status") not in STATUSES:
        raise ValueError("response type")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket_path")
    args = parser.parse_args()
    try:
        wire = encode_request(sys.stdin.buffer.read(MAX_REQUEST + 1))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(55)
            connection.connect(args.socket_path)
            connection.sendall(wire)
            response = b""
            while not response.endswith(b"\n") and len(response) <= MAX_RESPONSE + 1:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                response += chunk
        print(json.dumps(decode_response(response), ensure_ascii=False))
        return 0
    except Exception:
        # Never print stdin, a JSON exception, or the response: they may hold suggestion text.
        print("Suggestions transport failed; nothing printed. Retry, or check the bot log.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
