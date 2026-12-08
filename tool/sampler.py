#!/usr/bin/env python3
"""One GPU sample per run, for the compute history. Run every minute (cron on Linux, Task Scheduler on Windows).

Records GPU use and memory, the processes on each GPU with user and command line, loaded Ollama models,
host memory, and live job files (a file NAME.job whose first word is a live pid). Appends one JSON line to
--out; "YYYY-MM" in the path becomes the current month. Standard library only. Read-only: it never stops
or starts anything.

Line format (short keys keep the files small):
  t  "YYYY-MM-DD HH:MM"
  g  [[util %, mem used MB, mem total MB], ...] per GPU index (None where nvidia-smi gives N/A)
  p  [[pid, user, gpu index, mem MB, command line], ...] processes on a GPU
  o  [[model, VRAM MB], ...] Ollama models in memory
  j  [job name, ...] live job files
  m  [host total MB, host available MB]
"""
import argparse, datetime as dt, glob, json, os, subprocess, sys, time, urllib.request

WIN = sys.platform.startswith("win")
NOWIN = 0x08000000 if WIN else 0  # CREATE_NO_WINDOW: no console flash under pythonw


def sh(cmd, timeout=20):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=NOWIN).stdout
    except Exception:
        return ""


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def gpu_read():
    rows = {}
    for l in sh(["nvidia-smi", "--query-gpu=index,uuid,memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"]).splitlines():
        f = [x.strip() for x in l.split(",")]
        if len(f) >= 5:
            rows[f[1]] = (int(f[0]), num(f[2]), num(f[3]), num(f[4]))
    return rows


def cmdlines(pids):
    out = {}
    if not pids:
        return out
    if WIN:
        flt = " OR ".join(f"ProcessId={p}" for p in pids)
        ps = f"Get-CimInstance Win32_Process -Filter '{flt}' | ForEach-Object {{ \"$($_.ProcessId)`t$($_.CommandLine)\" }}"
        for l in sh(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 30).splitlines():
            if "\t" in l:
                p, c = l.split("\t", 1)
                out[p.strip()] = ("me", c.strip())
        return out
    import pwd
    for p in pids:
        try:
            c = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            u = pwd.getpwuid(os.stat(f"/proc/{p}").st_uid).pw_name
            out[p] = (u, c)
        except Exception:
            out[p] = ("?", "")
    return out


def host_mem():
    if WIN:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong), ("tot", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong)] + \
                       [(n, ctypes.c_ulonglong) for n in "abcde"]
        m = MS(); m.l = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return [m.tot // 2**20, m.avail // 2**20]
    kv = {}
    for l in open("/proc/meminfo"):
        k, v = l.split(":", 1)
        kv[k] = int(v.split()[0]) // 1024
    return [kv.get("MemTotal"), kv.get("MemAvailable")]


def ollama():
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=3) as r:
            return [[m["name"], round(m.get("size_vram", 0) / 2**20)] for m in json.loads(r.read()).get("models", [])]
    except Exception:
        return []


def alive(pid):
    if WIN:
        return str(pid) in sh(["tasklist", "/FI", f"PID eq {pid}", "/NH"])
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def job_files(dirs):
    out = []
    for d in dirs:
        for f in glob.glob(os.path.join(os.path.expanduser(d), "*.job")):
            try:
                pid = open(f).read().split()[0]
                if alive(pid):
                    out.append(os.path.basename(f)[:-4])
            except Exception:
                pass
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--job-dir", nargs="*", default=[])
    ap.add_argument("--reads", type=int, default=3)
    ap.add_argument("--gap", type=float, default=10)
    a = ap.parse_args()
    t = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    reads = []
    for i in range(a.reads):
        reads.append(gpu_read())
        if i < a.reads - 1:
            time.sleep(a.gap)
    last = reads[-1]
    g = []
    for uuid, (idx, used, total, _) in sorted(last.items(), key=lambda kv: kv[1][0]):
        us = [r[uuid][3] for r in reads if uuid in r and r[uuid][3] is not None]
        g.append([round(sum(us) / len(us), 1) if us else None, used, total])
    apps = []
    for l in sh(["nvidia-smi", "--query-compute-apps=pid,gpu_uuid,used_memory", "--format=csv,noheader,nounits"]).splitlines():
        f = [x.strip() for x in l.split(",")]
        if len(f) >= 3 and f[1] in last:
            apps.append((f[0], last[f[1]][0], num(f[2])))
    cl = cmdlines([p for p, _, _ in apps])
    p = [[int(pid), cl.get(pid, ("?", ""))[0], idx, mem, cl.get(pid, ("?", ""))[1][:300]] for pid, idx, mem in apps]
    rec = {"t": t, "g": g, "p": p, "o": ollama(), "j": job_files(a.job_dir), "m": host_mem()}
    out = os.path.expanduser(a.out.replace("YYYY-MM", t[:7]))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
