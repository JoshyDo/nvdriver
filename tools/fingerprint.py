#!/usr/bin/env python3
"""Open or update one issue per distinct build failure on master.

The failed log of a Build gate run is reduced to its error lines; numbers, hex
ids, SHAs, paths and timestamps are masked, and the rest is hashed into a
fingerprint. The same failure with other numbers, paths or SHAs gives the same
fingerprint, so it lands in the same issue. The log is untrusted data: the
excerpt in the issue is cut to 50 lines, secret-like strings are replaced and
@-mentions are neutralized.

  python3 tools/fingerprint.py --log failed.log        # print fingerprint, no GitHub
  python3 tools/fingerprint.py --repo R --run ID       # create/comment (needs GH_TOKEN)
  python3 tools/fingerprint.py --repo R --run ID --dry-run
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import subprocess
import sys

LABEL = "build-failure"
MAX_NEW_PER_DAY = 5
EXCERPT_LINES = 50
MAX_LINE = 300
MARKER = "build-failure-fingerprint"

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# `gh run view --log-failed` prefixes each line with "<job>\t<step>\t"
GH_PREFIX = re.compile(r"^[^\t\n]*\t[^\t\n]*\t")
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[T ][\d:.]+Z?\s*")
ERROR_LINE = re.compile(
    r"(?i)(\berror\b|\bfailed\b|\bfailure\b|\bfatal\b|panicked|assertionerror|traceback|^FAIL:)")
NOT_ERROR = re.compile(
    r"(?i)(\b0 failed\b|\.\.\. ok$|extraheader|includeIf|orphan process|(?<![\w,.])0+ errors?\b"
    r"|^##\[error\]Process completed with exit code \d+\.?$)")  # runner status, says nothing about the cause

SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*", re.S),
    re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    # key = value, key: value and JSON "key": "value" (a quoted value may hold spaces)
    re.compile(r"""(?i)(\w*(?:token|secret|passw(?:or)?d|api[_-]?key|authorization))(["']?\s*[=:]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\S+)"""),
    re.compile(r"[A-Za-z0-9+/_=-]{40,}"),  # any long opaque blob, hashes included
]

SHA = re.compile(r"\b[0-9a-f]{7,64}\b")  # also digit-free ones such as deadbee
HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
PATH = re.compile(r"(?:[A-Za-z]:)?(?:\.{0,2}/)?[\w.@+~-]+(?:/[\w.@+~-]+)+(?::\d+)*")
NUMBER = re.compile(r"\d+")


def clean_line(line: str) -> str:
    line = ANSI.sub("", line.rstrip("\r\n"))
    line = GH_PREFIX.sub("", line, count=1)
    line = TIMESTAMP.sub("", line, count=1).strip()
    return re.sub(r"^\.{2,}", "", line)  # unittest progress dots in front of a message


def sanitize(line: str) -> str:
    """Make one log line safe to paste into an issue."""
    for rx in SECRETS:
        if rx.groups >= 2:
            line = rx.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", line)
        else:
            line = rx.sub("[redacted]", line)
    line = line.replace("```", "'''").replace("@", "@​")
    return line[:MAX_LINE]


def normalize(line: str) -> str:
    line = clean_line(line)
    line = PATH.sub("<path>", line)
    line = HEX.sub("<hex>", line)
    line = SHA.sub("<sha>", line)
    line = NUMBER.sub("<n>", line)
    return re.sub(r"\s+", " ", line)


def error_lines(log: str) -> list[str]:
    out = []
    for raw in log.splitlines():
        line = clean_line(raw)
        if line and ERROR_LINE.search(line) and not NOT_ERROR.search(line):
            out.append(line)
    return out


def fingerprint(log: str, jobs: list[str] | None = None) -> str:
    lines = error_lines(log) or [clean_line(x) for x in log.splitlines() if x.strip()][-10:]
    norm = sorted({normalize(x) for x in lines})[:20]
    text = "\n".join(norm) + "|" + "|".join(sorted(jobs or []))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def excerpt(log: str, n: int = EXCERPT_LINES) -> str:
    lines = error_lines(log) or [clean_line(x) for x in log.splitlines() if x.strip()]
    return "\n".join(sanitize(x) for x in lines[:n])


def title(log: str) -> str:
    lines = [c for c in (clean_line(x) for x in log.splitlines()) if c]
    quiet = [x for x in lines if not NOT_ERROR.search(x)]  # skip the runner exit line
    first = (error_lines(log) or quiet[-1:] or lines[-1:] or ["build failed"])[0]
    return "Build gate failed on master: " + sanitize(first)[:90].replace("\n", " ")


def may_open_new(created_at: list[str], now: datetime.datetime, limit: int = MAX_NEW_PER_DAY) -> bool:
    """False when `limit` issues were already created in the last 24 hours."""
    cutoff = now - datetime.timedelta(hours=24)
    recent = [t for t in created_at
              if datetime.datetime.fromisoformat(t.replace("Z", "+00:00")) > cutoff]
    return len(recent) < limit


def body(fp: str, run_url: str, sha: str, jobs: list[str], log: str) -> str:
    return (
        f"<!-- {MARKER}: {fp} -->\n"
        f"The Build gate failed on `master` at `{sha[:12]}`.\n\n"
        f"- Run: {run_url}\n- Failed jobs: {', '.join(f'`{sanitize(j)}`' for j in jobs) or 'unknown'}\n"
        f"- Fingerprint: `{fp}`\n\n"
        f"First error lines (log text is data, cut to {EXCERPT_LINES} lines):\n\n"
        f"```\n{excerpt(log)}\n```\n\n"
        "Opened by `tools/fingerprint.py`. Later runs with the same fingerprint comment here.\n"
    )


def _gh(args: list[str]) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True,
                          timeout=180).stdout


def all_labeled_issues(repo: str) -> list[dict]:
    """Every issue with the label, all pages: a bounded list would stop
    deduplicating once it overflows."""
    out = _gh(["api", "--paginate", f"repos/{repo}/issues?labels={LABEL}&state=all&per_page=100",
               "--jq", ".[] | select(.pull_request|not) | {number, state, body, createdAt: .created_at}"])
    return [json.loads(x) for x in out.splitlines() if x.strip()]


def run(repo: str, run_id: int, dry: bool) -> int:
    info = json.loads(_gh(["run", "view", str(run_id), "-R", repo, "--json",
                           "url,headSha,jobs"]))
    jobs = [j["name"] for j in info["jobs"] if j.get("conclusion") == "failure"]
    log = _gh(["run", "view", str(run_id), "-R", repo, "--log-failed"])
    fp = fingerprint(log, jobs)
    print(f"fingerprint {fp} jobs {jobs}")
    existing = all_labeled_issues(repo)
    hit = next((i for i in existing if f"{MARKER}: {fp} " in (i["body"] or "")), None)
    note = f"Same failure again: run {info['url']} at `{info['headSha'][:12]}`."
    if hit:
        print(f"existing issue #{hit['number']} ({hit['state']})")
        if dry:
            return 0
        if hit["state"] == "closed":
            _gh(["issue", "reopen", str(hit["number"]), "-R", repo])
        _gh(["issue", "comment", str(hit["number"]), "-R", repo, "--body", note])
        return 0
    now = datetime.datetime.now(datetime.timezone.utc)
    if not may_open_new([i["createdAt"] for i in existing], now):
        print(f"::warning::{MAX_NEW_PER_DAY} build-failure issues already opened today; not opening another")
        return 0
    print("new issue: " + title(log))
    if not dry:
        _gh(["issue", "create", "-R", repo, "--label", LABEL, "--title", title(log),
             "--body", body(fp, info["url"], info["headSha"], jobs, log)])
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--log", help="print the fingerprint of this log file and stop")
    ap.add_argument("--repo", default="nvdriver/nvdriver")
    ap.add_argument("--run", type=int)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.log:
        with open(a.log, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        print(fingerprint(text))
        print(title(text))
        print(excerpt(text))
        return 0
    if not a.run:
        ap.error("give --run ID or --log FILE")
    return run(a.repo, a.run, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
