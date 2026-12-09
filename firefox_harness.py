#!/usr/bin/env python3
"""
Firefox ULTRA Memory Browser Control & 110-Tab Stress Benchmark Harness.

Features:
- Pure-stdlib Marionette TCP client (works against any Firefox build/worktree)
- Launches local multi-origin workload_proxy.py for 100+ distinct Fission sites
- Measures exact macOS kernel phys_footprint & RSS across the entire process tree
  via libSystem proc_pid_rusage(RUSAGE_INFO_V4)
- Captures in-browser ChromeUtils.requestProcInfo() and full about:memory .json.gz dumps
- Tests tab-switch wake latency, state preservation, BFCache back-navigation,
  and crash-free stability across all 7 archetypes.
"""

import argparse
import ctypes
import gzip
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path


# ---------------------------------------------------------------------------
# Exact macOS kernel memory measurement via proc_pid_rusage (RUSAGE_INFO_V4)
# ---------------------------------------------------------------------------

RUSAGE_INFO_V4 = 4


class RusageInfoV4(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
        ("ri_child_user_time", ctypes.c_uint64),
        ("ri_child_system_time", ctypes.c_uint64),
        ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_child_interrupt_wkups", ctypes.c_uint64),
        ("ri_child_pageins", ctypes.c_uint64),
        ("ri_child_elapsed_abstime", ctypes.c_uint64),
        ("ri_diskio_bytesread", ctypes.c_uint64),
        ("ri_diskio_byteswritten", ctypes.c_uint64),
        ("ri_cpu_time_qos_default", ctypes.c_uint64),
        ("ri_cpu_time_qos_maintenance", ctypes.c_uint64),
        ("ri_cpu_time_qos_background", ctypes.c_uint64),
        ("ri_cpu_time_qos_utility", ctypes.c_uint64),
        ("ri_cpu_time_qos_legacy", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_initiated", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_interactive", ctypes.c_uint64),
        ("ri_billed_system_time", ctypes.c_uint64),
        ("ri_serviced_system_time", ctypes.c_uint64),
        ("ri_logical_writes", ctypes.c_uint64),
        ("ri_lifetime_max_phys_footprint", ctypes.c_uint64),
        ("ri_instructions", ctypes.c_uint64),
        ("ri_cycles", ctypes.c_uint64),
        ("ri_billed_energy", ctypes.c_uint64),
        ("ri_serviced_energy", ctypes.c_uint64),
        ("ri_interval_max_phys_footprint", ctypes.c_uint64),
        ("ri_runnable_time", ctypes.c_uint64),
    ]


_LIBSYSTEM = None
if sys.platform == "darwin":
    _LIBSYSTEM = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    _LIBSYSTEM.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _LIBSYSTEM.proc_pid_rusage.restype = ctypes.c_int


def get_process_tree_pids(root_pid: int) -> list[tuple[int, int, int, str]]:
    """Return list of (pid, ppid, rss_kb, args) for root_pid and all descendants."""
    out = subprocess.check_output(
        ["ps", "-axo", "pid=,ppid=,rss=,args="],
        text=True,
        errors="replace",
    )
    children_map: dict[int, list[int]] = defaultdict(list)
    info: dict[int, tuple[int, int, str]] = {}
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss_kb = int(parts[2])
        except ValueError:
            continue
        cmd = parts[3]
        children_map[ppid].append(pid)
        info[pid] = (ppid, rss_kb, cmd)

    result = []
    stack = [root_pid]
    seen = set()
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in info:
            continue
        seen.add(cur)
        ppid, rss_kb, cmd = info[cur]
        result.append((cur, ppid, rss_kb, cmd))
        stack.extend(children_map.get(cur, []))
    return result


def classify_process(pid: int, root_pid: int, cmd: str) -> str:
    if pid == root_pid:
        return "parent"
    tokens = cmd.split()
    if tokens:
        last = tokens[-1]
        if last in ("tab", "rdd", "utility", "gpu", "gmplugin", "vr", "forkserver"):
            return last
    for kind in ("utility", "rdd", "gpu", "gmplugin", "tab"):
        if f" {kind}" in cmd:
            return kind
    return "child"


def snapshot_os_memory(root_pid: int) -> dict:
    """Measure kernel phys_footprint and RSS for every process in the Firefox tree."""
    procs = get_process_tree_pids(root_pid)
    total_phys = 0
    total_rss = 0
    total_wired = 0
    by_type = defaultdict(lambda: {"count": 0, "phys_bytes": 0, "rss_bytes": 0})
    per_proc = []

    for pid, ppid, rss_kb, cmd in procs:
        ptype = classify_process(pid, root_pid, cmd)
        rss_bytes = rss_kb * 1024
        phys_bytes = rss_bytes
        wired_bytes = 0
        max_phys_bytes = 0
        if _LIBSYSTEM is not None:
            ri = RusageInfoV4()
            if _LIBSYSTEM.proc_pid_rusage(pid, RUSAGE_INFO_V4, ctypes.byref(ri)) == 0:
                phys_bytes = int(ri.ri_phys_footprint)
                rss_bytes = int(ri.ri_resident_size)
                wired_bytes = int(ri.ri_wired_size)
                max_phys_bytes = int(ri.ri_lifetime_max_phys_footprint)

        total_phys += phys_bytes
        total_rss += rss_bytes
        total_wired += wired_bytes
        by_type[ptype]["count"] += 1
        by_type[ptype]["phys_bytes"] += phys_bytes
        by_type[ptype]["rss_bytes"] += rss_bytes
        per_proc.append({
            "pid": pid,
            "type": ptype,
            "phys_mb": round(phys_bytes / (1024 * 1024), 2),
            "rss_mb": round(rss_bytes / (1024 * 1024), 2),
            "max_phys_mb": round(max_phys_bytes / (1024 * 1024), 2),
        })

    by_type_summary = {
        k: {
            "count": v["count"],
            "phys_mb": round(v["phys_bytes"] / (1024 * 1024), 2),
            "rss_mb": round(v["rss_bytes"] / (1024 * 1024), 2),
        }
        for k, v in sorted(by_type.items())
    }

    return {
        "timestamp": time.time(),
        "process_count": len(procs),
        "total_phys_bytes": total_phys,
        "total_phys_gib": round(total_phys / (1024 ** 3), 3),
        "total_rss_bytes": total_rss,
        "total_rss_gib": round(total_rss / (1024 ** 3), 3),
        "total_wired_mb": round(total_wired / (1024 * 1024), 2),
        "by_type": by_type_summary,
        "top_processes": sorted(per_proc, key=lambda x: x["phys_mb"], reverse=True)[:15],
    }


# ---------------------------------------------------------------------------
# Pure-stdlib Marionette TCP Client
# ---------------------------------------------------------------------------

class MarionetteError(RuntimeError):
    pass


class MarionetteClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 2828, timeout: float = 300.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.buf = bytearray()
        self.msg_id = 0

    def connect(self, deadline: float = 45.0):
        end = time.monotonic() + deadline
        last_err = None
        while time.monotonic() < end:
            try:
                s = socket.create_connection((self.host, self.port), timeout=self.timeout)
                s.settimeout(self.timeout)
                self.sock = s
                hello = self._recv_packet()
                if "marionetteProtocol" not in hello:
                    raise MarionetteError(f"Unexpected Marionette greeting: {hello}")
                return hello
            except OSError as e:
                last_err = e
                time.sleep(0.25)
        raise MarionetteError(f"Timed out connecting to Marionette on {self.host}:{self.port}: {last_err}")

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _recv_exact(self, n: int) -> bytes:
        assert self.sock is not None
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise MarionetteError("Marionette socket closed unexpectedly")
            self.buf.extend(chunk)
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def _recv_packet(self):
        assert self.sock is not None
        while True:
            colon = self.buf.find(b":")
            if colon != -1:
                length = int(self.buf[:colon].decode("ascii"))
                del self.buf[: colon + 1]
                payload = self._recv_exact(length)
                return json.loads(payload.decode("utf-8"))
            chunk = self.sock.recv(65536)
            if not chunk:
                raise MarionetteError("Marionette socket closed while reading header")
            self.buf.extend(chunk)

    def send(self, command: str, params: dict | None = None):
        assert self.sock is not None
        self.msg_id += 1
        mid = self.msg_id
        body = json.dumps([0, mid, command, params or {}]).encode("utf-8")
        packet = f"{len(body)}:".encode("ascii") + body
        self.sock.sendall(packet)
        while True:
            resp = self._recv_packet()
            if isinstance(resp, list) and len(resp) == 4 and resp[0] == 1 and resp[1] == mid:
                err, res = resp[2], resp[3]
                if err is not None:
                    raise MarionetteError(f"Marionette error in {command}: {err}")
                return res

    def new_session(self):
        return self.send("WebDriver:NewSession", {"capabilities": {}})

    def set_context(self, ctx: str):
        return self.send("Marionette:SetContext", {"value": ctx})

    def execute_chrome_async(self, body: str, args: list | None = None, timeout_ms: int = 300000):
        self.send("WebDriver:SetTimeouts", {"script": timeout_ms})
        wrapped = (
            "const __resolve = arguments[arguments.length - 1];\n"
            "const __args = Array.prototype.slice.call(arguments, 0, -1);\n"
            "(async () => {\n"
            + body
            + "\n})().then(v => __resolve({ok: true, value: v}), "
              "e => __resolve({ok: false, error: String(e), stack: e && e.stack ? String(e.stack) : ''}));"
        )
        res = self.send(
            "WebDriver:ExecuteAsyncScript",
            {"script": wrapped, "args": args or [], "newSandbox": False},
        )
        val = res.get("value") if isinstance(res, dict) else res
        if isinstance(val, dict) and not val.get("ok", True):
            raise MarionetteError(f"Chrome script failed: {val.get('error')}\n{val.get('stack')}")
        return val.get("value") if isinstance(val, dict) and "value" in val else val


# ---------------------------------------------------------------------------
# about:memory JSON.gz parser
# ---------------------------------------------------------------------------

def parse_about_memory_gz(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        data = json.load(f)

    totals = defaultdict(int)
    per_proc_explicit = defaultdict(int)
    per_proc_unclassified = defaultdict(int)
    proc_names = set()

    for r in data.get("reports", []):
        proc = r.get("process", "unknown")
        proc_names.add(proc)
        p = r.get("path", "")
        amt = int(r.get("amount", 0))
        kind = r.get("kind", 0)  # 0=NONHEAP, 1=HEAP, 2=OTHER

        if p == "resident-phys-footprint":
            totals["resident_phys_footprint"] += amt
        elif p == "resident":
            totals["resident"] += amt
        elif p == "heap-allocated":
            totals["heap_allocated"] += amt
        elif p == "heap-overhead/bin-unused":
            totals["heap_overhead_bin_unused"] += amt
        elif p == "heap-overhead/page-cache":
            totals["heap_overhead_page_cache"] += amt
        elif p == "heap-overhead/bookkeeping":
            totals["heap_overhead_bookkeeping"] += amt
        elif p.startswith("explicit/"):
            if kind == 1:  # KIND_HEAP
                per_proc_explicit[proc] += amt
            if p.startswith("explicit/window-objects/"):
                totals["explicit_window_objects"] += amt
                if "/js-realm(" in p or "/js-compartment(" in p or "/js-zone(" in p:
                    totals["explicit_window_js"] += amt
                elif "/dom/" in p:
                    totals["explicit_window_dom"] += amt
                elif "/layout/" in p:
                    totals["explicit_window_layout"] += amt
                elif "/style-sheets" in p:
                    totals["explicit_window_style"] += amt
            elif p.startswith("explicit/js-non-window/"):
                totals["explicit_js_non_window"] += amt
            elif p.startswith("explicit/images/"):
                totals["explicit_images"] += amt
            elif p.startswith("explicit/gfx/"):
                totals["explicit_gfx"] += amt
            elif p.startswith("explicit/layout/"):
                totals["explicit_layout_shared"] += amt
            elif p.startswith("explicit/media/"):
                totals["explicit_media"] += amt
            elif p.startswith("explicit/heap-overhead/"):
                totals["explicit_heap_overhead"] += amt
            elif p.startswith("explicit/dom/"):
                totals["explicit_dom_other"] += amt
            elif p.startswith("explicit/cold-memory/"):
                totals["explicit_cold_memory"] += amt

    # Compute heap-unclassified across processes
    heap_alloc_per_proc = defaultdict(int)
    for r in data.get("reports", []):
        if r.get("path") == "heap-allocated":
            heap_alloc_per_proc[r.get("process", "unknown")] = int(r.get("amount", 0))
    for proc, halloc in heap_alloc_per_proc.items():
        unclass = max(0, halloc - per_proc_explicit.get(proc, 0))
        per_proc_unclassified[proc] = unclass
        totals["heap_unclassified"] += unclass

    return {
        "reported_processes": len(proc_names),
        "mb": {k: round(v / (1024 * 1024), 2) for k, v in sorted(totals.items())},
    }


# ---------------------------------------------------------------------------
# Main benchmark runner
# ---------------------------------------------------------------------------

def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_profile_prefs(profile_dir: Path, proxy_port: int, marionette_port: int, extra_prefs: dict):
    prefs = {
        "marionette.port": marionette_port,
        "network.proxy.type": 1,
        "network.proxy.http": "127.0.0.1",
        "network.proxy.http_port": proxy_port,
        "network.proxy.ssl": "127.0.0.1",
        "network.proxy.ssl_port": proxy_port,
        "network.proxy.no_proxies_on": "",
        "network.proxy.allow_hijacking_localhost": True,
        "browser.shell.checkDefaultBrowser": False,
        "browser.tabs.warnOnClose": False,
        "browser.sessionstore.resume_from_crash": False,
        "browser.startup.page": 0,
        "browser.startup.homepage": "about:blank",
        "browser.startup.homepage_override.mstone": "ignore",
        "browser.newtabpage.enabled": False,
        "datareporting.policy.dataSubmissionEnabled": False,
        "toolkit.telemetry.enabled": False,
        "toolkit.telemetry.unified": False,
        "app.update.enabled": False,
        "app.update.auto": False,
        "extensions.update.enabled": False,
        "extensions.autoDisableScopes": 15,
        "extensions.enabledScopes": 0,
        "dom.disable_open_during_load": False,
        "dom.max_script_run_time": 60,
        "media.autoplay.default": 0,
        "toolkit.asyncshutdown.crash_timeout": 15000,
    }
    prefs.update(extra_prefs)
    lines = []
    for k, v in sorted(prefs.items()):
        lines.append(f'user_pref({json.dumps(k)}, {json.dumps(v)});')
    (profile_dir / "user.js").write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_pref_value(raw: str):
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        return raw


def run_benchmark(args) -> dict:
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    proxy_port = pick_free_port()
    marionette_port = pick_free_port()
    profile_dir = Path(tempfile.mkdtemp(prefix="ff-ultra-profile-"))

    extra_prefs = {}
    for item in args.setpref or []:
        k, v = item.split("=", 1)
        extra_prefs[k.strip()] = parse_pref_value(v.strip())
    write_profile_prefs(profile_dir, proxy_port, marionette_port, extra_prefs)

    # Start local multi-origin workload proxy
    proxy_script = Path(__file__).parent / "workload_proxy.py"
    proxy_log = open(out_dir / "proxy.log", "w")
    proxy_proc = subprocess.Popen(
        [sys.executable, str(proxy_script), "--host", "127.0.0.1", "--port", str(proxy_port)],
        stdout=proxy_log,
        stderr=subprocess.STDOUT,
    )

    # Wait for proxy port
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)

    ff_log = open(out_dir / "firefox.log", "w")
    ff_cmd = [
        str(Path(args.binary).resolve()),
        "--no-remote",
        "-profile",
        str(profile_dir),
        "--marionette",
    ]
    if not args.no_headless:
        ff_cmd.append("--headless")

    env = os.environ.copy()
    env["MOZ_NO_REMOTE"] = "1"
    env["MOZ_REMOTE_ALLOW_SYSTEM_ACCESS"] = "1"

    print(f"[harness] Launching Firefox: {' '.join(ff_cmd)}", flush=True)
    ff_proc = subprocess.Popen(ff_cmd, stdout=ff_log, stderr=subprocess.STDOUT, env=env)
    client = MarionetteClient(port=marionette_port, timeout=600.0)

    report = {
        "label": args.label,
        "binary": str(Path(args.binary).resolve()),
        "tab_count": args.tabs,
        "scale": args.scale,
        "setpref": extra_prefs,
        "stages": {},
        "verification": {},
        "crashes": 0,
    }

    try:
        client.connect(deadline=60.0)
        client.new_session()
        client.set_context("chrome")

        # Import manifest from local proxy
        sys.path.insert(0, str(Path(__file__).parent))
        import workload_proxy
        manifest = workload_proxy.build_workload_manifest(intensity=args.scale)[: args.tabs]

        # Capture startup baseline
        time.sleep(2.0)
        report["stages"]["startup"] = snapshot_os_memory(ff_proc.pid)
        print(
            f"[harness] Startup: {report['stages']['startup']['process_count']} procs, "
            f"phys={report['stages']['startup']['total_phys_gib']} GiB, "
            f"rss={report['stages']['startup']['total_rss_gib']} GiB",
            flush=True,
        )

        # Open tabs in controlled waves (4 concurrent tabs per wave) so each renders cleanly
        t_load_start = time.monotonic()
        batch_size = args.batch_size
        opened_total = 0

        open_batch_js = """
        const batch = __args[0];
        const activateEach = __args[1];
        const win = Services.wm.getMostRecentWindow("navigator:browser");
        const gBrowser = win.gBrowser;

        function waitForBrowserLoad(browser, timeoutMs = 25000) {
          return new Promise(resolve => {
            let done = false;
            const finish = (ok) => {
              if (done) return;
              done = true;
              clearTimeout(timer);
              try { browser.removeProgressListener(listener); } catch (e) {}
              resolve(ok);
            };
            const timer = win.setTimeout(() => finish(false), timeoutMs);
            const listener = {
              QueryInterface: ChromeUtils.generateQI([
                "nsIWebProgressListener",
                "nsISupportsWeakReference",
              ]),
              onStateChange(wp, req, flags, status) {
                if (
                  wp.isTopLevel &&
                  (flags & Ci.nsIWebProgressListener.STATE_STOP) &&
                  (flags & Ci.nsIWebProgressListener.STATE_IS_NETWORK)
                ) {
                  finish(true);
                }
              },
            };
            browser.addProgressListener(listener);
          });
        }

        const results = [];
        const created = [];
        for (const item of batch) {
          const tab = gBrowser.addTab(item.url, {
            triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal(),
            skipAnimation: true,
          });
          created.push({ item, tab, loadPromise: waitForBrowserLoad(tab.linkedBrowser) });
        }

        for (const entry of created) {
          if (activateEach) {
            gBrowser.selectedTab = entry.tab;
          }
          const ok = await entry.loadPromise;
          // Give page scripts/decode/layout a brief tick to paint while visible
          await new Promise(r => win.setTimeout(r, 120));

          // Perform multi-hop BFCache navigations on bfcache tabs
          if (entry.item.hops && entry.item.hops.length) {
            gBrowser.selectedTab = entry.tab;
            for (const hopUrl of entry.item.hops) {
              const p = waitForBrowserLoad(entry.tab.linkedBrowser);
              entry.tab.linkedBrowser.loadURI(Services.io.newURI(hopUrl), {
                triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal(),
              });
              await p;
              await new Promise(r => win.setTimeout(r, 180));
            }
          }
          results.push({ id: entry.item.id, ok });
        }
        return { opened: results.length, totalTabs: gBrowser.tabs.length };
        """

        for start in range(0, len(manifest), batch_size):
            batch = manifest[start : start + batch_size]
            res = client.execute_chrome_async(open_batch_js, [batch, True], timeout_ms=240000)
            opened_total += res["opened"]
            if opened_total % 20 == 0 or opened_total == len(manifest):
                snap = snapshot_os_memory(ff_proc.pid)
                print(
                    f"[harness] Loaded {opened_total}/{len(manifest)} tabs: "
                    f"{snap['process_count']} procs, phys={snap['total_phys_gib']} GiB, "
                    f"rss={snap['total_rss_gib']} GiB",
                    flush=True,
                )

        report["load_elapsed_sec"] = round(time.monotonic() - t_load_start, 2)

        def collect_browser_proc_info():
            js = """
            const info = await ChromeUtils.requestProcInfo();
            const children = (info.children || []).map(c => ({
              pid: c.pid,
              type: c.type,
              origin: c.origin || "",
              residentSetSize: c.residentSetSize || 0,
              threads: (c.threads || []).length,
              windows: (c.windows || []).length,
            }));
            return {
              parentPid: info.pid,
              parentRSS: info.residentSetSize || 0,
              childCount: children.length,
              children,
            };
            """
            return client.execute_chrome_async(js, [], timeout_ms=60000)

        def dump_about_memory(tag: str) -> dict:
            gz_path = out_dir / f"about-memory-{tag}.json.gz"
            js = """
            const path = __args[0];
            const dumper = Cc["@mozilla.org/memory-info-dumper;1"].getService(Ci.nsIMemoryInfoDumper);
            await new Promise((resolve, reject) => {
              dumper.dumpMemoryReportsToNamedFile(path, () => resolve(true), null, false, false);
            });
            return true;
            """
            client.execute_chrome_async(js, [str(gz_path)], timeout_ms=240000)
            return parse_about_memory_gz(gz_path)

        # Stage 1: Peak right after loading all tabs
        time.sleep(3.0)
        report["stages"]["peak_loaded"] = snapshot_os_memory(ff_proc.pid)
        report["stages"]["peak_loaded"]["proc_info_summary"] = {
            "child_count": collect_browser_proc_info()["childCount"]
        }
        print(
            f"[harness] Stage peak_loaded: {report['stages']['peak_loaded']['process_count']} procs, "
            f"phys={report['stages']['peak_loaded']['total_phys_gib']} GiB, "
            f"rss={report['stages']['peak_loaded']['total_rss_gib']} GiB",
            flush=True,
        )
        if args.dump_memory:
            report["stages"]["peak_loaded"]["about_memory"] = dump_about_memory("peak")

        # Stage 2: Background settle 20s (L1 Shed-Transient window)
        if args.settle_l1 > 0:
            print(f"[harness] Settling {args.settle_l1}s for L1 background phase...", flush=True)
            time.sleep(args.settle_l1)
            report["stages"]["settle_l1"] = snapshot_os_memory(ff_proc.pid)
            print(
                f"[harness] Stage settle_l1: {report['stages']['settle_l1']['process_count']} procs, "
                f"phys={report['stages']['settle_l1']['total_phys_gib']} GiB, "
                f"rss={report['stages']['settle_l1']['total_rss_gib']} GiB",
                flush=True,
            )

        # Stage 3: Deep idle settle (L2/L3 hibernation, GC/CC, RDD/Utility idle shutdown)
        if args.settle_l2 > 0:
            print(f"[harness] Settling {args.settle_l2}s for L2/L3 idle phase...", flush=True)
            time.sleep(args.settle_l2)
            report["stages"]["settle_l2"] = snapshot_os_memory(ff_proc.pid)
            print(
                f"[harness] Stage settle_l2: {report['stages']['settle_l2']['process_count']} procs, "
                f"phys={report['stages']['settle_l2']['total_phys_gib']} GiB, "
                f"rss={report['stages']['settle_l2']['total_rss_gib']} GiB",
                flush=True,
            )
            if args.dump_memory:
                report["stages"]["settle_l2"]["about_memory"] = dump_about_memory("settle_l2")

        # Stage 4: Verification — wake up sample background tabs, check state & latency, test BFCache back
        verify_js = """
        const win = Services.wm.getMostRecentWindow("navigator:browser");
        const gBrowser = win.gBrowser;
        const tabs = Array.from(gBrowser.tabs);
        const totalTabs = tabs.length;
        // Sample indices spread across SPA, Gallery, Docs, Compute, Portal, BFCache, Media
        const sampleIndices = [1, 10, 28, 48, 63, 78, 92, 102].filter(i => i < totalTabs);
        const checks = [];

        for (const idx of sampleIndices) {
          const tab = tabs[idx];
          const t0 = performance.now();
          gBrowser.selectedTab = tab;
          await new Promise(r => win.requestAnimationFrame(() => win.requestAnimationFrame(r)));
          const wakeMs = Math.round((performance.now() - t0) * 100) / 100;
          const b = tab.linkedBrowser;
          const crashed = tab.hasAttribute("crashed");
          const discarded = tab.hasAttribute("pending") || !b.browsingContext;
          let title = tab.label || "";
          let uri = b.currentURI ? b.currentURI.spec : "";
          checks.push({ idx, title, uri, wakeMs, crashed, discarded });
        }

        // Test BFCache back navigation on the first bfcache tab if present
        let bfBackOk = null;
        const bfTab = tabs.find(t => t.linkedBrowser?.currentURI?.spec?.includes("/bf?"));
        if (bfTab) {
          gBrowser.selectedTab = bfTab;
          const beforeUri = bfTab.linkedBrowser.currentURI.spec;
          if (bfTab.linkedBrowser.canGoBack) {
            bfTab.linkedBrowser.goBack();
            await new Promise(r => win.setTimeout(r, 800));
            const afterUri = bfTab.linkedBrowser.currentURI.spec;
            bfBackOk = (afterUri !== beforeUri && afterUri.includes("hop=2"));
          } else {
            bfBackOk = false;
          }
        }

        const crashedTabs = tabs.filter(t => t.hasAttribute("crashed")).length;
        return { totalTabs, crashedTabs, checks, bfBackOk };
        """
        report["verification"] = client.execute_chrome_async(verify_js, [], timeout_ms=120000)
        report["crashes"] = report["verification"].get("crashedTabs", 0)

        # Stage 5: Optional minimize-memory-usage comparison
        if args.run_minimize:
            min_js = """
            const mgr = Cc["@mozilla.org/memory-reporter-manager;1"].getService(Ci.nsIMemoryReporterManager);
            await new Promise(resolve => mgr.minimizeMemoryUsage(() => resolve(true)));
            return true;
            """
            client.execute_chrome_async(min_js, [], timeout_ms=120000)
            time.sleep(3.0)
            report["stages"]["after_minimize"] = snapshot_os_memory(ff_proc.pid)
            print(
                f"[harness] Stage after_minimize: {report['stages']['after_minimize']['process_count']} procs, "
                f"phys={report['stages']['after_minimize']['total_phys_gib']} GiB, "
                f"rss={report['stages']['after_minimize']['total_rss_gib']} GiB",
                flush=True,
            )

        # Clean quit
        try:
            client.send("Marionette:Quit", {})
        except Exception:
            pass
    finally:
        client.close()
        if ff_proc.poll() is None:
            ff_proc.terminate()
            try:
                ff_proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                ff_proc.kill()
        if proxy_proc.poll() is None:
            proxy_proc.terminate()
            try:
                proxy_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy_proc.kill()
        ff_log.close()
        proxy_log.close()
        shutil.rmtree(profile_dir, ignore_errors=True)

    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"[harness] Saved report to {summary_path}", flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description="Firefox ULTRA Memory 110-Tab Stress Harness")
    parser.add_argument("--binary", required=True, help="Path to Nightly.app/Contents/MacOS/firefox")
    parser.add_argument("--label", default="run", help="Benchmark run label")
    parser.add_argument("--output-dir", required=True, help="Directory for logs & reports")
    parser.add_argument("--tabs", type=int, default=110, help="Number of diverse tabs to open")
    parser.add_argument("--scale", type=float, default=1.0, help="Payload intensity multiplier")
    parser.add_argument("--batch-size", type=int, default=4, help="Concurrent tabs opened per wave")
    parser.add_argument("--settle-l1", type=int, default=20, help="Seconds to wait for L1 settle")
    parser.add_argument("--settle-l2", type=int, default=65, help="Seconds to wait for L2/L3 settle")
    parser.add_argument("--dump-memory", action="store_true", help="Dump full about:memory .json.gz")
    parser.add_argument("--run-minimize", action="store_true", help="Also measure after minimizeMemoryUsage")
    parser.add_argument("--no-headless", action="store_true", help="Run with visible macOS GUI window")
    parser.add_argument("--setpref", action="append", help="Extra pref key=value (repeatable)")
    args = parser.parse_args()
    run_benchmark(args)


if __name__ == "__main__":
    main()
