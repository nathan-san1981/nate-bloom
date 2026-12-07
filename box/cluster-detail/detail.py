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


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.split("?")[0] != "/detail":
            self.send_response(404); self.end_headers(); return
        with lock:
            if not cache["data"] or time.time() - cache["t"] > 8:
                cache["data"], cache["t"] = build(), time.time()
            looked["t"] = time.time()
            body = json.dumps(dict(cache["data"], usage={k: v for k, v in usage.items() if time.time() - v["t"] < 30})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


if __name__ == "__main__":
    import sys
    if "--once" in sys.argv:
        print(json.dumps(build(), indent=1)); raise SystemExit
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
