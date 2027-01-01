"""
System-tray daemon. Renders 4 always-visible icons in the notification area:
Claude 5h, Claude 7d, Codex 5h, Codex 7d. Each icon shows the percentage
remaining inside a donut.

Click any icon to open the native stats dashboard.
Right-click any icon for: Refresh now / Open dashboard / Quit.

Designed to run via pythonw at logon through the current user's Run key.

Usage:
    pythonw tray.py
    python  tray.py --install-startup
    python  tray.py --uninstall-startup
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import subprocess
import sys
import threading
import time
import winreg
from pathlib import Path
from tempfile import gettempdir
from typing import Callable

from PIL import Image, ImageDraw, ImageFont
try:
    import pystray
except ImportError:  # pragma: no cover - allows headless unit testing without pystray
    pystray = None  # type: ignore[assignment]

import widget
from pace import measured_percent

HERE = Path(__file__).resolve().parent
WIDGET_PY = HERE / "widget.py"
PROBE_PY  = HERE / "probe_claude.py"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "AI Usage Tray"
RATELIMIT_CACHE_SECONDS = 300
_dashboard_proc: subprocess.Popen | None = None
_dashboard_lock = threading.Lock()

ICON_SIZE = 64           # rendered, downscaled by tray to 16x16/32x32 as needed
POLL_SECONDS = 60        # usage doesn't move fast enough to refresh more often

ACCENT = {
    "claude": (217, 119, 87, 255),
    "codex":  (16, 163, 127, 255),
}
BG = (24, 24, 28, 0)        # transparent — system applies its own background
TEXT_FG = (245, 245, 245, 255)


def find_python(name: str) -> Path:
    current = Path(sys.executable)
    candidates = [
        current if current.name.lower() == name.lower() else current.with_name(name),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python312" / name,
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python311" / name,
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(name)


@functools.lru_cache(maxsize=16)
def load_font(px: int) -> ImageFont.ImageFont:
    """Try Segoe UI Bold for crisp Win11 look; fall back to default (cached)."""
    for p in (
        r"C:\Windows\Fonts\seguibl.ttf",   # Segoe UI Black
        r"C:\Windows\Fonts\seguisb.ttf",   # Segoe UI Semibold
        r"C:\Windows\Fonts\segoeui.ttf",
    ):
        try:
            return ImageFont.truetype(p, px)
        except OSError:
            continue
    return ImageFont.load_default()


def render_icon(value: str, accent: tuple, utilization: float | None) -> Image.Image:
    """Tray icon: solid disk in accent colour with a dark pie slice for the
    portion of the window already used. Text sits on top of the fill.

    At 64x64 source -> 16-32 px in tray; a filled disk is far more visible
    than a thin donut ring.
    """
    size = ICON_SIZE
    img = Image.new("RGBA", (size, size), BG)
    d = ImageDraw.Draw(img)

    pad = 2
    box = (pad, pad, size - pad - 1, size - pad - 1)

    # 1) Filled accent disk (this is the "remaining capacity").
    d.ellipse(box, fill=accent)

    # 2) Dark "used" pie slice on top, sized to the utilization. Drawn from
    # 12 o'clock clockwise so a small slice ~= a little burned, a big slice
    # ~= nearly out.
    if utilization is not None and utilization > 0.5:
        used_sweep = max(0.0, min(360.0, float(utilization) * 3.6))
        used_color = (28, 28, 32, 235)
        d.pieslice(box, start=-90, end=-90 + used_sweep, fill=used_color)

    # 3) Subtle border so the disk reads cleanly against the taskbar BG
    border = (255, 255, 255, 35)
    d.ellipse(box, outline=border, width=1)

    # 4) Big number on top — scale down if it gets cramped.
    text = value
    for px in (34, 30, 26, 22, 18):
        font = load_font(px)
        l, t, r, b = d.textbbox((0, 0), text, font=font)
        tw, th = r - l, b - t
        if tw <= size - 10 and th <= size - 10:
            break
    x = (size - tw) // 2 - l
    y = (size - th) // 2 - t
    # Slight shadow for legibility regardless of fill behind it.
    shadow = (0, 0, 0, 180)
    d.text((x + 1, y + 1), text, font=font, fill=shadow)
    d.text((x, y), text, font=font, fill=TEXT_FG)

    return img


def fmt_pct(x: float | None) -> str:
    return f"{x:.0f}%" if x is not None else "—"


def fmt_tok(n) -> str:
    n = float(n or 0)
    if n >= 1e9:  return f"{n/1e9:.1f}B"
    if n >= 1e6:  return f"{n/1e6:.0f}M"
    if n >= 1e3:  return f"{n/1e3:.0f}k"
    return f"{int(n)}"


def _read_fresh_ratelimit_cache(cache_path: Path, max_age: float = RATELIMIT_CACHE_SECONDS) -> dict | None:
    """Read cached Claude rate-limit headers when still fresh to avoid spawning
    a Python subprocess every minute while idle."""
    if not cache_path.exists():
        return None
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            return None
        fetched = float(cached.get("_fetched_at_unix", 0) or 0)
        if fetched > 0 and (time.time() - fetched) < max_age:
            return cached
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    return None


# ----------------------------- data acquisition ---------------------------------

class Stats:
    def __init__(
        self,
        collector: widget.UsageCollector | None = None,
        probe_fn: Callable[[], dict] | None = None,
        ratelimit_cache_path: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.snapshot: dict = {}
        self._ratelimit_cache_path = (
            ratelimit_cache_path
            if ratelimit_cache_path is not None
            else Path(gettempdir()) / "claude_ratelimits.json"
        )
        self._collector = (
            collector
            if collector is not None
            else widget.UsageCollector(
                cache_path=widget.DEFAULT_CACHE_PATH,
                ratelimit_cache_path=self._ratelimit_cache_path,
            )
        )
        self._probe_fn = probe_fn

    def _fetch_plan(self) -> dict:
        if self._probe_fn is not None:
            try:
                res = self._probe_fn()
                return res if isinstance(res, dict) else {}
            except Exception:
                return {}

        cached = _read_fresh_ratelimit_cache(self._ratelimit_cache_path)
        if cached is not None:
            return cached

        try:
            py = find_python("python.exe")
            raw = subprocess.check_output(
                [str(py), str(PROBE_PY)],
                stderr=subprocess.DEVNULL, encoding="utf-8", timeout=15,
                creationflags=NO_WINDOW,
            )
            parsed = json.loads(raw or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def refresh(self) -> dict:
        data_error = None
        try:
            data = self._collector.collect()
            if not isinstance(data, dict) or not data:
                raise ValueError("Invalid usage snapshot")
            if data.get("_error"):
                raise ValueError(str(data["_error"]))
            for name in ("windows", "codex"):
                if data.get(name) is not None and not isinstance(data[name], dict):
                    raise ValueError(f"Invalid {name} summary")
            limits = (data.get("codex") or {}).get("rate_limits")
            if limits is not None and not isinstance(limits, dict):
                raise ValueError("Invalid rate limits")
        except Exception as e:
            data_error = str(e)
            data = None

        if data is None:
            with self._lock:
                if self.snapshot:
                    self.snapshot = dict(self.snapshot)
                    self.snapshot["error"] = data_error
                    return self.snapshot
            data = {}

        plan = self._fetch_plan()

        def util(key: str) -> float | None:
            return measured_percent(plan.get(key), fraction=True)

        claude_5h_used = util("anthropic-ratelimit-unified-5h-utilization")
        claude_7d_used = util("anthropic-ratelimit-unified-7d-utilization")

        def left(u): return None if u is None else max(0.0, 100 - u)

        def codex_snapshot(bucket):
            used = measured_percent(bucket.get("used_percent")) if isinstance(bucket, dict) else None
            return {"used": used, "left": left(used), "tokens": None, "fallback": False}

        # Fallback for Claude: when the plan probe isn't available, surface
        # tokens-used-in-window so the icons still show actual data instead
        # of "—". We render those as raw counts (e.g. "57M").
        windows = data.get("windows", {}) or {}
        claude_5h_tokens = windows.get("claude_5h_tokens")
        claude_7d_tokens = windows.get("claude_week_tokens")

        def claude_snapshot(used_pct, fallback_tokens):
            if used_pct is not None:
                return {"used": used_pct, "left": left(used_pct), "tokens": None, "fallback": False}
            return {"used": None, "left": None, "tokens": fallback_tokens, "fallback": True}

        rl = (data.get("codex") or {}).get("rate_limits") or {}

        with self._lock:
            self.snapshot = {
                "claude_5h": claude_snapshot(claude_5h_used, claude_5h_tokens),
                "claude_7d": claude_snapshot(claude_7d_used, claude_7d_tokens),
                "codex_5h":  codex_snapshot(rl.get("primary") or {}),
                "codex_7d":  codex_snapshot(rl.get("secondary") or {}),
                "generated_at": data.get("generated_at", time.strftime("%a %b %d · %I:%M %p")),
            }
            return self.snapshot

    def get(self) -> dict:
        with self._lock:
            return dict(self.snapshot)


# ----------------------------- tray glue ----------------------------------------

ICONS = [
    ("claude_5h", "Claude 5h", ACCENT["claude"]),
    ("claude_7d", "Claude 7d", ACCENT["claude"]),
    ("codex_5h",  "Codex 5h",  ACCENT["codex"]),
    ("codex_7d",  "Codex 7d",  ACCENT["codex"]),
]


def compute_icon_specs(snapshot: dict) -> dict[str, tuple[str, float | None, str]]:
    """Compute canonical (value_text, quantized_util, tooltip_title) per icon."""
    specs: dict[str, tuple[str, float | None, str]] = {}
    for slug, label, _accent in ICONS:
        s = snapshot.get(slug, {}) or {}
        if s.get("fallback"):
            value = fmt_tok(s.get("tokens"))
            util_key = None
            title = f"{label}: {value} tokens used (plan % unavailable)"
        else:
            value = fmt_pct(s.get("left"))
            raw_util = s.get("used")
            util_key = None if raw_util is None else round(float(raw_util), 1)
            title = f"{label}: {value} left"
        specs[slug] = (value, util_key, title)
    return specs


def apply_icon_updates(
    icons: list,
    snapshot: dict,
    last_specs: dict[str, tuple[str, float | None, str]],
    render_fn=render_icon,
) -> int:
    """Update only tray icons whose rendered value, utilization, or title changed.

    Returns the number of icons actually re-rendered and pushed to the tray.
    """
    specs = compute_icon_specs(snapshot)
    updated = 0
    for ico, (slug, _label, accent) in zip(icons, ICONS):
        spec = specs[slug]
        if last_specs.get(slug) == spec:
            continue
        value, util_key, title = spec
        try:
            ico.icon = render_fn(value, accent, util_key)
            ico.title = title
            last_specs[slug] = spec
            updated += 1
        except Exception:
            pass
    return updated


def open_dashboard(_icon=None, _item=None) -> None:
    global _dashboard_proc
    with _dashboard_lock:
        if _dashboard_proc and _dashboard_proc.poll() is None:
            return

    py = find_python("pythonw.exe")
    native = HERE / "widget_native.py"
    _dashboard_proc = subprocess.Popen(
        [str(py), str(native)],
        creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
    )


def build_icon(slug: str, label: str, accent: tuple, stats: Stats,
               force_refresh, quit_all) -> pystray.Icon:
    specs = compute_icon_specs(stats.get())
    value, util, title = specs[slug]
    image = render_icon(value, accent, util)

    def click(icon, item=None):
        open_dashboard()

    def refresh_clicked(icon, item):
        force_refresh()

    def quit_clicked(icon, item):
        quit_all()

    menu = pystray.Menu(
        pystray.MenuItem("Open dashboard", click, default=True),
        pystray.MenuItem("Refresh now",    refresh_clicked),
        pystray.MenuItem("Quit",           quit_clicked),
    )
    return pystray.Icon(name=f"ai-usage-{slug}",
                        icon=image, title=title, menu=menu)


def main_loop() -> int:
    stats = Stats()
    stats.refresh()

    # Build all four icons.
    icons: list[pystray.Icon] = []
    threads: list[threading.Thread] = []
    refresh_event = threading.Event()
    stop_event = threading.Event()
    last_specs: dict[str, tuple[str, float | None, str]] = {}

    def force_refresh():
        refresh_event.set()

    def quit_all():
        stop_event.set()
        refresh_event.set()
        for ico in list(icons):
            try:
                ico.stop()
            except Exception:
                pass

    initial_specs = compute_icon_specs(stats.get())
    for slug, label, accent in ICONS:
        ico = build_icon(slug, label, accent, stats, force_refresh, quit_all)
        icons.append(ico)
        last_specs[slug] = initial_specs[slug]
        t = threading.Thread(target=ico.run, daemon=True, name=f"tray-{slug}")
        t.start()
        threads.append(t)

    # Wait briefly for icons to appear in the tray before our first update push.
    time.sleep(0.5)
    apply_icon_updates(icons, stats.get(), last_specs)

    # Refresh once a minute. The "force_refresh" event lets the right-click
    # menu's "Refresh now" cut in early.
    try:
        while not stop_event.is_set():
            if refresh_event.wait(timeout=POLL_SECONDS):
                refresh_event.clear()
            if stop_event.is_set():
                break
            stats.refresh()
            apply_icon_updates(icons, stats.get(), last_specs)
    except KeyboardInterrupt:
        pass
    finally:
        quit_all()

    return 0


# ----------------------------- startup install ----------------------------------

def cleanup_legacy_startup_shortcuts() -> None:
    startup_dir = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    for name in ("AI Usage Tray.lnk", "AI Usage Widget.lnk", "AI Usage Live Refresh.lnk"):
        p = startup_dir / name
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def startup_command(pyw: Path) -> str:
    return f'"{pyw}" "{Path(__file__).resolve()}"'


def install_startup() -> None:
    pyw = find_python("pythonw.exe")
    cleanup_legacy_startup_shortcuts()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, startup_command(pyw))
    print(f"Installed startup Run entry: {RUN_VALUE}")
    print("Launching tray now (background)...")
    subprocess.Popen([str(pyw), str(Path(__file__).resolve())],
                     creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0))


def uninstall_startup() -> None:
    cleanup_legacy_startup_shortcuts()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_VALUE)
        print(f"Removed startup Run entry: {RUN_VALUE}")
    except FileNotFoundError:
        print(f"No startup Run entry named {RUN_VALUE}.")
    subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
         "Where-Object { $_.CommandLine -match 'tray.py' } | "
         "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
        check=False, capture_output=True, creationflags=NO_WINDOW,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--install-startup",   action="store_true")
    ap.add_argument("--uninstall-startup", action="store_true")
    args = ap.parse_args()

    if args.uninstall_startup:
        uninstall_startup(); return 0
    if args.install_startup:
        install_startup(); return 0
    return main_loop()


if __name__ == "__main__":
    sys.exit(main())
