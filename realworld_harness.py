#!/usr/bin/env python3
"""
Firefox ULTRA Memory Real-World Large SPA Stress Benchmark Harness.

Safely clones ONLY session/auth state (cookies, certs, permissions, and APFS
CoW storage/default & permanent) from a seed profile (e.g. Firefox Developer
Edition) into an ephemeral /tmp profile with ALL extensions strictly stripped,
opens 80-120+ diverse real-world heavyweight SPAs across 9 categories, executes
safe read-only per-SPA interaction choreography (infinite feed scrolling,
comment hydration, Workspace/Drive/Gmail scroller hydration, Photopea/Grafana/
Desmos/TS Playground initialization, WebGL/Maps pan+zoom, PDF.js multi-page
canvas rendering), accurately detects auth / login-wall / CAPTCHA gates, and
measures exact macOS kernel phys_footprint & RSS + about:memory + wake latency.

Strict Safety & Privacy Invariants:
- NEVER modifies the seed profile; always operates on an ephemeral /tmp clone
  that is deleted in `finally`.
- NEVER enables extensions (`extensions.enabledScopes=0`,
  `extensions.autoDisableScopes=15`, `xpinstall.enabled=false`).
- NEVER prints, logs, or inspects cookie values, auth tokens, passwords, or
  private message contents. Private-inbox page titles and sensitive query
  strings are redacted automatically.
- NEVER solves, clicks through, waits out, or bypasses CAPTCHAs, Cloudflare
  Turnstile, AWS WAF, or anti-bot gates. Any gated tab is immediately recorded
  as `captcha_gated` with zero interaction.
- ALL in-page interactions are strictly read-only and non-destructive.
"""

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).parent))
from firefox_harness import (  # noqa: E402
    RUSAGE_INFO_V4,
    RusageInfoV4,
    MarionetteClient,
    _LIBSYSTEM,
    parse_about_memory_gz,
    parse_pref_value,
    pick_free_port,
    snapshot_os_memory,
)

def discover_dev_edition_profile() -> str:
    """Auto-discover local Firefox Developer Edition profile on macOS or Linux."""
    env_override = os.environ.get("FIREFOX_SEED_PROFILE", "").strip()
    if env_override:
        return env_override
    candidates = [
        Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles",
        Path.home() / ".mozilla" / "firefox",
    ]
    for base in candidates:
        if base.is_dir():
            matches = sorted(base.glob("*.dev-edition-default*"))
            if matches:
                return str(matches[0])
    return ""


DEFAULT_SEED_PROFILE = discover_dev_edition_profile()

# Hosts whose page titles / query strings may include personal email subjects,
# document names, or private chat titles; redact titles and strip queries.
PRIVATE_TITLE_HOSTS = {
    "mail.google.com",
    "gemini.google.com",
    "drive.google.com",
    "docs.google.com",
    "calendar.google.com",
    "keep.google.com",
    "chatgpt.com",
    "x.com",
    "twitter.com",
}

# ---------------------------------------------------------------------------
# Curated, Empirically Verified Real-World Large SPA Corpus
# Format: category -> list of (interaction_kind, url)
#
# Stratified round-robin ordering via build_url_list() ensures every category
# is balanced whether running --tabs 24 (smoke), --tabs 80 (15-20 GiB target),
# or --tabs 110+.
# ---------------------------------------------------------------------------
REALWORLD_CATEGORIES: dict[str, list[tuple[str, str]]] = {
    # 1. Google Workspace & AI SPAs (verified authenticated app shells + public Google)
    "google_workspace_ai": [
        ("google_workspace", "https://gemini.google.com/app"),
        ("google_workspace", "https://mail.google.com/mail/u/0/"),
        ("google_workspace", "https://drive.google.com/drive/my-drive"),
        ("google_workspace", "https://chatgpt.com/"),
        ("google_workspace", "https://docs.google.com/document/u/0/"),
        ("google_workspace", "https://docs.google.com/spreadsheets/u/0/"),
        ("google_workspace", "https://calendar.google.com/calendar/u/0/r"),
        ("google_workspace", "https://docs.google.com/presentation/u/0/"),
        ("google_workspace", "https://keep.google.com/"),
        ("infinite_feed", "https://www.google.com/search?q=firefox+spidermonkey+garbage+collector+architecture"),
        ("infinite_feed", "https://www.google.com/search?q=apple+silicon+unified+memory+bandwidth"),
        ("infinite_feed", "https://news.google.com/"),
    ],
    # 2. Heavy Video & Streaming SPAs (YouTube + Bilibili + Vimeo, audio muted)
    "video_streaming": [
        ("video_watch", "https://www.youtube.com/watch?v=kCc8FmEb1nY"),
        ("infinite_feed", "https://www.youtube.com/"),
        ("infinite_feed", "https://www.bilibili.com/"),
        ("infinite_feed", "https://www.bilibili.com/v/popular/all"),
        ("video_watch", "https://www.youtube.com/watch?v=aircAruvnKk"),
        ("video_watch", "https://www.youtube.com/watch?v=zjkBMFhNj_g"),
        ("infinite_feed", "https://www.bilibili.com/v/tech/"),
        ("infinite_feed", "https://vimeo.com/watch"),
        ("video_watch", "https://www.youtube.com/watch?v=7xTGNNLPyMI"),
        ("infinite_feed", "https://www.youtube.com/results?search_query=rust+systems+programming+conference"),
        ("infinite_feed", "https://www.bilibili.com/v/knowledge/"),
        ("video_watch", "https://www.youtube.com/watch?v=rfscVS0vtbw"),
        ("infinite_feed", "https://www.youtube.com/@3blue1brown/videos"),
        ("infinite_feed", "https://search.bilibili.com/all?keyword=firefox+%E5%86%85%E5%AD%98%E4%BC%98%E5%8C%96"),
        ("video_watch", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ],
    # 3. GitHub Heavy Code, PRs & Mega-Repos (verified logged-in)
    "github_dev": [
        ("github_heavy", "https://github.com/mozilla-firefox/firefox/blob/main/js/src/gc/GC.cpp"),
        ("github_heavy", "https://github.com/mozilla-firefox/firefox"),
        ("github_heavy", "https://github.com/rust-lang/rust/pulls"),
        ("github_heavy", "https://github.com/"),
        ("github_heavy", "https://github.com/torvalds/linux/blob/master/kernel/sched/core.c"),
        ("github_heavy", "https://github.com/rust-lang/rust"),
        ("github_heavy", "https://github.com/facebook/react"),
        ("github_heavy", "https://github.com/microsoft/vscode"),
        ("github_heavy", "https://github.com/llvm/llvm-project"),
        ("github_heavy", "https://github.com/v8/v8"),
        ("github_heavy", "https://github.com/kubernetes/kubernetes"),
        ("github_heavy", "https://github.com/trending"),
    ],
    # 4. Social & Infinite-Scroll SPAs (verified authenticated or non-gated public feeds)
    "social_feeds": [
        ("infinite_feed", "https://x.com/home"),
        ("infinite_feed", "https://www.xiaohongshu.com/explore"),
        ("infinite_feed", "https://www.reddit.com/"),
        ("infinite_feed", "https://www.reddit.com/r/programming/"),
        ("infinite_feed", "https://www.zhihu.com/explore"),
        ("infinite_feed", "https://news.ycombinator.com/"),
        ("infinite_feed", "https://www.reddit.com/r/rust/"),
        ("infinite_feed", "https://x.com/explore"),
        ("infinite_feed", "https://www.reddit.com/r/firefox/"),
        ("infinite_feed", "https://www.reddit.com/r/MachineLearning/"),
        ("infinite_feed", "https://www.reddit.com/r/LocalLLaMA/"),
        ("infinite_feed", "https://www.v2ex.com/"),
    ],
    # 5. WASM, Canvas, BI & Heavy Dev Interactive SPAs
    "wasm_bi_dev": [
        ("wasm_canvas_bi", "https://play.grafana.org/"),
        ("mega_dom_gallery", "https://leetcode.com/problemset/"),
        ("wasm_canvas_bi", "https://www.typescriptlang.org/play/"),
        ("wasm_canvas_bi", "https://www.photopea.com/"),
        ("wasm_canvas_bi", "https://www.desmos.com/calculator"),
        ("wasm_canvas_bi", "https://excalidraw.com/"),
        ("infinite_feed", "https://huggingface.co/models"),
        ("mega_dom_gallery", "https://developer.mozilla.org/en-US/docs/Web/API/WebGL_API"),
        ("infinite_feed", "https://stackoverflow.com/questions?tab=Votes"),
        ("infinite_feed", "https://huggingface.co/spaces"),
        ("mega_dom_gallery", "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference"),
    ],
    # 6. WebGL Maps & Interactive 3D Scenes
    "webgl_maps": [
        ("webgl_maps", "https://www.google.com/maps/@37.7749,-122.4194,13z"),
        ("webgl_maps", "https://threejs.org/examples/webgl_animation_keyframes.html"),
        ("webgl_maps", "https://www.windy.com/"),
        ("webgl_maps", "https://earth.nullschool.net/"),
        ("webgl_maps", "https://www.google.com/maps/@35.6762,139.6503,13z"),
        ("webgl_maps", "https://threejs.org/examples/webgl_materials_car.html"),
        ("webgl_maps", "https://www.openstreetmap.org/#map=13/37.7749/-122.4194"),
        ("webgl_maps", "https://threejs.org/examples/webgl_postprocessing_unreal_bloom.html"),
        ("webgl_maps", "https://threejs.org/examples/"),
    ],
    # 7. Finance Live Charts & Heavy News Portals
    "finance_news": [
        ("infinite_feed", "https://finance.yahoo.com/quote/NVDA/"),
        ("infinite_feed", "https://www.wired.com/"),
        ("infinite_feed", "https://www.cnn.com/"),
        ("infinite_feed", "https://finance.yahoo.com/quote/AAPL/"),
        ("infinite_feed", "https://www.theverge.com/"),
        ("infinite_feed", "https://www.bbc.com/news"),
        ("infinite_feed", "https://finance.yahoo.com/quote/GOOG/"),
        ("infinite_feed", "https://arstechnica.com/"),
        ("infinite_feed", "https://finance.yahoo.com/quote/MSFT/"),
        ("infinite_feed", "https://techcrunch.com/"),
        ("infinite_feed", "https://finance.yahoo.com/markets/"),
        ("infinite_feed", "https://finance.yahoo.com/"),
    ],
    # 8. High-Res Galleries & Product Showcases
    "galleries_media": [
        ("infinite_feed", "https://unsplash.com/"),
        ("infinite_feed", "https://images.nasa.gov/"),
        ("infinite_feed", "https://store.steampowered.com/"),
        ("mega_dom_gallery", "https://www.apple.com/macbook-pro/"),
        ("infinite_feed", "https://unsplash.com/t/nature"),
        ("mega_dom_gallery", "https://www.apple.com/apple-vision-pro/"),
        ("mega_dom_gallery", "https://www.apple.com/iphone/"),
        ("infinite_feed", "https://unsplash.com/t/architecture-interior"),
        ("mega_dom_gallery", "https://www.apple.com/ipad-pro/"),
    ],
    # 9. Multi-Page PDF.js (ArXiv) & Mega-DOM Reference (Wikipedia)
    "pdf_mega_dom": [
        ("pdf_viewer", "https://arxiv.org/pdf/2412.19437"),  # DeepSeek-V3 (53 pp)
        ("mega_dom_gallery", "https://en.wikipedia.org/wiki/World_War_II"),
        ("pdf_viewer", "https://arxiv.org/pdf/2303.08774"),  # GPT-4 Tech Report (100 pp)
        ("mega_dom_gallery", "https://en.wikipedia.org/wiki/List_of_Unicode_characters"),
        ("pdf_viewer", "https://arxiv.org/pdf/2302.13971"),  # LLaMA
        ("mega_dom_gallery", "https://arxiv.org/html/2412.19437v1"),
        ("pdf_viewer", "https://arxiv.org/pdf/1706.03762"),  # Attention Is All You Need
        ("mega_dom_gallery", "https://en.wikipedia.org/wiki/United_States"),
        ("mega_dom_gallery", "https://en.wikipedia.org/wiki/Linux_kernel"),
        ("mega_dom_gallery", "https://en.wikipedia.org/wiki/History_of_the_world"),
        ("mega_dom_gallery", "https://commons.wikimedia.org/wiki/Commons:Featured_pictures"),
        ("mega_dom_gallery", "https://en.wikipedia.org/wiki/Python_(programming_language)"),
    ],
}

# Flat corpus view kept for callers that inspect REALWORLD_CORPUS directly
REALWORLD_CORPUS: list[tuple[str, str, str]] = [
    (cat, ikind, url)
    for cat, items in REALWORLD_CATEGORIES.items()
    for ikind, url in items
]

# Overflow heavy variants used only when target_tabs > len(REALWORLD_CORPUS)
EXTRA_HEAVY_VARIANTS: list[tuple[str, str, str]] = [
    ("finance_news", "infinite_feed", "https://finance.yahoo.com/quote/AMZN/"),
    ("finance_news", "infinite_feed", "https://finance.yahoo.com/quote/META/"),
    ("finance_news", "infinite_feed", "https://finance.yahoo.com/quote/TSLA/"),
    ("finance_news", "infinite_feed", "https://finance.yahoo.com/quote/AMD/"),
    ("github_dev", "github_heavy", "https://github.com/pytorch/pytorch"),
    ("github_dev", "github_heavy", "https://github.com/tensorflow/tensorflow"),
    ("github_dev", "github_heavy", "https://github.com/golang/go"),
    ("github_dev", "github_heavy", "https://github.com/denoland/deno"),
    ("github_dev", "github_heavy", "https://github.com/oven-sh/bun"),
    ("github_dev", "github_heavy", "https://github.com/sveltejs/svelte"),
    ("github_dev", "github_heavy", "https://github.com/vuejs/core"),
    ("pdf_mega_dom", "pdf_viewer", "https://arxiv.org/pdf/2005.14165"),  # GPT-3 (75 pp)
    ("pdf_mega_dom", "pdf_viewer", "https://arxiv.org/pdf/2203.15556"),  # Chinchilla
    ("pdf_mega_dom", "mega_dom_gallery", "https://en.wikipedia.org/wiki/Operating_system"),
    ("pdf_mega_dom", "mega_dom_gallery", "https://en.wikipedia.org/wiki/Web_browser"),
    ("pdf_mega_dom", "mega_dom_gallery", "https://en.wikipedia.org/wiki/Compiler"),
    ("pdf_mega_dom", "mega_dom_gallery", "https://en.wikipedia.org/wiki/Machine_learning"),
    ("social_feeds", "infinite_feed", "https://www.reddit.com/r/cpp/"),
    ("social_feeds", "infinite_feed", "https://www.reddit.com/r/javascript/"),
    ("social_feeds", "infinite_feed", "https://www.reddit.com/r/linux/"),
    ("social_feeds", "infinite_feed", "https://www.reddit.com/r/webdev/"),
    ("webgl_maps", "webgl_maps", "https://threejs.org/examples/webgl_loader_gltf.html"),
    ("webgl_maps", "webgl_maps", "https://www.google.com/maps/@51.5074,-0.1278,13z"),
    ("video_streaming", "infinite_feed", "https://www.youtube.com/results?search_query=systems+engineering+talk+{i}"),
    ("google_workspace_ai", "infinite_feed", "https://www.google.com/search?q=webassembly+memory+management+{i}"),
    ("github_dev", "github_heavy", "https://github.com/search?q=language%3ARust+stars%3A%3E5000&type=repositories&p={i}"),
]


def build_url_list(target_tabs: int) -> list[tuple[str, str, str]]:
    """
    Build a deterministic, category-balanced list of (category, interaction_kind, url)
    via round-robin stratified sampling across all 9 SPA categories.
    """
    cat_names = list(REALWORLD_CATEGORIES.keys())
    cursors = {c: 0 for c in cat_names}
    urls: list[tuple[str, str, str]] = []

    while len(urls) < target_tabs:
        progressed = False
        for c in cat_names:
            if len(urls) >= target_tabs:
                break
            items = REALWORLD_CATEGORIES[c]
            idx = cursors[c]
            if idx < len(items):
                ikind, u = items[idx]
                urls.append((c, ikind, u))
                cursors[c] = idx + 1
                progressed = True
        if not progressed:
            break

    extra_idx = 0
    while len(urls) < target_tabs:
        cat, ikind, tpl = EXTRA_HEAVY_VARIANTS[extra_idx % len(EXTRA_HEAVY_VARIANTS)]
        urls.append((cat, ikind, tpl.format(i=extra_idx + 1)))
        extra_idx += 1

    return urls


def pid_phys_mb(pid: int) -> float:
    """Measure exact macOS kernel phys_footprint (MiB) for a single PID."""
    if not pid or _LIBSYSTEM is None:
        return 0.0
    ri = RusageInfoV4()
    if _LIBSYSTEM.proc_pid_rusage(pid, RUSAGE_INFO_V4, ctypes.byref(ri)) == 0:
        return round(ri.ri_phys_footprint / (1024 * 1024), 1)
    return 0.0


def sanitize_url_and_title(url: str, title: str) -> tuple[str, str]:
    """Strip sensitive query/fragment tokens and redact personal inbox/chat titles."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if host in PRIVATE_TITLE_HOSTS:
        safe_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"[:120]
        safe_title = f"<private:{host}>"
    else:
        # Keep short non-sensitive query params on public search/watch URLs, drop fragments
        q = f"?{parsed.query}" if parsed.query and len(parsed.query) <= 48 else ""
        safe_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}{q}"[:120]
        safe_title = (title or "").strip()[:80]
    return safe_url, safe_title


# ---------------------------------------------------------------------------
# In-Page Content Scripts (Marionette Content Context — Strictly Read-Only!)
# ---------------------------------------------------------------------------

INSPECT_SPA_JS = r"""
const done = arguments[arguments.length - 1];
try {
  const url = String(location.href || "");
  const docUri = String(document.documentURI || url);
  const host = String(location.hostname || "").toLowerCase();
  const title = String(document.title || "");
  const titleLow = title.toLowerCase();
  const urlLow = url.toLowerCase();

  const domNodes = document.getElementsByTagName("*").length;
  const imgs = document.images ? document.images.length : 0;
  let loadedImgs = 0;
  if (document.images) {
    for (let i = 0; i < document.images.length; i++) {
      if (document.images[i].complete && document.images[i].naturalWidth > 0) loadedImgs++;
    }
  }
  const canvases = document.querySelectorAll("canvas").length;
  const videos = document.querySelectorAll("video").length;
  const iframes = document.querySelectorAll("iframe").length;
  const scrollH = Math.max(
    document.documentElement ? document.documentElement.scrollHeight : 0,
    document.body ? document.body.scrollHeight : 0
  );

  // Coarse visible text snippet for gate detection only (NEVER logged or returned)
  const bodyText = (document.body ? (document.body.innerText || "") : "").slice(0, 5000);
  const bodyLow = bodyText.toLowerCase();

  const isVisible = (el) => {
    if (!el) return false;
    try {
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity) === 0) {
        return false;
      }
      const r = el.getBoundingClientRect();
      return r.width > 10 && r.height > 10;
    } catch (e) {
      return false;
    }
  };

  const isNetError =
    docUri.startsWith("about:neterror") ||
    docUri.startsWith("about:certerror") ||
    titleLow === "problem loading page" ||
    titleLow === "server not found";

  // 1. CAPTCHA / Anti-Bot Gate Detection (visibility-aware to avoid hidden modal false positives)
  const captchaSignals = [];
  if (
    titleLow.includes("just a moment") ||
    titleLow.includes("attention required") ||
    titleLow.includes("verify you are human") ||
    titleLow.includes("confirm you are human") ||
    titleLow.includes("human verification") ||
    titleLow.includes("are you a robot") ||
    titleLow.includes("access denied") ||
    titleLow.includes("ddos-guard") ||
    titleLow.includes("security check")
  ) {
    captchaSignals.push("title_challenge");
  }
  if (
    urlLow.includes("/sorry/index") ||
    urlLow.includes("/cdn-cgi/challenge") ||
    urlLow.includes("challenge-platform") ||
    /\/captcha(\/|\?|$)/i.test(urlLow)
  ) {
    captchaSignals.push("url_challenge");
  }
  const challengeSelectors = [
    "#challenge-running",
    "#challenge-stage",
    "#cf-challenge-running",
    ".cf-turnstile",
    "iframe[src*='challenges.cloudflare.com']",
    "iframe[src*='turnstile']",
    "#px-captcha",
    ".g-recaptcha",
    "iframe[src*='recaptcha/api2/bframe']",
    "iframe[src*='hcaptcha.com']",
    ".h-captcha",
    "[class*='geetest_panel']",
  ];
  let visibleChallenge = false;
  for (const sel of challengeSelectors) {
    const el = document.querySelector(sel);
    if (el && isVisible(el)) {
      visibleChallenge = true;
      break;
    }
  }
  if (visibleChallenge && domNodes < 1200) {
    captchaSignals.push("visible_challenge_dom");
  }
  if (
    domNodes < 1200 &&
    (bodyLow.includes("verify you are human") ||
      bodyLow.includes("let's confirm you are human") ||
      bodyLow.includes("confirm you are human") ||
      bodyLow.includes("checking your browser before accessing") ||
      bodyLow.includes("unusual traffic from your computer") ||
      bodyLow.includes("enable javascript and cookies to continue") ||
      bodyLow.includes("please verify that you are a human") ||
      bodyLow.includes("安全验证") ||
      bodyLow.includes("人机验证") ||
      bodyLow.includes("滑块验证"))
  ) {
    captchaSignals.push("challenge_body_text");
  }

  // 2. Domain-Scoped Authenticated App-Shell Indicators (coarse booleans only)
  const authSignals = [];
  const hostIs = (dom) => host === dom || host.endsWith("." + dom);

  if (hostIs("google.com")) {
    if (
      document.querySelector(
        "a[href*='SignOut'], a[aria-label*='Google Account'], img[src*='googleusercontent.com/ogw'], img[src*='lh3.googleusercontent.com'], a[href*='accounts.google.com/SignOutOptions']"
      )
    ) {
      authSignals.push("google_account");
    }
    if (host === "gemini.google.com" && document.querySelector("rich-textarea, bard-sidenav, chat-window, [aria-label*='Enter a prompt']")) {
      authSignals.push("gemini_shell");
    }
    if (host === "mail.google.com" && document.querySelector("div[role='main'] table, [gh='tl'], [data-tooltip='Inbox'], [aria-label='Compose']")) {
      authSignals.push("gmail_shell");
    }
    if (host === "docs.google.com" && document.querySelector(".docs-homescreen-grid, .docs-homescreen-container, #docs-editor")) {
      authSignals.push("gdocs_shell");
    }
    if (host === "drive.google.com" && document.querySelector("[data-target='my-drive'], [aria-label='My Drive'], [data-tooltip='My Drive'], .a-s-tb-sc-Ja")) {
      authSignals.push("gdrive_shell");
    }
    if (host === "calendar.google.com" && document.querySelector("[role='grid'][aria-label], [data-viewkey]")) {
      authSignals.push("gcal_shell");
    }
    if (host === "keep.google.com" && document.querySelector("[aria-label*='Take a note'], .notes-container, [role='main']")) {
      authSignals.push("gkeep_shell");
    }
  }
  if (hostIs("youtube.com") && document.querySelector("button#avatar-btn, ytd-topbar-menu-button-renderer img#img")) {
    authSignals.push("youtube_authed");
  }
  if (hostIs("bilibili.com") && document.querySelector(".header-avatar-wrap, .bili-avatar, a[href*='space.bilibili.com']")) {
    authSignals.push("bilibili_authed");
  }
  if (hostIs("github.com") && document.querySelector("meta[name='user-login'][content]:not([content=''])")) {
    authSignals.push("github_authed");
  }
  if (
    (hostIs("x.com") || hostIs("twitter.com")) &&
    document.querySelector("[data-testid='SideNav_AccountSwitcher_Button'], [data-testid='AppTabBar_Profile_Link'], [data-testid='tweetTextarea_0']")
  ) {
    authSignals.push("x_authed");
  }
  if (
    hostIs("reddit.com") &&
    document.querySelector("#expand-user-drawer-button, faceplate-tracker[noun='profile'], shreddit-app[user-logged-in='true'], [id*='USER_DROPDOWN']")
  ) {
    authSignals.push("reddit_authed");
  }
  if (hostIs("zhihu.com") && document.querySelector(".AppHeader-profileAvatar, img.Avatar.AppHeader-profileAvatar")) {
    authSignals.push("zhihu_authed");
  }
  if (
    hostIs("xiaohongshu.com") &&
    document.querySelector(".user.side-bar-component a[href*='/user/profile/'], .side-bar-component .avatar, a.link-wrapper[href*='/user/profile/']")
  ) {
    authSignals.push("xhs_authed");
  }
  if (hostIs("chatgpt.com")) {
    const hasLoginBtn = !!document.querySelector("[data-testid='login-button']");
    const hasShell = !!document.querySelector("#prompt-textarea, [data-testid='profile-button'], nav[aria-label='Chat history'], main textarea, main [contenteditable='true']");
    if (hasShell && !hasLoginBtn) authSignals.push("chatgpt_shell");
  }
  if (hostIs("linux.do") && (document.querySelector(".current-user, #current-user, html.logged-in") || /^\(\d+\)\s/.test(title))) {
    authSignals.push("discourse_authed");
  }
  if (hostIs("v2ex.com") && document.querySelector("#Top a[href^='/member/']")) {
    authSignals.push("v2ex_authed");
  }

  // 3. Login-Wall Detection (visibility-aware & redirect-aware)
  const loginSignals = [];
  if (
    host.startsWith("accounts.") ||
    host.startsWith("auth.") ||
    host.startsWith("login.") ||
    host.startsWith("passport.") ||
    host.startsWith("sso.")
  ) {
    loginSignals.push("auth_host_redirect");
  }
  if (/\/(servicelogin|signin|sign-in|login|i\/flow\/login|oauth\/authorize|auth\/login)(\/|\?|$)/i.test(url)) {
    loginSignals.push("auth_path_redirect");
  }
  let visiblePwd = 0;
  for (const inp of document.querySelectorAll("input[type='password']")) {
    if (isVisible(inp)) visiblePwd++;
  }
  if (visiblePwd > 0 && domNodes < 1200 && authSignals.length === 0) {
    loginSignals.push("visible_password_form");
  }
  const signInTitle = /\b(sign in|log in|login)\b|登录/.test(titleLow);
  if (signInTitle && domNodes < 900 && authSignals.length === 0) {
    loginSignals.push("login_title");
  }
  const visibleLoginWallModal = document.querySelector(
    "[class*='SignFlow'], [class*='signFlow'], [class*='LoginModal'], [class*='login-modal']"
  );
  if (visibleLoginWallModal && isVisible(visibleLoginWallModal) && domNodes < 700 && authSignals.length === 0) {
    loginSignals.push("visible_login_modal");
  }

  const isPdfJs = !!document.querySelector("#viewer.pdfViewer, .pdfViewer .page");
  const perfHeapMb =
    window.performance && window.performance.memory && window.performance.memory.usedJSHeapSize
      ? Math.round((window.performance.memory.usedJSHeapSize / 1048576) * 10) / 10
      : null;

  done({
    url,
    host,
    title: title.slice(0, 100),
    domNodes,
    imgs,
    loadedImgs,
    canvases,
    videos,
    iframes,
    scrollH,
    isNetError,
    isPdfJs,
    perfHeapMb,
    captchaSignals,
    loginSignals,
    authSignals,
    readyState: document.readyState,
  });
} catch (e) {
  done({ error: String(e) });
}
"""


INTERACT_SPA_JS = r"""
const kind = arguments[0];
const done = arguments[arguments.length - 1];
(async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let steps = 0;
  const actions = [];

  const findMainScroller = () => {
    const docScroller = document.scrollingElement || document.documentElement;
    const docOverflow = (docScroller ? docScroller.scrollHeight : 0) - window.innerHeight;
    let best = docScroller;
    let bestScore = docOverflow > 300 ? docOverflow : 0;

    // Prefer large inner overflow-y scrollers used by Gmail, Drive, Gemini, ChatGPT, XHS, Grafana
    const candidates = document.querySelectorAll(
      "main, [role='main'], .docs-homescreen-grid, #viewerContainer, [data-testid='primaryColumn'], section, div"
    );
    const limit = Math.min(candidates.length, 600);
    for (let i = 0; i < limit; i++) {
      const el = candidates[i];
      if (!el || el === document.body || el === document.documentElement) continue;
      if (el.clientHeight < 260 || el.clientWidth < 300) continue;
      const overflow = el.scrollHeight - el.clientHeight;
      if (overflow < 260) continue;
      const st = getComputedStyle(el);
      if (st.overflowY === "auto" || st.overflowY === "scroll") {
        const areaWeight = (el.clientWidth * el.clientHeight) / (window.innerWidth * window.innerHeight || 1);
        const score = overflow * Math.min(areaWeight, 1.5);
        if (docOverflow <= 250 ? score > bestScore : areaWeight > 0.35 && score > bestScore * 1.2) {
          bestScore = score;
          best = el;
        }
      }
    }
    return best;
  };

  const scrollBurst = async (scroller, bursts, stepPx, pauseMs) => {
    const isDoc =
      !scroller ||
      scroller === document.scrollingElement ||
      scroller === document.documentElement ||
      scroller === document.body;
    for (let i = 0; i < bursts; i++) {
      if (isDoc) {
        window.scrollBy({ top: stepPx, behavior: "smooth" });
      } else {
        scroller.scrollTop += stepPx;
        scroller.dispatchEvent(new Event("scroll", { bubbles: true }));
      }
      steps++;
      await sleep(pauseMs);
    }
  };

  try {
    const host = String(location.hostname || "").toLowerCase();

    if (kind === "pdf_viewer") {
      // PDF.js: scroll smoothly across 16-24 pages so PDF.js renders page canvases & font tables
      const vc = document.getElementById("viewerContainer") || document.scrollingElement || document.documentElement;
      const maxH = Math.max((vc && vc.scrollHeight) || 0, 24000);
      const pagesToSweep = 16;
      const stepPx = Math.min(2000, Math.max(950, Math.floor(maxH / (pagesToSweep + 2))));
      for (let i = 1; i <= pagesToSweep; i++) {
        vc.scrollTop = Math.min(maxH, i * stepPx);
        vc.dispatchEvent(new Event("scroll", { bubbles: true }));
        steps++;
        await sleep(240);
      }
      actions.push(`pdf_sweep_${pagesToSweep}`);
    } else if (kind === "video_watch") {
      // YouTube / Bilibili watch pages: hydrate player + sidebar + scroll deep into comment threads
      await sleep(700);
      await scrollBurst(document.scrollingElement || document.documentElement, 5, 1300, 480);
      actions.push("video_comments_scroll");
    } else if (kind === "google_workspace") {
      // Strictly READ-ONLY hydration & list/grid scrolling (NEVER click delete/send/compose/logout)
      await sleep(600);
      const scroller = findMainScroller();
      await scrollBurst(scroller, 4, 1100, 420);
      actions.push("workspace_readonly_scroll");
    } else if (kind === "github_heavy") {
      // Large source files, PR lists, repo READMEs: scroll to hydrate syntax lines & widgets
      const scroller = findMainScroller();
      await scrollBurst(scroller, 5, 1500, 420);
      actions.push("github_code_scroll");
    } else if (kind === "wasm_canvas_bi") {
      // Read-only WASM/Canvas/BI workspace initialization
      if (host.includes("photopea.com")) {
        // Safely dismiss Photopea landing splash ("Start using Photopea") to mount WASM/Canvas workspace
        const startBtn = Array.from(document.querySelectorAll("button, a, div")).find(
          (el) => (el.textContent || "").trim() === "Start using Photopea"
        );
        if (startBtn) {
          startBtn.click();
          steps++;
          actions.push("photopea_start_workspace");
          await sleep(1800);
        }
      }
      if (host.includes("play.grafana.org")) {
        // Scroll Grafana dashboard to hydrate all uPlot/Canvas panels
        const scroller = findMainScroller();
        await scrollBurst(scroller, 4, 1100, 450);
        actions.push("grafana_panels_scroll");
      } else {
        // Desmos / Excalidraw / TS Playground / Photopea canvas wheel zoom & scroll
        const target = document.querySelector("canvas") || document.body;
        if (target) {
          const rect = target.getBoundingClientRect();
          const cx = Math.max(200, Math.floor(rect.left + rect.width / 2));
          const cy = Math.max(200, Math.floor(rect.top + rect.height / 2));
          for (let i = 0; i < 4; i++) {
            target.dispatchEvent(
              new WheelEvent("wheel", {
                bubbles: true,
                cancelable: true,
                clientX: cx,
                clientY: cy,
                deltaY: i % 2 === 0 ? -180 : 120,
              })
            );
            steps++;
            await sleep(280);
          }
          actions.push("canvas_wheel_zoom");
        }
        const scroller = findMainScroller();
        await scrollBurst(scroller, 3, 900, 320);
      }
    } else if (kind === "webgl_maps") {
      // Google Maps, OpenStreetMap, Windy, Earth Nullschool, Three.js WebGL scenes:
      // safe viewport wheel zoom + smooth mouse drag pan to load fresh WebGL tiles/textures
      const target = document.querySelector("canvas") || document.querySelector(".leaflet-container") || document.body;
      if (target) {
        const rect = target.getBoundingClientRect();
        const cx = Math.max(220, Math.floor(rect.left + rect.width / 2));
        const cy = Math.max(220, Math.floor(rect.top + rect.height / 2));
        for (let i = 0; i < 4; i++) {
          target.dispatchEvent(
            new WheelEvent("wheel", {
              bubbles: true,
              cancelable: true,
              clientX: cx,
              clientY: cy,
              deltaY: i < 2 ? -200 : 140,
            })
          );
          steps++;
          await sleep(320);
        }
        target.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, clientX: cx, clientY: cy, buttons: 1 }));
        for (let dx = 30; dx <= 180; dx += 30) {
          target.dispatchEvent(
            new MouseEvent("mousemove", {
              bubbles: true,
              clientX: cx + dx,
              clientY: cy + Math.floor(dx / 2),
              buttons: 1,
            })
          );
          await sleep(65);
        }
        target.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, clientX: cx + 180, clientY: cy + 90 }));
        steps++;
        actions.push("webgl_zoom_pan");
      }
      if ((document.documentElement.scrollHeight || 0) > window.innerHeight + 300) {
        await scrollBurst(document.scrollingElement || document.documentElement, 3, 900, 260);
      }
    } else if (kind === "mega_dom_gallery") {
      // Wikipedia mega-DOM, Apple scroll showcases, LeetCode, MDN: 6 bursts across long page
      const scroller = findMainScroller();
      await scrollBurst(scroller, 6, 1600, 400);
      actions.push("megadom_gallery_scroll");
    } else {
      // Default infinite_feed: YouTube/Bilibili/Reddit/X/XHS/Zhihu/Unsplash/Finance/News
      const scroller = findMainScroller();
      await scrollBurst(scroller, 5, 1500, 460);
      actions.push("infinite_feed_scroll");
    }

    await sleep(650);
    done({ ok: true, steps, actions });
  } catch (e) {
    done({ ok: false, steps, actions, error: String(e) });
  }
})();
"""


def classify_tab_status(
    *,
    crashed: bool,
    inspect_before: dict,
    inspect_after: dict,
    script_error: str,
) -> str:
    """
    Classify a tab into one of:
      ok_authenticated | ok_public | login_wall | captcha_gated | error_or_timeout | crashed
    """
    if crashed:
        return "crashed"

    info = inspect_after if inspect_after and not inspect_after.get("error") else inspect_before
    if not info or info.get("error") or info.get("isNetError"):
        return "error_or_timeout"

    url = str(info.get("url") or "")
    if not url or url.startswith("about:blank") or url.startswith("about:neterror"):
        return "error_or_timeout"

    captcha_sigs = info.get("captchaSignals") or inspect_before.get("captchaSignals") or []
    if captcha_sigs:
        return "captcha_gated"

    auth_sigs = info.get("authSignals") or inspect_before.get("authSignals") or []
    login_sigs = info.get("loginSignals") or inspect_before.get("loginSignals") or []

    # Explicit login-host or login-path redirect without positive auth signals => login_wall
    if login_sigs and not auth_sigs:
        return "login_wall"

    dom_nodes = int(info.get("domNodes") or 0)
    canvases = int(info.get("canvases") or 0)
    if dom_nodes < 15 and canvases == 0:
        return "error_or_timeout"

    if script_error and dom_nodes < 30 and canvases == 0:
        return "error_or_timeout"

    if auth_sigs:
        return "ok_authenticated"
    return "ok_public"


# ---------------------------------------------------------------------------
# Ephemeral Seed Profile Cloning & Clean Extension-Free Prefs
# ---------------------------------------------------------------------------

def clone_seed_profile_safely(seed_dir: Path, dst_dir: Path) -> dict:
    """
    Create an ephemeral profile copying ONLY auth/session files (cookies,
    certs, permissions, and APFS CoW storage/default & permanent).
    NEVER modifies seed_dir and NEVER copies extensions or caches.
    """
    copied = []
    if not seed_dir.exists():
        return {"seeded": False, "reason": f"seed profile missing: {seed_dir}"}

    auth_files = [
        "cookies.sqlite",
        "cookies.sqlite-wal",
        "cookies.sqlite-shm",
        "cert9.db",
        "key4.db",
        "permissions.sqlite",
        "containers.json",
        "SiteSecurityServiceState.bin",
        "storage.sqlite",
        "webappsstore.sqlite",
        "webappsstore.sqlite-wal",
        "webappsstore.sqlite-shm",
        "logins.json",
        "logins.db",
    ]
    for fn in auth_files:
        src = seed_dir / fn
        if src.is_file():
            try:
                shutil.copy2(src, dst_dir / fn)
                copied.append(fn)
            except OSError:
                pass

    # Clone persistent origin storage (localStorage / IndexedDB) using APFS CoW
    # (`cp -c -R`) on macOS so it uses ~0 extra disk space and finishes fast,
    # skipping ephemeral caches & temporary storage.
    storage_dst = dst_dir / "storage"
    for sub in ("default", "permanent"):
        src_sub = seed_dir / "storage" / sub
        if src_sub.is_dir():
            storage_dst.mkdir(parents=True, exist_ok=True)
            dst_sub = storage_dst / sub
            if sys.platform == "darwin":
                res = subprocess.run(
                    ["cp", "-c", "-R", str(src_sub), str(dst_sub)],
                    capture_output=True,
                )
                if res.returncode == 0:
                    copied.append(f"storage/{sub}(CoW)")
                    continue
            shutil.copytree(src_sub, dst_sub, dirs_exist_ok=True)
            copied.append(f"storage/{sub}")

    return {"seeded": True, "seed_dir": "<redacted-seed-profile>", "copied": copied}


def write_realworld_prefs(
    profile_dir: Path,
    marionette_port: int,
    extra_prefs: dict,
    proxy_mode: str = "auto",
):
    proxy_type_map = {"direct": 0, "auto": 4, "system": 5}
    proxy_type = proxy_type_map.get(proxy_mode, 4)
    prefs = {
        "marionette.port": marionette_port,
        # Default "auto" (4) matches Dev Edition's direct/TUN routing & avoids
        # single-proxy 32-connection starvation across 80-120 concurrent tabs.
        "network.proxy.type": proxy_type,
        "network.trr.mode": 5,
        "network.http.max-persistent-connections-per-proxy": 256,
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
        # Strictly disable all extensions/add-ons
        "extensions.update.enabled": False,
        "extensions.autoDisableScopes": 15,
        "extensions.enabledScopes": 0,
        "xpinstall.enabled": False,
        # Mute all media & block noisy autoplay while still loading video SPAs
        "media.volume_scale": "0.0",
        "media.autoplay.default": 5,
        "dom.disable_open_during_load": False,
        "dom.max_script_run_time": 45,
        "toolkit.asyncshutdown.crash_timeout": 20000,
        # Prevent modal permission prompts (geolocation/notifications/etc.)
        "permissions.default.geo": 2,
        "permissions.default.desktop-notification": 2,
        "permissions.default.camera": 2,
        "permissions.default.microphone": 2,
    }
    prefs.update(extra_prefs)
    lines = [f"user_pref({json.dumps(k)}, {json.dumps(v)});" for k, v in sorted(prefs.items())]
    (profile_dir / "user.js").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Main Benchmark Runner
# ---------------------------------------------------------------------------

def run_realworld_benchmark(args) -> dict:
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    marionette_port = pick_free_port()
    profile_dir = Path(tempfile.mkdtemp(prefix="ff-realworld-profile-", dir="/tmp"))

    seed_info = {"seeded": False}
    if not args.no_seed_profile and args.seed_profile:
        seed_info = clone_seed_profile_safely(Path(args.seed_profile), profile_dir)
        print(
            f"[realworld] Ephemeral profile cloned (extensions stripped): "
            f"{len(seed_info.get('copied', []))} items -> {profile_dir}",
            flush=True,
        )
    elif not args.no_seed_profile:
        print(
            "[realworld] No local Dev Edition profile auto-discovered; "
            "running with fresh unseeded profile (pass --seed-profile <path> to enable).",
            flush=True,
        )

    extra_prefs = {}
    for item in args.setpref or []:
        k, v = item.split("=", 1)
        extra_prefs[k.strip()] = parse_pref_value(v.strip())
    write_realworld_prefs(profile_dir, marionette_port, extra_prefs, proxy_mode=args.proxy_mode)

    ff_log = open(out_dir / "firefox.log", "w")
    ff_cmd = [
        str(Path(args.binary).resolve()),
        "--no-remote",
        "-profile",
        str(profile_dir),
        "--marionette",
    ]
    if not args.no_headless:
        ff_cmd.extend(["--headless", "--window-size=1440,900"])

    env = os.environ.copy()
    env["MOZ_NO_REMOTE"] = "1"
    env["MOZ_REMOTE_ALLOW_SYSTEM_ACCESS"] = "1"
    env.setdefault("MOZ_DISABLE_CONTENT_SANDBOX", "0")
    print(f"[realworld] Launching Firefox: {' '.join(ff_cmd)}", flush=True)
    ff_proc = subprocess.Popen(ff_cmd, stdout=ff_log, stderr=subprocess.STDOUT, env=env)

    urls = build_url_list(args.tabs)
    report = {
        "label": args.label,
        "suite": "realworld_large_spa",
        "binary": str(Path(args.binary).resolve()),
        "tab_count": len(urls),
        "interactive": not args.no_interact,
        "proxy_mode": args.proxy_mode,
        "seed_info": seed_info,
        "setpref": extra_prefs,
        "stages": {},
        "timeline": [],
        "load_summary": {},
        "tabs": [],
        "verification": {},
        "crashes": 0,
    }

    client = None
    try:
        client = MarionetteClient("127.0.0.1", marionette_port, timeout=300.0)
        client.connect(deadline=75.0)
        client.new_session()
        client.set_context("chrome")
        # Ensure desktop 1440x900 viewport so SPAs hydrate full sidebars/comments/canvases
        client.execute_chrome_async(
            """
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            win.resizeTo(1440, 900);
            return { w: win.outerWidth, h: win.outerHeight };
            """,
            [],
            timeout_ms=15000,
        )
        time.sleep(2.0)

        report["stages"]["startup"] = snapshot_os_memory(ff_proc.pid)
        print(
            f"[realworld] Startup: {report['stages']['startup']['process_count']} procs, "
            f"phys={report['stages']['startup']['total_phys_gib']} GiB, "
            f"rss={report['stages']['startup']['total_rss_gib']} GiB",
            flush=True,
        )

        batch_size = args.batch_size
        per_batch_wait_ms = args.batch_wait_ms
        status_counts: Counter = Counter()
        per_category: dict[str, dict] = {}
        tab_records: list[dict] = []

        total_load_delta_mb = 0.0
        total_interact_delta_mb = 0.0
        total_dom_before = 0
        total_dom_after = 0
        total_img_before = 0
        total_img_after = 0
        total_canvases = 0

        opened_total = 0

        for start in range(0, len(urls), batch_size):
            batch = urls[start : start + batch_size]
            batch_urls = [u for _, _, u in batch]

            # Record existing Marionette window handles before opening the wave
            client.set_context("content")
            handles_before = set(client.send("WebDriver:GetWindowHandles"))

            client.set_context("chrome")
            mem_wave_pre = snapshot_os_memory(ff_proc.pid)

            js_open_wave = """
            const urls = __args[0];
            const waitMs = __args[1];
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            const gBrowser = win.gBrowser;
            const principal = Services.scriptSecurityManager.getSystemPrincipal();
            const items = [];
            let finished = 0;

            await new Promise(resolve => {
              const timer = win.setTimeout(() => { cleanup(); resolve(); }, waitMs);
              const listener = {
                onStateChange(aBrowser, aWP, aReq, aFlags, aStatus) {
                  const STOP = Ci.nsIWebProgressListener.STATE_STOP;
                  const NET = Ci.nsIWebProgressListener.STATE_IS_NETWORK;
                  if ((aFlags & STOP) && (aFlags & NET)) {
                    const it = items.find(x => x.tab.linkedBrowser === aBrowser);
                    if (it && !it.done && aBrowser.currentURI && aBrowser.currentURI.spec !== "about:blank") {
                      it.done = true;
                      it.status = aStatus;
                      finished++;
                      if (finished >= items.length) {
                        cleanup();
                        resolve();
                      }
                    }
                  }
                }
              };
              function cleanup() {
                clearTimeout(timer);
                try { gBrowser.removeTabsProgressListener(listener); } catch (e) {}
              }
              gBrowser.addTabsProgressListener(listener);
              for (const u of urls) {
                const t = gBrowser.addTab(u, {
                  triggeringPrincipal: principal,
                  inBackground: false,
                  skipAnimation: true,
                });
                gBrowser.selectedTab = t;
                items.push({ tab: t, url: u, done: false, status: -1 });
              }
            });

            // Hydration settle so initial SPA shells mount before inspection/interaction
            await new Promise(r => win.setTimeout(r, 2200));

            return items.map(it => {
              const b = it.tab.linkedBrowser;
              return {
                url: it.url,
                done: it.done,
                tabIdx: gBrowser.tabs.indexOf(it.tab),
                osPid: b && b.frameLoader && b.frameLoader.remoteTab ? b.frameLoader.remoteTab.osPid : 0,
                curUri: b && b.currentURI ? b.currentURI.spec : "",
                title: it.tab.label || "",
                crashed: !!(b && b.isCrashed) || it.tab.hasAttribute("crashed"),
              };
            });
            """
            wave_items = client.execute_chrome_async(
                js_open_wave,
                [batch_urls, per_batch_wait_ms],
                timeout_ms=max(60000, per_batch_wait_ms + 40000),
            )

            mem_wave_loaded = snapshot_os_memory(ff_proc.pid)
            wave_load_mb = (mem_wave_loaded["total_phys_bytes"] - mem_wave_pre["total_phys_bytes"]) / 1048576.0
            total_load_delta_mb += wave_load_mb

            client.set_context("content")
            handles_after = client.send("WebDriver:GetWindowHandles")
            new_handles = [h for h in handles_after if h not in handles_before]

            mem_int_wave_pre = snapshot_os_memory(ff_proc.pid)

            for j, ((cat, ikind, orig_url), winfo) in enumerate(zip(batch, wave_items)):
                opened_total += 1
                handle = new_handles[j] if j < len(new_handles) else None
                pid_before_mb = pid_phys_mb(winfo.get("osPid", 0))
                before_info: dict = {}
                after_info: dict = {}
                interact_res: dict = {}
                script_err = ""
                crashed = bool(winfo.get("crashed"))

                if handle and not crashed:
                    try:
                        # Bring tab to foreground briefly so layout/IntersectionObserver/rAF run
                        client.set_context("chrome")
                        client.execute_chrome_async(
                            """
                            const idx = __args[0];
                            const win = Services.wm.getMostRecentWindow("navigator:browser");
                            if (idx >= 0 && idx < win.gBrowser.tabs.length) {
                              win.gBrowser.selectedTab = win.gBrowser.tabs[idx];
                            }
                            await new Promise(r => win.setTimeout(r, 300));
                            return true;
                            """,
                            [winfo["tabIdx"]],
                            timeout_ms=15000,
                        )

                        client.set_context("content")
                        client.send("WebDriver:SwitchToWindow", {"handle": handle, "focus": True})
                        client.send("WebDriver:SetTimeouts", {"script": 30000})

                        r_pre = client.send(
                            "WebDriver:ExecuteAsyncScript",
                            {"script": INSPECT_SPA_JS, "args": []},
                        )
                        before_info = r_pre.get("value", {}) if isinstance(r_pre, dict) else {}

                        # Strict rule: NEVER interact with CAPTCHA/bot gates, neterrors, or login walls
                        pre_status = classify_tab_status(
                            crashed=crashed,
                            inspect_before=before_info,
                            inspect_after={},
                            script_error="",
                        )
                        if (
                            not args.no_interact
                            and pre_status in ("ok_authenticated", "ok_public")
                        ):
                            r_int = client.send(
                                "WebDriver:ExecuteAsyncScript",
                                {"script": INTERACT_SPA_JS, "args": [ikind]},
                            )
                            interact_res = r_int.get("value", {}) if isinstance(r_int, dict) else {}
                            r_post = client.send(
                                "WebDriver:ExecuteAsyncScript",
                                {"script": INSPECT_SPA_JS, "args": []},
                            )
                            after_info = r_post.get("value", {}) if isinstance(r_post, dict) else {}
                        else:
                            after_info = before_info
                    except Exception as e:
                        script_err = str(e)[:120]

                # Re-check crash status & post-interaction PID footprint
                client.set_context("chrome")
                tab_post = client.execute_chrome_async(
                    """
                    const idx = __args[0];
                    const win = Services.wm.getMostRecentWindow("navigator:browser");
                    const t = win.gBrowser.tabs[idx];
                    const b = t ? t.linkedBrowser : null;
                    return {
                      osPid: b && b.frameLoader && b.frameLoader.remoteTab ? b.frameLoader.remoteTab.osPid : 0,
                      crashed: !!(b && b.isCrashed) || !!(t && t.hasAttribute("crashed")),
                    };
                    """,
                    [winfo["tabIdx"]],
                    timeout_ms=15000,
                )
                crashed = crashed or bool(tab_post.get("crashed"))
                pid_after_mb = pid_phys_mb(tab_post.get("osPid", 0))

                status = classify_tab_status(
                    crashed=crashed,
                    inspect_before=before_info,
                    inspect_after=after_info,
                    script_error=script_err,
                )

                b_info = before_info if isinstance(before_info, dict) else {}
                a_info = after_info if isinstance(after_info, dict) else {}
                eff_info = a_info if a_info else b_info

                raw_final_url = (
                    a_info.get("url")
                    or b_info.get("url")
                    or winfo.get("curUri")
                    or orig_url
                )
                raw_title = (
                    a_info.get("title")
                    or b_info.get("title")
                    or winfo.get("title")
                    or ""
                )
                safe_url, safe_title = sanitize_url_and_title(raw_final_url, raw_title)

                dom_pre = int(b_info.get("domNodes") or 0)
                dom_post = int(eff_info.get("domNodes") or 0)
                img_pre = int(b_info.get("loadedImgs") or 0)
                img_post = int(eff_info.get("loadedImgs") or 0)
                canvases = int(eff_info.get("canvases") or 0)
                scroll_h = int(eff_info.get("scrollH") or 0)
                perf_heap_mb = eff_info.get("perfHeapMb")

                total_dom_before += dom_pre
                total_dom_after += dom_post
                total_img_before += img_pre
                total_img_after += img_post
                total_canvases += canvases

                status_counts[status] += 1
                cat_bucket = per_category.setdefault(
                    cat,
                    {
                        "total": 0,
                        "ok_authenticated": 0,
                        "ok_public": 0,
                        "login_wall": 0,
                        "captcha_gated": 0,
                        "error_or_timeout": 0,
                        "crashed": 0,
                    },
                )
                cat_bucket["total"] += 1
                cat_bucket[status] += 1

                tab_records.append(
                    {
                        "idx": winfo["tabIdx"],
                        "seq": opened_total,
                        "category": cat,
                        "interaction_kind": ikind,
                        "url": orig_url,
                        "final_url": safe_url,
                        "title": safe_title,
                        "status": status,
                        "load_done": bool(winfo.get("done")),
                        "dom_nodes_before": dom_pre,
                        "dom_nodes": dom_post,
                        "images_loaded_before": img_pre,
                        "images_loaded": img_post,
                        "canvases": canvases,
                        "scroll_height_after": scroll_h,
                        "perf_heap_mb": perf_heap_mb,
                        "pid_phys_before_mb": pid_before_mb,
                        "pid_phys_after_mb": pid_after_mb,
                        "interaction_steps": int(interact_res.get("steps") or 0),
                        "interaction_actions": interact_res.get("actions") or [],
                        "auth_signals": (after_info or before_info).get("authSignals") or [],
                        "login_signals": before_info.get("loginSignals") or [],
                        "captcha_signals": before_info.get("captchaSignals") or [],
                        "script_error": script_err,
                    }
                )

            mem_int_wave_post = snapshot_os_memory(ff_proc.pid)
            wave_int_mb = (mem_int_wave_post["total_phys_bytes"] - mem_int_wave_pre["total_phys_bytes"]) / 1048576.0
            total_interact_delta_mb += wave_int_mb

            mem_int_wave_post["tabs_opened"] = opened_total
            report["timeline"].append(mem_int_wave_post)
            if opened_total % max(batch_size * 2, 8) == 0 or opened_total == len(urls):
                print(
                    f"[realworld] Loaded+interacted {opened_total}/{len(urls)} tabs "
                    f"(auth={status_counts['ok_authenticated']}, pub={status_counts['ok_public']}, "
                    f"login={status_counts['login_wall']}, gated={status_counts['captcha_gated']}, "
                    f"err={status_counts['error_or_timeout']}, crash={status_counts['crashed']}): "
                    f"{mem_int_wave_post['process_count']} procs, "
                    f"phys={mem_int_wave_post['total_phys_gib']} GiB, "
                    f"rss={mem_int_wave_post['total_rss_gib']} GiB",
                    flush=True,
                )

        # Switch back to initial neutral tab so ALL real-world SPA tabs sit in
        # background for L1/L2/L3 measurement (matching real idle background pool)
        client.set_context("chrome")
        client.execute_chrome_async(
            """
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            win.gBrowser.selectedTab = win.gBrowser.tabs[0];
            await new Promise(r => win.setTimeout(r, 2000));
            return win.gBrowser.tabs.length;
            """,
            [],
            timeout_ms=30000,
        )

        report["tabs"] = tab_records
        report["load_summary"] = {
            "opened": opened_total,
            "ok_authenticated": status_counts["ok_authenticated"],
            "ok_public": status_counts["ok_public"],
            "login_wall": status_counts["login_wall"],
            "captcha_gated": status_counts["captcha_gated"],
            "error_or_timeout": status_counts["error_or_timeout"],
            "crashed": status_counts["crashed"],
            "dom_nodes_before_total": total_dom_before,
            "dom_nodes_after_total": total_dom_after,
            "images_loaded_before_total": total_img_before,
            "images_loaded_after_total": total_img_after,
            "canvases_total": total_canvases,
            "sum_wave_load_delta_mb": round(total_load_delta_mb, 1),
            "sum_interaction_delta_mb": round(total_interact_delta_mb, 1),
            "by_category": per_category,
        }

        # Print crisp auth / login-wall / gate audit table
        flagged = [
            t
            for t in tab_records
            if t["status"] in ("login_wall", "captcha_gated", "error_or_timeout", "crashed")
        ]
        print(
            f"\n[realworld] === Auth & Interaction Audit ({opened_total} tabs) ===\n"
            f"  ok_authenticated={status_counts['ok_authenticated']}  ok_public={status_counts['ok_public']}  "
            f"login_wall={status_counts['login_wall']}  captcha_gated={status_counts['captcha_gated']}  "
            f"error_or_timeout={status_counts['error_or_timeout']}  crashed={status_counts['crashed']}\n"
            f"  DOM nodes: {total_dom_before:,} -> {total_dom_after:,}  |  "
            f"Decoded imgs: {total_img_before:,} -> {total_img_after:,}  |  Canvases: {total_canvases}\n"
            f"  Cumulative OS phys delta: load={total_load_delta_mb:.1f} MiB, "
            f"interaction={total_interact_delta_mb:+.1f} MiB",
            flush=True,
        )
        if flagged:
            print("[realworld] Flagged tabs (login_wall / captcha_gated / error / crashed):", flush=True)
            print(f"  {'#':>3}  {'Status':<17}  {'Category':<19}  {'URL':<52}  {'Signals'}", flush=True)
            for t in flagged:
                sigs = t["captcha_signals"] or t["login_signals"] or ([t["script_error"][:35]] if t["script_error"] else [])
                print(
                    f"  {t['seq']:>3}  {t['status']:<17}  {t['category']:<19}  "
                    f"{t['final_url'][:52]:<52}  {sigs}",
                    flush=True,
                )
        else:
            print("[realworld] Flagged tabs: NONE (100% ok_authenticated / ok_public!)", flush=True)

        def dump_about_memory(tag: str) -> dict:
            gz_path = out_dir / f"about-memory-{tag}.json.gz"
            js = """
            const path = __args[0];
            const dumper = Cc["@mozilla.org/memory-info-dumper;1"].getService(Ci.nsIMemoryInfoDumper);
            await new Promise((resolve, reject) => {
              try {
                dumper.dumpMemoryReportsToNamedFile(path, () => resolve(true), null, false, false);
              } catch (e) {
                reject(e);
              }
            });
            return true;
            """
            client.execute_chrome_async(js, [str(gz_path)], timeout_ms=180000)
            return parse_about_memory_gz(gz_path)

        # Stage 1: Peak loaded (post-interaction)
        report["stages"]["peak_loaded"] = snapshot_os_memory(ff_proc.pid)
        avg_tab_mb = (
            (report["stages"]["peak_loaded"]["total_phys_bytes"] - report["stages"]["startup"]["total_phys_bytes"])
            / (1048576.0 * max(opened_total, 1))
        )
        report["load_summary"]["avg_incremental_phys_mb_per_tab"] = round(avg_tab_mb, 1)
        print(
            f"[realworld] Stage peak_loaded: {report['stages']['peak_loaded']['process_count']} procs, "
            f"phys={report['stages']['peak_loaded']['total_phys_gib']} GiB "
            f"(~{avg_tab_mb:.1f} MiB/tab), "
            f"rss={report['stages']['peak_loaded']['total_rss_gib']} GiB",
            flush=True,
        )
        if args.dump_memory:
            report["stages"]["peak_loaded"]["about_memory"] = dump_about_memory("peak")

        # Stage 2: L1 settle
        if args.settle_l1 > 0:
            print(f"[realworld] Settling {args.settle_l1}s for L1 phase...", flush=True)
            time.sleep(args.settle_l1)
            report["stages"]["settle_l1"] = snapshot_os_memory(ff_proc.pid)
            print(
                f"[realworld] Stage settle_l1: {report['stages']['settle_l1']['process_count']} procs, "
                f"phys={report['stages']['settle_l1']['total_phys_gib']} GiB, "
                f"rss={report['stages']['settle_l1']['total_rss_gib']} GiB",
                flush=True,
            )

        # Stage 3: L2/L3 deep idle settle
        if args.settle_l2 > 0:
            print(f"[realworld] Settling {args.settle_l2}s for L2/L3 idle phase...", flush=True)
            time.sleep(args.settle_l2)
            report["stages"]["settle_l2"] = snapshot_os_memory(ff_proc.pid)
            print(
                f"[realworld] Stage settle_l2: {report['stages']['settle_l2']['process_count']} procs, "
                f"phys={report['stages']['settle_l2']['total_phys_gib']} GiB, "
                f"rss={report['stages']['settle_l2']['total_rss_gib']} GiB",
                flush=True,
            )
            if args.dump_memory:
                report["stages"]["settle_l2"]["about_memory"] = dump_about_memory("settle_l2")

        # Stage 4: Wake verification across up to 10 evenly spaced healthy SPA tabs
        ok_indices = [
            t["idx"]
            for t in tab_records
            if t["status"] in ("ok_authenticated", "ok_public") and t["idx"] > 0
        ]
        if len(ok_indices) > 10:
            step = max(1, len(ok_indices) // 10)
            sample_indices = ok_indices[::step][:10]
        else:
            sample_indices = ok_indices

        verify_js = """
        const sampleIdx = __args[0];
        const win = Services.wm.getMostRecentWindow("navigator:browser");
        const gBrowser = win.gBrowser;
        const totalTabs = gBrowser.tabs.length;
        const checks = [];
        for (const idx of sampleIdx) {
          if (idx <= 0 || idx >= totalTabs) continue;
          const tab = gBrowser.tabs[idx];
          const t0 = ChromeUtils.now();
          gBrowser.selectedTab = tab;
          await new Promise(r => win.requestAnimationFrame(() => win.requestAnimationFrame(r)));
          const dt = ChromeUtils.now() - t0;
          const b = tab.linkedBrowser;
          checks.push({
            idx,
            uri: b && b.currentURI ? b.currentURI.spec.slice(0, 80) : "",
            wakeMs: Math.round(dt * 100) / 100,
            crashed: !!(b && b.isCrashed) || tab.hasAttribute("crashed"),
            discarded: !!(tab.getAttribute("pending") === "true" || !b || !b.browsingContext),
          });
        }
        let crashedTabs = 0;
        for (const t of gBrowser.tabs) {
          if ((t.linkedBrowser && t.linkedBrowser.isCrashed) || t.hasAttribute("crashed")) {
            crashedTabs++;
          }
        }
        return { totalTabs, crashedTabs, checks };
        """
        ver = client.execute_chrome_async(verify_js, [sample_indices], timeout_ms=90000)
        # Sanitize URIs in verification checks as well
        for chk in ver.get("checks", []):
            s_uri, _ = sanitize_url_and_title(chk.get("uri", ""), "")
            chk["uri"] = s_uri
        report["verification"] = ver
        report["crashes"] = ver.get("crashedTabs", 0)

        # Stage 5: Optional minimizeMemoryUsage
        if args.run_minimize:
            client.execute_chrome_async(
                """
                const mgr = Cc["@mozilla.org/memory-reporter-manager;1"].getService(Ci.nsIMemoryReporterManager);
                await new Promise(r => mgr.minimizeMemoryUsage(() => r(true)));
                await new Promise(r => Services.wm.getMostRecentWindow("navigator:browser").setTimeout(r, 3000));
                return true;
                """,
                [],
                timeout_ms=120000,
            )
            report["stages"]["after_minimize"] = snapshot_os_memory(ff_proc.pid)
            print(
                f"[realworld] Stage after_minimize: {report['stages']['after_minimize']['process_count']} procs, "
                f"phys={report['stages']['after_minimize']['total_phys_gib']} GiB, "
                f"rss={report['stages']['after_minimize']['total_rss_gib']} GiB",
                flush=True,
            )

        out_path = out_dir / "summary.json"
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"[realworld] Saved report to {out_path}", flush=True)
        return report

    finally:
        if client:
            try:
                client.send("Marionette:Quit", {})
            except Exception:
                pass
            client.close()
        if ff_proc.poll() is None:
            ff_proc.terminate()
            try:
                ff_proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                ff_proc.kill()
                ff_proc.wait()
        ff_log.close()
        shutil.rmtree(profile_dir, ignore_errors=True)


def main():
    p = argparse.ArgumentParser(description="Firefox ULTRA Real-World Large SPA Benchmark Harness")
    p.add_argument("--binary", required=True, help="Path to Nightly.app/Contents/MacOS/firefox")
    p.add_argument("--label", default="realworld", help="Run label")
    p.add_argument("--output-dir", required=True, help="Output directory")
    p.add_argument("--seed-profile", default=DEFAULT_SEED_PROFILE, help="Seed Dev Edition profile (read-only)")
    p.add_argument("--no-seed-profile", action="store_true", help="Skip cloning cookies/storage")
    p.add_argument("--tabs", type=int, default=70, help="Number of real-world SPA tabs (70 ~= 16-19 GiB baseline)")
    p.add_argument("--batch-size", type=int, default=4, help="Concurrent tabs opened per wave")
    p.add_argument("--batch-wait-ms", type=int, default=16000, help="Max ms to wait per wave load")
    p.add_argument("--proxy-mode", choices=["auto", "system", "direct"], default="auto", help="Network proxy mode (auto=4 matches Dev Edition)")
    p.add_argument("--no-interact", action="store_true", help="Disable per-SPA interaction choreography (load-only)")
    p.add_argument("--settle-l1", type=int, default=20, help="Seconds for L1 settle")
    p.add_argument("--settle-l2", type=int, default=75, help="Seconds for L2/L3 idle settle")
    p.add_argument("--dump-memory", action="store_true", help="Dump full about:memory .json.gz")
    p.add_argument("--run-minimize", action="store_true", help="Also measure after minimizeMemoryUsage")
    p.add_argument("--no-headless", action="store_true", help="Show GUI window")
    p.add_argument("--setpref", action="append", default=[], help="Extra pref key=value")
    args = p.parse_args()
    run_realworld_benchmark(args)


if __name__ == "__main__":
    main()
