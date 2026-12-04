"""Bounded retry example for lost responses. Reuse Idempotency-Key across every retry."""
import argparse
import json
import random
import re
import sys
import time
import uuid

import httpx

RETRYABLE = {429, 500, 502, 503, 504}


def predict(client, payload, key, attempts=4, sleep=time.sleep, jitter=random.random):
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key) or not 1 <= attempts <= 8:
        raise ValueError("invalid request key or retry count")
    for attempt in range(attempts):
        response = None
        try:
            response = client.post("/predict", json=payload, headers={"Idempotency-Key": key})
            if response.status_code not in RETRYABLE:
                response.raise_for_status()
                return response
        except httpx.TransportError:
            if attempt == attempts - 1:
                raise
        if attempt == attempts - 1:
            response.raise_for_status()
        # Bound both exponential backoff and a server-supplied Retry-After value.
        delay = min(4, 2 ** attempt)
        if response is not None:
            retry = response.headers.get("Retry-After", "")
            if retry.isascii() and retry.isdigit():
                delay = max(delay, min(4, int(retry[:8])))
        sleep(delay + min(1, max(0, jitter())) * .2)
    raise RuntimeError("retry budget exhausted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request_file")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--idempotency-key", default=None)
    parser.add_argument("--attempts", type=int, default=4)
    args = parser.parse_args()
    key = args.idempotency_key or uuid.uuid4().hex
    print("Idempotency-Key: " + key, file=sys.stderr, flush=True)
    try:
        with open(args.request_file, encoding="utf-8") as source:
            payload = json.load(source)
        with httpx.Client(base_url=args.url.rstrip("/"), timeout=httpx.Timeout(11, connect=1), trust_env=False) as client:
            response = predict(client, payload, key, args.attempts)
        print(response.text)
    except (OSError, ValueError, httpx.HTTPError) as ex:
        print(f"Request not confirmed; retry later with the same key: {key} ({type(ex).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
