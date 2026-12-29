#!/usr/bin/env python3
"""Compare recorded module and Rust object digests, without verifying artifacts."""

import argparse
from pathlib import Path
import re

from evidence_json import loads


def binary_digests(path):
    receipt = loads(path.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or type(receipt.get("schema")) is not int or receipt["schema"] != 1:
        raise ValueError("expected a schema 1 build receipt")
    artifacts = receipt.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("expected an artifacts object")
    digests = {}
    for role in ("module", "rust_object"):
        ref = artifacts.get(role)
        digest = ref.get("sha256") if isinstance(ref, dict) else None
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"artifacts.{role}.sha256: expected a lowercase SHA-256 digest")
        digests[role] = digest
    return digests


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    args = parser.parse_args(argv)
    receipts = []
    for path in (args.left, args.right):
        try:
            receipts.append(binary_digests(path))
        except (OSError, ValueError) as error:
            parser.error(f"{path}: {error}")
    left, right = receipts
    for role in left:
        print(f"{role}: {'same recorded digest' if left[role] == right[role] else 'different recorded digest'}")
    return int(left != right)


if __name__ == "__main__":
    raise SystemExit(main())
