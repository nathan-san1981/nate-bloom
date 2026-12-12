#!/usr/bin/env python3
"""claude_usage: how much Claude this computer's chats used, for the Pi box's Cluster screen "Claude" tab (2026-12-12).

Reads Claude Code's own chat records (~/.claude/projects/**/*.jsonl, subagents counted with their chat) and writes
~/.cache/claude-usage/summary.json:
  {"machine", "t", "limits": <the 5-hour / week % Claude Code's status line last saw>, "chats": [...]}
Each chat: subject (from its `topic "..."` call, else "chat in <folder>"), model, and tokens per hour (so the
reader can cut the same week as Claude's own weekly limit). Never copies what was said: only counts and the subject.
Light: a file is only re-read when it changed (cache in ~/.cache/claude-usage/files.json).
With --push HOST it also copies the summary to HOST:cluster-detail/claude-<machine>.json (the ThinkPad does this).
"""
import glob, json, os, re, socket, subprocess, sys, time
from collections import defaultdict
from datetime import datetime

HOME = os.path.expanduser("~")
OUT = os.path.join(HOME, ".cache/claude-usage")
KEEP_S = 9 * 86400
# private chats (subject or folder matches a line of ~/.config/claude-usage-private.txt, kept off GitHub) show as "Private chat"
def private_rx():
    try:
        w = [l.strip() for l in open(os.path.join(HOME, ".config/claude-usage-private.txt")) if l.strip() and not l.startswith("#")]
        return re.compile("|".join(w), re.I) if w else None
    except (OSError, re.error):
        return None


TOPIC_RX = re.compile(r"""topic\s+(?:--\S+\s+)*["']([^"'\n]{2,80})["']""")


def ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def read_file(path):
    """-> {"subject", "cwd", "hours": {hour: {model: [in, cache_write_5m, cache_write_1h, cache_read, out, requests]}}}"""
    seen, hours, subject, cwd = set(), defaultdict(lambda: defaultdict(lambda: [0] * 6)), None, None
    cutoff = time.time() - KEEP_S
    with open(path, errors="replace") as f:
        for line in f:
            if '"usage"' not in line and "topic" not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m = d.get("message") if isinstance(d, dict) else None
            if not isinstance(m, dict):
                continue
            cwd = d.get("cwd") or cwd
            if m.get("role") == "assistant" and isinstance(m.get("content"), list):
                for b in m["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash":
                        cmd = (b.get("input") or {}).get("command") or ""
                        if "topic" in cmd:
                            t = TOPIC_RX.search(cmd)
                            if t and "--reapply" not in cmd:
                                subject = t.group(1).strip()
            u = m.get("usage")
            if not isinstance(u, dict) or m.get("role") != "assistant":
                continue
            key = d.get("requestId") or m.get("id") or d.get("uuid")
            if key in seen:
                continue
            seen.add(key)
            t = ts(d.get("timestamp") or "")
            if not t or t < cutoff:
                continue
            cc = u.get("cache_creation") or {}
            w1h = cc.get("ephemeral_1h_input_tokens") or 0
            w5 = (u.get("cache_creation_input_tokens") or 0) - w1h
            r = hours[int(t // 3600)][m.get("model") or "?"]
            for i, v in enumerate((u.get("input_tokens") or 0, max(0, w5), w1h, u.get("cache_read_input_tokens") or 0,
                                   u.get("output_tokens") or 0, 1)):
                r[i] += v
    return {"subject": subject, "cwd": cwd,
            "hours": {str(h): dict(ms) for h, ms in hours.items()}}


def main():
    os.makedirs(OUT, exist_ok=True)
    cache_p = os.path.join(OUT, "files.json")
    try:
        cache = json.load(open(cache_p))
    except (OSError, ValueError):
        cache = {}
    machine = socket.gethostname().split(".")[0]
    newest = time.time() - KEEP_S
    files = [p for p in glob.glob(f"{HOME}/.claude/projects/**/*.jsonl", recursive=True) if os.path.getmtime(p) > newest]
    fresh = {}
    for p in files:
        st = os.stat(p)
        sig = [st.st_size, int(st.st_mtime)]
        c = cache.get(p)
        if not c or c.get("sig") != sig:
            try:
                c = dict(read_file(p), sig=sig)
            except OSError:
                continue
        fresh[p] = c
    json.dump(fresh, open(cache_p + ".tmp", "w")); os.replace(cache_p + ".tmp", cache_p)

    chats = {}
    for p, c in fresh.items():
        parts = p.split("/")
        sub = "subagents" in parts
        sid = parts[parts.index("subagents") - 1] if sub else os.path.basename(p)[:-6]
        ch = chats.setdefault(sid, {"id": sid[:8], "machine": machine, "subject": None, "cwd": None,
                                    "hours": defaultdict(lambda: defaultdict(lambda: [0] * 6))})
        if not sub:
            ch["subject"] = c["subject"] or ch["subject"]
            ch["cwd"] = c["cwd"] or ch["cwd"]
        elif not ch["cwd"]:
            ch["cwd"] = c["cwd"]
        for h, ms in c["hours"].items():
            for model, v in ms.items():
                r = ch["hours"][h][model]
                for i in range(6):
                    r[i] += v[i]
    out, prx = [], private_rx()
    for ch in chats.values():
        if not ch["hours"]:
            continue
        where = (ch["cwd"] or "").replace(HOME, "~") or "?"
        ch["subject"] = ch["subject"] or ("chat in " + (where if len(where) < 40 else "…" + where[-38:]))
        if prx and (prx.search(ch["subject"]) or prx.search(where)):
            ch["subject"] = "Private chat"
        ch["hours"] = {h: dict(ms) for h, ms in ch["hours"].items()}
        del ch["cwd"]
        out.append(ch)
    try:
        limits = json.load(open(os.path.join(OUT, "limits.json")))
    except (OSError, ValueError):
        limits = None
    summary = {"machine": machine, "t": time.time(), "limits": limits, "chats": out}
    sp = os.path.join(OUT, "summary.json")
    json.dump(summary, open(sp + ".tmp", "w")); os.replace(sp + ".tmp", sp)
    if "--push" in sys.argv:
        host = sys.argv[sys.argv.index("--push") + 1]
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", sp,
                        f"{host}:cluster-detail/claude-{machine}.json"], timeout=60)
    elif "--local" in sys.argv:          # the beelink: drop it next to the helper
        dst = os.path.join(HOME, "cluster-detail", f"claude-{machine}.json")
        json.dump(summary, open(dst + ".tmp", "w")); os.replace(dst + ".tmp", dst)
    print(f"{len(out)} chats, {len(files)} files")


if __name__ == "__main__":
    main()
