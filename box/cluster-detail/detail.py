#!/usr/bin/env python3
"""cluster-detail: extra, look-only detail for the Nate Bloom Box's Cluster screen (2026-12-06).

GET /detail -> {"machines": {node: {...}}, "jobs": {id: {...}}, "t": now}
  machines: CPUs, load, CPU split (jobs / everything else), memory, temperature, what the owner is using, each slot's job and card, and the gpubox
            cards' live use (nvidia-smi over ssh).
  jobs: started, ran, estimated time left: from the job's own printed progress, else a list of pieces or time
        budget in its command; else custom jobs ("run") from the time limit they were sent with (that limit
        is padded about 1.5x, so the guess is limit/1.5, and the limit is the latest it can run); other types from
        the median of the last finished jobs of that type (condor_history).
Reads HTCondor (condor_q / condor_status / condor_history) on request only, cached 8 s (history 10 min), so it
costs nothing while nobody is looking. Changes nothing. Listens on the Tailscale address + localhost, port 8742.
"""
import json, os, re, statistics, subprocess, threading, time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8742
HOSTS = ("127.0.0.1", "100.116.65.1")
GPU_HOSTS = ("gpubox",)
import os
KNOWN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "known_hosts")   # the gpubox's own host key, pinned (not added to ~/.ssh)
lock = threading.Lock()
cache = {"t": 0, "data": None}
JOBS_DIR = "/var/lib/tandem/jobs"      # Tandem keeps each job's live stdout here (streamed from the machine running it)
heads = {}                             # job folder -> total found at the start of its output ("3000 steps")
seen = {}                              # job folder -> [(time, done)] samples, for the speed

# progress, from the end of a job's own output: the newest line that says how far it is. Plain words or numbers, any job:
LEFT_RX = re.compile(r"(?:~|about |eta[: ]+)\s*(\d+(?:\.\d+)?)\s*(h|hours?|min|minutes?|m|s|sec)\b[^\n]{0,20}(?:left|remaining)?", re.I)
FRAC_RX = [re.compile(r"\b(\d{1,9})\s*/\s*(\d{1,9})\b"),                      # step 200/1500, analysed 1350/3657
           re.compile(r"\bSTEP (\d+) (\d+)\b"),                                # STEP 2140 6000
           re.compile(r"\b(\d{1,9}) of (\d{1,9})\b")]                          # 12 of 40
PCT_RX = re.compile(r"(\d{1,3}(?:\.\d+)?)%\|")                                  # tqdm: 45%|####
STEP_RX = re.compile(r"[\"']?step[\"']?\s*[:=]\s*(\d+)", re.I)                    # "step": 2700  (total from the head)
TOTAL_RX = re.compile(r"\b(\d{2,9}) (?:steps|rounds|epochs|iterations|pictures to make|songs|files)\b", re.I)


def _lines(path, start, size):
    try:
        with open(path, "rb") as f:
            if start < 0:
                f.seek(0, 2); n = f.tell(); f.seek(max(0, n + start))
            data = f.read(size)
    except OSError:
        return []
    out = []
    for ln in data.replace(b"\r", b"\n").decode("utf-8", "replace").split("\n"):
        ln = re.sub(r"[A-Za-z0-9+/=]{120,}", "", ln)      # pictures sent as text
        if ln.strip():
            out.append(ln[:400])
    return out


def progress(tid, ran):
    """(fraction done, seconds left or None, words) from the job's own output, or None."""
    path = os.path.join(JOBS_DIR, tid, "stdout.txt")
    if not os.path.exists(path):
        return None
    if tid not in heads:
        tot = None
        for ln in _lines(path, 0, 400_000):
            m = TOTAL_RX.search(ln)
            if m:
                tot = int(m.group(1)); break
        heads[tid] = tot
    now = time.time()
    for ln in reversed(_lines(path, -200_000, 200_000)):
        m = LEFT_RX.search(ln)
        if m and re.search(r"left|remaining|eta", ln, re.I):
            v = float(m.group(1)); u = m.group(2).lower()
            left = v * 3600 if u.startswith("h") else v if u.startswith("s") else v * 60
            done = None
            for rx in FRAC_RX:
                f = rx.search(ln)
                if f and 0 < int(f.group(2)) and int(f.group(1)) <= int(f.group(2)):
                    done = int(f.group(1)) / int(f.group(2)); break
            return done, left, "its own estimate"
        frac = None
        for rx in FRAC_RX:
            f = rx.search(ln)
            if f:
                a, b = int(f.group(1)), int(f.group(2))
                if 0 < b and a <= b and b > 1 and not re.search(r"\d{4}-\d\d-\d\d|/\d{2}/", ln):
                    frac = (a, b); break
        if not frac:
            p = PCT_RX.search(ln)
            if p:
                frac = (float(p.group(1)), 100.0)
        if not frac and heads.get(tid):
            st = STEP_RX.search(ln)
            if st and int(st.group(1)) <= heads[tid]:
                frac = (int(st.group(1)), heads[tid])
        if frac:
            a, b = frac
            sm = seen.setdefault(tid, [])
            if not sm or sm[-1][1] != a:
                sm.append((now, a)); del sm[:-30]
            if len(sm) >= 2 and sm[-1][1] > sm[0][1] and sm[-1][0] - sm[0][0] > 60:
                rate = (sm[-1][1] - sm[0][1]) / (sm[-1][0] - sm[0][0])       # its speed lately
            else:
                rate = a / ran if ran > 30 and a > 0 else None              # its average speed since it started
            left = (b - a) / rate if rate else None
            return a / b, left, f"its progress ({int(a)} of {int(b)})"
    return None
BUDGET_RX = re.compile(r"\b[A-Z_]*MINUTES=(\d+(?:\.\d+)?)\b|--(?:max-|time-)?minutes[ =](\d+(?:\.\d+)?)")
LIST_RX = re.compile(r"--(?:only|items|songs|files|ids|names)[ =]([^\s]+)")


def from_command(tid, argv, ran):
    """For jobs that print no progress: (fraction, seconds left, words) from what the command itself says, or None.
    A list of pieces (--only a,b,c): how many of those names its output has mentioned so far.
    A time budget (JUDGE_MINUTES=125, --minutes 40): it stops when the budget is used up."""
    cmd = " ".join(str(a) for a in argv)
    m = LIST_RX.search(cmd)
    items = [x for x in m.group(1).split(",") if x] if m else []
    if len(items) >= 3:
        text = "\n".join(_lines(os.path.join(JOBS_DIR, tid, "stdout.txt"), -400_000, 400_000))
        done = sum(1 for x in items if re.search(r"(?<![\w-])" + re.escape(x) + r"(?!\w)", text))
        if done and ran > 30:
            return done / len(items), (len(items) - done) * ran / done, f"pieces done ({done} of {len(items)})"
    b = BUDGET_RX.search(cmd)
    if b:
        mins = float(b.group(1) or b.group(2))
        return min(1.0, ran / (mins * 60)), max(0, mins * 60 - ran), f"its own time budget ({mins:g} min)"
    return None
hist = {"t": 0, "usual": {}}

# Live use of every CPU thread and graphics chip, for the Usage tab: the beelink reads its own files, the others over
# ssh (pinned host keys; Victoria's PC lets this key run only the read below). Sampled every 3 s, only while the screen
# has asked in the last 90 s, so it costs nothing when nobody looks.
USAGE_HOSTS = {"gpubox": "gpubox", "thinkpad": "thinkpad", "victoria-beelink": "victoria-beelink"}
READ = "cat /proc/stat /sys/class/drm/card*/device/gpu_busy_percent 2>/dev/null"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "-o", "UserKnownHostsFile=" + KNOWN, "-o", "StrictHostKeyChecking=yes",
       "-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/cluster-detail-%r@%h", "-o", "ControlPersist=120"]
usage, prev, looked = {}, {}, {"t": 0}


def read_usage(name, host):
    if host is None:
        out = run(["sh", "-c", READ], timeout=4)
    else:
        out = run(SSH + [host, READ], timeout=6)
    cpu, igpu = {}, []
    for ln in out.splitlines():
        p = ln.split()
        if p and p[0].startswith("cpu") and len(p) >= 9:
            cpu[p[0]] = [int(x) for x in p[1:9]]
        elif len(p) == 1 and p[0].isdigit():
            igpu.append(int(p[0]))
    if not cpu:
        usage.pop(name, None); return
    old = prev.get(name); prev[name] = cpu
    if not old:
        return
    def pct(k):
        a, b = old.get(k), cpu.get(k)
        if not a or not b: return 0
        tot = sum(b) - sum(a); idle = (b[3] + b[4]) - (a[3] + a[4])
        return round(100 * (tot - idle) / tot) if tot > 0 else 0
    threads = sorted((k for k in cpu if k != "cpu"), key=lambda k: int(k[3:]))
    usage[name] = {"all": pct("cpu"), "threads": [pct(k) for k in threads], "igpu": igpu, "t": time.time()}


def sampler():
    hosts = dict(USAGE_HOSTS, beelink=None)
    while True:
        if time.time() - looked["t"] < 90:
            ts = [threading.Thread(target=read_usage, args=(n, h), daemon=True) for n, h in hosts.items()]
            [t.start() for t in ts]; [t.join(8) for t in ts]
        else:
            prev.clear()
        time.sleep(3)


def run(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def af(cmd, attrs):
    out = []
    for line in run(cmd + ["-af:t"] + attrs).splitlines():
        p = line.split("\t")
        if len(p) == len(attrs):
            out.append({a: (None if v == "undefined" else v) for a, v in zip(attrs, p)})
    return out


def num(v, d=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def usual():
    if time.time() - hist["t"] < 600:
        return hist["usual"]
    d = defaultdict(list)
    for r in af(["condor_history", "-limit", "600"], ["TandemType", "JobStatus", "RemoteWallClockTime"]):
        w = num(r["RemoteWallClockTime"])
        if r["JobStatus"] == "4" and w and r["TandemType"] and r["TandemType"] != "run":
            d[r["TandemType"]].append(w)
    hist["usual"] = {t: {"median_s": statistics.median(v), "n": len(v)} for t, v in d.items() if len(v) >= 3}
    hist["t"] = time.time()
    return hist["usual"]


def gpus(host):
    out = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "UserKnownHostsFile=" + KNOWN, "-o", "StrictHostKeyChecking=yes", host, "nvidia-smi",
               "--query-gpu=uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
               "--format=csv,noheader,nounits"], timeout=8)
    res = []
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) == 7:
            res.append({"id": p[0][:12], "name": p[1].replace("NVIDIA GeForce ", ""), "use": num(p[2]),
                        "mem_used_mb": num(p[3]), "mem_total_mb": num(p[4]), "temp": num(p[5]), "watts": num(p[6])})
    return res


def build():
    now = time.time()
    slots = af(["condor_status"], ["Name", "TandemNode", "JobId", "AssignedGPUs", "GPUs_DeviceName", "Cpus", "LoadAvg",
                                   "TandemTempC", "TandemMemAvailMB", "DetectedMemory", "DetectedCpus", "TandemOtherCpu",
                                   "TandemOtherCpuName", "TandemCpuCap", "EnteredCurrentActivity", "Activity", "TandemScratchFreeGB", "TandemThreads",
                                   "TotalCondorLoadAvg", "LastHeardFrom", "CondorLoadAvg"])
    machines = {}
    for s in slots:
        n = s["TandemNode"] or s["Name"].split("@")[-1].split(".")[0]
        m = machines.setdefault(n, {"cpus": num(s["DetectedCpus"]), "load": num(s["LoadAvg"]), "temp": num(s["TandemTempC"]),
                                    "mem_total_mb": num(s["DetectedMemory"]), "mem_free_mb": num(s["TandemMemAvailMB"]),
                                    "owner_cpu": num(s["TandemOtherCpu"], 0), "owner_what": s["TandemOtherCpuName"] or "",
                                    "job_threads": num(s["TandemCpuCap"]), "threads": num(s["TandemThreads"]),
                                    "disk_free_gb": num(s["TandemScratchFreeGB"]), "slots": [], "gpus": [],
                                    "job_cpu": num(s["TotalCondorLoadAvg"], 0),     # cores Tandem jobs use now (HTCondor measures them)
                                    "other_cpu": num(s["TandemOtherCpu"], 0),       # cores everything else uses, last 60 s (Tandem sensor)
                                    "heard": num(s["LastHeardFrom"])})              # computers report every ~20 s
        m["slots"].append({"name": s["Name"].split("@")[0], "job": (s["JobId"] or "").split(".")[0] or None,
                           "gpu": (s["AssignedGPUs"] or "")[:12] or None,
                           "card": (s["GPUs_DeviceName"] or "").replace("NVIDIA GeForce ", "") or None,
                           "cpus": num(s["Cpus"]), "since": num(s["EnteredCurrentActivity"]),
                           "load": num(s["CondorLoadAvg"], 0)})              # cores this slot's job uses now
    for h in GPU_HOSTS:
        if h in machines:
            machines[h]["gpus"] = gpus(h)
    u = usual()
    jobs = {}
    for j in af(["condor_q"], ["ClusterId", "JobStatus", "JobPrio", "TandemType", "TandemOpts", "JobCurrentStartDate", "RemoteHost", "QDate", "RequestMemory", "NumJobStarts", "TandemClass", "TandemId"]):
        try:
            opts = json.loads(j["TandemOpts"] or "{}")
        except ValueError:
            opts = {}
        limit = num(opts.get("minutes"))
        running = j["JobStatus"] == "2"
        start = num(j["JobCurrentStartDate"]) if running else None
        ran = now - start if start else 0
        est = basis = None; pct = None
        pr = progress(j["TandemId"], ran) if (running and j["TandemId"]) else None
        if not (pr and pr[1] is not None) and running and j["TandemId"]:
            pr = from_command(j["TandemId"], opts.get("argv") or [], ran) or pr
        if pr and pr[1] is not None:
            pct, est, basis = pr[0], ran + pr[1], pr[2]
        elif j["TandemType"] == "run" and limit:
            est, basis = limit * 60 / 1.5, "time limit"
        elif j["TandemType"] in u:
            est, basis = u[j["TandemType"]]["median_s"], "usual for " + j["TandemType"]
        jobs[j["ClusterId"]] = {"running": running, "start": start, "ran_s": round(ran), "est_s": round(est) if est else None,
                                "left_s": round(max(0, est - ran)) if est else None, "limit_s": round(limit * 60) if limit else None,
                                "latest": round(start + limit * 60) if (start and limit) else None, "basis": basis,
                                "slot": (j["RemoteHost"] or "").split("@")[0] or None,
                                "node": (j["RemoteHost"] or "").split("@")[-1].split(".")[0] or None,
                                "gpu": bool(opts.get("gpu")), "mem_mb": num(j["RequestMemory"]), "vram_mb": num(opts.get("vram")),
                                "pct": round(pct, 3) if pct is not None else None, "queued": num(j["QDate"]), "starts": int(num(j["NumJobStarts"], 0)), "bulk": j["TandemClass"] == "bulk", "prio": int(num(j["JobPrio"], 0))}
    return {"t": now, "machines": machines, "jobs": jobs}


# ---- Claude tab (2026-12-12): Claude's tokens per chat this week vs. what the home computers did per job ----
# claude-<machine>.json files sit next to this script (claude_usage.py writes/pushes them). Prices = Anthropic's
# paid-API list prices per million tokens [in, out, cache read]; cache writes cost 1.25x (5 min) / 2x (1 hour) of
# input. The subscription doesn't charge per token: this is only "what it would cost on the API", a size measure.
PRICES = [("opus-5-5", 4, 20, .2), ("opus-5", 5, 25, .5), ("opus-4", 5, 25, .5), ("fable-5-2", 8, 40, .2),
          ("fable", 10, 50, 1), ("mythos", 10, 50, 1), ("sonnet-5-5", 2, 10, .1), ("sonnet", 2, 10, .2),
          ("haiku-5-5", .1, .5, .01), ("haiku", 1, 5, .1)]
KWH_CPU_H, KWH_CARD_H, USD_KWH = 0.012, 0.15, 0.14     # rough: one busy core ~12 W, one busy card ~150 W, St. Louis power
claude_cache = {"t": 0, "data": None}
HERE = os.path.dirname(os.path.abspath(__file__))
PIECE_RX = re.compile(r"[\s·:#(\[-]*(?:piece|part|item)?\s*\d+\s*(?:/|of)\s*\d+\s*[)\]]?\s*$", re.I)
COPY_RX = re.compile(r"\s*\(\d+\)\s*$")       # "Fit Listener auto-judge (1)"


def price(model):
    for k, i, o, r in PRICES:
        if k in model:
            return i, o, r
    return 4, 20, .2


def claude_tab():
    if time.time() - claude_cache["t"] < 300:
        return claude_cache["data"]
    now = time.time()
    files, limits = [], None
    for f in sorted(os.listdir(HERE)):
        if f.startswith("claude-") and f.endswith(".json"):
            try:
                d = json.load(open(os.path.join(HERE, f)))
            except (OSError, ValueError):
                continue
            files.append(d)
            l = d.get("limits")
            if l and (not limits or l.get("seen", 0) > limits.get("seen", 0)):
                limits = l
    week = (limits or {}).get("seven_day") or {}
    reset = num(week.get("resets_at"))
    start = reset - 7 * 86400 if reset and reset > now else now - 7 * 86400
    tot = defaultdict(float); models = defaultdict(float); chats = []
    for d in files:
        for c in d.get("chats", []):
            t = defaultdict(float); mus = defaultdict(float); last = 0
            for h, ms in c.get("hours", {}).items():
                if int(h) * 3600 + 3600 < start:
                    continue
                last = max(last, int(h) * 3600 + 1800)
                for m, v in ms.items():
                    i, o, r = price(m)
                    usd = (v[0] * i + v[1] * i * 1.25 + v[2] * i * 2 + v[3] * r + v[4] * o) / 1e6
                    for k, x in zip(("in", "write", "write", "read", "out", "requests"), v):
                        t[k] += x
                    t["usd"] += usd; mus[m] += usd
            if not t:
                continue
            main = max(mus, key=mus.get).replace("claude-", "")
            for k, x in t.items():
                tot[k] += x
            for m, x in mus.items():
                if x > 0.005:
                    models[m.replace("claude-", "")] += x
            chats.append({"subject": c.get("subject") or "?", "machine": d.get("machine"), "model": main, "last": last,
                          "tokens": round(t["in"] + t["write"] + t["read"] + t["out"]), "out": round(t["out"]),
                          "requests": int(t["requests"]), "usd": round(t["usd"], 2)})
    chats.sort(key=lambda c: -c["usd"])
    # the home computers: every Tandem job that finished since the week started
    jobs = {}
    for r in af(["condor_history", "-completedsince", str(int(start))],
                ["TandemName", "TandemType", "RemoteWallClockTime", "RemoteUserCpu", "RemoteSysCpu", "TandemWantsGPU",
                 "LastRemoteHost", "JobStatus", "TandemOrigin"]):
        name = COPY_RX.sub("", PIECE_RX.sub("", (r["TandemName"] or r["TandemType"] or "job").strip())) or "job"
        wall, cpu = num(r["RemoteWallClockTime"], 0), num(r["RemoteUserCpu"], 0) + num(r["RemoteSysCpu"], 0)
        node = (r["LastRemoteHost"] or "").split("@")[-1].split(".")[0]
        card = wall if r["TandemWantsGPU"] == "true" and node in GPU_HOSTS else 0     # built-in graphics: counted as CPU only
        j = jobs.setdefault(name, {"name": name, "runs": 0, "wall_h": 0, "cpu_h": 0, "card_h": 0, "machines": set(),
                                   "failed": 0, "by_claude": r["TandemOrigin"] == "claude"})
        j["runs"] += 1; j["wall_h"] += wall / 3600; j["cpu_h"] += cpu / 3600; j["card_h"] += card / 3600
        j["failed"] += r["JobStatus"] != "4"
        if r["LastRemoteHost"]:
            j["machines"].add(r["LastRemoteHost"].split("@")[-1].split(".")[0])
    local = []
    for j in jobs.values():
        kwh = j["cpu_h"] * KWH_CPU_H + j["card_h"] * KWH_CARD_H
        local.append(dict(j, machines=sorted(j["machines"]), kwh=round(kwh, 2), usd=round(kwh * USD_KWH, 2),
                          wall_h=round(j["wall_h"], 2), cpu_h=round(j["cpu_h"], 2), card_h=round(j["card_h"], 2)))
    local.sort(key=lambda j: -j["kwh"])
    lt = {k: round(sum(j[k] for j in local), 2) for k in ("wall_h", "cpu_h", "card_h", "kwh", "usd", "runs")}
    data = {"t": now, "start": start, "reset": reset, "limits": limits,
            "claude": {"total": {k: round(v, 2) for k, v in tot.items()}, "models": {k: round(v, 2) for k, v in models.items()},
                       "chats": chats[:40], "n_chats": len(chats), "machines": [d.get("machine") for d in files],
                       "fresh": {d.get("machine"): d.get("t") for d in files}},
            "local": {"total": lt, "jobs": local[:40], "n_jobs": len(local)},
            "rates": {"kwh_cpu_h": KWH_CPU_H, "kwh_card_h": KWH_CARD_H, "usd_kwh": USD_KWH}}
    claude_cache["data"], claude_cache["t"] = data, now
    return data



def claude_refresh():
    """Rebuild the Claude tab in the background (the box waits only 5 s for /detail), at most every 5 min."""
    if claude_cache.get("busy") or time.time() - claude_cache["t"] < 300:
        return
    claude_cache["busy"] = True
    def go():
        try:
            cache["claude"] = claude_tab()
        except Exception as e:
            cache["claude"] = {"error": str(e)[:200]}; claude_cache["t"] = time.time()
        finally:
            claude_cache["busy"] = False
    threading.Thread(target=go, daemon=True).start()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.split("?")[0] != "/detail":
            self.send_response(404); self.end_headers(); return
        with lock:
            if not cache["data"] or time.time() - cache["t"] > 8:
                cache["data"], cache["t"] = build(), time.time()
                claude_refresh()
            looked["t"] = time.time()
            body = json.dumps(dict(cache["data"], claude=cache.get("claude"), usage={k: v for k, v in usage.items() if time.time() - v["t"] < 30})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


if __name__ == "__main__":
    import sys
    if "--once" in sys.argv:
        print(json.dumps(build(), indent=1)); raise SystemExit
    if "--claude" in sys.argv:
        print(json.dumps(claude_tab(), indent=1, default=str)); raise SystemExit
    threading.Thread(target=sampler, daemon=True).start()
    servers = []
    for h in HOSTS:
        try:
            servers.append(ThreadingHTTPServer((h, PORT), H))
        except OSError as e:
            print("can't listen on", h, e, flush=True)
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()
