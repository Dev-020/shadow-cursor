"""
#018 live resource helper (baselines: internal notes).

Run from the primary tree while Shadow Cursor is running:

    python tools/live/018.py children [--seconds 60]
        Walk Shadow Cursor's process tree every 0.5 s, record each process once
        (pid, ppid, name, full cmdline, peak private MB), and flag any process
        under AGY's tree whose command line looks like an MCP server.

    python tools/live/018.py idle [--settle 15] [--seconds 60]
        Wait --settle seconds, then sample once a second for --seconds:
        CPU % of all cores for the whole tree, private/RSS memory per process
        and in total, and process count (note 11's method).

    python tools/live/018.py compare <file>
        Print one run's figures beside note 11's numbers.

It only reads: it never kills, suspends, or signals any process, and never
touches %LOCALAPPDATA%\\ShadowCursor.
"""
import argparse
import datetime
import json
import os
import sys
import time

import psutil

BS = "\\"
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
MCP_TOKENS = ("mcp", "npx", "uvx", "node", "server")

# Hard-coded baselines from internal notes:
# - Lines 26-35 (2026-09-17, both engines resident, 12 logical CPUs, 60 s idle):
#   - Line 30: python src/main.py: CPU avg 1.73% / peak 3.08%, private 89 MB, RSS 153 MB
#   - Line 35: Total (10 processes): CPU avg 1.87% / peak 4.57%, private ~749 MB, RSS ~689 MB
# - Lines 52-55 (2026-09-18, #018 AC #1 repaint change, 60 s idle after 15 s settle):
#   - Line 54: before (adaf254): main process avg 2.116%, peak 3.517%, RSS 101.7 MB, engine children 2
#   - Line 55: after (291049c): main process avg 0.144%, peak 0.392%, RSS 98.9 MB, engine children 2
# - Lines 62-63 (2026-09-18, warm user instance, 60 s idle):
#   - Line 63: main process avg 0.198%, peak 1.175%
NOTE_11_BASELINES = {
    "2026-09-17_total": {
        "label": "Note 11 (2026-09-17, lines 26-35, total 10 procs)",
        "cpu_avg_pct": 1.87,
        "cpu_peak_pct": 4.57,
        "private_mb": 749.0,
        "rss_mb": 689.0,
        "process_count": 10,
    },
    "2026-09-17_main": {
        "label": "Note 11 (2026-09-17, line 30, main proc)",
        "cpu_avg_pct": 1.73,
        "cpu_peak_pct": 3.08,
        "private_mb": 89.0,
        "rss_mb": 153.0,
    },
    "2026-09-18_after": {
        "label": "Note 11 (2026-09-18, line 55, after repaint)",
        "cpu_avg_pct": 0.144,
        "cpu_peak_pct": 0.392,
        "rss_mb": 98.9,
        "engine_children": 2,
    },
    "2026-09-18_warm": {
        "label": "Note 11 (2026-09-18, lines 62-63, warm instance)",
        "cpu_avg_pct": 0.198,
        "cpu_peak_pct": 1.175,
    },
}


def is_app_main(cmdline):
    """True for a python.exe/pythonw.exe command line running src/main.py."""
    if not cmdline:
        return False
    exe = os.path.basename(cmdline[0]).lower()
    if exe not in ("python.exe", "pythonw.exe"):
        return False
    return any(arg.replace(BS, "/").endswith("src/main.py") for arg in cmdline[1:])


def is_app_process(name, cmdline):
    """True for ShadowCursor.exe or python(w).exe running src/main.py."""
    if (name or "").lower() == "shadowcursor.exe":
        return True
    if cmdline and os.path.basename(cmdline[0]).lower() == "shadowcursor.exe":
        return True
    return is_app_main(cmdline or [])


def is_agy_process(name, cmdline):
    """True for an AGY CLI process (agy or agy.exe)."""
    if (name or "").lower() in ("agy", "agy.exe"):
        return True
    if cmdline:
        exe = os.path.basename(cmdline[0]).lower()
        if exe in ("agy", "agy.exe"):
            return True
    return False


def is_mcp_cmdline(cmdline):
    """True if command line contains any MCP-server token."""
    if not cmdline:
        return False
    joined = " ".join(cmdline).lower()
    return any(token in joined for token in MCP_TOKENS)


def _private_bytes(mem_info):
    """Extract private memory bytes from a psutil memory_info object."""
    return getattr(mem_info, "private", getattr(mem_info, "rss", 0))


def _safe_read_proc(proc):
    """Read process metadata safely, returning None if it exited or denied access."""
    try:
        pid = proc.pid
        ppid = proc.ppid()
        name = proc.name() or ""
        cmdline = proc.cmdline() or []
        mem = proc.memory_info()
        private_mb = _private_bytes(mem) / (1024 * 1024)
        rss_mb = getattr(mem, "rss", 0) / (1024 * 1024)
        return {
            "proc": proc,
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "cmdline": cmdline,
            "private_mb": private_mb,
            "rss_mb": rss_mb,
        }
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def find_app_processes(procs=None):
    """Find running Shadow Cursor root processes."""
    if procs is None:
        procs = psutil.process_iter()
    roots = []
    for proc in procs:
        try:
            name = (proc.name() or "").lower()
            if name not in ("shadowcursor.exe", "python.exe", "pythonw.exe"):
                continue
            cmdline = proc.cmdline() or []
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if is_app_process(name, cmdline):
            roots.append(proc)
    return roots


def walk_process_tree(roots, procs=None):
    """
    Walk the process tree rooted at `roots` using a single snapshot `procs`.

    Returns a list of process dicts with `under_agy` and `mcp_suspect` flags.
    Processes that raise NoSuchProcess or AccessDenied mid-walk are skipped.
    """
    if procs is None:
        procs = psutil.process_iter()

    proc_by_pid = {}
    children_map = {}
    for proc in procs:
        try:
            pid = proc.pid
            ppid = proc.ppid()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        proc_by_pid[pid] = proc
        children_map.setdefault(ppid, []).append(pid)

    visited = set()
    result = []

    def _visit(pid, ancestor_is_agy):
        if pid in visited or pid not in proc_by_pid:
            return
        visited.add(pid)
        info = _safe_read_proc(proc_by_pid[pid])
        if info is None:
            return
        self_is_agy = is_agy_process(info["name"], info["cmdline"])
        under_agy = ancestor_is_agy
        mcp_suspect = under_agy and is_mcp_cmdline(info["cmdline"])
        entry = {
            "proc": info["proc"],
            "pid": pid,
            "ppid": info["ppid"],
            "name": info["name"],
            "cmdline": info["cmdline"],
            "private_mb": info["private_mb"],
            "rss_mb": info["rss_mb"],
            "under_agy": under_agy,
            "mcp_suspect": mcp_suspect,
        }
        result.append(entry)
        next_agy = ancestor_is_agy or self_is_agy
        for child_pid in children_map.get(pid, []):
            _visit(child_pid, next_agy)

    for root in roots:
        try:
            root_pid = root.pid
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if root_pid not in proc_by_pid:
            proc_by_pid[root_pid] = root
        _visit(root_pid, False)

    return result


def _write_json(prefix, payload, out_dir=OUT_DIR):
    """Write JSON report to out_dir/018_<prefix>_<timestamp>.json."""
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"018_{prefix}_{stamp}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return path


def collect_children(seconds=60.0, interval=0.5, out_dir=OUT_DIR, find_roots=None):
    """Walk Shadow Cursor's process tree every `interval` s for `seconds`."""
    get_roots = find_roots or find_app_processes
    roots = get_roots()
    if not roots:
        print("No Shadow Cursor process running (ShadowCursor.exe or python running src/main.py).")
        return 1

    seen = {}
    samples = 0
    deadline = time.monotonic() + seconds

    while True:
        current_roots = get_roots() or roots
        tree = walk_process_tree(current_roots)
        samples += 1
        for entry in tree:
            pid = entry["pid"]
            if pid not in seen:
                seen[pid] = {
                    "pid": pid,
                    "ppid": entry["ppid"],
                    "name": entry["name"],
                    "cmdline": entry["cmdline"],
                    "peak_private_mb": round(entry["private_mb"], 2),
                    "under_agy": entry["under_agy"],
                    "mcp_suspect": entry["mcp_suspect"],
                }
            else:
                rec = seen[pid]
                if entry["private_mb"] > rec["peak_private_mb"]:
                    rec["peak_private_mb"] = round(entry["private_mb"], 2)
                rec["under_agy"] = rec["under_agy"] or entry["under_agy"]
                rec["mcp_suspect"] = rec["mcp_suspect"] or entry["mcp_suspect"]

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    processes = sorted(seen.values(), key=lambda r: r["pid"])
    mcp_suspects = [r for r in processes if r["mcp_suspect"]]
    root_summaries = []
    for r in roots:
        try:
            root_summaries.append({"pid": r.pid, "name": r.name(), "cmdline": r.cmdline()})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    payload = {
        "command": "children",
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "duration_seconds": seconds,
        "interval_seconds": interval,
        "samples": samples,
        "roots": root_summaries,
        "processes": processes,
        "mcp_suspects": mcp_suspects,
    }
    out_path = _write_json("children", payload, out_dir=out_dir)

    print(f"Sampled {samples}x over {seconds:.1f}s; {len(processes)} unique process(es), {len(mcp_suspects)} MCP suspect(s).")
    print(f"{'PID':>7} {'PPID':>7} {'PEAK MB':>8} {'MCP':>4}  {'NAME':<20} CMDLINE")
    for rec in processes:
        flag = "YES" if rec["mcp_suspect"] else "-"
        cmd = " ".join(rec["cmdline"])
        if len(cmd) > 90:
            cmd = cmd[:87] + "..."
        print(f"{rec['pid']:>7} {rec['ppid']:>7} {rec['peak_private_mb']:>8.1f} {flag:>4}  {rec['name']:<20} {cmd}")
    print(f"Wrote {out_path}")
    return 0


def collect_idle(settle=15.0, seconds=60.0, out_dir=OUT_DIR, find_roots=None):
    """Note 11's idle method: wait `settle` s, then sample once/s for `seconds`."""
    get_roots = find_roots or find_app_processes
    roots = get_roots()
    if not roots:
        print("No Shadow Cursor process running (ShadowCursor.exe or python running src/main.py).")
        return 1

    logical_cpus = psutil.cpu_count(logical=True) or 1
    if settle > 0:
        print(f"Settling for {settle:.0f}s...")
        time.sleep(settle)

    proc_cache = {}
    # Prime cpu_percent on the current tree before the first 1-second interval.
    for entry in walk_process_tree(find_app_processes() or roots):
        pid = entry["pid"]
        proc_cache[pid] = entry["proc"]
        try:
            entry["proc"].cpu_percent(interval=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    tree_cpu_samples = []
    proc_stats = {}
    proc_counts = []
    n_samples = max(1, int(round(seconds)))

    for _ in range(n_samples):
        time.sleep(1.0)
        current_roots = find_app_processes() or roots
        tree = walk_process_tree(current_roots)
        proc_counts.append(len(tree))
        sample_cpu = 0.0

        for entry in tree:
            pid = entry["pid"]
            cached = proc_cache.get(pid)
            if cached is None:
                cached = entry["proc"]
                proc_cache[pid] = cached
            try:
                cpu = cached.cpu_percent(interval=None) / logical_cpus
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                cpu = 0.0
            sample_cpu += cpu

            st = proc_stats.setdefault(
                pid,
                {
                    "pid": pid,
                    "ppid": entry["ppid"],
                    "name": entry["name"],
                    "cmdline": entry["cmdline"],
                    "cpu_samples": [],
                    "private_samples": [],
                    "rss_samples": [],
                },
            )
            st["cpu_samples"].append(cpu)
            st["private_samples"].append(entry["private_mb"])
            st["rss_samples"].append(entry["rss_mb"])

        tree_cpu_samples.append(sample_cpu)

    processes = []
    for st in sorted(proc_stats.values(), key=lambda s: s["pid"]):
        cpus = st["cpu_samples"]
        privs = st["private_samples"]
        rsss = st["rss_samples"]
        processes.append(
            {
                "pid": st["pid"],
                "ppid": st["ppid"],
                "name": st["name"],
                "cmdline": st["cmdline"],
                "cpu_avg_pct": round(sum(cpus) / len(cpus), 3),
                "cpu_peak_pct": round(max(cpus), 3),
                "private_mb": round(sum(privs) / len(privs), 1),
                "rss_mb": round(sum(rsss) / len(rsss), 1),
            }
        )

    tree_cpu_avg = round(sum(tree_cpu_samples) / len(tree_cpu_samples), 3)
    tree_cpu_peak = round(max(tree_cpu_samples), 3)
    total_private = round(sum(p["private_mb"] for p in processes), 1)
    total_rss = round(sum(p["rss_mb"] for p in processes), 1)
    proc_count_max = max(proc_counts) if proc_counts else 0
    proc_count_typical = proc_counts[-1] if proc_counts else 0

    payload = {
        "command": "idle",
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "settle_seconds": settle,
        "duration_seconds": seconds,
        "interval_seconds": 1.0,
        "logical_cpus": logical_cpus,
        "samples": len(tree_cpu_samples),
        "tree_cpu_avg_pct": tree_cpu_avg,
        "tree_cpu_peak_pct": tree_cpu_peak,
        "total_private_mb": total_private,
        "total_rss_mb": total_rss,
        "process_count": proc_count_typical,
        "process_count_max": proc_count_max,
        "processes": processes,
    }
    out_path = _write_json("idle", payload, out_dir=out_dir)

    print(f"{logical_cpus} logical CPUs; CPU % is of all cores.")
    print("| process | CPU avg / peak | private MB | RSS MB |")
    print("|---|---|---|---|")
    for p in processes:
        label = f"`{p['name']}` (pid {p['pid']})"
        print(f"| {label} | {p['cpu_avg_pct']:.3f}% / {p['cpu_peak_pct']:.3f}% | {p['private_mb']:.1f} | {p['rss_mb']:.1f} |")
    print(f"| **Total ({proc_count_typical} processes)** | **{tree_cpu_avg:.3f}% / {tree_cpu_peak:.3f}%** | **{total_private:.1f}** | **{total_rss:.1f}** |")
    print(f"Wrote {out_path}")
    return 0


def format_compare(data):
    """Format a comparison table between an idle JSON payload and note 11."""
    lines = [
        "| source | CPU avg | CPU peak | private MB | RSS MB | processes |",
        "|---|---|---|---|---|---|",
        (
            f"| Current run ({data.get('timestamp', 'unknown')}) | "
            f"{data.get('tree_cpu_avg_pct', 0.0):.3f}% | "
            f"{data.get('tree_cpu_peak_pct', 0.0):.3f}% | "
            f"{data.get('total_private_mb', 0.0):.1f} | "
            f"{data.get('total_rss_mb', 0.0):.1f} | "
            f"{data.get('process_count', 0)} |"
        ),
    ]
    for key in ("2026-09-17_total", "2026-09-17_main", "2026-09-18_after", "2026-09-18_warm"):
        b = NOTE_11_BASELINES[key]
        priv = f"{b['private_mb']:.1f}" if "private_mb" in b else "-"
        rss = f"{b['rss_mb']:.1f}" if "rss_mb" in b else "-"
        procs = str(b["process_count"]) if "process_count" in b else "-"
        lines.append(
            f"| {b['label']} | {b['cpu_avg_pct']:.3f}% | {b['cpu_peak_pct']:.3f}% | {priv} | {rss} | {procs} |"
        )
    return "\n".join(lines)


def cmd_compare(file_path):
    """Load an idle JSON file and print it beside note 11's numbers."""
    if not os.path.isfile(file_path):
        print(f"File not found: {file_path}")
        return 1
    with open(file_path, encoding="utf-8") as f:
        data = json.load(f)
    print(format_compare(data))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description="Shadow Cursor #018 live resource helper.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_children = sub.add_parser("children", help="Walk process tree and flag AGY MCP server candidates.")
    p_children.add_argument("--seconds", type=float, default=60.0, help="Sampling duration in seconds (default 60).")

    p_idle = sub.add_parser("idle", help="Sample idle CPU, memory, and process count (note 11 method).")
    p_idle.add_argument("--settle", type=float, default=15.0, help="Settle wait in seconds (default 15).")
    p_idle.add_argument("--seconds", type=float, default=60.0, help="Sampling duration in seconds (default 60).")

    p_compare = sub.add_parser("compare", help="Compare a saved idle JSON run against note 11.")
    p_compare.add_argument("file", help="Path to an 018_idle_*.json file.")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "children":
        return collect_children(seconds=args.seconds)
    if args.subcommand == "idle":
        return collect_idle(settle=args.settle, seconds=args.seconds)
    if args.subcommand == "compare":
        return cmd_compare(args.file)
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
