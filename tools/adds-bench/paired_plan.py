#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Deterministic balanced paired run order. Does not switch drivers or run GPU jobs."""
import argparse
from contextlib import contextmanager
import itertools
import json
import random
from tempfile import TemporaryDirectory
from pathlib import Path

def plan(seed, pairs, rounds):
    if pairs < 8 or pairs % 2 or not 1 <= rounds <= 10000:
        raise ValueError("need an even number of pairs >=8 and 1..10000 rounds")
    rng = random.Random(seed)
    cases = list(itertools.product(("stream","event","timeline"), (1,8,64,512), ("idle","sparse","dense")))
    entries = []
    for mode, waiters, pattern in cases:
        orders = [("stock","nvdriver"),("nvdriver","stock")] * (pairs//2)
        rng.shuffle(orders)
        for i, order in enumerate(orders):
            entries.append({"case": f"{mode}-{waiters}-{pattern}", "mode":mode,
                            "waiters":waiters,"pattern":pattern,"pair":i,"order":order,"rounds":rounds})
    rng.shuffle(entries)
    return {"seed":seed,"pairs_per_case":pairs,"rounds_per_run":rounds,"entries":entries,
            "warning":"Plan only. Exact matched configuration and authorised manual driver selection required."}

@contextmanager
def plan_output(destination):
    with TemporaryDirectory(dir=destination.parent, ignore_cleanup_errors=True) as directory:
        pending = Path(directory) / "plan.json"
        with pending.open("x", encoding="utf-8") as stream:
            yield stream
        # Publish only after close, without replacing an existing plan.
        destination.hardlink_to(pending)


class PlanDestination:
    """CLI output path that publishes only after the serialization finishes."""

    def __init__(self, path):
        self.path = Path(path)

    def open(self, mode):
        if mode != "x":
            raise ValueError("plans must be published exclusively")
        return plan_output(self.path)


if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--seed",type=int,required=True)
    p.add_argument("--pairs",type=int,default=8)
    p.add_argument("--rounds",type=int,default=100)
    p.add_argument("--output",type=PlanDestination,required=True)
    a=p.parse_args()
    try:
        paired = plan(a.seed,a.pairs,a.rounds)
    except ValueError as exc:
        p.error(str(exc))
    with a.output.open("x") as f:
        json.dump(paired,f,indent=2)
        f.write("\n")
