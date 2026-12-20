"""Validate the production Worker health response without logging the body."""

import json
import re
import sys


def generation(body: str) -> str:
    result = json.loads(body)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ValueError("Production Worker is not healthy")
    value = result.get("generation")
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{24}", value):
        raise ValueError("Invalid catalog generation")
    return value


if __name__ == "__main__":
    try:
        print("Production API health passed:", generation(sys.stdin.read()))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
