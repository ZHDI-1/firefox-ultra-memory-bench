#!/usr/bin/env python3
"""
Local multi-origin HTTP proxy & diverse 110-tab synthetic workload generator
for Firefox ULTRA Memory benchmarking.

Routes arbitrary *.test domains through a local asyncio HTTP proxy so Firefox
creates authentic Fission `webIsolated=$SITE` processes, real cross-origin
OOP iframes, real SHIP BFCache cross-site navigations, ImageLib/WebRender
surfaces, Stylo/DOM/Layout trees, SpiderMonkey/WASM heaps, and Media/MSE
streams—100% deterministic with zero external network traffic.
"""

import argparse
import asyncio
import hashlib
import io
import json
import os
import struct
import sys
import time
import zlib
from urllib.parse import parse_qs, urlsplit


# ---------------------------------------------------------------------------
# Deterministic binary asset generators (PNG, Animated GIF, WAV, fMP4)
# ---------------------------------------------------------------------------

def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


_ASSET_CACHE: dict[str, bytes] = {}


def make_png(width: int, height: int, seed: int) -> bytes:
    """Generate a valid RGB PNG that compresses small over HTTP but expands to W*H*4 RGBA8."""
    key = f"png:{width}:{height}:{seed}"
    cached = _ASSET_CACHE.get(key)
    if cached is not None:
        return cached

    # Build scanlines with deterministic striped/gradient pattern so zlib is fast
    # while still being visually distinct and non-degenerate.
    r0 = (seed * 53 + 17) & 0xFF
    g0 = (seed * 97 + 41) & 0xFF
    b0 = (seed * 131 + 73) & 0xFF

    # Build scanlines with wide horizontal bands & PNG Sub filter (type 1) so
    # HTTP transfer stays ~25-80 KiB (like real compressed web images) while
    # ImageLib decodes to full W*H*4 RGBA8 (~8 MiB for 1920x1080).
    r0 = (seed * 53 + 17) & 0xFF
    g0 = (seed * 97 + 41) & 0xFF
    b0 = (seed * 131 + 73) & 0xFF

    rows = []
    for band in range(16):
        row = bytearray(1 + width * 3)
        row[0] = 0  # filter None
        br = (r0 + band * 15) & 0xFF
        bg = (g0 + band * 9) & 0xFF
        bb = (b0 + band * 21) & 0xFF
        # 8 wide color blocks across width -> compresses ~100x with zlib!
        seg_w = max(1, width // 8)
        for seg in range(8):
            x0 = seg * seg_w
            x1 = width if seg == 7 else min(width, (seg + 1) * seg_w)
            px = bytes([(br + seg * 17) & 0xFF, (bg + seg * 23) & 0xFF, (bb + seg * 11) & 0xFF])
            row[1 + x0 * 3 : 1 + x1 * 3] = px * (x1 - x0)
        rows.append(bytes(row))

    band_h = max(1, height // 16)
    raw = b"".join(rows[min(15, y // band_h)] for y in range(height))
    compressed = zlib.compress(raw, level=1)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    if len(_ASSET_CACHE) < 64:
        _ASSET_CACHE[key] = png
    return png


def _lzw_min_code_clear_stream(pixel_count: int, color_index: int) -> bytes:
    """
    Encode a solid-color GIF frame using valid GIF89a LZW (min_code_size=2).
    Uses max-length repeating symbols (clear=4, eoi=5, colors=0..3) via minimal
    run-length dictionary entries so decoding is instant and spec-compliant.
    """
    # For min_code_size=2: code_size starts at 3 bits.
    # Clear = 4, EOI = 5. First dictionary code = 6.
    # Emit Clear, then emit repeated pixels using growing runs, emitting Clear before 12-bit overflow.
    min_code_size = 2
    clear_code = 4
    eoi_code = 5

    out = bytearray()
    bit_buf = 0
    bit_count = 0

    def write_code(code: int, size: int):
        nonlocal bit_buf, bit_count
        bit_buf |= (code << bit_count)
        bit_count += size
        while bit_count >= 8:
            out.append(bit_buf & 0xFF)
            bit_buf >>= 8
            bit_count -= 8

    # All pixels equal to `color_index` (0..3):
    # Dictionary entries for a single repeated symbol grow by +1 length each time:
    # code 6 = 2x, code 7 = 3x, ..., code (5+k) = k x color_index.
    remaining = pixel_count
    code_size = 3
    next_code = 6
    write_code(clear_code, code_size)

    # First emission is 1 pixel (color_index)
    cur_code = color_index
    cur_len = 1
    remaining -= 1

    while remaining > 0:
        if remaining >= cur_len:
            write_code(cur_code, code_size)
            remaining -= cur_len
            # Decoder adds (prev + first_char) = (cur_len + 1) chars as next_code
            new_code = next_code
            next_code += 1
            if next_code > (1 << code_size) and code_size < 12:
                code_size += 1
            if next_code >= 4094:
                write_code(clear_code, code_size)
                code_size = 3
                next_code = 6
                cur_code = color_index
                cur_len = 1
            else:
                cur_code = new_code
                cur_len += 1
        else:
            # Emit exact remainder using smaller code
            if remaining == 1:
                write_code(color_index, code_size)
            else:
                write_code(4 + remaining, code_size)
            remaining = 0

    write_code(cur_code, code_size)
    write_code(eoi_code, code_size)
    if bit_count > 0:
        out.append(bit_buf & 0xFF)

    # Split into GIF sub-blocks (max 255 bytes each)
    subblocks = bytearray([min_code_size])
    pos = 0
    n = len(out)
    while pos < n:
        chunk = out[pos : pos + 255]
        subblocks.append(len(chunk))
        subblocks.extend(chunk)
        pos += len(chunk)
    subblocks.append(0)  # block terminator
    return bytes(subblocks)


def make_animated_gif(width: int, height: int, num_frames: int, seed: int) -> bytes:
    """Generate a valid multi-frame GIF89a animation that decodes to num_frames * W * H * 4 bytes."""
    key = f"gif:{width}:{height}:{num_frames}:{seed}"
    cached = _ASSET_CACHE.get(key)
    if cached is not None:
        return cached

    buf = bytearray()
    # Header + Logical Screen Descriptor (4-color global color table, size bits = 1 -> 2^(1+1)=4)
    buf.extend(b"GIF89a")
    buf.extend(struct.pack("<HHBBB", width, height, 0x91, 0, 0))
    # 4 RGB colors
    for i in range(4):
        buf.extend([
            (seed * 37 + i * 61) & 0xFF,
            (seed * 73 + i * 43 + 80) & 0xFF,
            (seed * 19 + i * 89 + 160) & 0xFF,
        ])
    # NETSCAPE2.0 infinite loop extension
    buf.extend(b"\x21\xFF\x0BNETSCAPE2.0\x03\x01\x00\x00\x00")

    pixel_count = width * height
    frame_streams = [_lzw_min_code_clear_stream(pixel_count, c) for c in range(4)]

    for f in range(num_frames):
        # Graphic Control Extension (delay 10 = 100ms)
        buf.extend(b"\x21\xF9\x04\x04\x0A\x00\x00\x00")
        # Image Descriptor
        buf.extend(b"\x2C" + struct.pack("<HHHHB", 0, 0, width, height, 0))
        buf.extend(frame_streams[f & 3])

    buf.append(0x3B)  # Trailer
    data = bytes(buf)
    if len(_ASSET_CACHE) < 64:
        _ASSET_CACHE[key] = data
    return data


def make_wav(duration_sec: int = 8, sample_rate: int = 44100) -> bytes:
    """Generate a valid silent/low-tone PCM WAV for real MediaCache/Utility audio pipeline exercise."""
    key = f"wav:{duration_sec}:{sample_rate}"
    cached = _ASSET_CACHE.get(key)
    if cached is not None:
        return cached

    num_channels = 2
    bits_per_sample = 16
    num_samples = duration_sec * sample_rate
    data_size = num_samples * num_channels * (bits_per_sample // 8)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        num_channels,
        sample_rate,
        sample_rate * num_channels * (bits_per_sample // 8),
        num_channels * (bits_per_sample // 8),
        bits_per_sample,
        b"data",
        data_size,
    )
    # Deterministic low-amplitude pattern (non-zero so OS commits pages!)
    block = (b"\x01\x00\xff\xff" * 1024)
    repeats = (data_size + len(block) - 1) // len(block)
    wav = header + (block * repeats)[:data_size]
    _ASSET_CACHE[key] = wav
    return wav


# ---------------------------------------------------------------------------
# Workload manifest (110 diverse tabs across 100+ distinct eTLD+1 sites)
# ---------------------------------------------------------------------------

def build_workload_manifest(intensity: float = 1.0) -> list[dict]:
    """
    Build a deterministic list of 110 diverse tabs targeting 10–16 GiB total
    physical footprint on unpatched Firefox baseline.
    `intensity` scales per-tab payload size if tuning is needed.
    """
    tabs = []
    tid = 1

    # 1. 25 Heavy SPA tabs (Custom Elements, Shadow DOM, CSS-in-JS, SelectorCache churn,
    #    preserved DOM wrappers, BufferAllocator slots/Maps/Sets)
    for i in range(1, 26):
        tabs.append({
            "id": tid,
            "kind": "spa",
            "site": f"spa-{i:03d}.site{i:03d}.test",
            "url": f"http://spa-{i:03d}.site{i:03d}.test/app?id={i}&scale={intensity}",
        })
        tid += 1

    # 2. 20 High-Res Image Gallery & Animated GIF + Canvas tabs
    for i in range(26, 46):
        tabs.append({
            "id": tid,
            "kind": "gallery",
            "site": f"gallery-{i:03d}.site{i:03d}.test",
            "url": f"http://gallery-{i:03d}.site{i:03d}.test/gallery?id={i}&scale={intensity}",
        })
        tid += 1

    # 3. 15 Long-Form Rich Docs & Massive Data Grids (12k+ DOM nodes, TextRuns, CSS vars)
    for i in range(46, 61):
        tabs.append({
            "id": tid,
            "kind": "docs",
            "site": f"docs-{i:03d}.site{i:03d}.test",
            "url": f"http://docs-{i:03d}.site{i:03d}.test/doc?id={i}&scale={intensity}",
        })
        tid += 1

    # 4. 15 JS / WASM / RegExp / JIT Heavy Compute Apps
    for i in range(61, 76):
        tabs.append({
            "id": tid,
            "kind": "compute",
            "site": f"compute-{i:03d}.site{i:03d}.test",
            "url": f"http://compute-{i:03d}.site{i:03d}.test/compute?id={i}&scale={intensity}",
        })
        tid += 1

    # 5. 15 Multi-Cross-Origin Iframe News Portals (4 cross-origin iframes each!)
    for i in range(76, 91):
        tabs.append({
            "id": tid,
            "kind": "portal",
            "site": f"portal-{i:03d}.site{i:03d}.test",
            "url": f"http://portal-{i:03d}.site{i:03d}.test/news?id={i}&scale={intensity}",
        })
        tid += 1

    # 6. 10 BFCache Multi-Hop Navigation Tabs (each navigates across 3 distinct origins!)
    for i in range(91, 101):
        tabs.append({
            "id": tid,
            "kind": "bfcache",
            "site": f"bf-{i:03d}-h1.bfsite{i:03d}a.test",
            "url": f"http://bf-{i:03d}-h1.bfsite{i:03d}a.test/bf?id={i}&hop=1&scale={intensity}",
            "hops": [
                f"http://bf-{i:03d}-h2.bfsite{i:03d}b.test/bf?id={i}&hop=2&scale={intensity}",
                f"http://bf-{i:03d}-h3.bfsite{i:03d}c.test/bf?id={i}&hop=3&scale={intensity}",
            ],
        })
        tid += 1

    # 7. 5 Media / Audio / MSE Streaming Tabs (spawns RDD + Utility, exercises MediaCache)
    for i in range(101, 106):
        tabs.append({
            "id": tid,
            "kind": "media",
            "site": f"media-{i:03d}.site{i:03d}.test",
            "url": f"http://media-{i:03d}.site{i:03d}.test/media?id={i}&scale={intensity}",
        })
        tid += 1

    # 8. 5 Same-Site Extra Tabs (reusing site001..site005 to exercise webIsolated=4 pool!)
    for i in range(1, 6):
        tabs.append({
            "id": tid,
            "kind": "spa",
            "site": f"spa-{i:03d}.site{i:03d}.test",
            "url": f"http://spa-{i:03d}.site{i:03d}.test/app?id={105+i}&sub=dup&scale={intensity}",
        })
        tid += 1

    return tabs


# ---------------------------------------------------------------------------
# HTML page generators for each archetype
# ---------------------------------------------------------------------------

def render_spa_page(tab_id: int, scale: float) -> bytes:
    shadow_count = max(20, int(120 * scale))
    node_count = max(400, int(2400 * scale))
    selector_churn = max(200, int(1800 * scale))
    heap_mb = max(8, int(36 * scale))
    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>SPA App #{tab_id}</title>
<style>
  :root {{
    --brand-bg: #111827; --brand-fg: #f3f4f6; --accent: #3b82f6;
    --border-1: #374151; --radius-1: 6px; --pad-1: 8px;
  }}
  body {{ font-family: -apple-system, sans-serif; margin: 0; background: var(--brand-bg); color: var(--brand-fg); }}
  .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; padding: 12px; }}
  .card {{ padding: 8px; border: 1px solid var(--border-1); border-radius: var(--radius-1); animation: pulse 4s infinite alternate; }}
  @keyframes pulse {{ from {{ opacity: 0.92; }} to {{ opacity: 1.0; }} }}
</style>
</head>
<body>
<input id="state-input" value="spa-user-input-{tab_id}" />
<div id="status">loading</div>
<div id="app" class="grid"></div>
<script>
(() => {{
  const TAB_ID = {tab_id};
  const SHADOW_COUNT = {shadow_count};
  const NODE_COUNT = {node_count};
  const SELECTOR_CHURN = {selector_churn};
  const HEAP_MB = {heap_mb};

  // Custom element with per-instance CSSStyleSheet (exercises FatSlots + Stylo author_data_cache)
  class UltraCard extends HTMLElement {{
    constructor() {{
      super();
      const shadow = this.attachShadow({{ mode: "open" }});
      const sheet = new CSSStyleSheet();
      sheet.insertRule(`.inner {{ padding: 6px; border-left: 3px solid hsl(${{(TAB_ID * 29) % 360}}, 70%, 55%); }}`);
      sheet.insertRule(`.inner .meta {{ font-size: 12px; opacity: 0.8; }}`);
      shadow.adoptedStyleSheets = [sheet];
      shadow.innerHTML = `<div class="inner"><slot></slot><div class="meta">Card ${{TAB_ID}}</div></div>`;
    }}
  }}
  customElements.define("ultra-card", UltraCard);

  const app = document.getElementById("app");
  const frag = document.createDocumentFragment();
  const preservedNodes = [];

  for (let i = 0; i < SHADOW_COUNT; i++) {{
    const card = document.createElement("ultra-card");
    card.className = "card";
    card.dataset.cardId = `c-${{TAB_ID}}-${{i}}`;
    card.dataset.category = `cat-${{i % 7}}`;
    card.part.add("card-part");
    card.textContent = `Component #${{i}} on SPA ${{TAB_ID}} — state token ${{i * 97}}`;
    // Preserve DOM wrapper + create JS<->DOM cycle with closure
    card.__expandoState = {{ idx: i, payload: `state-${{TAB_ID}}-${{i}}`.repeat(4), owner: card }};
    card.addEventListener("click", () => card.__expandoState.idx++);
    preservedNodes.push(card);
    frag.appendChild(card);
  }}

  for (let i = 0; i < NODE_COUNT; i++) {{
    const div = document.createElement("div");
    div.className = "row";
    div.setAttribute("data-item-id", `item-${{TAB_ID}}-${{i}}`);
    div.setAttribute("data-group", `g-${{i % 13}}`);
    div.textContent = `Row ${{i}}: synthetic SPA content block with dynamic attributes (${{TAB_ID}})`;
    if ((i & 3) === 0) {{
      div.__reactFiber = {{ key: i, node: div, memo: new Array(8).fill(i) }};
      preservedNodes.push(div);
    }}
    frag.appendChild(div);
  }}
  app.appendChild(frag);

  // Trigger SelectorCache unique interpolated selectors (exercises Bug #1 SelectorCache leak!)
  let matched = 0;
  for (let i = 0; i < SELECTOR_CHURN; i++) {{
    if (document.querySelector(`[data-item-id="item-${{TAB_ID}}-${{i}}"]`)) matched++;
  }}

  // Realistic JS state graph: objects with dynamic slots, Maps, Sets, strings, Buffers
  const store = window.__ULTRA_STATE = {{
    tabId: TAB_ID,
    marker: "spa-alive-" + TAB_ID,
    preservedCount: preservedNodes.length,
    matched,
    entities: new Map(),
    chunks: [],
    strings: [],
  }};

  // Allocate HEAP_MB of realistic JS + ArrayBuffer + BufferAllocator heap
  const chunksCount = Math.max(4, Math.floor(HEAP_MB / 2));
  for (let c = 0; c < chunksCount; c++) {{
    // 1 MiB typed buffer with real non-zero bytes (committed physical pages)
    const buf = new Uint8Array(1024 * 1024);
    for (let p = 0; p < buf.length; p += 4096) {{
      buf[p] = (TAB_ID + c + (p >> 12)) & 0xFF;
      buf[p + 1] = 0x5A;
    }}
    store.chunks.push(buf);

    // ~1 MiB of structured JS objects (dynamic slots + elements + strings)
    const batch = [];
    for (let j = 0; j < 2500; j++) {{
      const obj = {{
        id: `${{TAB_ID}}:${{c}}:${{j}}`,
        ts: 1700000000 + j,
        flags: j & 255,
        tags: [`t${{j % 17}}`, `g${{c}}`, `s${{TAB_ID}}`],
        text: `payload-${{TAB_ID}}-${{c}}-${{j}}-` + "abcdef0123456789".repeat(4),
      }};
      if ((j & 7) === 0) {{
        // Extra properties -> dynamic slots in BufferAllocator
        obj.p1 = j; obj.p2 = j + 1; obj.p3 = j + 2; obj.p4 = j + 3;
        obj.p5 = j + 4; obj.p6 = j + 5; obj.p7 = j + 6; obj.p8 = j + 7;
      }}
      batch.push(obj);
    }}
    store.entities.set(`batch-${{c}}`, batch);
  }}

  // Detach & re-create a temporary batch of ShadowRoots to exercise author_data_cache orphan leak
  const tempHost = document.createElement("div");
  const tempShadow = tempHost.attachShadow({{ mode: "open" }});
  const tempSheet = new CSSStyleSheet();
  tempSheet.insertRule(".temp {{ color: red; }}");
  tempShadow.adoptedStyleSheets = [tempSheet];
  document.body.appendChild(tempHost);
  void tempHost.offsetHeight;
  tempHost.remove();

  // Gentle idle timer (should be suspended in L2 hibernation)
  window.__tickCount = 0;
  setInterval(() => {{ window.__tickCount++; }}, 2000);

  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_gallery_page(tab_id: int, scale: float) -> bytes:
    img_count = max(4, int(10 * scale))
    gif_count = max(1, int(3 * scale))
    imgs_html = "\n".join(
        f'<img src="/img/{tab_id}-{i}.png?w=1920&h=1080&s={tab_id * 31 + i}" width="480" height="270" loading="eager" />'
        for i in range(img_count)
    )
    gifs_html = "\n".join(
        f'<img src="/anim/{tab_id}-{i}.gif?w=640&h=480&f=24&s={tab_id * 17 + i}" width="320" height="240" loading="eager" />'
        for i in range(gif_count)
    )
    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Gallery #{tab_id}</title>
<style>
  body {{ margin: 0; background: #0b0f19; color: #fff; font-family: sans-serif; }}
  .wrap {{ display: flex; flex-wrap: wrap; gap: 6px; padding: 8px; }}
  img, canvas {{ display: block; border: 1px solid #334155; }}
</style>
</head>
<body>
<div id="status">loading</div>
<div class="wrap">
{imgs_html}
{gifs_html}
<canvas id="c1" width="1920" height="1080"></canvas>
<canvas id="c2" width="1920" height="1080"></canvas>
</div>
<script>
(async () => {{
  const TAB_ID = {tab_id};
  // Paint both high-res canvases so backing surfaces & WebRender textures commit
  for (const id of ["c1", "c2"]) {{
    const cv = document.getElementById(id);
    const ctx = cv.getContext("2d");
    const grad = ctx.createLinearGradient(0, 0, cv.width, cv.height);
    grad.addColorStop(0, `hsl(${{(TAB_ID * 23) % 360}}, 75%, 40%)`);
    grad.addColorStop(1, `hsl(${{(TAB_ID * 59 + 120) % 360}}, 75%, 25%)`);
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, cv.width, cv.height);
    ctx.fillStyle = "#fff";
    ctx.font = "36px sans-serif";
    ctx.fillText(`Canvas ${{id}} Tab #${{TAB_ID}}`, 40, 80);
  }}

  // Wait for all images to finish decoding so SurfaceCache & TextureCache populate
  const imgs = Array.from(document.querySelectorAll("img"));
  await Promise.all(imgs.map(img => img.decode().catch(() => {{}})));

  // Also keep a modest JS image metadata store
  window.__ULTRA_STATE = {{ tabId: TAB_ID, marker: "gallery-alive-" + TAB_ID, decodedCount: imgs.length }};
  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_docs_page(tab_id: int, scale: float) -> bytes:
    para_count = max(400, int(2500 * scale))
    table_rows = max(200, int(1200 * scale))
    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Long Document #{tab_id}</title>
<style>
  :root {{
    {"".join(f"--tok-{k}: hsl({(k * 19 + tab_id) % 360}, 60%, 50%); " for k in range(60))}
  }}
  .lv1 {{ --tok-0: #eee; }}
  .lv2 {{ --tok-1: #ddd; }}
  .lv3 {{ --tok-2: #ccc; }}
  .lv4 {{ --tok-3: #bbb; }}
  .lv5 {{ --tok-4: #aaa; }}
  body {{ font-family: Georgia, serif; line-height: 1.5; margin: 16px; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
  td, th {{ border: 1px solid #cbd5e1; padding: 4px 6px; }}
  .para {{ margin-bottom: 6px; }}
</style>
</head>
<body>
<div id="status">loading</div>
<div class="lv1"><div class="lv2"><div class="lv3"><div class="lv4"><div class="lv5" id="doc-root"></div></div></div></div></div>
<script>
(() => {{
  const TAB_ID = {tab_id};
  const root = document.getElementById("doc-root");
  const frag = document.createDocumentFragment();

  for (let i = 0; i < {para_count}; i++) {{
    const p = document.createElement("p");
    p.className = "para";
    // Mix Latin1 and CJK Unicode text to exercise both 1-byte and 2-byte CharacterDataBuffer + gfxTextRun
    p.textContent = (i % 5 === 0)
      ? `文档 #${{TAB_ID}} 第 ${{i}} 段：Firefox Gecko 布局引擎与 Stylo 样式系统文本排版压力测试，包含多语言字形缓存与 TextRun 内存占用分析。`
      : `Document #${{TAB_ID}} paragraph ${{i}}: Detailed architectural analysis of browser memory layout, frame arena slab allocation, retained display lists, and glyph shaping caches across long-lived tabs.`;
    frag.appendChild(p);
  }}

  const table = document.createElement("table");
  const tbody = document.createElement("tbody");
  for (let r = 0; r < {table_rows}; r++) {{
    const tr = document.createElement("tr");
    for (let c = 0; c < 6; c++) {{
      const td = document.createElement("td");
      td.textContent = `R${{r}}C${{c}}-${{TAB_ID}}-${{(r * 31 + c * 17) % 9999}}`;
      tr.appendChild(td);
    }}
    tbody.appendChild(tr);
  }}
  table.appendChild(tbody);
  frag.appendChild(table);
  root.appendChild(frag);

  // Force full layout & textrun construction
  const h = root.getBoundingClientRect().height;
  window.__ULTRA_STATE = {{ tabId: TAB_ID, marker: "docs-alive-" + TAB_ID, height: h }};
  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_compute_page(tab_id: int, scale: float) -> bytes:
    wasm_pages = max(128, int(512 * scale))  # 512 * 64 KiB = 32 MiB WASM linear memory
    ab_mb = max(8, int(32 * scale))
    fn_count = max(40, int(160 * scale))
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Compute/WASM #{tab_id}</title></head>
<body>
<div id="status">loading</div>
<pre id="out"></pre>
<script>
(() => {{
  const TAB_ID = {tab_id};
  // 1. Allocate & commit WASM Linear Memory (exercises cold WASM page compression!)
  const wasmMem = new WebAssembly.Memory({{ initial: {wasm_pages}, maximum: {wasm_pages} }});
  const wasmView = new Uint8Array(wasmMem.buffer);
  for (let i = 0; i < wasmView.length; i += 4096) {{
    // Highly compressible structured pattern like real WASM heaps
    wasmView[i] = (TAB_ID + (i >> 12)) & 0xFF;
    wasmView[i + 1] = 0x42;
    wasmView[i + 16] = (i >> 16) & 0xFF;
  }}

  // 2. Large ArrayBuffers (exercises Buffer/ArrayBuffer compression + mozjemalloc)
  const buffers = [];
  for (let b = 0; b < {ab_mb}; b++) {{
    const ab = new ArrayBuffer(1024 * 1024);
    const u8 = new Uint8Array(ab);
    for (let p = 0; p < u8.length; p += 4096) {{
      u8[p] = (b + TAB_ID) & 0xFF;
      u8[p + 8] = (p >> 12) & 0xFF;
    }}
    buffers.push(ab);
  }}

  // 3. Warm up JIT (Baseline + Warp) & RegExp JIT & ExecutablePool
  const fns = [];
  const regexps = [];
  let checksum = 0;
  for (let i = 0; i < {fn_count}; i++) {{
    const fn = new Function("x", "a", `
      let s = x + ${{i}};
      for (let k = 0; k < 40; k++) {{
        s = (s * 3 + k + a.v${{i % 10}}) | 0;
      }}
      return s;
    `);
    const sample = {{ v0:1, v1:2, v2:3, v3:4, v4:5, v5:6, v6:7, v7:8, v8:9, v9:10 }};
    for (let iter = 0; iter < 1600; iter++) {{
      checksum = (checksum + fn(iter, sample)) | 0;
    }}
    fns.push(fn);

    const re = new RegExp(`^(?:tok_${{TAB_ID}}_${{i}})_([a-z0-9]{{2,12}})_(\\d+)$`);
    for (let iter = 0; iter < 30; iter++) {{
      if (re.test(`tok_${{TAB_ID}}_${{i}}_abc${{iter}}_${{iter}}`)) checksum++;
    }}
    regexps.push(re);
  }}

  // 4. Wide-property objects triggering PropMapTable hash tables
  const wideObjects = [];
  for (let o = 0; o < 200; o++) {{
    const obj = {{}};
    for (let p = 0; p < 180; p++) {{
      obj[`prop_${{o & 7}}_${{p}}`] = `val_${{TAB_ID}}_${{o}}_${{p}}`;
    }}
    wideObjects.push(obj);
  }}

  window.__ULTRA_STATE = {{
    tabId: TAB_ID,
    marker: "compute-alive-" + TAB_ID,
    wasmMem,
    buffers,
    fns,
    regexps,
    wideObjects,
    checksum,
  }};
  document.getElementById("out").textContent = `checksum=${{checksum}} wasm=${{wasmView.length}} ab=${{buffers.length}}MiB`;
  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_portal_page(tab_id: int, scale: float) -> bytes:
    # Embed 4 distinct cross-origin iframes (spawning Fission OOP iframe processes!)
    iframes = [
        f"http://ad-{tab_id}.adnet-{(tab_id % 15) + 1:02d}.test/iframe?id={tab_id}&slot=ad&scale={scale}",
        f"http://widget-{tab_id}.widgets-{(tab_id % 15) + 1:02d}.test/iframe?id={tab_id}&slot=widget&scale={scale}",
        f"http://comments-{tab_id}.social-{(tab_id % 15) + 1:02d}.test/iframe?id={tab_id}&slot=social&scale={scale}",
        f"http://track-{tab_id}.metrics-{(tab_id % 15) + 1:02d}.test/iframe?id={tab_id}&slot=track&scale={scale}",
    ]
    iframe_tags = "\n".join(
        f'<iframe src="{u}" width="320" height="180"></iframe>' for u in iframes
    )
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>News Portal #{tab_id}</title></head>
<body>
<h1>Portal #{tab_id}</h1>
<div id="status">loading</div>
<img src="/img/portal-{tab_id}.png?w=1600&h=900&s={tab_id * 41}" width="400" height="225" />
<div id="frames">{iframe_tags}</div>
<script>
(async () => {{
  const TAB_ID = {tab_id};
  // Allocate top-level portal state (~12 MiB)
  const buf = new Uint8Array(12 * 1024 * 1024);
  for (let p = 0; p < buf.length; p += 4096) buf[p] = (TAB_ID + (p >> 12)) & 0xFF;
  const frames = Array.from(document.querySelectorAll("iframe"));
  await Promise.all(frames.map(f => new Promise(res => {{
    if (f.dataset.loaded) return res();
    f.addEventListener("load", () => res(), {{ once: true }});
    setTimeout(res, 4000);
  }})));
  window.__ULTRA_STATE = {{ tabId: TAB_ID, marker: "portal-alive-" + TAB_ID, buf }};
  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_iframe_page(tab_id: int, slot: str, scale: float) -> bytes:
    mb = max(2, int(6 * scale))
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Iframe {slot} #{tab_id}</title></head>
<body style="margin:0;font-family:sans-serif;background:#1e293b;color:#e2e8f0;">
<div>Cross-origin iframe: {slot} #{tab_id}</div>
<img src="/img/if-{tab_id}-{slot}.png?w=640&h=360&s={tab_id * 13 + len(slot)}" width="160" height="90" />
<script>
(() => {{
  const data = new Uint8Array({mb} * 1024 * 1024);
  for (let p = 0; p < data.length; p += 4096) data[p] = (({tab_id} + (p >> 12)) & 0xFF) | 1;
  const items = [];
  for (let i = 0; i < 400; i++) {{
    const el = document.createElement("span");
    el.textContent = `{slot}-${{i}} `;
    document.body.appendChild(el);
    items.push({{ i, text: el.textContent }});
  }}
  window.__IFRAME_STATE = {{ data, items }};
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_bfcache_page(tab_id: int, hop: int, scale: float) -> bytes:
    mb = max(12, int(42 * scale))
    # Explicitly NO unload listener, NO WebRTC, NO MSE -> 100% BFCache eligible!
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>BFCache Tab #{tab_id} Hop {hop}</title></head>
<body>
<h1>BFCache Tab #{tab_id} — Hop {hop}</h1>
<div id="status">loading</div>
<img src="/img/bf-{tab_id}-{hop}.png?w=1920&h=1080&s={tab_id * 97 + hop * 13}" width="480" height="270" />
<div id="content"></div>
<script>
(async () => {{
  const TAB_ID = {tab_id};
  const HOP = {hop};
  const bufs = [];
  for (let i = 0; i < {mb}; i++) {{
    const u8 = new Uint8Array(1024 * 1024);
    for (let p = 0; p < u8.length; p += 4096) u8[p] = (TAB_ID + HOP + i + (p >> 12)) & 0xFF;
    bufs.push(u8);
  }}
  const root = document.getElementById("content");
  const frag = document.createDocumentFragment();
  for (let i = 0; i < 1500; i++) {{
    const p = document.createElement("p");
    p.textContent = `BFCache tab ${{TAB_ID}} hop ${{HOP}} paragraph ${{i}} retained across history navigation.`;
    frag.appendChild(p);
  }}
  root.appendChild(frag);
  const img = document.querySelector("img");
  await img.decode().catch(() => {{}});
  window.__ULTRA_STATE = {{ tabId: TAB_ID, hop: HOP, marker: `bf-${{TAB_ID}}-${{HOP}}`, bufs }};
  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


def render_media_page(tab_id: int, scale: float) -> bytes:
    buf_mb = max(8, int(24 * scale))
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Media Tab #{tab_id}</title></head>
<body>
<h1>Media Tab #{tab_id}</h1>
<div id="status">loading</div>
<audio id="aud" preload="auto" controls src="/media/track-{tab_id}.wav?dur=20"></audio>
<canvas id="vid" width="1280" height="720"></canvas>
<script>
(async () => {{
  const TAB_ID = {tab_id};
  const aud = document.getElementById("aud");
  // Wait for audio metadata + MediaCache buffering (spawns Utility audio process on play/decode)
  await new Promise(res => {{
    aud.addEventListener("canplaythrough", res, {{ once: true }});
    aud.addEventListener("error", res, {{ once: true }});
    setTimeout(res, 4000);
  }});
  // Also decode audio via WebAudio AudioContext to exercise Utility audio decoding
  try {{
    const resp = await fetch("/media/track-" + TAB_ID + ".wav?dur=6");
    const arr = await resp.arrayBuffer();
    const ctx = new OfflineAudioContext(2, 44100 * 2, 44100);
    window.__DECODED_AUDIO = await ctx.decodeAudioData(arr);
  }} catch (e) {{}}

  // Keep media-like segment ring buffers (~buf_mb MiB)
  const segments = [];
  for (let i = 0; i < {buf_mb}; i++) {{
    const seg = new Uint8Array(1024 * 1024);
    for (let p = 0; p < seg.length; p += 4096) seg[p] = (TAB_ID + i + (p >> 12)) & 0xFF;
    segments.push(seg);
  }}

  const cv = document.getElementById("vid");
  const c2d = cv.getContext("2d");
  c2d.fillStyle = "#1d4ed8";
  c2d.fillRect(0, 0, cv.width, cv.height);
  c2d.fillStyle = "#fff";
  c2d.fillText("Media Stream #" + TAB_ID, 40, 60);

  window.__ULTRA_STATE = {{ tabId: TAB_ID, marker: "media-alive-" + TAB_ID, segments }};
  document.getElementById("status").textContent = "ready";
  window.__ULTRA_READY = true;
}})();
</script>
</body>
</html>"""
    return html.encode("utf-8")


# ---------------------------------------------------------------------------
# Async HTTP Proxy Server
# ---------------------------------------------------------------------------

def route_request(target: str, method: str) -> tuple[int, str, bytes]:
    parsed = urlsplit(target)
    path = parsed.path or "/"
    qs = parse_qs(parsed.query)

    def qint(name: str, default: int) -> int:
        try:
            return int(qs.get(name, [default])[0])
        except Exception:
            return default

    def qfloat(name: str, default: float) -> float:
        try:
            return float(qs.get(name, [default])[0])
        except Exception:
            return default

    if path == "/manifest.json":
        scale = qfloat("scale", 1.0)
        return 200, "application/json", json.dumps(build_workload_manifest(scale)).encode("utf-8")
    if path == "/app":
        return 200, "text/html; charset=utf-8", render_spa_page(qint("id", 1), qfloat("scale", 1.0))
    if path == "/gallery":
        return 200, "text/html; charset=utf-8", render_gallery_page(qint("id", 1), qfloat("scale", 1.0))
    if path == "/doc":
        return 200, "text/html; charset=utf-8", render_docs_page(qint("id", 1), qfloat("scale", 1.0))
    if path == "/compute":
        return 200, "text/html; charset=utf-8", render_compute_page(qint("id", 1), qfloat("scale", 1.0))
    if path == "/news":
        return 200, "text/html; charset=utf-8", render_portal_page(qint("id", 1), qfloat("scale", 1.0))
    if path == "/iframe":
        slot = qs.get("slot", ["ad"])[0]
        return 200, "text/html; charset=utf-8", render_iframe_page(qint("id", 1), slot, qfloat("scale", 1.0))
    if path == "/bf":
        return 200, "text/html; charset=utf-8", render_bfcache_page(qint("id", 1), qint("hop", 1), qfloat("scale", 1.0))
    if path == "/media":
        return 200, "text/html; charset=utf-8", render_media_page(qint("id", 1), qfloat("scale", 1.0))
    if path.startswith("/img/"):
        w = qint("w", 1280)
        h = qint("h", 720)
        s = qint("s", 1)
        return 200, "image/png", make_png(w, h, s)
    if path.startswith("/anim/"):
        w = qint("w", 640)
        h = qint("h", 480)
        f = qint("f", 24)
        s = qint("s", 1)
        return 200, "image/gif", make_animated_gif(w, h, f, s)
    if path.startswith("/media/"):
        dur = qint("dur", 12)
        return 200, "audio/wav", make_wav(dur)
    if path == "/favicon.ico":
        return 204, "image/x-icon", b""

    return 200, "text/html; charset=utf-8", b"<!doctype html><html><body>OK</body></html>"


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            request_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
            if not request_line:
                break
            parts = request_line.decode("latin1", errors="replace").strip().split(" ")
            if len(parts) < 2:
                break
            method, target = parts[0], parts[1]

            # Read headers
            headers = {}
            while True:
                line = await reader.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                if b":" in line:
                    k, v = line.decode("latin1", errors="replace").split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            # Reject CONNECT (HTTPS telemetry/external pings from Firefox) quickly
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                break

            # Block non-.test / non-localhost external requests immediately (keeps run 100% isolated)
            host = urlsplit(target).hostname or headers.get("host", "").split(":")[0]
            if host and not (host.endswith(".test") or host in ("127.0.0.1", "localhost")):
                writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                break

            status, content_type, body = route_request(target, method)
            if method == "HEAD":
                body_len = len(body)
                body = b""
            else:
                body_len = len(body)

            # Support Range requests for <audio> / MediaCache
            range_hdr = headers.get("range")
            if status == 200 and range_hdr and range_hdr.startswith("bytes=") and body:
                spec = range_hdr[6:].split(",")[0].strip()
                start_s, end_s = spec.split("-", 1)
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else len(body) - 1
                end = min(end, len(body) - 1)
                if start <= end < len(body):
                    chunk = body[start : end + 1]
                    resp_hdr = (
                        f"HTTP/1.1 206 Partial Content\r\n"
                        f"Content-Type: {content_type}\r\n"
                        f"Content-Range: bytes {start}-{end}/{len(body)}\r\n"
                        f"Accept-Ranges: bytes\r\n"
                        f"Content-Length: {len(chunk)}\r\n"
                        f"Cache-Control: max-age=3600\r\n"
                        f"Connection: keep-alive\r\n\r\n"
                    ).encode("latin1")
                    writer.write(resp_hdr)
                    writer.write(chunk)
                    await writer.drain()
                    continue

            reason = {200: "OK", 204: "No Content", 404: "Not Found"}.get(status, "OK")
            resp_hdr = (
                f"HTTP/1.1 {status} {reason}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Accept-Ranges: bytes\r\n"
                f"Content-Length: {body_len}\r\n"
                f"Cache-Control: max-age=3600\r\n"
                f"Connection: keep-alive\r\n\r\n"
            ).encode("latin1")
            writer.write(resp_hdr)
            if body:
                writer.write(body)
            await writer.drain()

            if headers.get("connection", "").lower() == "close":
                break
    except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def run_server(host: str, port: int):
    server = await asyncio.start_server(handle_client, host, port)
    addrs = ", ".join(str(sock.getsockname()) for sock in server.sockets)
    print(f"[workload_proxy] listening on {addrs}", flush=True)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="Firefox ULTRA multi-origin workload proxy")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()
    asyncio.run(run_server(args.host, args.port))


if __name__ == "__main__":
    main()
