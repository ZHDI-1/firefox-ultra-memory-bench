# Firefox ULTRA Memory — Benchmark & Verification Suite

End-to-end memory benchmarking, real-world interactive SPA stress testing, and L3 byte-integrity verification suite for **[Firefox ULTRA Memory](https://github.com/ZHDI-1/firefox)**.

## Components

| File | Purpose |
| :--- | :--- |
| `firefox_harness.py` | **110-Tab Synthetic Multi-Origin Fission Stress Harness** — launches Firefox with a fresh ephemeral profile (`--no-remote`, zero extensions), drives 110 diverse tabs (SPA, Gallery, Long Docs, Compute/WASM, Multi-Iframe Portal, 3-Hop BFCache, Media) via Marionette, samples macOS kernel `phys_footprint` & RSS, dumps `about:memory`, verifies wake latency & zero discards. |
| `workload_proxy.py` | Local deterministic HTTP proxy simulating 110+ distinct Fission origins (`site-001.test`..`site-110.test`) with realistic DOM, decoded images, JS TypedArrays/ArrayBuffers, Canvas, BFCache multi-hop pages, and cross-origin iframes (targeting `~12–13 GiB` baseline). |
| `realworld_harness.py` | **70-Tab Real-World Heavyweight Interactive SPA Harness** — loads 70 stratified real-world SPAs across 9 categories (Google Workspace & AI, YouTube/Bilibili, GitHub large files/PRs, X/Reddit/Xiaohongshu/Zhihu, Photopea/Grafana/Desmos/Excalidraw/TS Playground, Three.js/Windy/OSM, Yahoo Finance/News, Unsplash/NASA/Steam/Apple, ArXiv PDF.js & Wikipedia) with read-only per-SPA interaction choreography (targeting `~18.5 GiB` phys / `30.4 GiB` RSS baseline). Uses an ephemeral APFS CoW session clone with **all extensions stripped & disabled**, strictly read-only interactions, zero CAPTCHA bypass, and automatic private-title redaction. |
| `verify_l3_integrity.py` | **L3 Cold Compression & BFCache Byte-Integrity Verifier** — verifies byte-for-byte identity of `ArrayBuffer`s, unbuffered `TypedArray`s, cross-origin iframe states, and 3-hop BFCache windows before and after `L3` `PROT_NONE` freezing + transparent page-fault decompression. |
| `compare_runs.py` | Side-by-side comparison CLI for `results/*/summary.json`. |
| `mozconfigs/` | Portable `mozconfig.baseline` and `mozconfig.ultra` build templates. |
| `results/` | Historical sanitized `summary.json` snapshots across Stock Baseline and ULTRA Waves C → I Round 1 (raw `*.log` and `*.json.gz` dumps are `.gitignore`d). |

---

## Verified Benchmark Progression (macOS ARM64, Kernel `phys_footprint`)

### 1. 110-Tab Synthetic Multi-Origin Stress

| Run | Procs | Peak Loaded (`phys`) | Settle L2/L3 65s (`phys`) | After Minimize (`phys`) | L3 Cold Saved | Wake Latency | Crashes / Discards |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `baseline_110` (Stock `87cba2bc55`) | 186 | 12.653 GiB | 12.376 GiB | 8.482 GiB | 0 MiB | 14.8 ms | 0 / 0 |
| `ultra_110` (Wave C) | 41 | 6.535 GiB | 4.918 GiB | 4.303 GiB | ~950 MiB | — | 0 / 0 |
| `ultra_110_v2` (Wave D) | 32 | 5.967 GiB | 3.880 GiB | 3.370 GiB | 1,551 MiB | 29.7 ms | 0 / 0 |
| `ultra_110_v3` (Wave E) | 32 | 5.737 GiB | 2.821 GiB | 2.382 GiB | 2,591 MiB | 15.7 ms | 0 / 0 |
| `ultra_110_v4b` (Wave F) | 30 | 5.609 GiB | 2.374 GiB | 2.149 GiB | 2,819 MiB | 31.2 ms | 0 / 0 |
| `ultra_110_v5` (Wave G) | 30 | 5.700 GiB | 2.424 GiB | 2.177 GiB | 2,713 MiB | 15.5 ms | 0 / 0 |
| `ultra_110_v6` (Wave H) | 20 | 5.353 GiB | 2.323 GiB | 1.921 GiB | 2,712 MiB | 15.9 ms | 0 / 0 |
| **`ultra_110_v7` (Wave I R1)** | **20** | **5.349 GiB** (`-57.7%`) | **2.100 GiB (`-83.0%`)** | **1.915 GiB (`-77.4%`)** | **2,911 MiB** | **~15 ms** | **0 / 0** |

### 2. 70-Tab Real-World Interactive SPA Stress

| Run | Procs (Peak / Idle) | Peak Loaded (`phys` / `RSS`) | Settle L2/L3 75s (`phys` / `RSS`) | `resident-unique` | L3 Cold Saved | Wake Avg | Crashes |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `realworld_baseline_70` | 134 / 138 | 18.569 / 30.384 GiB | 18.361 / 30.466 GiB | ~13+ GiB | 0 MiB | 34.5 ms | 0 |
| `realworld_ultra_70` (Wave H) | 23 / 20 | 11.559 / 10.539 GiB | 11.033 / 9.997 GiB | 7.530 GiB | 144.0 MiB | 27.3 ms | 0 |
| **`realworld_ultra_70_r1` (Wave I R1)** | **21 / 20** | **10.743 / 8.634 GiB** | **8.983 (`-51.1%`) / 7.445 GiB (`-75.6%`)** | **4.546 GiB** | **2,446.5 MiB** | **~27 ms** | **0** |

---

## Quick Start (Resuming on Another Machine)

### 1. Build Firefox ULTRA
```bash
# Inside your firefox workspace (see ULTRA_MEMORY_CHANGES.md in ZHDI-1/firefox)
cp bench/mozconfigs/mozconfig.ultra ./mozconfig.ultra
cd ultra
MOZCONFIG=$PWD/../mozconfig.ultra ./mach build
MOZCONFIG=$PWD/../mozconfig.ultra ./mach gtest 'UltraMemory.*:Jemalloc*:PHC*'
```

### 2. Run L3 Byte-Exact Integrity Verification
```bash
python3 bench/verify_l3_integrity.py \
  --binary obj-ultra/dist/Nightly.app/Contents/MacOS/firefox \
  --wait-l3 70
```

### 3. Run 110-Tab Synthetic Stress Benchmark
```bash
python3 bench/firefox_harness.py \
  --binary obj-ultra/dist/Nightly.app/Contents/MacOS/firefox \
  --label ultra_110_v8 \
  --output-dir bench/results/ultra_110_v8 \
  --tabs 110 --settle-l1 20 --settle-l2 65 \
  --dump-memory --run-minimize
```

### 4. Run 70-Tab Real-World Interactive SPA Benchmark
```bash
# Auto-discovers local Firefox Developer Edition profile for read-only session cloning
# (extensions stripped & disabled), or pass --seed-profile <path> / --no-seed-profile:
python3 bench/realworld_harness.py \
  --binary obj-ultra/dist/Nightly.app/Contents/MacOS/firefox \
  --label realworld_ultra_70_r2 \
  --output-dir bench/results/realworld_ultra_70_r2 \
  --tabs 70 --settle-l1 20 --settle-l2 75 \
  --dump-memory --run-minimize
```

### 5. Compare Results
```bash
python3 bench/compare_runs.py \
  bench/results/baseline_110/summary.json \
  bench/results/ultra_110_v7/summary.json
```

> **Note**: On Linux, replace `obj-ultra/dist/Nightly.app/Contents/MacOS/firefox` with `obj-ultra/dist/bin/firefox`.
