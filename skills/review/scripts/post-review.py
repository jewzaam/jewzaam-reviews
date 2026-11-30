#!/usr/bin/env python3
"""Post a Findings-review*.json to a GitHub PR as ONE review with inline comments.

Runs as the user logged into `gh`; stdlib only. By default the review is left
PENDING (the user submits it on GitHub); --submit posts it as a COMMENT review.
Never APPROVE or REQUEST_CHANGES. critical and important only; suggestions never.
Re-running skips findings whose hidden marker is already on the PR.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

RANK = {"critical": 0, "important": 1}
PR_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)/?$")


def marker(content_hash):
    return f"<!-- review-finding:{content_hash} -->"


def parse_diff(diff):
    """Unified diff -> {path: set(new-side line numbers a comment can anchor to)}."""
    files, cur, n = {}, None, 0
    for line in str(diff).splitlines():
        if line.startswith("diff --git"):
            cur = None
            continue
        m = re.match(r"^\+\+\+ b/(.+)$", line)
        if m:
            cur = files.setdefault(m.group(1), set())
            continue
        if line.startswith("--- "):
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", line)
        if m:
            n = int(m.group(1))
            continue
        if cur is None:
            continue
        if line.startswith(("+", " ")):  # '-' and '\ No newline' do not advance the new side
            cur.add(n)
            n += 1
    return files


def line_range(s):
    m = re.match(r"^\s*(\d+)(?:\s*[-–]\s*(\d+))?", str(s if s is not None else ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or m.group(1))


def block_for(md, fid):
    """The finding's block of the markdown, verbatim: its heading to the next heading of the same or higher level."""
    lines = str(md).splitlines()
    head = re.compile("^#{3,5} " + re.escape(fid) + ": ")
    start = next((i for i, ln in enumerate(lines) if head.match(ln)), None)
    if start is None:
        return None
    level = len(re.match(r"#+", lines[start]).group(0))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        m = re.match(r"^(#+) ", lines[i])
        if m and len(m.group(1)) <= level:
            end = i
            break
    return "\n".join(lines[start:end]).strip()


def comment_body(f, md):
    block = block_for(md, f["id"])
    if not block:
        raise ValueError(f"finding {f['id']} is not in the markdown; refusing to post a different text than the report")
    return block + "\n\n" + marker(f["content_hash"])


RUN_MARK = "<!-- review-run:{} -->"


def build_review(doc, diff_lines, md, min_sev="important", already=frozenset(), sha="", submit=False,
                 already_runs=frozenset(), on_behalf_of=""):
    """Return {payload, posted, skipped}. payload omits `event` (PENDING) unless submit."""
    keep = [f for f in doc.get("findings") or [] if f.get("severity") in RANK and RANK[f["severity"]] <= RANK[min_sev]]
    fresh = [f for f in keep if f["content_hash"] not in already]
    comments, loose = [], []
    for f in fresh:
        locs = f.get("locations") or []
        loc = next((x for x in locs if x.get("role") == "primary"), locs[0] if locs else None)
        r = line_range(loc.get("line")) if loc else None
        s = diff_lines.get(loc.get("path")) if loc else None
        if r and s:
            a, b = r
            c = None
            if a < b and a in s and b in s:
                c = {"line": b, "start_line": a, "start_side": "RIGHT"}
            elif a in s:
                c = {"line": a}
            elif b in s:
                c = {"line": b}
            if c:
                comments.append({"path": loc["path"], "side": "RIGHT", **c, "body": comment_body(f, md)})
                continue
        loose.append(f)
    ver = doc.get("schema_version")
    run = doc.get("run_id")
    head = "Review generated with [jewzaam-reviews](https://github.com/jewzaam/jewzaam-reviews)"
    if on_behalf_of:  # posted by another account (e.g. an agent's): name the person it is for
        head = f"Automated review on behalf of @{on_behalf_of} using [jewzaam-reviews](https://github.com/jewzaam/jewzaam-reviews)"
    if ver:
        head += f" v{ver}"
    if run:
        head += f" (run {run})"
    old = len(keep) - len(fresh)
    counts = {}
    for f in doc.get("findings") or []:
        counts[f.get("severity")] = counts.get(f.get("severity"), 0) + 1
    found = ", ".join(f"{counts[k]} {k}" for k in ("critical", "important", "suggestion") if counts.get(k)) or "no findings"
    if keep:
        summary = f"Summary: {len(fresh)} finding(s) posted" + (f", {old} already on this PR" if old else "") + f" (found: {found})."
    else:  # a clean result is information too: post it rather than nothing
        shown = " or ".join(k for k in RANK if RANK[k] <= RANK[min_sev])
        summary = f"Summary: no {shown} findings (found: {found})."
    lines = [head, summary]
    if sha:
        lines.append(f"Commit: {sha[:7]}")
    for f in loose:
        lines.append("\n" + comment_body(f, md))  # not on a changed line: same block, in the review body
    if run:
        lines.append(RUN_MARK.format(run))
    payload = {"body": "\n".join(lines), "comments": comments}
    if sha:
        payload["commit_id"] = sha
    if submit:
        payload["event"] = "COMMENT"
    # nothing to post only when every finding is already on the PR, or this run's clean result already is
    empty = (bool(keep) and not fresh) or (not keep and bool(run) and run in already_runs)
    return {"payload": payload, "posted": len(fresh), "skipped": old, "empty": empty}


def gh(args, input_text=None):
    r = subprocess.run(["gh", *args], input=input_text, capture_output=True, text=True,
                       encoding="utf-8", timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {r.stderr.strip()}")
    return r.stdout


def _pages(text):
    """`gh api --paginate` prints one JSON array per page, back to back."""
    dec, i, out = json.JSONDecoder(), 0, []
    text = text.strip()
    while i < len(text):
        v, i = dec.raw_decode(text, i)
        out.extend(v)
        while i < len(text) and text[i].isspace():
            i += 1
    return out


def _read(path):
    return Path(path).read_text(encoding="utf-8-sig")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Post review findings to a GitHub PR as a (pending) review by the gh user.")
    ap.add_argument("--pr", required=True, help="https://github.com/<owner>/<repo>/pull/<n>")
    ap.add_argument("--findings", help="Findings-review*.json (default: the only one in the cwd); the .md next to it is required")
    ap.add_argument("--min", default="important", choices=list(RANK))
    ap.add_argument("--commit", help="commit the review was made against (default: PR head)")
    ap.add_argument("--on-behalf-of", default="", metavar="LOGIN",
                    help="GitHub login the review is for, when the gh user posting it is someone else (e.g. an agent account)")
    ap.add_argument("--submit", action="store_true", help="submit as a COMMENT review instead of leaving it pending")
    ap.add_argument("--dry-run", action="store_true", help="print the review payload JSON and post nothing")
    a = ap.parse_args(argv)
    m = PR_RE.match(a.pr)
    if not m:
        print("--pr must look like https://github.com/<owner>/<repo>/pull/<n>", file=sys.stderr)
        return 2
    if not a.findings:
        c = sorted(p.name for p in Path(".").glob("Findings-review*.json")
                   if not re.search(r"-supplementary|-intent", p.name))
        if len(c) != 1:
            print(f"several Findings-review*.json here ({', '.join(c)}); pass --findings" if c
                  else "no Findings-review*.json in this folder", file=sys.stderr)
            return 2
        a.findings = c[0]
    md_file = Path(a.findings).with_suffix(".md")
    if not md_file.exists():
        print(f"{md_file} not found: the comments are its text", file=sys.stderr)
        return 2
    md, doc = _read(md_file), json.loads(_read(a.findings))
    owner, repo, n = m.groups()
    base = f"repos/{owner}/{repo}/pulls/{n}"
    pr = json.loads(gh(["api", base]))
    head = pr["head"]["sha"]
    sha = a.commit or head
    if a.commit and not (head.startswith(a.commit) or a.commit.startswith(head)):
        print(f"warning: PR head is {head[:7]} but the review was made against {a.commit[:7]}; "
              "line anchors refer to the reviewed commit", file=sys.stderr)
    diff = gh(["api", "-H", "Accept: application/vnd.github.v3.diff", base])
    # only markers this poster (or the person it posts for) wrote count: anyone else could forge one to hide a finding
    trusted = {json.loads(gh(["api", "user"]))["login"].lower()} | ({a.on_behalf_of.lower()} if a.on_behalf_of else set())
    already, runs = set(), set()
    for item in _pages(gh(["api", "--paginate", f"{base}/comments"])) + _pages(gh(["api", "--paginate", f"{base}/reviews"])):
        if str((item.get("user") or {}).get("login") or "").lower() not in trusted:
            continue
        already.update(re.findall(r"review-finding:(\w+)", str(item.get("body") or "")))
        runs.update(re.findall(r"review-run:(\w+)", str(item.get("body") or "")))
    try:
        rv = build_review(doc, parse_diff(diff), md, a.min, already, sha, a.submit, runs, a.on_behalf_of)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    if a.dry_run:
        print(json.dumps(rv["payload"], indent=1))
        return 0
    if rv["empty"]:
        print(f"Nothing new to post ({rv['skipped']} finding(s) already on the PR, or this run's result already is).")
        return 0
    res = json.loads(gh(["api", "-X", "POST", f"{base}/reviews", "--input", "-"], json.dumps(rv["payload"])))
    state = "submitted as COMMENT" if a.submit else "PENDING (only you see it; submit it on GitHub)"
    print(f"Posted {rv['posted']} finding(s), review {state}: {res.get('html_url')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
