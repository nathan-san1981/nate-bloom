#!/usr/bin/env python3
"""cluster-detail: extra, look-only detail for the Nate Bloom Box's Cluster screen (2026-12-06).

GET /detail -> {"machines": {node: {...}}, "jobs": {id: {...}}, "t": now}
  machines: CPUs, load, memory, temperature, what the owner is using, each slot's job and card, and the gpubox
            cards' live use (nvidia-smi over ssh).
  jobs: started, ran, estimated time left: custom jobs ("run") from the time limit they were sent with (that limit
        is padded about 1.5x, so the guess is limit/1.5, and the limit is the latest it can run); other types from
        the median of the last finished jobs of that type (condor_history).
Reads HTCondor (condor_q / condor_status / condor_history) on request only, cached 8 s (history 10 min), so it
costs nothing while nobody is looking. Changes nothing. Listens on the Tailscale address + localhost, port 8742.
"""
import json, statistics, subprocess, threading, time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8742
HOSTS = ("127.0.0.1", "100.116.65.1")
GPU_HOSTS = ("gpubox",)
import os
KNOWN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "known_hosts")   # the gpubox's own host key, pinned (not added to ~/.ssh)
lock = threading.Lock()
cache = {"t": 0, "data": None}
hist = {"t": 0, "usual": {}}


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
                                   "TandemOtherCpuName", "TandemCpuCap", "EnteredCurrentActivity", "Activity", "TandemScratchFreeGB", "TandemThreads"])
    machines = {}
    for s in slots:
        n = s["TandemNode"] or s["Name"].split("@")[-1].split(".")[0]
        m = machines.setdefault(n, {"cpus": num(s["DetectedCpus"]), "load": num(s["LoadAvg"]), "temp": num(s["TandemTempC"]),
                                    "mem_total_mb": num(s["DetectedMemory"]), "mem_free_mb": num(s["TandemMemAvailMB"]),
                                    "owner_cpu": num(s["TandemOtherCpu"], 0), "owner_what": s["TandemOtherCpuName"] or "",
                                    "job_threads": num(s["TandemCpuCap"]), "threads": num(s["TandemThreads"]),
                                    "disk_free_gb": num(s["TandemScratchFreeGB"]), "slots": [], "gpus": []})
        m["slots"].append({"name": s["Name"].split("@")[0], "job": (s["JobId"] or "").split(".")[0] or None,
                           "gpu": (s["AssignedGPUs"] or "")[:12] or None,
                           "card": (s["GPUs_DeviceName"] or "").replace("NVIDIA GeForce ", "") or None,
                           "cpus": num(s["Cpus"]), "since": num(s["EnteredCurrentActivity"])})
    for h in GPU_HOSTS:
        if h in machines:
            machines[h]["gpus"] = gpus(h)
    u = usual()
    jobs = {}
    for j in af(["condor_q"], ["ClusterId", "JobStatus", "TandemType", "TandemOpts", "JobCurrentStartDate", "RemoteHost", "QDate", "RequestMemory", "NumJobStarts", "TandemClass"]):
        try:
            opts = json.loads(j["TandemOpts"] or "{}")
        except ValueError:
            opts = {}
        limit = num(opts.get("minutes"))
        running = j["JobStatus"] == "2"
        start = num(j["JobCurrentStartDate"]) if running else None
        ran = now - start if start else 0
        est = basis = None
        if j["TandemType"] == "run" and limit:
            est, basis = limit * 60 / 1.5, "time limit"
        elif j["TandemType"] in u:
            est, basis = u[j["TandemType"]]["median_s"], "usual for " + j["TandemType"]
        jobs[j["ClusterId"]] = {"running": running, "start": start, "ran_s": round(ran), "est_s": round(est) if est else None,
                                "left_s": round(max(0, est - ran)) if est else None, "limit_s": round(limit * 60) if limit else None,
                                "latest": round(start + limit * 60) if (start and limit) else None, "basis": basis,
                                "slot": (j["RemoteHost"] or "").split("@")[0] or None,
                                "node": (j["RemoteHost"] or "").split("@")[-1].split(".")[0] or None,
                                "gpu": bool(opts.get("gpu")), "mem_mb": num(j["RequestMemory"]), "vram_mb": num(opts.get("vram")),
                                "queued": num(j["QDate"]), "starts": int(num(j["NumJobStarts"], 0)), "bulk": j["TandemClass"] == "bulk"}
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
            body = json.dumps(cache["data"]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


if __name__ == "__main__":
    import sys
    if "--once" in sys.argv:
        print(json.dumps(build(), indent=1)); raise SystemExit
    servers = []
    for h in HOSTS:
        try:
            servers.append(ThreadingHTTPServer((h, PORT), H))
        except OSError as e:
            print("can't listen on", h, e, flush=True)
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()
