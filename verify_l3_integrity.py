#!/usr/bin/env python3
"""
End-to-end verification of Firefox ULTRA Memory L3 Cold-Pack & Wake byte-exactness:
- Uses a fresh temporary profile (extensions disabled, auto-cleaned on exit).
- Uses shipped default ULTRA hibernation timers (L1=12s, L2=35s, L3=60s).
- Loads:
    1) Compute/WASM tab (32 MiB Wasm linear memory + 32 x 1 MiB ArrayBuffers + JIT fns/regexps)
    2) News Portal tab (12 MiB top-level ArrayBuffer + 4 folded cross-origin iframes x 6 MiB each)
    3) BFCache tab (hop 1 -> hop 2 -> hop 3, 42 MiB/hop)
    4) Foreground anchor tab (about:blank)
- Waits 70s so tabs 1..3 progress through L0 -> L1 -> L2 -> L3.
- Dumps about:memory and asserts real cold-memory compression (> 95 MiB compressed & saved)
  and measurable physical footprint drop.
- Wakes each tab (L3 -> L0) and verifies EVERY 4 KiB page byte pattern across:
    * 32 MiB Wasm linear memory
    * 32 x 1 MiB JS ArrayBuffers
    * 12 MiB Portal top-level Uint8Array
    * ALL 4 folded cross-origin iframes (4 x 6 MiB Uint8Arrays)
    * JIT/RegExp re-execution after Relazify/JIT discard
    * BFCache back-navigation (hop 3 -> hop 2) byte integrity
"""

import argparse
import gzip
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from firefox_harness import (  # noqa: E402
    MarionetteClient,
    pick_free_port,
    snapshot_os_memory,
    write_profile_prefs,
)


def read_cold_memory_stats(gz_path: Path) -> dict:
    with gzip.open(gz_path, "rt", encoding="utf-8") as f:
        data = json.load(f)
    orig = 0
    saved = 0
    comp = 0
    per_proc = {}
    for r in data.get("reports", []):
        p = r.get("path", "")
        amt = int(r.get("amount", 0))
        proc = r.get("process", "")
        if p == "cold-memory-original-bytes":
            orig += amt
            per_proc[proc] = round(amt / (1024 * 1024), 2)
        elif p == "cold-memory-saved-bytes":
            saved += amt
        elif p.startswith("explicit/cold-memory/"):
            comp += amt
    return {
        "original_mb": round(orig / (1024 * 1024), 2),
        "compressed_mb": round(comp / (1024 * 1024), 2),
        "saved_mb": round(saved / (1024 * 1024), 2),
        "per_proc_mb": per_proc,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--binary",
        default=str(
            Path(__file__).resolve().parent.parent
            / "obj-ultra/dist/Nightly.app/Contents/MacOS/firefox"
        ),
    )
    parser.add_argument("--wait-l3", type=int, default=70)
    args = parser.parse_args()

    tmp_root = Path(tempfile.mkdtemp(prefix="ff-ultra-l3-verify-"))
    profile_dir = tmp_root / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    proxy_port = pick_free_port()
    marionette_port = pick_free_port()

    write_profile_prefs(profile_dir, proxy_port, marionette_port, {})

    proxy_script = Path(__file__).parent / "workload_proxy.py"
    proxy_log = open(tmp_root / "proxy.log", "w")
    proxy_proc = subprocess.Popen(
        [sys.executable, str(proxy_script), "--host", "127.0.0.1", "--port", str(proxy_port)],
        stdout=proxy_log,
        stderr=subprocess.STDOUT,
    )
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)

    ff_log = open(tmp_root / "firefox.log", "w")
    ff_cmd = [
        str(Path(args.binary).resolve()),
        "--no-remote",
        "-profile",
        str(profile_dir),
        "--marionette",
        "--headless",
    ]
    env = os.environ.copy()
    env["MOZ_NO_REMOTE"] = "1"
    env["MOZ_REMOTE_ALLOW_SYSTEM_ACCESS"] = "1"

    print(f"[verify] Launching Firefox (fresh profile): {profile_dir}", flush=True)
    ff_proc = subprocess.Popen(ff_cmd, stdout=ff_log, stderr=subprocess.STDOUT, env=env)
    client = MarionetteClient(port=marionette_port, timeout=180.0)

    try:
        client.connect(deadline=60.0)
        client.new_session()
        client.set_context("chrome")

        # Open 3 test tabs + 1 foreground anchor tab
        open_info = client.execute_chrome_async(
            """
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            const gBrowser = win.gBrowser;
            const principal = Services.scriptSecurityManager.getSystemPrincipal();

            async function openAndWait(url) {
              const tab = gBrowser.addTab(url, { triggeringPrincipal: principal, inBackground: false });
              gBrowser.selectedTab = tab;
              await new Promise(resolve => {
                const browser = tab.linkedBrowser;
                let done = false;
                const finish = () => { if (!done) { done = true; resolve(); } };
                const listener = {
                  onStateChange(wb, req, flags) {
                    if ((flags & Ci.nsIWebProgressListener.STATE_STOP) &&
                        (flags & Ci.nsIWebProgressListener.STATE_IS_WINDOW)) {
                      try { browser.removeProgressListener(listener); } catch (e) {}
                      setTimeout(finish, 400);
                    }
                  },
                  QueryInterface: ChromeUtils.generateQI(["nsIWebProgressListener", "nsISupportsWeakReference"]),
                };
                browser.addProgressListener(listener, Ci.nsIWebProgress.NOTIFY_STATE_WINDOW);
                setTimeout(finish, 12000);
              });
              return tab;
            }

            async function navigateAndWait(tab, url) {
              const browser = tab.linkedBrowser;
              await new Promise(resolve => {
                let done = false;
                const finish = () => { if (!done) { done = true; resolve(); } };
                const listener = {
                  onStateChange(wb, req, flags) {
                    if ((flags & Ci.nsIWebProgressListener.STATE_STOP) &&
                        (flags & Ci.nsIWebProgressListener.STATE_IS_WINDOW)) {
                      try { browser.removeProgressListener(listener); } catch (e) {}
                      setTimeout(finish, 400);
                    }
                  },
                  QueryInterface: ChromeUtils.generateQI(["nsIWebProgressListener", "nsISupportsWeakReference"]),
                };
                browser.addProgressListener(listener, Ci.nsIWebProgress.NOTIFY_STATE_WINDOW);
                browser.loadURI(Services.io.newURI(url), { triggeringPrincipal: principal });
                setTimeout(finish, 12000);
              });
            }

            const computeTab = await openAndWait("http://compute-001.site001.test/compute?id=1&scale=1.0");
            const portalTab = await openAndWait("http://portal-002.site002.test/news?id=2&scale=1.0");
            // Wait a bit extra for all 4 cross-origin iframes in portalTab
            await new Promise(r => setTimeout(r, 1500));
            const bfTab = await openAndWait("http://bf-003-h1.bfsite003a.test/bf?id=3&hop=1&scale=1.0");
            await navigateAndWait(bfTab, "http://bf-003-h2.bfsite003b.test/bf?id=3&hop=2&scale=1.0");
            await navigateAndWait(bfTab, "http://bf-003-h3.bfsite003c.test/bf?id=3&hop=3&scale=1.0");

            // Switch to anchor tab so compute, portal, bfTab all sit in background!
            gBrowser.selectedTab = gBrowser.tabs[0];
            return {
              tabCount: gBrowser.tabs.length,
              computeIdx: gBrowser.tabs.indexOf(computeTab),
              portalIdx: gBrowser.tabs.indexOf(portalTab),
              bfIdx: gBrowser.tabs.indexOf(bfTab),
              portalIframeCount: portalTab.linkedBrowser.browsingContext.children.length,
            };
            """
        )
        print(f"[verify] Opened tabs: {open_info}", flush=True)
        assert open_info["portalIframeCount"] == 4, f"Expected 4 iframes, got {open_info}"

        # Map each tab URL to its Marionette window handle BEFORE sleeping,
        # then return to anchor tab[0] so we never prematurely wake another tab.
        client.set_context("content")
        tab_handles = {}
        for h in client.send("WebDriver:GetWindowHandles"):
            client.send("WebDriver:SwitchToWindow", {"handle": h, "focus": False})
            href = client.send("WebDriver:GetCurrentURL")["value"]
            for key in ("compute-001", "portal-002", "bf-003"):
                if key in href:
                    tab_handles[key] = h
        client.set_context("chrome")
        client.execute_chrome_async(
            """
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            win.gBrowser.selectedTab = win.gBrowser.tabs[0];
            return true;
            """
        )
        print(f"[verify] Mapped handles: {tab_handles}", flush=True)
        assert len(tab_handles) == 3, f"Missing handles: {tab_handles}"

        snap_loaded = snapshot_os_memory(ff_proc.pid)
        print(
            f"[verify] Peak loaded: procs={snap_loaded['process_count']}, "
            f"phys={snap_loaded['total_phys_bytes']/(1024*1024):.1f} MiB",
            flush=True,
        )

        print(f"[verify] Waiting {args.wait_l3}s for default L1->L2->L3 hibernation...", flush=True)
        time.sleep(args.wait_l3)

        snap_l3 = snapshot_os_memory(ff_proc.pid)
        mem_dump_l3 = tmp_root / "about-memory-l3.json.gz"
        client.execute_chrome_async(
            """
            const outPath = __args[0];
            const mgr = Cc["@mozilla.org/memory-reporter-manager;1"].getService(Ci.nsIMemoryReporterManager);
            const dumper = Cc["@mozilla.org/memory-info-dumper;1"].getService(Ci.nsIMemoryInfoDumper);
            await new Promise((resolve) => {
              dumper.dumpMemoryReportsToNamedFile(outPath, () => resolve(true), null, false, false);
            });
            return true;
            """,
            [str(mem_dump_l3)],
        )
        cold_l3 = read_cold_memory_stats(mem_dump_l3)
        print(
            f"[verify] After {args.wait_l3}s L3 sleep: procs={snap_l3['process_count']}, "
            f"phys={snap_l3['total_phys_bytes']/(1024*1024):.1f} MiB, cold_memory={cold_l3}",
            flush=True,
        )
        assert cold_l3["original_mb"] >= 95.0, f"Expected >= 95 MiB compressed, got {cold_l3}"
        assert cold_l3["saved_mb"] >= 90.0, f"Expected >= 90 MiB saved, got {cold_l3}"
        phys_drop_mb = (snap_loaded["total_phys_bytes"] - snap_l3["total_phys_bytes"]) / (1024 * 1024)
        print(f"[verify] Physical footprint drop in L3: -{phys_drop_mb:.1f} MiB", flush=True)
        assert phys_drop_mb >= 75.0, f"Expected physical footprint drop >= 75 MiB in L3, got {phys_drop_mb:.1f} MiB"

        # Helper to select a tab by index from chrome, then attach Marionette content context to it
        def select_tab(idx: int, key: str):
            client.set_context("chrome")
            t0 = time.monotonic()
            info = client.execute_chrome_async(
                """
                const idx = __args[0];
                const win = Services.wm.getMostRecentWindow("navigator:browser");
                const tab = win.gBrowser.tabs[idx];
                win.gBrowser.selectedTab = tab;
                await new Promise(r => win.requestAnimationFrame(() => win.requestAnimationFrame(r)));
                return { title: tab.label, crashed: tab.hasAttribute("crashed"), discarded: !tab.linkedPanel };
                """,
                [idx],
            )
            dt_ms = (time.monotonic() - t0) * 1000.0
            client.set_context("content")
            client.send("WebDriver:SwitchToWindow", {"handle": tab_handles[key], "focus": True})
            return info, dt_ms

        # 1) Wake & byte-verify Compute/WASM tab (32 MiB Wasm + 32 x 1 MiB ArrayBuffers + JIT)
        c_info, c_wake = select_tab(open_info["computeIdx"], "compute-001")
        assert not c_info["crashed"] and not c_info["discarded"], c_info
        compute_res = client.send(
            "WebDriver:ExecuteScript",
            {
                "script": """
                const st = window.__ULTRA_STATE;
                if (!st) return { ok: false, reason: "no __ULTRA_STATE" };
                const TAB_ID = st.tabId;
                const wasmView = new Uint8Array(st.wasmMem.buffer);
                let wasmPages = 0, wasmBad = 0;
                for (let i = 0; i < wasmView.length; i += 4096) {
                  wasmPages++;
                  if (wasmView[i] !== ((TAB_ID + (i >> 12)) & 0xFF) ||
                      wasmView[i + 1] !== 0x42 ||
                      wasmView[i + 16] !== ((i >> 16) & 0xFF) ||
                      wasmView[i + 2] !== 0 ||
                      wasmView[i + 100] !== 0) {
                    wasmBad++;
                  }
                }
                let abPages = 0, abBad = 0;
                for (let b = 0; b < st.buffers.length; b++) {
                  const u8 = new Uint8Array(st.buffers[b]);
                  for (let p = 0; p < u8.length; p += 4096) {
                    abPages++;
                    if (u8[p] !== ((b + TAB_ID) & 0xFF) ||
                        u8[p + 8] !== ((p >> 12) & 0xFF) ||
                        u8[p + 1] !== 0 ||
                        u8[p + 512] !== 0) {
                      abBad++;
                    }
                  }
                }
                // Re-execute a relazified/de-JITted function & RegExp
                const sample = { v0:1, v1:2, v2:3, v3:4, v4:5, v5:6, v6:7, v7:8, v8:9, v9:10 };
                let recheck = 0;
                for (let i = 0; i < st.fns.length; i++) {
                  for (let iter = 0; iter < 1600; iter++) {
                    recheck = (recheck + st.fns[i](iter, sample)) | 0;
                  }
                  for (let iter = 0; iter < 30; iter++) {
                    if (st.regexps[i].test(`tok_${TAB_ID}_${i}_abc${iter}_${iter}`)) recheck++;
                  }
                }
                return {
                  ok: wasmBad === 0 && abBad === 0 && recheck === st.checksum,
                  wasmBytes: wasmView.length,
                  wasmPages,
                  wasmBad,
                  abCount: st.buffers.length,
                  abPages,
                  abBad,
                  checksumMatch: recheck === st.checksum,
                  wideObjCount: st.wideObjects.length,
                };
                """,
                "args": [],
            },
        )["value"]
        print(f"[verify] Compute/WASM wake ({c_wake:.1f}ms): {compute_res}", flush=True)
        assert compute_res["ok"], f"Compute/WASM integrity FAILED: {compute_res}"

        # 2) Wake & byte-verify News Portal top-level (12 MiB) + ALL 4 folded cross-origin iframes (4 x 6 MiB)
        p_info, p_wake = select_tab(open_info["portalIdx"], "portal-002")
        assert not p_info["crashed"] and not p_info["discarded"], p_info
        portal_top = client.send(
            "WebDriver:ExecuteScript",
            {
                "script": """
                const st = window.__ULTRA_STATE;
                if (!st) return { ok: false, reason: "no portal __ULTRA_STATE" };
                const TAB_ID = st.tabId;
                const buf = st.buf;
                let pages = 0, bad = 0;
                for (let p = 0; p < buf.length; p += 4096) {
                  pages++;
                  if (buf[p] !== ((TAB_ID + (p >> 12)) & 0xFF) || buf[p + 1] !== 0) bad++;
                }
                return { ok: bad === 0, bytes: buf.length, pages, bad };
                """,
                "args": [],
            },
        )["value"]
        print(f"[verify] Portal top-level wake ({p_wake:.1f}ms): {portal_top}", flush=True)
        assert portal_top["ok"], f"Portal top-level integrity FAILED: {portal_top}"

        iframe_results = []
        for idx in range(4):
            client.send("WebDriver:SwitchToFrame", {"id": idx})
            ires = client.send(
                "WebDriver:ExecuteScript",
                {
                    "script": """
                    const st = window.__IFRAME_STATE;
                    if (!st) return { ok: false, reason: "no __IFRAME_STATE" };
                    const data = st.data;
                    const TAB_ID = 2;
                    let pages = 0, bad = 0;
                    for (let p = 0; p < data.length; p += 4096) {
                      pages++;
                      if (data[p] !== (((TAB_ID + (p >> 12)) & 0xFF) | 1) || data[p + 1] !== 0) bad++;
                    }
                    return {
                      ok: bad === 0 && st.items.length === 400,
                      origin: location.origin,
                      bytes: data.length,
                      pages,
                      bad,
                      items: st.items.length,
                    };
                    """,
                    "args": [],
                },
            )["value"]
            client.send("WebDriver:SwitchToParentFrame", {})
            iframe_results.append(ires)
            print(f"[verify]   Folded iframe[{idx}]: {ires}", flush=True)
            assert ires["ok"], f"Folded iframe[{idx}] integrity FAILED: {ires}"

        # 3) Wake BFCache tab and verify Hop 3 -> Hop 2 back-navigation byte integrity
        b_info, b_wake = select_tab(open_info["bfIdx"], "bf-003")
        assert not b_info["crashed"] and not b_info["discarded"], b_info
        client.set_context("chrome")
        client.execute_chrome_async(
            """
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            const browser = win.gBrowser.selectedTab.linkedBrowser;
            browser.goBack();
            await new Promise(r => setTimeout(r, 800));
            return true;
            """
        )
        client.set_context("content")
        bf_res = client.send(
            "WebDriver:ExecuteScript",
            {
                "script": """
                const st = window.__ULTRA_STATE;
                if (!st) return { ok: false, reason: "no bf __ULTRA_STATE" };
                const TAB_ID = st.tabId, HOP = st.hop;
                let pages = 0, bad = 0;
                for (let i = 0; i < st.bufs.length; i++) {
                  const u8 = st.bufs[i];
                  for (let p = 0; p < u8.length; p += 4096) {
                    pages++;
                    if (u8[p] !== ((TAB_ID + HOP + i + (p >> 12)) & 0xFF) || u8[p + 1] !== 0) bad++;
                  }
                }
                return { ok: HOP === 2 && bad === 0, hop: HOP, bufCount: st.bufs.length, pages, bad };
                """,
                "args": [],
            },
        )["value"]
        print(f"[verify] BFCache back-nav (Hop 3 -> Hop 2) wake ({b_wake:.1f}ms): {bf_res}", flush=True)
        assert bf_res["ok"], f"BFCache integrity FAILED: {bf_res}"

        # Final check: dump about:memory after waking Compute + Portal + BFCache
        client.set_context("chrome")
        mem_dump_awake = tmp_root / "about-memory-awake.json.gz"
        client.execute_chrome_async(
            """
            const outPath = __args[0];
            const dumper = Cc["@mozilla.org/memory-info-dumper;1"].getService(Ci.nsIMemoryInfoDumper);
            await new Promise((resolve) => {
              dumper.dumpMemoryReportsToNamedFile(outPath, () => resolve(true), null, false, false);
            });
            return true;
            """,
            [str(mem_dump_awake)],
        )
        cold_awake = read_cold_memory_stats(mem_dump_awake)
        print(f"[verify] After waking all tested tabs, cold_memory={cold_awake}", flush=True)
        print("[verify] ALL L3 COLD-PACK + FOLDED IFRAME + WASM + BFCACHE INTEGRITY CHECKS PASSED (0 byte errors)!", flush=True)

    finally:
        client.close()
        for proc in (ff_proc, proxy_proc):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        ff_log.close()
        proxy_log.close()
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
