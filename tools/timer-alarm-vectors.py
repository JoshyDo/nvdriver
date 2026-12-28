#!/usr/bin/env python3
"""Generate or verify Rust timer-alarm test vectors from reports/timer-alarm-original.json."""
import argparse
import json
from pathlib import Path

R = Path(__file__).resolve().parents[1]
TAGS = {"flag": 0, "access": 1, "write": 2, "time": 3, "pending": 4, "diagnostic": 5}
KINDS = {"alarm": 0, "schedule": 1, "countdown": 2}
POLICIES = {"valid": 0, "not_loaded": 1, "inaccessible": 2}


def time_u64(value, field):
    if type(value) is not int or not 0 <= value < 1 << 64:
        raise ValueError(f"{field} must be an unsigned 64-bit integer: {value!r}")
    return value


def render_vectors(data):
    lines = [
        "use super::Vector;",
        "// Actual original016384/059642/059655 instruction outputs; not Rust-generated expectations.",
        "#[rustfmt::skip]",
        "pub(super) const VECTORS: &[Vector] = &[",
    ]
    for index, row in enumerate(data["cases"]):
        c = row["input"]
        events = ",".join(
            "&[" + ",".join(map(str, [TAGS[e[0]], *e[1:]])) + "]" for e in row["events"]
        )
        values = ",".join(
            str(time_u64(value, f"cases[{index}].input.times[{sample}]"))
            for sample, value in enumerate(c["times"])
        )
        pending = ",".join(map(str, c["pending"]))
        status = "None" if row["status"] is None else f"Some({row['status']})"
        lines.append(
            "Vector {kind:%d,deadline:%d,flags:%d,gpu908:%d,disabled:%d,countdown:%d,policy:%d,"
            "times:&[%s],pending:&[%s],events:&[%s],status:%s},"
            % (
                KINDS[c["kind"]],
                time_u64(c["deadline"], f"cases[{index}].input.deadline"),
                c["flags"],
                c["gpu908"],
                c["disabled"],
                c["countdown"],
                POLICIES[c["policy"]],
                values,
                pending,
                events,
                status,
            )
        )
    lines.append("];")
    return "\n".join(lines) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--check", action="store_true")
    a = p.parse_args(argv)
    data = json.loads((R / "reports/timer-alarm-original.json").read_text())
    rendered = render_vectors(data)
    dest = R / "tests/timer-alarm/vectors.rs"
    if a.check:
        if not dest.is_file() or dest.read_text() != rendered:
            raise SystemExit("Original alarm Rust vectors drift")
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered)
    print(len(data["cases"]), "independent original vectors retained")


if __name__ == "__main__":
    main()
