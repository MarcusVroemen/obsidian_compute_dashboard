#!/usr/bin/env python3
"""compute: one registry, one status file and one history for all GPU machines.

Registry: machines.json next to this file. Output: the data/ folder next to this file, and Compute.html.
Probes are read-only; this tool never starts jobs. Python 3.8+, standard library only.

  compute.py status [--json|--quiet] [--only ID]   probe all machines, write status and history
  compute.py show [--json]                         print the last status without probing
  compute.py pick --vram GB [--bf16] [--cached]    rank GPU options for a job
  compute.py usage [--days N]                      use per machine from the history
  compute.py add ID --kind ssh --host ALIAS ...     probe a new machine and add it to the registry
  compute.py check                                 validate the registry and reach every machine
  compute.py claim MACHINE --job NAME --hours H    reserve a free GPU before a job (not for SLURM: sbatch allocates)
  compute.py release CLAIM_ID | --job NAME         end a claim when the job stops
  compute.py claims                                list active claims
  compute.py brief                                 short summary of the status
  compute.py jobs [--days N]                       jobs per machine from the minute samples
  compute.py dashboard [--days N]                  write Compute.html next to this file
  compute.py install-sampler ID                    install the minute sampler on a machine (cron or Task Scheduler)
  compute.py queue add --machine M --job NAME --hours H [--cwd D] [--log F] [--progress RE] [--units N] -- CMD ...
  compute.py queue list | cancel ID | tick        jobs for the laptop GPU, started one at a time by the queue runner
  compute.py install-queue                        install the queue runner (Task Scheduler, every minute)
"""
import argparse, concurrent.futures as cf, datetime as dt, json, os, pathlib, re, shlex, subprocess, sys, time

HERE = pathlib.Path(__file__).resolve().parent
VAULT = next((p for p in (HERE, *HERE.parents) if (p / ".obsidian").is_dir()), HERE)   # the Obsidian vault that holds this folder
REG = HERE / "machines.json"
OUT = HERE / "data"
STATUS, SUMMARY, HIST = OUT / "status.json", OUT / "status.md", OUT / "history"
CLAIMS, CLAIMLOG, SAMPLES = OUT / "claims.json", OUT / "claims-log.jsonl", OUT / "samples"
DASH, DASH_TPL = HERE / "Compute.html", HERE / "dashboard.template.html"
HPC_DAYS = 60     # days of own SLURM jobs fetched from sacct
QUEUE, QLOGS = OUT / "queue.json", OUT / "queue-logs"
STORAGE, STORAGE_TTL_H, FORCE_STORAGE = OUT / "storage.json", 6, False
VPN_PREFETCH = None   # optional eduVPN check started at the beginning of status, so its 1 s overlaps the probes
JOB_GAP_MIN = 3   # a job seen again after a longer gap counts as a new run
STALE_MIN = 30
VRAM_MARGIN_GB = 1.0    # kept free on a GPU for the desktop and drivers
UNKNOWN_VRAM_GB = 1.5   # more VRAM than this in use without a claim or reservation: someone else uses the GPU
POLICIES = ("free", "shared", "permission", "never")
KINDS = ("local", "ssh", "slurm")
FREE_UNIFIED_MB = 30 * 1024     # a unified-memory machine counts as free with at least 30 GB available
BUSY_UTIL = 10                  # percent

# GPU spec table, read from "gpu_specs" in machines.json (vendor peak figures, for comparison only). Each entry has a
# "pattern" (regex on the lower-case GPU name without spaces and punctuation) and name, vram_gb, bw, fp32, tensor, bf16,
# rank. "rank" is a dense BF16 (or FP16) tensor TFLOPS figure used to order options. Unknown GPUs still work.
def _load_specs():
    try:
        items = json.loads(REG.read_text(encoding="utf-8")).get("gpu_specs", [])
    except (OSError, ValueError):
        items = []
    base = dict(vram_gb=0, bw="-", fp32=None, tensor="-", bf16=True, rank=0)
    return [(x["pattern"], {**base, **{k: v for k, v in x.items() if k != "pattern"}}) for x in items if x.get("pattern") and x.get("name")]


SPECS = _load_specs()


def spec(name):
    k = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    for pat, s in SPECS:
        if re.search(pat, k):
            return s
    return None


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def num(x):
    try:
        return float(str(x).strip())
    except ValueError:
        return None


def load_reg():
    return json.loads(REG.read_text(encoding="utf-8"))


def run(cmd, stdin=None, timeout=60):
    try:
        p = subprocess.run(cmd, input=stdin.encode() if stdin else None, capture_output=True, timeout=timeout,
                           creationflags=0x08000000 if sys.platform.startswith("win") else 0)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return 255, "", str(e)


def ssh(host, script, timeout=60):
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "bash -s"], script.replace("\r", ""), timeout)


# ---------- probes ----------

GPU_Q = "nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu --format=csv,noheader,nounits"
APP_Q = "nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory,process_name --format=csv,noheader,nounits"
LINUX_PROBE = f"""
echo "H|$(hostname)|$(nproc)|$(cut -d' ' -f1 /proc/loadavg)"
free -m | awk '/^Mem:/{{print "M|"$2"|"$7}}'
for i in 1 2 3; do {GPU_Q} | sed 's/^/G|/'; [ $i -lt 3 ] && sleep 1; done
{APP_Q} 2>/dev/null | while IFS=, read -r pid uuid mem name; do
  pid=$(echo $pid); u=$(ps -o user= -p "$pid" 2>/dev/null | tr -d ' ')
  echo "P|$pid|$(echo $uuid)|$(echo $mem)|$(basename "$(echo $name)")|$u"; done
command -v ollama >/dev/null 2>&1 && ollama ps 2>/dev/null | awk 'NR>1{{print "O|"$1}}'
true
"""


def windows_lines():
    """The same lines as LINUX_PROBE, from nvidia-smi on this Windows machine."""
    import ctypes, time
    out = []

    class MS(ctypes.Structure):
        _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong), ("tot", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                    ("a", ctypes.c_ulonglong), ("b", ctypes.c_ulonglong), ("c", ctypes.c_ulonglong), ("d", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong)]
    m = MS(); m.l = ctypes.sizeof(MS)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        out.append(f"M|{m.tot // 2**20}|{m.avail // 2**20}")
    out.append(f"H|{os.environ.get('COMPUTERNAME', 'local')}|{os.cpu_count()}|")
    for i in range(3):
        rc, o, _ = run(GPU_Q.split(), timeout=20)
        if rc != 0:
            return None
        out += ["G|" + l for l in o.splitlines() if l.strip()]
        if i < 2:
            time.sleep(1)
    rc, o, _ = run(APP_Q.split(), timeout=20)
    for l in o.splitlines():
        f = [x.strip() for x in l.split(",")]
        if len(f) >= 4:
            out.append(f"P|{f[0]}|{f[1]}|{f[2]}|{os.path.basename(f[3])}|me")
    return out


def parse_node_lines(lines, me):
    host, mem, gpus, procs, ollama = {}, {}, {}, [], []
    for l in lines:
        f = l.split("|")
        if f[0] == "H" and len(f) >= 3:
            host = {"name": f[1], "cpus": int(num(f[2]) or 0), "load": num(f[3]) if len(f) > 3 else None}
        elif f[0] == "M" and len(f) >= 3:
            mem = {"total_mb": int(num(f[1]) or 0), "avail_mb": int(num(f[2]) or 0)}
        elif f[0] == "G":
            g = [x.strip() for x in f[1].split(",")]
            if len(g) < 6:
                continue
            e = gpus.setdefault(g[1], {"index": int(num(g[0]) or 0), "uuid": g[1], "name": g[2], "mem_total_mb": num(g[3]),
                                       "mem_used_mb": num(g[4]), "utils": []})
            if num(g[5]) is not None:
                e["utils"].append(num(g[5]))
        elif f[0] == "P" and len(f) >= 6:
            u = f[5] or "?"
            procs.append({"pid": f[1], "uuid": f[2], "mem_mb": num(f[3]), "name": f[4], "user": "me" if u in me or u == "me" else u})
        elif f[0] == "O" and len(f) >= 2:
            ollama.append(f[1])
    out = []
    for g in sorted(gpus.values(), key=lambda x: x["index"]):
        s = spec(g["name"]) or {}
        unified = bool(s.get("unified")) or (g["mem_total_mb"] is None and mem)
        if unified and mem:
            g["mem_total_mb"], g["mem_used_mb"] = mem["total_mb"], mem["total_mb"] - mem["avail_mb"]
        util = round(sum(g["utils"]) / len(g["utils"]), 1) if g["utils"] else None
        users = {}
        for p in procs:
            if p["uuid"] == g["uuid"]:
                users[p["user"]] = users.get(p["user"], 0) + int(p["mem_mb"] or 0)
        idle = (util or 0) < BUSY_UTIL
        free = idle and (mem.get("avail_mb", 0) >= FREE_UNIFIED_MB if unified else (g["mem_used_mb"] or 0) < 0.1 * (g["mem_total_mb"] or 1))
        out.append({"index": g["index"], "name": g["name"], "spec": s.get("name"), "unified": bool(unified), "mem_total_mb": g["mem_total_mb"],
                    "mem_used_mb": g["mem_used_mb"], "util": util, "users": users, "mine": "me" in users, "free": bool(free)})
    return host, mem, out, procs, ollama


def probe_node(m, me):
    if m["kind"] == "local" and sys.platform.startswith("win"):
        lines, err = windows_lines(), "nvidia-smi failed"
    else:
        rc, o, e = run(["bash", "-s"], LINUX_PROBE) if m["kind"] == "local" else ssh(m["host"], LINUX_PROBE, 45)
        lines, err = (o.splitlines() if rc == 0 and o.strip() else None), (e.strip().splitlines() or ["no output"])[-1]
    if not lines:
        return {"reachable": False, "error": err}
    host, mem, gpus, procs, ollama = parse_node_lines(lines, me)
    r = {"reachable": True, "host": host, "host_mem": mem, "gpus": gpus,
         "procs": [{k: p[k] for k in ("user", "pid", "name", "mem_mb")} for p in procs]}
    if ollama:
        r["ollama"] = ollama
    types = {}
    for g in gpus:
        t = types.setdefault(g["name"], {"type": g["name"], "spec": g["spec"], "total": 0, "free": 0, "mine": 0})
        t["total"] += 1; t["free"] += g["free"]; t["mine"] += g["mine"]
    r["summary"] = list(types.values())
    return r


SLURM_PROBE = """
P="{parts}"
echo "ME|$USER"
sinfo -h -N -p "$P" -o "S|%N|%P"
NODES=$(sinfo -h -N -p "$P" -o %N | sort -u | paste -sd,)
scontrol -o show node "$NODES" | sed 's/^/N|/'
for p in ${{P//,/ }}; do echo "Q|$p|$(squeue -h -p $p -t PD | wc -l)"; done
squeue -h -t R -w "$NODES" -O "UserName:20,NodeList:24,tres-alloc:140,TimeUsed:16,TimeLeft:16,Partition:24,JobID:14" | awk '{{print "R|"$1"|"$2"|"$3"|"$4"|"$5"|"$6"|"$7}}'
for u in $(squeue -h -t R -o %u | sort -u); do echo "U|$u|$(getent passwd $u | cut -d: -f5 | cut -d, -f1)"; done
squeue -u $USER -h -o "J|%i|%j|%T|%M|%P|%R"
sacct -u $USER -S now-{days}days -X -n -P -o JobID,JobName,Start,End,Elapsed,AllocTRES,State,Partition,NodeList | sed 's/^/A|/'
"""


def hours(e):
    d = 0
    if "-" in e:
        a, e = e.split("-", 1); d = int(num(a) or 0)
    p = e.split(":")
    if len(p) == 2:
        p = ["0"] + p
    return d * 24 + int(num(p[0]) or 0) + (num(p[1]) or 0) / 60 + (num(p[2]) or 0) / 3600 if len(p) == 3 else 0.0


def gres_gpus(s):
    m = re.search(r"gres/gpu[^=,]*=(\d+)", s or "")
    return int(m.group(1)) if m else 0


def probe_slurm(m, me):
    parts = m["partitions"]
    rc, o, e = ssh(m["host"], SLURM_PROBE.format(parts=",".join(parts), days=HPC_DAYS), 90)
    if rc != 0 or not o.strip():
        return {"reachable": False, "error": (e.strip().splitlines() or ["no output"])[-1]}
    user, nodepart, nodes, pend, running, jobs, hist = "", {}, [], {}, [], [], []
    names = {}
    for l in o.splitlines():
        f = l.split("|")
        if f[0] == "U" and len(f) >= 3:
            if f[2].strip() and f[2].strip().lower() != "root":  # staff accounts have no real name in the passwd data
                names[f[1]] = f[2].strip()
        elif f[0] == "ME":
            user = f[1]
        elif f[0] == "S" and len(f) >= 3:
            p = f[2].rstrip("*")
            if f[1] not in nodepart or parts.index(p) < parts.index(nodepart[f[1]]):
                nodepart[f[1]] = p
        elif f[0] == "N":
            kv = dict(re.findall(r"(\w+)=(\S*)", f[1]))
            g = re.match(r"gpu:([^:(]+):(\d+)", kv.get("Gres", ""))
            if not g:
                continue
            total, used = int(g.group(2)), gres_gpus(kv.get("AllocTRES"))
            real, alloc = int(num(kv.get("RealMemory")) or 0), int(num(kv.get("AllocMem")) or 0)
            nodes.append({"node": kv["NodeName"], "gpu": g.group(1), "spec": (spec(g.group(1)) or {}).get("name"), "total": total, "used": used,
                          "free": max(total - used, 0) if not re.search(r"DOWN|DRAIN|FAIL|MAINT", kv.get("State", "")) else 0,
                          "mem_free_mb": real - alloc, "cpus_free": int(num(kv.get("CPUTot")) or 0) - int(num(kv.get("CPUAlloc")) or 0),
                          "state": kv.get("State", ""), "mine": 0})
        elif f[0] == "Q" and len(f) >= 3:
            pend[f[1]] = int(num(f[2]) or 0)
        elif f[0] == "R" and len(f) >= 8:
            running.append({"user": f[1], "mine": f[1] in me, "node": f[2], "gpus": gres_gpus(f[3]), "used": f[4], "left": f[5],
                            "partition": f[6], "id": f[7]})
        elif f[0] == "J" and len(f) >= 7:
            jobs.append({"id": f[1], "name": f[2], "state": f[3], "time": f[4], "partition": f[5], "reason": f[6]})
        elif f[0] == "A" and len(f) >= 10:
            h, g = hours(f[5]), gres_gpus(f[6])
            hist.append({"id": f[1], "name": f[2], "start": f[3].replace("T", " ")[:16], "end": f[4].replace("T", " ")[:16],
                         "hours": round(h, 2), "gpus": g, "gpuHours": round(g * h, 2), "state": f[7].split()[0], "partition": f[8], "nodes": f[9]})
    try:  # own mapping (id -> name) takes priority; edit data/slurm-users.json
        names.update(json.loads((OUT / "slurm-users.json").read_text(encoding="utf-8")))
    except Exception:
        pass
    for r in running:
        if names.get(r["user"]):
            r["name"] = names[r["user"]]
    for n in nodes:
        n["partition"] = nodepart.get(n["node"], "")
        n["mine"] = sum(r["gpus"] for r in running if r["mine"] and r["node"] == n["node"])
    types = {}
    for n in nodes:
        t = types.setdefault((n["gpu"], n["partition"]), {"type": n["gpu"], "spec": n["spec"], "partition": n["partition"], "total": 0, "free": 0,
                                                         "mine": 0, "pending": pend.get(n["partition"], 0), "mem_free_mb": 0})
        t["total"] += n["total"]; t["free"] += n["free"]; t["mine"] += n["mine"]
        if n["free"]:
            t["mem_free_mb"] = max(t["mem_free_mb"], n["mem_free_mb"])
    return {"reachable": True, "me": user, "nodes": nodes, "pending": pend, "running": running, "jobs": jobs, "history": hist,
            "gpuHours7": round(sum(x["gpuHours"] for x in hist if x["start"] >= (dt.datetime.now() - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M")), 1),
            "summary": list(types.values())}


def allowed(m):
    if m["use"] == "never":
        return False
    if m["use"] != "permission":
        return True
    f = VAULT / m.get("permission_file", "")
    return f.is_file() and re.search(r"(?m)^allowed:\s*true\s*$", f.read_text(encoding="utf-8")) is not None


# ---------- finding a machine whose address changed ----------
# A machine with "locate" writes "<time> <hostname> <ip>" to a file on another host every 5 minutes (announce-ip.sh,
# cron). When the machine does not answer, the address from that file replaces HostName in ~/.ssh/config.

SSH_CONFIG = pathlib.Path.home() / ".ssh" / "config"


def ssh_hostname(alias):
    """(line index, current HostName) of the Host block that names this alias."""
    lines = SSH_CONFIG.read_text(encoding="utf-8").splitlines()
    inblock = False
    for i, l in enumerate(lines):
        t = l.strip().split()
        if t and t[0].lower() == "host":
            inblock = alias in t[1:]
        elif inblock and t and t[0].lower() == "hostname":
            return i, t[1]
    return None, None


def locate(m, fix=True):
    loc = m.get("locate")
    if not loc:
        return None
    rc, o, e = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", loc["via"], f"cat {loc['file']}"], timeout=40)
    f = o.strip().split()
    if rc != 0 or len(f) < 4:
        return {"ok": False, "error": (e.strip().splitlines() or ["no heartbeat file"])[-1]}
    seen, ip = f"{f[0]} {f[1]}", f[3]
    age = int((dt.datetime.now() - dt.datetime.strptime(seen, "%Y-%m-%d %H:%M")).total_seconds() // 60)
    i, cur = ssh_hostname(m["host"])
    out = {"ok": True, "ip": ip, "heartbeat": seen, "age_min": age, "config_ip": cur, "changed": False}
    if fix and i is not None and cur != ip and age <= 30:
        lines = SSH_CONFIG.read_text(encoding="utf-8").splitlines()
        lines[i] = re.sub(r"(?i)(hostname\s+)\S+", lambda mm: mm.group(1) + ip, lines[i])
        (SSH_CONFIG.with_name("config.bak-compute")).write_text(SSH_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
        SSH_CONFIG.write_text("\n".join(lines) + "\n", encoding="utf-8")
        out["changed"] = True
        with open(OUT / "address-changes.log", "a", encoding="utf-8") as fh:
            fh.write(f"{now()} {m['id']}: {cur} -> {ip} (heartbeat {seen})\n")
    return out


def probe(m, me):
    try:
        r = probe_slurm(m, me) if m["kind"] == "slurm" else probe_node(m, me)
    except Exception as e:  # one broken machine must not stop the others
        r = {"reachable": False, "error": f"{type(e).__name__}: {e}"}
    if not r.get("reachable") and m.get("locate"):
        loc = locate(m)
        if loc and loc.get("changed"):  # the address moved: try again at the new one
            r = probe_slurm(m, me) if m["kind"] == "slurm" else probe_node(m, me)
        if loc:
            r["locate"] = loc
            if not r.get("reachable") and loc.get("ok"):
                r["error"] = (r.get("error") or "") + (f" (heartbeat {loc['heartbeat']}, {loc['age_min']} min old: the machine is up at {loc['ip']}, "
                              "so the network path fails)" if loc["age_min"] <= 15 else f" (last heartbeat {loc['heartbeat']}: the machine itself may be down)")
    base = {k: m.get(k) for k in ("id", "label", "kind", "host", "use", "owner", "rules")}
    return {**base, "allowed": allowed(m), "checked": now(), **r}


# ---------- eduVPN (laptop) ----------
# Optional: a machine with "needs_vpn" is reached through eduVPN. Some institutions end a session after a fixed time and
# the user must log in again. This reads the expiry from the client's state file (no tokens). Windows only.

def vpn_status():
    import glob
    f = sorted(glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "eduVPN", "*", "state.json")))
    if not f:
        return None
    try:
        v2 = json.loads(pathlib.Path(f[-1]).read_text(encoding="utf-8"))["v2"]
        sid = v2.get("last_chosen_id", "")
        srv = next((x for k, x in v2.get("server_list", {}).items() if k == sid), None) or next(iter(v2.get("server_list", {}).values()), {})
        host = re.sub(r"^\d+,https?://|/.*$", "", sid)
        exp = srv.get("expire_time")
        exp_local = dt.datetime.fromisoformat(exp.replace("Z", "+00:00")).astimezone().replace(tzinfo=None) if exp else None
    except (ValueError, KeyError, OSError):
        return None
    rc, o, _ = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    f"(Get-NetAdapter -Name '{host}' -ErrorAction SilentlyContinue).Status"], timeout=20)
    up = o.strip() == "Up"
    left = int((exp_local - dt.datetime.now()).total_seconds() // 60) if exp_local else None
    return {"server": host, "connected": up and (left is None or left > 0),
            "expires": exp_local.strftime("%Y-%m-%d %H:%M") if exp_local else None, "minutes_left": left}


def vpn_text(v):
    if not v:
        return ""
    if v["connected"]:
        return f"eduVPN connected until {v['expires'][11:]}" + (f" ({v['minutes_left'] // 60} h {v['minutes_left'] % 60} min left)" if v["minutes_left"] is not None else "")
    return f"eduVPN down (session ended {v['expires'] or '?'}); renew it in the eduVPN app. Machines behind it may be fine"


# ---------- Claude plan usage (optional, off by default) ----------
# Shows how much of the 5-hour and weekly limit of a Claude subscription (Pro, Max, Team) is used. It needs the login
# that Claude Code keeps in ~/.claude/.credentials.json and Anthropic's usage endpoint, which Anthropic does not
# document, so it can change; then the section shows "usage unavailable". API-key logins have no such limits.
# Rules for the token: it is read per request into a local variable, never stored, logged or written to a file;
# it goes only to api.anthropic.com over HTTPS without redirects; errors give a short text only; the tool never
# refreshes it (a refresh could replace the login that Claude Code uses; open Claude Code to renew it).
# Registry (top level, all optional):
#   "claude_usage": {"enabled": true, "credentials": "~/.claude/.credentials.json", "ttl_min": 5,
#                    "windows": [{"key": "five_hour", "label": "5-hour"}, {"key": "seven_day", "label": "Weekly"}]}
# "windows" may be "auto": every block in the reply that has a "utilization" value. The expanded view also shows the
# separate per-model limits (Opus, Sonnet) when the plan has them, and the weekly share per product (Claude Code, chats).
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_WINDOWS = [{"key": "five_hour", "label": "5-hour"}, {"key": "seven_day", "label": "Weekly"}]


def _claude_creds_path(cfg):
    if cfg.get("credentials"):
        return pathlib.Path(os.path.expanduser(cfg["credentials"]))
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (pathlib.Path(base) if base else pathlib.Path.home() / ".claude") / ".credentials.json"


def _claude_fetch(cfg):
    """Returns (windows, error). The token never leaves this function."""
    import urllib.request, urllib.error
    try:
        raw = json.loads(_claude_creds_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "no Claude login found (needs a subscription login of Claude Code; see README)"
    oauth = raw.get("claudeAiOauth", raw) if isinstance(raw, dict) else {}
    token, exp = oauth.get("accessToken"), oauth.get("expiresAt")
    if not token:
        return None, "no Claude login found"
    if isinstance(exp, (int, float)) and exp < time.time() * 1000:
        return None, "login expired: open Claude Code once to renew it"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    req = urllib.request.Request(CLAUDE_USAGE_URL, headers={"Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20",
                                                              "Accept": "application/json", "User-Agent": "compute-dashboard"})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=8) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        return None, f"usage unavailable (HTTP {e.code})"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"usage unavailable ({type(e).__name__})"
    finally:
        token = None
    if not isinstance(body, dict):
        return None, "usage unavailable (unknown format)"

    def block(key, label):
        b = body.get(key)
        if not isinstance(b, dict) or not isinstance(b.get("utilization"), (int, float)):
            return None
        return {"key": key, "label": label, "pct": round(float(b["utilization"]), 1), "resets": _local_minute(b.get("resets_at"))}

    spec = cfg.get("windows", CLAUDE_WINDOWS)
    if spec == "auto":
        spec = [{"key": k, "label": k.replace("_", " ")} for k in body]
    wins = [x for x in (block(w["key"], w.get("label", w["key"])) for w in spec) if x]
    # Separate limits per model (some plans have them): seven_day_opus, seven_day_sonnet. Null when the plan has none.
    models = [x for x in (block(k, k.rsplit("_", 1)[-1].title()) for k in body if re.fullmatch(r"seven_day_(opus|sonnet|haiku)", k)) if x]
    # Share of the weekly use per product (Claude Code, Chats, Cowork, other). Not per model: the endpoint gives no model counts.
    rows = (body.get("seven_day_breakdown") or {}).get("rows") if isinstance(body.get("seven_day_breakdown"), dict) else None
    split = [{"name": str(r.get("display_name") or r.get("key"))[:40], "share": r.get("percent"), "of_limit": r.get("percent_of_limit")}
             for r in rows or [] if isinstance(r, dict) and isinstance(r.get("percent"), (int, float))]
    if not wins:
        return None, "usage unavailable (unknown format)"
    return {"windows": wins, "models": models, "split": split}, ""


def _local_minute(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().replace(tzinfo=None).strftime("%Y-%m-%d %H:%M")
    except (ValueError, AttributeError):
        return None


def claude_usage(reg, force=False):
    cfg = reg.get("claude_usage")
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None
    prev = None
    try:
        prev = json.loads(STATUS.read_text(encoding="utf-8")).get("claude")
    except (OSError, ValueError):
        pass
    if prev and prev.get("ok") and not force:
        try:
            if (dt.datetime.now() - dt.datetime.strptime(prev["checked"], "%Y-%m-%d %H:%M")).total_seconds() < cfg.get("ttl_min", 5) * 60:
                return prev
        except (KeyError, ValueError):
            pass
    data, err = _claude_fetch(cfg)
    if data:
        return {"ok": True, "checked": now(), **data}
    keep = {k: (prev or {}).get(k, []) for k in ("windows", "models", "split")}
    return {"ok": False, "checked": now(), "error": err, **keep, "last_ok": (prev or {}).get("checked") if (prev or {}).get("ok") else (prev or {}).get("last_ok")}


def claude_text(c):
    if not c:
        return ""
    ws = "; ".join(f"{w['label']} {w['pct']:g}%" + (f" (resets {w['resets']})" if w.get("resets") else "") for w in c.get("windows", []))
    return ws if c.get("ok") else f"Claude usage: {c.get('error', 'unavailable')}" + (f"; last known: {ws}" if ws else "")


# ---------- LLM services (optional) ----------
# Shows an LLM endpoint with an OpenAI-compatible API (a hosted gateway, vLLM, Ollama, LiteLLM): whether it answers
# and which models it lists. Registry (top level), a list of entries:
#   "llm_services": [{"id": "gw", "label": "LLM gateway", "via": "gpu-server", "env_file": "~/.env",
#                     "url_var": "LLM_BASE_URL", "key_var": "LLM_API_KEY", "ttl_min": 10,
#                     "commands": [], "model": null, "headers": {}}]
# "via" is an ssh alias: the probe runs on that machine, reads the key there and only the reply comes back (the key never
# reaches this computer). Without "via" the probe runs here; the key then comes from env_file or from the environment
# variable named by key_var. "commands" are optional chat messages whose reply is shown (the tables in it become tables
# in the dashboard); use them only for a gateway that answers such commands itself, since any other endpoint treats them
# as a normal prompt and uses tokens. "headers" are extra request headers for /models. The endpoint must be your own.
LLM_PROBE = r'''
import os, json, urllib.request
cfg = json.loads(__CFG__)
env = dict(os.environ)
try:
    for l in open(os.path.expanduser(cfg["env_file"])):
        if "=" in l and not l.lstrip().startswith("#"):
            k, v = l.strip().split("=", 1); env[k] = v.strip().strip("'\"")
except (OSError, KeyError, TypeError):
    pass
out = {}
try:
    base, key = env[cfg["url_var"]].rstrip("/"), env.get(cfg["key_var"], "")
    if not base.endswith("/v1"): base += "/v1"
    def req(path, body=None, hdr=None):
        h = {"Content-Type": "application/json", **(hdr or {})}
        if key: h["Authorization"] = "Bearer " + key
        r = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None, headers=h)
        return json.load(urllib.request.urlopen(r, timeout=40))
    ids = [x["id"] for x in req("/models", hdr=cfg.get("headers"))["data"]]
    out["ids"] = ids
    out["replies"] = {}
    for c in cfg.get("commands") or []:
        m = cfg.get("model") or ids[0]
        out["replies"][c] = req("/chat/completions", {"model": m, "messages": [{"role": "user", "content": c}]})["choices"][0]["message"]["content"][:20000]
except KeyError as e:
    out = {"error": "setting not found: " + str(e)[:40]}
except Exception as e:
    out = {"error": type(e).__name__ + (" HTTP " + str(e.code) if hasattr(e, "code") else "")}
print("LLM|" + json.dumps(out))
'''


def _md_tables(text):
    """Markdown tables as [(heading, [row dict])]."""
    out, head, hdr, rows = [], "", None, []
    def close():
        nonlocal hdr, rows
        if hdr and rows:
            out.append((head, rows))
        hdr, rows = None, []
    for l in text.splitlines():
        if l.startswith("|"):
            cells = [c.strip().strip("`") for c in l.strip().strip("|").split("|")]
            if hdr is None:
                hdr = cells
            elif not all(re.fullmatch(r":?-+:?", c) for c in cells):
                rows.append(dict(zip(hdr, cells)))
        else:
            close()
            m = re.match(r"#+\s*`?([^`]+)`?\s*$", l)
            if m:
                head = m.group(1).strip()
    close()
    return out


def probe_llm_services(reg, force=False):
    try:
        old = {s["id"]: s for s in json.loads(STATUS.read_text(encoding="utf-8")).get("llm_services", [])}
    except (OSError, ValueError, KeyError):
        old = {}
    res = []
    for sv in reg.get("llm_services") or []:
        prev = old.get(sv["id"])
        if prev and not prev.get("error") and not force:
            try:
                if (dt.datetime.now() - dt.datetime.strptime(prev["checked"], "%Y-%m-%d %H:%M")).total_seconds() < sv.get("ttl_min", 10) * 60:
                    res.append(prev); continue
            except ValueError:
                pass
        cfg = {"env_file": sv.get("env_file", ""), "url_var": sv.get("url_var", "LLM_BASE_URL"), "key_var": sv.get("key_var", "LLM_API_KEY"),
               "headers": sv.get("headers") or {}, "commands": sv.get("commands") or [], "model": sv.get("model")}
        script = LLM_PROBE.replace("__CFG__", repr(json.dumps(cfg)))
        rc, o, e = ssh(sv["via"], "python3 - <<'PY_EOF'" + script + "PY_EOF\n", 90) if sv.get("via") else run([sys.executable, "-"], script, 90)
        line = next((l for l in o.splitlines() if l.startswith("LLM|")), None)
        try:
            raw = json.loads(line[4:]) if line else {"error": "no answer (is the host reachable?)"}
        except ValueError:
            raw = {"error": "unreadable reply"}
        base = {"id": sv["id"], "label": sv.get("label", sv["id"]), "checked": now()}
        if raw.get("error"):
            res.append({**{k: v for k, v in (prev or {}).items() if k != "error"}, **base, "error": raw["error"], "stale": bool(prev)})
        else:
            res.append({**base, "models": raw.get("ids", []),
                        "replies": [{"command": c, "tables": [{"heading": h, "rows": r} for h, r in _md_tables(t)], "text": t if not _md_tables(t) else ""}
                                    for c, t in (raw.get("replies") or {}).items()]})
    return res


def llm_services_md(st):
    L = []
    for s in st.get("llm_services") or []:
        L += ["", f"## {s['label']}", ""]
        if s.get("error"):
            L.append(f"Not reachable: {s['error']}")
            continue
        L.append(f"{len(s['models'])} models: {', '.join(s['models'][:12])}{' ...' if len(s['models']) > 12 else ''}")
        for rp in s["replies"]:
            for tb in rp["tables"]:
                cols = list(tb["rows"][0])
                L += ["", f"**{tb['heading'] or rp['command']}**", "", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
                L += ["| " + " | ".join(str(r.get(c, "")) for c in cols) + " |" for r in tb["rows"]]
            if rp["text"]:
                L += ["", rp["text"]]
    return "\n".join(L) + "\n" if L else ""


# ---------- history and usage ----------

def history_line(r):
    h = {"t": r["checked"], "id": r["id"], "ok": r["reachable"]}
    if not r["reachable"]:
        return h
    if r["kind"] == "slurm":
        users = {}
        for x in r["running"]:
            users[x["user"]] = users.get(x["user"], 0) + x["gpus"]
        h.update(free={s["type"]: s["free"] for s in r["summary"]}, total={s["type"]: s["total"] for s in r["summary"]},
                 mine=sum(s["mine"] for s in r["summary"]), pending=sum(r["pending"].values()), users=users)
    else:
        users = {}
        for g in r["gpus"]:
            for u in g["users"]:
                users[u] = users.get(u, 0) + 1
        h.update(util=[g["util"] for g in r["gpus"]], mem=[g["mem_used_mb"] for g in r["gpus"]], users=users,
                 mine=sum(g["mine"] for g in r["gpus"]), avail_mb=r["host_mem"].get("avail_mb"))
    return h


def read_history(days):
    cut = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    recs = []
    for f in sorted(HIST.glob("*.jsonl")):
        if f.stem < cut[:7]:
            continue
        for l in f.read_text(encoding="utf-8").splitlines():
            try:
                x = json.loads(l)
            except ValueError:
                continue
            if x["t"] >= cut:
                recs.append(x)
    return recs


def usage(days):
    """Per machine: samples, reachable share, busy share, mean util and estimated hours (gaps capped at 15 min)."""
    out = {}
    by = {}
    for x in read_history(days):
        by.setdefault(x["id"], []).append(x)
    for mid, rs in by.items():
        rs.sort(key=lambda x: x["t"])
        ok = [x for x in rs if x["ok"]]
        u = {"samples": len(rs), "reachable_pct": round(100 * len(ok) / len(rs)), "first": rs[0]["t"], "last": rs[-1]["t"]}
        gap = lambda i: min(15.0, (dt.datetime.strptime(rs[i + 1]["t"], "%Y-%m-%d %H:%M") - dt.datetime.strptime(rs[i]["t"], "%Y-%m-%d %H:%M")).total_seconds() / 60) if i + 1 < len(rs) else 10.0
        mins = {"busy": 0.0, "mine": 0.0, "covered": 0.0}
        users = {}
        utils = []
        for i, x in enumerate(rs):
            if not x["ok"]:
                continue
            g = gap(i); mins["covered"] += g
            if "util" in x:
                us = [v for v in x["util"] if v is not None]
                if us:
                    utils.append(sum(us) / len(us))
                    if max(us) >= BUSY_UTIL:
                        mins["busy"] += g
            if x.get("mine"):
                mins["mine"] += g * x["mine"]
            for k, v in (x.get("users") or {}).items():
                users[k] = users.get(k, 0) + g * v
        u["covered_h"] = round(mins["covered"] / 60, 1)
        if utils:
            u["mean_util"] = round(sum(utils) / len(utils), 1)
            u["busy_pct"] = round(100 * mins["busy"] / mins["covered"]) if mins["covered"] else 0
        u["my_gpu_h"] = round(mins["mine"] / 60, 1)
        u["users_gpu_h"] = {k: round(v / 60, 1) for k, v in sorted(users.items(), key=lambda kv: -kv[1])}
        out[mid] = u
    return out


# ---------- output ----------

def gb(mb):
    return "-" if mb is None else f"{mb / 1024:.0f} GB"


def summary_md(st):
    L = ["---", f"updated: {st['updated']}", "---", "# Compute status", "",
         f"Updated {st['updated']} by `compute.py status`. If this is more than 30 minutes old, run the tool for a fresh view. "
         "Registry and setup: README.md of the compute-dashboard plugin.", "",
         "| Machine | Policy | GPU type | Free / total | Mine | Memory | Notes |", "|---|---|---|---|---|---|---|"]
    for r in st["machines"]:
        pol = r["use"] + ("" if r["allowed"] else " (not allowed now)")
        if not r["reachable"]:
            L.append(f"| {r['label']} | {pol} | - | unreachable | - | - | last seen {r.get('last_seen') or 'never'}; {r.get('error', '')[:80]} |")
            continue
        for s in r["summary"]:
            if r["kind"] == "slurm":
                mem, note = f"{gb(s['mem_free_mb'])} host free", f"{s['partition']}, {s['pending']} waiting"
            else:
                g = next(g for g in r["gpus"] if g["name"] == s["type"])
                mem = f"{gb(g['mem_used_mb'])} of {gb(g['mem_total_mb'])}" + (" unified" if g["unified"] else "")
                note = f"util {g['util']}%" + (f"; Ollama: {', '.join(r['ollama'])}" if r.get("ollama") else "")
            L.append(f"| {r['label']} | {pol} | {s['spec'] or s['type']} | {s['free']} / {s['total']} | {s['mine']} | {mem} | {note} |")
    need = [r["label"] for r in st["machines"] if r.get("vpn")]
    if st.get("vpn") and need:
        L += ["", f"Network: {vpn_text(st['vpn'])}. Needed from the laptop for: {', '.join(need)}. Machines that are not behind it do not need it."]
    if st.get("claude"):
        L += ["", "## Claude plan usage", "", claude_text(st["claude"]) + f" (checked {st['claude']['checked']})"]
    L += ["", "## Rules per machine", ""]
    L += [f"- **{r['label']}** ({r['use']}): {r.get('rules') or '-'}" for r in st["machines"]]
    cs = active_claims()
    L += ["", "## Active GPU claims", ""] + ([f"- {c['machine']} GPU {c['gpu']} ({c['gpu_name']}): '{c['job']}' by {c['by']}, {c['start']} to {c['until']} (id {c['id']})" for c in cs] or ["None."])
    jobs = [(r["label"], j) for r in st["machines"] if r.get("jobs") for j in r["jobs"]]
    if jobs:
        L += ["", "## My queued and running jobs", ""] + [f"- {m}: {j['id']} {j['name']} {j['state']} {j['time']} ({j['partition']}, {j['reason']})" for m, j in jobs]
    L += ["", "## GPU specs (vendor peak)", "", "| GPU | VRAM | Bandwidth | FP32 TFLOPS | Tensor | BF16 |", "|---|---|---|---|---|---|"]
    L += [f"| {s['name']} | {s['vram_gb']} GB | {s['bw']} | {s['fp32'] or '-'} | {s['tensor']} | {'yes' if s['bf16'] else 'no'} |" for _, s in SPECS]
    return "\n".join(L) + "\n"


# ---------- storage (rough, cached) ----------
# Disk use per machine and destination (registry field "storage": [{label, path, du}]). du absent: filesystem
# figures only; 0: also the size of the path; 1: also its subfolders. Refreshed at most every STORAGE_TTL_H hours
# (status --storage forces it), because du on large trees is slow.

def _dir_size(path, limit_s=60):
    end, tot, stack = time.time() + limit_s, 0, [path]
    while stack and time.time() < end:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            tot += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return tot


def storage_local(items):
    import shutil
    out = []
    for it in items:
        try:
            u = shutil.disk_usage(it["path"])
        except OSError:
            continue
        e = {"label": it["label"], "path": it["path"], "total": u.total, "used": u.used, "avail": u.free}
        if it.get("du") is not None:
            e["own"] = _dir_size(it["path"])
        out.append(e)
    return out


def storage_remote(host, items):
    parts = []
    for i, it in enumerate(items):
        q = '"' + it["path"].replace("~", "$HOME", 1) + '"'
        parts.append(f'echo "@@{i}"; df -Pk {q} 2>/dev/null | tail -1')
        if it.get("du") is not None:
            depth = 1 if it["du"] else 0
            parts.append(f'echo "@@du{i}"; timeout 150 nice -n 19 du -k --max-depth={depth} {q} 2>/dev/null')
    rc, o, e = ssh(host, "\n".join(parts), 400)
    res, cur = {}, None
    for l in o.splitlines():
        if l.startswith("@@"):
            cur = l[2:]; res[cur] = []
        elif cur is not None:
            res[cur].append(l)
    out = []
    for i, it in enumerate(items):
        d = (res.get(str(i)) or [""])[0].split()
        if len(d) < 6:
            continue
        e = {"label": it["label"], "path": it["path"], "total": int(d[1]) * 1024, "used": int(d[2]) * 1024, "avail": int(d[3]) * 1024}
        du = []
        for l in res.get(f"du{i}", []):
            f = l.split(None, 1)
            if len(f) == 2 and f[0].isdigit():
                du.append((int(f[0]) * 1024, f[1].strip()))
        if du:
            e["own"] = du[-1][0]
            sub = sorted(((n.rstrip("/").split("/")[-1], b) for b, n in du[:-1]), key=lambda x: -x[1])[:8]
            if sub:
                e["parts"] = sub
        out.append(e)
    return out


def add_storage(reg, results):
    try:
        cache = json.loads(STORAGE.read_text(encoding="utf-8")) if STORAGE.is_file() else {}
    except ValueError:
        cache = {}
    stale = []
    for m in reg["machines"]:
        r = next((x for x in results if x["id"] == m["id"]), None)
        c = cache.get(m["id"])
        if not m.get("storage") or not r or not r.get("reachable"):
            continue
        if FORCE_STORAGE or not c or (dt.datetime.now() - dt.datetime.strptime(c["t"], "%Y-%m-%d %H:%M")).total_seconds() > STORAGE_TTL_H * 3600:
            stale.append(m)

    def work(m):
        try:
            return m["id"], (storage_local(m["storage"]) if m["kind"] == "local" else storage_remote(m["host"], m["storage"]))
        except Exception:
            return m["id"], None
    if stale:
        with cf.ThreadPoolExecutor(len(stale)) as ex:
            for mid, items in ex.map(work, stale):
                if items:
                    cache[mid] = {"t": now(), "items": items}
        STORAGE.write_text(json.dumps(cache, indent=1, ensure_ascii=False), encoding="utf-8")
    for r in results:
        if cache.get(r["id"]):
            r["storage"] = cache[r["id"]]


def write_status(results, fresh=None):
    old = {}
    if STATUS.is_file():
        try:
            old = {m["id"]: m for m in json.loads(STATUS.read_text(encoding="utf-8"))["machines"]}
        except (ValueError, KeyError):
            pass
    for r in results:
        r["last_seen"] = r["checked"] if r["reachable"] else old.get(r["id"], {}).get("last_seen")
    st = {"updated": now(), "machines": results}
    reg = load_reg()
    vpn = (VPN_PREFETCH.result() if VPN_PREFETCH else vpn_status()) if sys.platform.startswith("win") else None
    if vpn:
        st["vpn"] = vpn
        need = {m["id"] for m in reg["machines"] if m.get("needs_vpn")}
        for r in results:
            if r["id"] in need and (vpn["connected"] or not r.get("reachable")):  # on the campus network a down VPN is irrelevant
                r["vpn"] = vpn_text(vpn)
    try:
        cl = claude_usage(reg, FORCE_STORAGE)
    except Exception as e:  # a usage problem must never break the status; the message holds no token
        cl = {"ok": False, "checked": now(), "error": f"usage unavailable ({type(e).__name__})", "windows": []}
    if cl:
        st["claude"] = cl
    try:
        ls = probe_llm_services(reg, FORCE_STORAGE)
    except Exception as e:  # an endpoint problem must never break the status
        print(f"llm services failed: {type(e).__name__}", file=sys.stderr)
        ls = []
    if ls:
        st["llm_services"] = ls
    OUT.mkdir(parents=True, exist_ok=True); HIST.mkdir(exist_ok=True)
    add_storage(reg, results)
    with open(HIST / f"{dt.date.today():%Y-%m}.jsonl", "a", encoding="utf-8") as f:
        for r in results:
            if fresh is None or r["id"] in fresh:
                f.write(json.dumps(history_line(r), ensure_ascii=False) + "\n")
    use = usage(1)
    for r in results:
        r["usage24"] = use.get(r["id"])
    STATUS.write_text(json.dumps(st, indent=1, ensure_ascii=False), encoding="utf-8")
    md = summary_md(st) + llm_services_md(st)
    SUMMARY.write_text(md, encoding="utf-8")
    try:
        write_dashboard(st)
    except Exception as e:  # the dashboard must never break the status
        print(f"dashboard failed: {type(e).__name__}: {e}", file=sys.stderr)
    return st, md


def mirror(reg, st, md):
    for m in reg["machines"]:
        r = next((x for x in st["machines"] if x["id"] == m["id"]), None)
        if m.get("mirror") and r and r["reachable"] and m["kind"] != "local":
            d = m.get("mirror_dir", "~/compute")
            ssh(m["host"], f"mkdir -p {d} && cat > {d}/status.json <<'EOF_JSON'\n{json.dumps(st, ensure_ascii=False)}\nEOF_JSON\n"
                           f"cat > {d}/status.md <<'EOF_MD'\n{md}EOF_MD\n", 30)


def probe_all(reg, only=None):
    ms = [m for m in reg["machines"] if not only or m["id"] in only]
    with cf.ThreadPoolExecutor(len(ms) or 1) as ex:
        return list(ex.map(lambda m: probe(m, reg.get("me", [])), ms))


# ---------- claims ----------
# A claim reserves one GPU of a local or ssh machine for one job, so two agents never share a GPU.
# SLURM machines need no claim: the scheduler allocates. Claims expire at "until"; a claim with a pid on
# this laptop also ends when that process ends.

def _lock(name=".claims.lock"):
    import time
    lk = OUT / name
    OUT.mkdir(parents=True, exist_ok=True)
    for _ in range(50):
        try:
            return os.open(lk, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lk.stat().st_mtime > 60:
                    lk.unlink()
            except OSError:
                pass
            time.sleep(0.2)
    raise SystemExit("The claims file is locked by another process.")


def _unlock(fd, name=".claims.lock"):
    os.close(fd)
    try:
        (OUT / name).unlink()
    except OSError:
        pass


def pid_alive(pid):
    if not pid:
        return True
    if sys.platform.startswith("win"):
        rc, o, _ = run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], timeout=15)
        return str(pid) in o
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def active_claims():
    if not CLAIMS.is_file():
        return []
    try:
        cs = json.loads(CLAIMS.read_text(encoding="utf-8"))
    except ValueError:
        return []
    t = now()
    return [c for c in cs if c["until"] > t and (c.get("pid_host") != "local" or pid_alive(c.get("pid")))]


def log_claim(event, c):
    with open(CLAIMLOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": now(), "event": event, **c}, ensure_ascii=False) + "\n")


def save_claims(cs):
    tmp = CLAIMS.with_suffix(".tmp")
    tmp.write_text(json.dumps(cs, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CLAIMS)


def claim(reg, mid, job, hrs, gpu=None, pid=None, by=None, log=None, progress=None, units=None, vram=None):
    m = next((x for x in reg["machines"] if x["id"] == mid), None)
    if not m:
        return 1, f"No machine '{mid}' in the registry."
    if m["kind"] == "slurm":
        return 1, f"{m['label']} is a SLURM cluster: submit with sbatch; the scheduler allocates GPUs."
    if not allowed(m):
        return 1, f"{m['label']} has policy '{m['use']}' and is not allowed now" + (f" (see {m['permission_file']})." if m.get("permission_file") else ".")
    r = probe(m, reg.get("me", []))
    if not r["reachable"]:
        return 1, f"{m['label']} is not reachable: {r.get('error')}"
    res = reservations(m)
    fd = _lock()
    try:
        cs = active_claims()
        cands = [g for g in r["gpus"] if gpu is None or g["index"] == gpu]
        if not cands:
            return 1, f"{m['label']} has no GPU {gpu}."
        why = []
        for g in cands:
            i = g["index"]
            held = [c for c in cs if c["machine"] == mid and c["gpu"] == i]
            rs = [x for x in res if x["gpu"] == i]
            whole = next((c for c in held if not c.get("vram_gb")), None)
            if whole:
                why.append(f"GPU {i} claimed whole by {whole['by']} for '{whole['job']}' until {whole['until']}"); continue
            committed = sum(c["vram_gb"] for c in held) + sum(x["vram_gb"] for x in rs)
            used = (g["mem_used_mb"] or 0) / 1024
            if g["unified"]:  # GB10: GPU memory is host memory; use the free flag (at least 30 GB available)
                if not g["free"] and not held:
                    why.append(f"GPU {i} busy or less than {FREE_UNIFIED_MB // 1024} GB available"); continue
                room = (r["host_mem"].get("avail_mb", 0) / 1024) - 16
            else:
                if not held and not rs and not g["free"]:
                    why.append(f"GPU {i} busy (util {g['util']}%, {gb(g['mem_used_mb'])} used, no claim)"); continue
                if used - committed > UNKNOWN_VRAM_GB:
                    why.append(f"GPU {i}: {used - committed:.1f} GB in use by processes without a claim or reservation"); continue
                room = (g["mem_total_mb"] or 0) / 1024 - VRAM_MARGIN_GB - max(committed, used)
            if (vram and vram > room) or room < 1:
                parts = [f"'{c['job']}' {c['vram_gb']} GB" for c in held] + [f"{x['job']} {x['vram_gb']} GB (reserved)" for x in rs]
                why.append(f"GPU {i}: {max(room, 0):.1f} GB free for a claim" + (f"; held: {', '.join(parts)}" if parts else "")); continue
            grant = round(vram or room, 1)
            start = dt.datetime.now()
            host = os.environ.get("COMPUTERNAME") or os.uname().nodename
            c = {"id": f"{mid}-{start:%m%d%H%M%S}", "machine": mid, "gpu": i, "gpu_name": g["spec"] or g["name"], "job": job,
                 "by": by or f"{host}:{pathlib.Path.cwd().name}", "granted_gb": grant,
                 "start": start.strftime("%Y-%m-%d %H:%M"), "until": (start + dt.timedelta(hours=hrs)).strftime("%Y-%m-%d %H:%M")}
            if vram:
                c["vram_gb"] = vram  # a share: other claims may use the rest
            if pid:
                c["pid"], c["pid_host"] = pid, ("local" if m["kind"] == "local" else mid)
            for k, v in (("log", log), ("progress", progress), ("units", units)):
                if v:
                    c[k] = v
            save_claims(cs + [c])
            log_claim("claim", c)
            share = f"{vram} GB of" if vram else f"the rest ({grant} GB) of"
            return 0, (f"Claimed {share} {m['label']} GPU {i} ({c['gpu_name']}) for '{job}' until {c['until']}. Claim id: {c['id']}. "
                       f"Keep the job within {grant} GB (PyTorch: torch.cuda.set_per_process_memory_fraction; queue jobs get COMPUTE_VRAM_GB). "
                       f"Rules: {m.get('rules') or '-'} Release with: compute.py release {c['id']}")
        return 1, f"No room on {m['label']}: " + "; ".join(why) + "."
    finally:
        _unlock(fd)


def reservations(m):
    """Standing reservations: registry rules {"match": regex on the command line, "vram_gb": N, "label": ...} that hold
    VRAM while a matching process runs (for example an app that keeps a model on the GPU). No claim needed."""
    rules = m.get("reserve") or []
    if not rules:
        return []
    if m["kind"] == "local" and sys.platform.startswith("win"):
        rc, o, _ = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"], timeout=30)
    elif m["kind"] == "local":
        rc, o, _ = run(["ps", "-eo", "pid=,args="], timeout=15)
    else:
        rc, o, _ = ssh(m["host"], "ps -eo pid=,args=", 30)
    procs = [l.strip().split(None, 1) for l in o.splitlines() if l.strip()]
    out = []
    for rule in rules:
        pids = [p[0] for p in procs if len(p) == 2 and re.search(rule["match"], p[1]) and "compute.py" not in p[1]]
        if pids:
            out.append({"machine": m["id"], "gpu": rule.get("gpu", 0), "job": rule.get("label", rule["match"]), "vram_gb": rule["vram_gb"],
                        "reserve": True, "by": "standing reservation", "pids": pids[:3]})
    return out


def release(cid=None, job=None):
    fd = _lock()
    try:
        cs = active_claims()
        keep = [c for c in cs if not ((cid and c["id"] == cid) or (job and c["job"] == job))]
        save_claims(keep)
        for c in cs:
            if c not in keep:
                log_claim("release", c)
        return len(cs) - len(keep)
    finally:
        _unlock(fd)


def brief(st):
    """Short text for the SessionStart hook: what exists, what is free, what is claimed, and the rules."""
    age = int((dt.datetime.now() - dt.datetime.strptime(st["updated"], "%Y-%m-%d %H:%M")).total_seconds() // 60)
    tool = f'python "{HERE / "compute.py"}"'
    stale = f"; STALE: run `{tool} status` before you rely on it" if age > STALE_MIN else ""
    L = [f"## Compute (status {st['updated']}, {age} min old{stale})",
         "GPU machines the user can use. Before any GPU job, read the status file. On a local or ssh machine, claim a GPU first "
         f"(`{tool} claim <machine> --job <name> --hours <h>`) and release it when the job ends. On SLURM, submit with sbatch."]
    for r in st["machines"]:
        pol = r["use"] + ("" if r["allowed"] else ", not allowed now")
        route = f"ssh {r['host']}" if r["kind"] == "ssh" else (f"sbatch on {r['host']}" if r["kind"] == "slurm" else "this laptop")
        head = f"- {r['label']} ({pol}; {route})"
        if not r["reachable"]:
            L.append(f"{head}: unreachable, last seen {r.get('last_seen') or 'never'}.")
            continue
        agg = {}
        for x in r["summary"]:
            a = agg.setdefault(x["spec"] or x["type"], [0, 0, 0])
            a[0] += x["free"]; a[1] += x["total"]; a[2] += x.get("pending", 0)
        L.append(f"{head}: " + ", ".join(f"{f}/{t} {n} free" + (f" ({w} waiting)" if w else "") for n, (f, t, w) in agg.items()) + ".")
    cs = active_claims()
    L.append("Active claims: " + ("; ".join(f"{c['machine']} GPU {c['gpu']} by {c['by']} for '{c['job']}' until {c['until']}" for c in cs) if cs else "none") + ".")
    if st.get("vpn") and any(r.get("vpn") for r in st["machines"]):
        L.append(f"Network: {vpn_text(st['vpn'])} (from this computer to the machines that need it).")
    if st.get("claude"):
        L.append("Claude plan usage: " + claude_text(st["claude"]) + ".")
    for s in st.get("llm_services") or []:
        L.append(f"LLM service {s['label']}: " + (f"not reachable ({s['error']})" if s.get("error") else f"{len(s['models'])} models listed (details in status.md)") + ".")
    L.append("Rules per machine: see status.md.")
    return "\n".join(L) + "\n"


# ---------- minute samples, jobs and dashboard ----------
# sampler.py writes one line per minute on each machine with a "sampler" entry in the registry. The laptop
# writes straight into samples/laptop/; ssh machines write ~/compute/samples/ and status pulls the new lines.

PULL = """
import glob, os, sys
last = sys.argv[1]
for f in sorted(glob.glob(os.path.expanduser("~/compute/samples/*.jsonl"))):
    if os.path.basename(f)[:7] < last[:7]:
        continue
    for l in open(f, encoding="utf-8"):
        if l[7:23] > last:
            sys.stdout.write(l)
"""


def last_sample_t(mid):
    fs = sorted((SAMPLES / mid).glob("*.jsonl"))
    for f in reversed(fs):
        ls = f.read_text(encoding="utf-8").strip().splitlines()
        if ls:
            return json.loads(ls[-1])["t"]
    return "0000-00-00 00:00"


def pull_samples(m):
    """Copy the sample lines newer than the last local one from an ssh machine. Returns the number of lines."""
    if m["kind"] != "ssh" or not m.get("sampler"):
        return 0
    last = last_sample_t(m["id"])
    rc, o, _ = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", m["host"], f"python3 - '{last}'"], PULL, 120)
    if rc != 0:
        return 0
    n = 0
    (SAMPLES / m["id"]).mkdir(parents=True, exist_ok=True)
    for l in o.splitlines():
        try:
            t = json.loads(l)["t"]
        except (ValueError, KeyError):
            continue
        with open(SAMPLES / m["id"] / f"{t[:7]}.jsonl", "a", encoding="utf-8") as f:
            f.write(l.strip() + "\n")
        n += 1
    return n


def read_samples(mid, days):
    cut = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    out = []
    for f in sorted((SAMPLES / mid).glob("*.jsonl")):
        if f.stem < cut[:7]:
            continue
        for l in f.read_text(encoding="utf-8").splitlines():
            try:
                x = json.loads(l)
            except ValueError:
                continue
            if x["t"] >= cut:
                out.append(x)
    out.sort(key=lambda x: x["t"])
    return out


def job_label(cmd):
    """Short job name from a command line: the script (or module) plus a --tag, --name, --job, --run or --exp value."""
    if not cmd:
        return None
    try:
        tok = shlex.split(cmd, posix=False)
    except ValueError:
        tok = cmd.split()
    tok = [t.strip('"\'') for t in tok]
    base = lambda t: re.split(r"[\\/]", t)[-1]
    name = None
    for i, t in enumerate(tok):
        if t == "-m" and i + 1 < len(tok):
            name = tok[i + 1]; break
        if re.search(r"\.(py|sh|ps1|ipynb)$", t, re.I):
            name = base(t); break
    first = base(tok[0]) if tok else ""
    if re.search(r"llama-server|vllm", cmd):
        mm = re.search(r"(?:-m|--model)\s+(\S+)", cmd)
        return ("llama-server" if "llama-server" in cmd else "vllm") + (f" {base(mm.group(1))}" if mm else "")
    if not name:
        name = re.sub(r"\.exe$", "", first, flags=re.I) or None
    for flag in ("--tag", "--name", "--job", "--run", "--exp", "--step"):
        if flag in tok and tok.index(flag) + 1 < len(tok):
            return f"{name} {tok[tok.index(flag) + 1]}"
    return name


def tmin(t):
    return int(dt.datetime.strptime(t, "%Y-%m-%d %H:%M").timestamp() // 60)


def derive_jobs(mid, samples, me):
    """Group the minute samples into job runs: GPU processes by (user, label), Ollama models, live job files."""
    runs, openr = [], {}
    for x in samples:
        t = tmin(x["t"])
        g = x.get("g") or []
        utilgpu = lambda i: (g[i][0] if i is not None and i < len(g) and g[i] else None)
        seen = {}
        for pid, user, idx, mem, cmd in x.get("p") or []:
            if re.search(r"ollama", cmd or "", re.I):
                continue  # Ollama runners: shown through their models
            lab = job_label(cmd) or f"pid {pid}"
            mine = user == "me" or user in me
            kind = "llm" if re.match(r"llama-server|vllm", lab) else ("mine" if mine else "other")
            k = (kind, "me" if mine else user, lab)
            e = seen.setdefault(k, {"util": utilgpu(idx), "mem": 0, "pids": set(), "gpus": set(), "cmd": cmd})
            e["mem"] += mem or 0; e["pids"].add(pid); e["gpus"].add(idx)
        for name, vram in x.get("o") or []:
            seen[("llm", "ollama", f"Ollama {name}")] = {"util": utilgpu(0), "mem": vram, "pids": set(), "gpus": {0}, "cmd": ""}
        for j in x.get("j") or []:
            seen[("step", "me", f"step {j}")] = {"util": utilgpu(0), "mem": 0, "pids": set(), "gpus": set(), "cmd": ""}
        for k, e in seen.items():
            r = openr.get(k)
            if r and t - r["_last"] <= JOB_GAP_MIN:
                r["_last"] = t; r["n"] += 1
            else:
                r = openr[k] = {"machine": mid, "kind": k[0], "user": k[1], "job": k[2], "_first": t, "_last": t, "n": 1,
                                "_u": [], "peak_mb": 0, "pids": set(), "gpus": set(), "cmd": e["cmd"][:200]}
                runs.append(r)
            if e["util"] is not None:
                r["_u"].append(e["util"])
            r["peak_mb"] = max(r["peak_mb"], int(e["mem"] or 0)); r["pids"] |= e["pids"]; r["gpus"] |= {i for i in e["gpus"] if i is not None}
    last_t = tmin(samples[-1]["t"]) if samples else 0
    out = []
    for r in runs:
        out.append({"machine": mid, "kind": r["kind"], "user": r["user"], "job": r["job"], "start": r["_first"], "end": r["_last"] + 1,
                    "open": r["_last"] == last_t, "samples": r["n"],
                    "util": round(sum(r["_u"]) / len(r["_u"]), 1) if r["_u"] else None, "peak_mb": r["peak_mb"] or None,
                    "pids": sorted(r["pids"])[:5], "gpus": sorted(r["gpus"]), "cmd": r["cmd"]})
    return out


def series(samples):
    """Compact series: [minute, max GPU util, GPU memory used MB, host available MB]. Per minute for the last 2 days,
    per 5 minutes (maximum) before that, which keeps the dashboard data and its drawing time small."""
    out, cut = [], tmin(now()) - 2880
    for x in samples:
        g = [y for y in (x.get("g") or []) if y]
        us = [y[0] for y in g if y[0] is not None]
        mem = sum(y[1] for y in g if y[1] is not None) if any(y[1] is not None for y in g) else None
        t, host = tmin(x["t"]), (x.get("m") or [None, None])[1]
        u = max(us) if us else None
        if t < cut:
            b = t // 5 * 5
            if out and out[-1][0] == b:
                o = out[-1]
                if u is not None and (o[1] is None or u > o[1]): o[1] = u
                if mem is not None and (o[2] is None or mem > o[2]): o[2] = mem
                continue
            t = b
        out.append([t, u, mem, host])
    return out


def claim_runs(days):
    if not CLAIMLOG.is_file():
        return []
    cut = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    by = {}
    for l in CLAIMLOG.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(l)
        except ValueError:
            continue
        c = by.setdefault(e["id"], {"id": e["id"], "machine": e["machine"], "gpu": e["gpu"], "job": e["job"], "by": e["by"],
                                     "start": tmin(e["start"]), "end": tmin(e["until"])})
        if e["event"] == "release":
            c["end"] = min(c["end"], tmin(e["t"]))
    return [c for c in by.values() if c["end"] >= tmin(cut)]


def write_dashboard(st, days=14):
    reg = load_reg()
    me = reg.get("me", [])
    data = {"updated": st["updated"], "now_min": tmin(now()), "days": days, "python": sys.executable, "tool": str(HERE / "compute.py"),
            "vault_rel_permission": {m["id"]: m.get("permission_file") for m in reg["machines"] if m.get("permission_file")},
            "machines": st["machines"], "series": {}, "jobs": [], "claims": claim_runs(days), "active_claims": active_claims(),
            "specs": [dict(s, pattern=p) for p, s in SPECS], "sampled": [], "queue": q_view(), "vpn": st.get("vpn"), "claude": st.get("claude"), "llm_services": st.get("llm_services", [])}
    for m in reg["machines"]:
        if m.get("reserve") and m["kind"] != "slurm":
            try:
                data["active_claims"] += reservations(m)
            except Exception:
                pass
    for c in data["active_claims"]:
        if c.get("log"):
            c["prog"] = job_progress(c["log"], c.get("progress"), c.get("units"), c.get("start"))
    for m in reg["machines"]:
        if m.get("sampler"):
            sm = read_samples(m["id"], days)
            data["sampled"].append(m["id"])
            data["series"][m["id"]] = series(sm)
            data["jobs"] += derive_jobs(m["id"], sm, me)
    data["data_file"] = str((OUT / "dashboard.json").relative_to(VAULT)).replace("\\", "/")
    (OUT / "dashboard.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tpl = DASH_TPL.read_text(encoding="utf-8")
    js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    DASH.write_text(tpl.replace("/*DATA*/null", js), encoding="utf-8")
    return DASH


WIN_TASK = r"""
$a = New-ScheduledTaskAction -Execute '{pyw}' -Argument '"{sampler}" --out "{out}" {jobdirs}'
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'Compute sampler ({id})' -Action $a -Trigger $t -Settings $s -Force | Out-Null
Get-ScheduledTask -TaskName 'Compute sampler ({id})' | Select-Object -ExpandProperty State
"""


def install_sampler(m):
    jd = m.get("sampler", {}).get("job_dirs", []) if isinstance(m.get("sampler"), dict) else []
    if m["kind"] == "local" and sys.platform.startswith("win"):
        pyw = pathlib.Path(sys.executable).with_name("pythonw.exe")
        if not pyw.is_file():  # uv shims: use the real interpreter's pythonw
            rc, o, _ = run([sys.executable, "-c", "import sys; print(sys.base_prefix)"])
            pyw = pathlib.Path(o.strip()) / "pythonw.exe"
        out = SAMPLES / m["id"] / "YYYY-MM.jsonl"
        ps = WIN_TASK.format(pyw=pyw, sampler=HERE / "sampler.py", out=out, id=m["id"],
                             jobdirs=("--job-dir " + " ".join(f'"{d}"' for d in jd)) if jd else "")
        rc, o, e = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=60)
        return rc == 0, (o + e).strip()
    if m["kind"] == "ssh":
        src = (HERE / "sampler.py").read_text(encoding="utf-8")
        line = "* * * * * python3 ~/compute/sampler.py --out ~/compute/samples/YYYY-MM.jsonl" + (" --job-dir " + " ".join(jd) if jd else "") + " >/dev/null 2>&1"
        script = (f"mkdir -p ~/compute/samples && cat > ~/compute/sampler.py <<'EOF_SAMPLER'\n{src}EOF_SAMPLER\n"
                  f"(crontab -l 2>/dev/null | grep -v 'compute/sampler.py'; echo '{line}') | crontab -\n"
                  "crontab -l | grep compute/sampler.py && python3 ~/compute/sampler.py --out /tmp/sampler-test.jsonl --reads 1 && tail -c 300 /tmp/sampler-test.jsonl")
        rc, o, e = ssh(m["host"], script, 90)
        return rc == 0, (o + e).strip()
    return False, "install-sampler supports local Windows and ssh machines."


# ---------- progress and queue ----------

def job_progress(log, regex=None, units=None, start=None):
    """Last log line, units done and the expected end. A regex with two groups gives (done, total) from its last
    match; a regex without groups or with one group counts its matches as done units, out of `units`."""
    out = {"log": log}
    try:
        f = pathlib.Path(log)
        size = f.stat().st_size
        with open(f, "rb") as fh:
            if size > 20 * 2**20:
                fh.seek(size - 2**20)
            text = fh.read().decode("utf-8", "replace")
        out["log_age_min"] = int((dt.datetime.now().timestamp() - f.stat().st_mtime) // 60)
    except OSError:
        return out
    lines = [l.strip() for l in text.replace("\r", "\n").splitlines() if l.strip()]
    if lines:
        out["last_line"] = lines[-1][:200]
    if regex:
        ms = [m for m in (re.search(regex, l) for l in lines) if m]
        done = total = None
        if ms and len(ms[-1].groups()) >= 2:
            done, total = int(ms[-1].group(1)), int(ms[-1].group(2))
        else:
            done, total = len(ms), units
        out["done"], out["total"] = done, total
        if start and done and total:
            t0 = dt.datetime.strptime(start, "%Y-%m-%d %H:%M")
            el = (dt.datetime.now() - t0).total_seconds()
            out["eta"] = (t0 + dt.timedelta(seconds=el * total / done)).strftime("%Y-%m-%d %H:%M")
    return out


def q_load():
    if not QUEUE.is_file():
        return []
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8"))
    except ValueError:
        return []


def q_save(items):
    tmp = QUEUE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, QUEUE)


def pythonw():
    pyw = pathlib.Path(sys.executable).with_name("pythonw.exe")
    if pyw.is_file():
        return pyw
    rc, o, _ = run([sys.executable, "-c", "import sys; print(sys.base_prefix)"])
    pyw = pathlib.Path(o.strip()) / "pythonw.exe"
    return pyw if pyw.is_file() else pathlib.Path(sys.executable)


def q_add(reg, machine, job, hours, argv, cwd=None, log=None, progress=None, units=None, by=None, vram=None):
    m = next((x for x in reg["machines"] if x["id"] == machine), None)
    if not m:
        return 1, f"No machine '{machine}' in the registry."
    if m["kind"] != "local":
        return 1, "The queue runs jobs on this laptop only (kind local). Use sbatch on a SLURM machine; on an ssh machine, use its own job runner."
    if not argv:
        return 1, "Give the command after --."
    fd = _lock(".queue.lock")
    try:
        items = q_load()
        qid = f"q{dt.datetime.now():%m%d%H%M%S}"
        while any(x["id"] == qid for x in items):  # two adds in one second
            qid += "b"
        QLOGS.mkdir(parents=True, exist_ok=True)
        it = {"id": qid, "machine": machine, "job": job, "argv": argv, "cwd": str(pathlib.Path(cwd or os.getcwd()).resolve()),
              "log": str(pathlib.Path(log).resolve()) if log else str(QLOGS / f"{qid} {re.sub(r'[^A-Za-z0-9._-]+', '_', job)}.log"),
              "hours": hours, "progress": progress, "units": units, "vram": vram, "state": "queued", "added": now(),
              "by": by or f"{os.environ.get('COMPUTERNAME', 'local')}:{pathlib.Path.cwd().name}"}
        items.append(it)
        q_save(items)
    finally:
        _unlock(fd, ".queue.lock")
    ahead = sum(1 for x in items if x["machine"] == machine and x["state"] in ("queued", "running")) - 1
    return 0, (f"Queued {qid} '{job}' on {m['label']} ({ahead} job(s) ahead). Log: {it['log']}. "
               f"The runner starts it within a minute after the GPU is free and allowed. Cancel: compute.py queue cancel {qid}")


def kill_tree(pid):
    if sys.platform.startswith("win"):
        run(["taskkill", "/T", "/F", "/PID", str(pid)], timeout=30)
    else:
        run(["pkill", "-TERM", "-P", str(pid)]); run(["kill", "-TERM", str(pid)])


def q_finish(qid, state, code=None):
    fd = _lock(".queue.lock")
    try:
        items = q_load()
        for it in items:
            if it["id"] == qid and it["state"] in ("queued", "running"):
                it["state"], it["end"] = state, now()
                if code is not None:
                    it["exit"] = code
        q_save(items)
    finally:
        _unlock(fd, ".queue.lock")
    fdc = _lock()
    try:
        cs = active_claims()
        keep = [c for c in cs if c.get("queue") != qid]
        if len(keep) != len(cs):
            save_claims(keep)
            for c in cs:
                if c not in keep:
                    log_claim("release", c)
    finally:
        _unlock(fdc)


def q_exec(qid):
    """Runs one queue item (started detached by the runner): the command with its output in the log, then the end state."""
    it = next((x for x in q_load() if x["id"] == qid), None)
    if not it:
        return 1
    argv = list(it["argv"])
    if sys.platform.startswith("win") and re.search(r"\.sh$", argv[0]):
        argv = [r"C:\Program Files\Git\bin\bash.exe", "-l"] + argv
    flags = 0x08000000 if sys.platform.startswith("win") else 0
    env = dict(os.environ)
    c = next((x for x in active_claims() if x["by"] == f"queue {qid}"), None)
    if c and c.get("granted_gb"):
        env["COMPUTE_VRAM_GB"] = str(c["granted_gb"])  # the job should keep its GPU memory within this
    with open(it["log"], "a", encoding="utf-8") as lf:
        lf.write(f"# {now()} queue {qid} start: {' '.join(argv)} (in {it['cwd']})\n"); lf.flush()
        try:
            p = subprocess.Popen(argv, cwd=it["cwd"], stdout=lf, stderr=subprocess.STDOUT, creationflags=flags, env=env)
            code = p.wait()
        except OSError as e:
            lf.write(f"# start failed: {e}\n"); code = 127
        lf.write(f"# {now()} queue {qid} end, exit {code}\n")
    q_finish(qid, "done" if code == 0 else "failed", code)
    try:
        write_dashboard(json.loads(STATUS.read_text(encoding="utf-8")))
    except Exception:
        pass
    return code


def heal(reg):
    """Every minute (queue tick): when a machine with a locate entry no longer answers on its ssh port, fix its address.
    A dead machine costs one heartbeat read per 3 minutes; a moved machine is repaired within a minute of its next heartbeat."""
    import socket
    stamp = OUT / ".heal-stamp"
    for m in reg["machines"]:
        if not m.get("locate"):
            continue
        _, ip = ssh_hostname(m["host"])
        if not ip:
            continue
        try:
            socket.create_connection((ip, 22), timeout=3).close()
            continue
        except OSError:
            pass
        try:
            if stamp.exists() and time.time() - stamp.stat().st_mtime < 180:
                continue
            stamp.write_text(now(), encoding="utf-8")
        except OSError:
            pass
        locate(m)  # without a route to the HPC this returns an error and changes nothing


def q_tick(reg):
    """The runner: close items whose process died, then start the next queued item per free machine."""
    changed = False
    fd = _lock(".queue.lock")
    try:
        items = q_load()
        for it in items:
            if it["state"] == "running" and not pid_alive(it.get("pid")):
                it["state"], it["end"], it["note"] = "failed", now(), "the runner process ended without an end state"
                changed = True
        busy = {it["machine"] for it in items if it["state"] == "running"}
        start = []
        for it in items:
            if it["state"] != "queued" or it["machine"] in busy:
                continue
            busy.add(it["machine"])  # only the first queued item per machine may start
            start.append(it)
        q_save(items)
    finally:
        _unlock(fd, ".queue.lock")
    for it in start:
        rc, msg = claim(reg, it["machine"], it["job"], it["hours"], by=f"queue {it['id']}", log=it["log"], progress=it.get("progress"),
                        units=it.get("units"), vram=it.get("vram"))
        fd = _lock(".queue.lock")
        try:
            items = q_load()
            cur = next(x for x in items if x["id"] == it["id"])
            if cur["state"] != "queued":
                continue
            if rc:
                if cur.get("wait") != msg:
                    cur["wait"] = msg; changed = True
                q_save(items)
                continue
            flags = (0x00000008 | 0x00000200 | 0x08000000) if sys.platform.startswith("win") else 0  # detached, new group, no window
            p = subprocess.Popen([str(pythonw()), str(HERE / "compute.py"), "queue", "exec", cur["id"]], creationflags=flags,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                 start_new_session=not sys.platform.startswith("win"))
            cur.update(state="running", pid=p.pid, start=now()); cur.pop("wait", None)
            q_save(items); changed = True
        finally:
            _unlock(fd, ".queue.lock")
        fdc = _lock()
        try:  # tie the claim to the runner process, so it ends when the job ends
            cs = active_claims()
            for c in cs:
                if c["by"] == f"queue {it['id']}":
                    c.update(pid=p.pid, pid_host="local", queue=it["id"])
            save_claims(cs)
        finally:
            _unlock(fdc)
    if changed and STATUS.is_file():
        write_dashboard(json.loads(STATUS.read_text(encoding="utf-8")))
    return changed


def q_cancel(qid):
    fd = _lock(".queue.lock")
    try:
        items = q_load()
        it = next((x for x in items if x["id"] == qid), None)
        if not it or it["state"] not in ("queued", "running"):
            return 1, f"No queued or running item '{qid}'."
        if it["state"] == "running" and it.get("pid"):
            kill_tree(it["pid"])
        it["state"], it["end"] = "cancelled", now()
        q_save(items)
    finally:
        _unlock(fd, ".queue.lock")
    q_finish(qid, "cancelled")
    return 0, f"Cancelled {qid}" + (" and stopped its process tree." if it.get("pid") else ".")


def q_view(days=3):
    """Queue items for the dashboard: open ones and those that ended in the last `days` days, with progress."""
    cut = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    out = []
    for it in q_load():
        if it["state"] in ("queued", "running") or (it.get("end") or "") >= cut:
            x = dict(it)
            if it["state"] != "queued":
                x["prog"] = job_progress(it["log"], it.get("progress"), it.get("units"), it.get("start"))
            out.append(x)
    return out


WIN_QUEUE_TASK = r"""
$a = New-ScheduledTaskAction -Execute '{pyw}' -Argument '"{tool}" queue tick'
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'Compute queue (laptop)' -Action $a -Trigger $t -Settings $s -Force | Out-Null
Get-ScheduledTask -TaskName 'Compute queue (laptop)' | Select-Object -ExpandProperty State
"""


def pick(st, vram, bf16):
    rows = []
    order = {"free": 0, "shared": 1, "permission": 2}
    claimed = {}
    for c in active_claims():
        claimed[c["machine"]] = claimed.get(c["machine"], 0) + 1
    for r in st["machines"]:
        if not r["reachable"] or not r["allowed"] or r["use"] == "never":
            continue
        for s in r["summary"]:
            sp = spec(s["type"]) or {}
            if sp.get("vram_gb", 0) < vram or (bf16 and not sp.get("bf16")):
                continue
            how = ((f"sbatch -p {s['partition']} --gres=gpu:1 --mem=<{s['mem_free_mb'] // 1024}G" if s["free"] else f"sbatch -p {s['partition']} (queue)")
                   if r["kind"] == "slurm"
                   else f"ssh {r.get('host') or 'local'}; {r.get('rules') or ''}")
            free = s["free"] if r["kind"] == "slurm" else max(0, s["free"] - claimed.get(r["id"], 0))
            rows.append({"machine": r["label"], "gpu": sp.get("name", s["type"]), "free": free, "total": s["total"],
                         "waiting": s.get("pending", 0), "rank": sp.get("rank", 0), "est": sp.get("est", False), "policy": r["use"], "how": how,
                         "key": (free == 0, order.get(r["use"], 3), -sp.get("rank", 0))})
    rows.sort(key=lambda x: x["key"])
    for x in rows:
        del x["key"]
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status"); s.add_argument("--json", action="store_true"); s.add_argument("--quiet", action="store_true"); s.add_argument("--storage", action="store_true")
    s.add_argument("--only", nargs="*"); s.add_argument("--no-mirror", action="store_true")
    s = sub.add_parser("show"); s.add_argument("--json", action="store_true")
    s = sub.add_parser("pick"); s.add_argument("--vram", type=float, required=True); s.add_argument("--bf16", action="store_true")
    s.add_argument("--cached", action="store_true")
    s = sub.add_parser("usage"); s.add_argument("--days", type=float, default=7)
    s = sub.add_parser("add"); s.add_argument("id"); s.add_argument("--kind", choices=KINDS, required=True); s.add_argument("--host")
    s.add_argument("--use", choices=POLICIES, default="permission"); s.add_argument("--label"); s.add_argument("--owner", default="")
    s.add_argument("--rules", default=""); s.add_argument("--partitions", nargs="*"); s.add_argument("--permission-file")
    s.add_argument("--mirror", action="store_true")
    sub.add_parser("check")
    s = sub.add_parser("locate"); s.add_argument("id"); s.add_argument("--no-fix", action="store_true")
    s = sub.add_parser("claim"); s.add_argument("machine"); s.add_argument("--job", required=True); s.add_argument("--hours", type=float, required=True)
    s.add_argument("--gpu", type=int); s.add_argument("--pid", type=int); s.add_argument("--by")
    s.add_argument("--log"); s.add_argument("--progress"); s.add_argument("--units", type=int)
    s.add_argument("--vram", type=float, help="claim only this many GB; without it the claim takes the whole free GPU")
    s = sub.add_parser("release"); s.add_argument("id", nargs="?"); s.add_argument("--job")
    sub.add_parser("claims")
    sub.add_parser("brief")
    s = sub.add_parser("jobs"); s.add_argument("--days", type=float, default=1); s.add_argument("--machine")
    s = sub.add_parser("dashboard"); s.add_argument("--days", type=int, default=14)
    s = sub.add_parser("install-sampler"); s.add_argument("id")
    sub.add_parser("install-queue")
    s = sub.add_parser("queue"); qs = s.add_subparsers(dest="qcmd", required=True)
    q = qs.add_parser("add"); q.add_argument("--machine", default="laptop"); q.add_argument("--job", required=True)
    q.add_argument("--hours", type=float, required=True); q.add_argument("--cwd"); q.add_argument("--log"); q.add_argument("--progress")
    q.add_argument("--units", type=int); q.add_argument("--by"); q.add_argument("--vram", type=float)
    q.add_argument("argv", nargs=argparse.REMAINDER)
    qs.add_parser("list"); q = qs.add_parser("cancel"); q.add_argument("id"); qs.add_parser("tick")
    q = qs.add_parser("exec"); q.add_argument("id")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    reg = load_reg()

    if a.cmd == "status":
        global FORCE_STORAGE, VPN_PREFETCH
        FORCE_STORAGE = a.storage
        if sys.platform.startswith("win"):
            VPN_PREFETCH = cf.ThreadPoolExecutor(1).submit(vpn_status)
        only = set(a.only) if a.only else None
        for m in reg["machines"]:
            if (not only or m["id"] in only) and m.get("sampler") and m["kind"] == "ssh":
                pull_samples(m)
        res = probe_all(reg, only)
        if only and STATUS.is_file():  # keep the other machines from the last status
            prev = json.loads(STATUS.read_text(encoding="utf-8"))["machines"]
            res = [next((r for r in res if r["id"] == m["id"]), m) for m in prev] + [r for r in res if r["id"] not in {m["id"] for m in prev}]
        st, md = write_status(res, only)
        if not a.no_mirror:
            mirror(reg, st, md)
        if a.json:
            print(json.dumps(st, ensure_ascii=False))
        elif not a.quiet:
            print(md.split("\n## Rules")[0])
    elif a.cmd == "show":
        st = json.loads(STATUS.read_text(encoding="utf-8"))
        print(json.dumps(st, ensure_ascii=False, indent=1) if a.json else SUMMARY.read_text(encoding="utf-8"))
    elif a.cmd == "pick":
        st = json.loads(STATUS.read_text(encoding="utf-8")) if a.cached else write_status(probe_all(reg))[0]
        rows = pick(st, a.vram, a.bf16)
        if not rows:
            print("No allowed GPU type meets the request."); return 1
        print(f"Options for {a.vram:g} GB VRAM{' with BF16' if a.bf16 else ''} (status {st['updated']}), best first:")
        for x in rows:
            print(f"- {x['machine']}: {x['gpu']}, {x['free']}/{x['total']} free, {x['waiting']} waiting, rank {x['rank']}{' (estimate)' if x['est'] else ''}, "
                  f"policy {x['policy']}. {x['how']}")
    elif a.cmd == "usage":
        u = usage(a.days)
        print(json.dumps(u, indent=1, ensure_ascii=False))
        if STATUS.is_file():
            for m in json.loads(STATUS.read_text(encoding="utf-8"))["machines"]:
                if m.get("gpuHours7") is not None:
                    print(f"{m['label']}: my GPU-hours in the last 7 days from sacct: {m['gpuHours7']}")
    elif a.cmd == "add":
        if any(m["id"] == a.id for m in reg["machines"]):
            print(f"'{a.id}' exists in the registry; edit machines.json to change it."); return 1
        if a.kind != "local" and not a.host:
            print("--host is required for ssh and slurm machines."); return 1
        if a.kind == "slurm" and not a.partitions:
            print("--partitions is required for a slurm machine."); return 1
        if a.use == "permission" and not a.permission_file:
            print("--permission-file is required with --use permission."); return 1
        m = {"id": a.id, "label": a.label or a.id, "kind": a.kind, "use": a.use, "owner": a.owner, "rules": a.rules}
        if a.host: m["host"] = a.host
        if a.partitions: m["partitions"] = a.partitions
        if a.permission_file: m["permission_file"] = a.permission_file
        if a.mirror: m["mirror"] = True
        r = probe(m, reg.get("me", []))
        if not r["reachable"]:
            print(f"Probe failed, not added: {r.get('error')}"); return 1
        if not r["summary"]:
            print("The machine answers but nvidia-smi shows no GPU; not added."); return 1
        reg["machines"].append(m)
        REG.write_text(json.dumps(reg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Added {a.id}: " + ", ".join(f"{s['total']}x {s['spec'] or s['type']}" for s in r["summary"]))
        unknown = [s["type"] for s in r["summary"] if not s["spec"]]
        if unknown:
            print(f"Unknown GPU type(s) {unknown}: add them under 'gpu_specs' in machines.json.")
    elif a.cmd == "check":
        bad = 0
        for m in reg["machines"]:
            errs = [f"kind {m.get('kind')}" for _ in [0] if m.get("kind") not in KINDS] + [f"use {m.get('use')}" for _ in [0] if m.get("use") not in POLICIES]
            if m.get("kind") in ("ssh", "slurm") and not m.get("host"): errs.append("no host")
            if m.get("kind") == "slurm" and not m.get("partitions"): errs.append("no partitions")
            if m.get("use") == "permission" and not m.get("permission_file"): errs.append("no permission_file")
            if not errs:
                r = probe(m, reg.get("me", []))
                if not r["reachable"]: errs.append(f"unreachable: {r.get('error')}")
                else: errs += [f"unknown GPU {s['type']}" for s in r["summary"] if not s["spec"]]
            bad += bool(errs)
            print(f"{m.get('id')}: {'OK' if not errs else '; '.join(errs)}")
        return 1 if bad else 0
    elif a.cmd == "claim":
        rc, msg = claim(reg, a.machine, a.job, a.hours, a.gpu, a.pid, a.by, a.log, a.progress, a.units, a.vram)
        print(msg)
        return rc
    elif a.cmd == "release":
        if not (a.id or a.job):
            print("Give a claim id or --job."); return 1
        n = release(a.id, a.job)
        print(f"Released {n} claim(s).")
        return 0 if n else 1
    elif a.cmd == "claims":
        cs = active_claims()
        print("\n".join(f"{c['id']}: {c['machine']} GPU {c['gpu']} '{c['job']}' by {c['by']} until {c['until']}" for c in cs) or "No active claims.")
    elif a.cmd == "queue":
        if a.qcmd == "add":
            argv = a.argv[1:] if a.argv and a.argv[0] == "--" else a.argv
            rc, msg = q_add(reg, a.machine, a.job, a.hours, argv, a.cwd, a.log, a.progress, a.units, a.by, a.vram)
            print(msg); return rc
        if a.qcmd == "list":
            for it in q_view(7):
                pr = it.get("prog") or {}
                extra = (f" {pr.get('done')}/{pr.get('total')}" if pr.get("done") is not None else "") + (f", expected end {pr['eta']}" if pr.get("eta") and it["state"] == "running" else "")
                print(f"{it['id']} {it['state']:9} {it['job']} (added {it['added']}{', started ' + it['start'] if it.get('start') else ''}"
                      f"{', ended ' + it['end'] if it.get('end') else ''}){extra}{'; waiting: ' + it['wait'] if it.get('wait') else ''}")
            return 0
        if a.qcmd == "cancel":
            rc, msg = q_cancel(a.id); print(msg); return rc
        if a.qcmd == "tick":
            heal(reg); q_tick(reg); return 0
        if a.qcmd == "exec":
            return q_exec(a.id)
    elif a.cmd == "install-queue":
        rc, o, e = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WIN_QUEUE_TASK.format(pyw=pythonw(), tool=HERE / "compute.py")], timeout=60)
        print((o + e).strip()); return rc
    elif a.cmd == "locate":
        m = next((x for x in reg["machines"] if x["id"] == a.id), None)
        if not m or not m.get("locate"):
            print(f"'{a.id}' has no locate entry in the registry."); return 1
        print(json.dumps(locate(m, fix=not a.no_fix), indent=1)); return 0
    elif a.cmd == "jobs":
        for m in reg["machines"]:
            if m.get("sampler") and (not a.machine or m["id"] == a.machine):
                for j in derive_jobs(m["id"], read_samples(m["id"], a.days), reg.get("me", [])):
                    f = lambda x: dt.datetime.fromtimestamp(x * 60).strftime("%m-%d %H:%M")
                    print(f"{m['id']}: {f(j['start'])} to {f(j['end'])}{' (running)' if j['open'] else ''}  {j['kind']:5} {j['user']:8} {j['job']}"
                          f"  util {j['util']}%  peak {j['peak_mb'] or '-'} MB")
    elif a.cmd == "dashboard":
        print(write_dashboard(json.loads(STATUS.read_text(encoding="utf-8")), a.days))
    elif a.cmd == "install-sampler":
        m = next((x for x in reg["machines"] if x["id"] == a.id), None)
        if not m:
            print(f"No machine '{a.id}'."); return 1
        if not m.get("sampler"):
            m["sampler"] = {"job_dirs": []}
            REG.write_text(json.dumps(reg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        ok, msg = install_sampler(m)
        print(msg); return 0 if ok else 1
    elif a.cmd == "brief":
        print(brief(json.loads(STATUS.read_text(encoding="utf-8"))), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
