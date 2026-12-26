"""Desktop shell launcher for the standalone Liquid Glass Studio (U02, W06)."""

from __future__ import annotations

import argparse
import ctypes
from importlib import resources
import os
from pathlib import Path
import sys
import threading
from typing import Any, Callable

from ..env_probe import detect_webview2
from .bridge import StudioBridge

POPOUT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Muv-Luv Monitor</title>
<style>
html,body{margin:0;height:100%;background:#0b0d14;color:#f3f4f6;font-family:-apple-system,"Segoe UI","Microsoft YaHei UI",sans-serif;overflow:hidden;display:flex;flex-direction:column}
.bar{display:flex;align-items:center;justify-content:space-between;padding:5px 8px;background:rgba(24,28,40,.92);border-bottom:1px solid rgba(255,255,255,.12);font-size:11px;gap:6px}
.stage{flex:1;position:relative;display:flex;align-items:center;justify-content:center;background:#05070b}
img{max-width:100%;max-height:100%;aspect-ratio:16/9;object-fit:contain}
.ph{font-size:12px;color:#9ca3af;text-align:center;padding:12px}
.dot{width:8px;height:8px;border-radius:50%;background:#6b7280;display:inline-block;margin-right:4px}
.dot.on{background:#34c759;box-shadow:0 0 8px #34c759}
.dot.warn{background:#ff9f0a}
button{background:rgba(255,255,255,.12);color:#fff;border:1px solid rgba(255,255,255,.2);border-radius:8px;padding:2px 8px;font-size:11px;cursor:pointer}
</style></head><body>
<div class="bar">
  <div><span id="dot" class="dot"></span><span id="meta">Monitor</span></div>
  <div><button id="btnPause">暂停</button></div>
</div>
<div class="stage"><img id="img" style="display:none"/><div id="ph" class="ph">等待设备画面…</div></div>
<script>
let lastSeq=0,paused=false,inFlight=false;
document.getElementById('btnPause').onclick=async()=>{
  if(!window.pywebview?.api)return;
  const btn=document.getElementById('btnPause');
  btn.disabled=true;
  try{
    const res=await window.pywebview.api.set_monitor_paused(!paused);
    paused=res.paused;
    btn.textContent=paused?'恢复':'暂停';
  }finally{btn.disabled=false;}
};
async function tick(){
  const started=performance.now();
  let waitMs=33;
  try{
    if(window.pywebview&&window.pywebview.api&&!inFlight){
      inFlight=true;
      const s=await window.pywebview.api.poll_monitor(lastSeq);
      inFlight=false;
      const btn=document.getElementById('btnPause');
      if(!btn.disabled){
        paused=s.paused;
        btn.textContent=paused?'恢复':'暂停';
      }
      const dot=document.getElementById('dot');
      const meta=document.getElementById('meta');
      const img=document.getElementById('img');
      const ph=document.getElementById('ph');
      dot.className='dot '+(s.device_online?(s.stale_level==='none'?'on':'warn'):'');
      const maskedFg=Boolean(s.foreground_state&&s.foreground_state!=='game');
      const fpsTxt=(typeof s.actual_fps==='number'&&s.active&&!maskedFg)?' · '+s.actual_fps.toFixed(1)+'FPS':'';
      meta.textContent=maskedFg?(s.foreground_state==='sensitive'?'已遮盖':'等待游戏前台'):(s.serial||'未连接')+' · '+(s.width||1280)+'x'+(s.height||720)+fpsTxt+' · #'+(s.frame_id||0)+(s.age_ms>=0?' · '+s.age_ms+'ms':'');
      if(!s.active){img.removeAttribute('src');img.style.display='none';ph.style.display='block';ph.textContent='监看未开启';lastSeq=0;}
      else if(s.paused){img.removeAttribute('src');img.style.display='none';ph.style.display='block';ph.textContent='监看已暂停';lastSeq=0;}
      else if(maskedFg){img.removeAttribute('src');img.style.display='none';ph.style.display='block';ph.textContent=s.foreground_state==='sensitive'?'敏感界面已遮盖':'非游戏前台已遮盖';lastSeq=0;}
      else if(s.stale_level==='clear'){img.removeAttribute('src');img.style.display='none';ph.style.display='block';ph.textContent='画面停更已清空';lastSeq=0;}
      else if(s.stale_level==='cover'){img.style.display='none';ph.style.display='block';ph.textContent='画面停更超过3秒';}
      else if(s.image_changed&&s.image){lastSeq=s.seq;img.src=s.image;img.style.display='block';ph.style.display='none';}
      const fps=s.effective_preview_fps||s.max_fps||30;
      waitMs=s.paused||!s.active?500:Math.max(1,Math.round(1000/fps-(performance.now()-started)));
    }
  }catch(_){
    inFlight=false;
    document.getElementById("img").removeAttribute("src");
    lastSeq=0;
    waitMs=500;
  }
  setTimeout(tick,waitMs);
}
tick();
</script></body></html>"""


def web_dir() -> Path:
    here = Path(__file__).resolve().parent / "web"
    if here.is_dir():
        return here
    return Path(str(resources.files("standalone.studio").joinpath("web")))


def _resolve_app_icon() -> Path | None:
    """Locate bundled pink app_icon.ico across dev, wheel, and portable layouts."""
    candidates = [
        web_dir() / "app_icon.ico",
        Path(__file__).resolve().parents[3] / "resource" / "ui" / "app_icon.ico",
        Path.cwd() / "resource" / "ui" / "app_icon.ico",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _set_windows_app_id(app_id: str = "MuvLuv.Studio.Standalone") -> None:
    """Detach Windows taskbar identity from pythonw.exe so custom pink icon is used."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _apply_win32_window_icon(window: Any, icon_path: Path | None) -> None:
    """Force Win32 WM_SETICON (small + big) so both title bar and taskbar show app_icon.ico."""
    if os.name != "nt" or icon_path is None or not icon_path.is_file():
        return
    try:
        native = getattr(window, "native", None)
        if native is None:
            return
        hwnd = int(native.Handle.ToInt64())
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = ctypes.c_void_p
        # IMAGE_ICON=1, LR_LOADFROMFILE=0x0010, LR_DEFAULTSIZE=0x0040
        h_small = user32.LoadImageW(None, str(icon_path), 1, 32, 32, 0x0010)
        h_big = user32.LoadImageW(None, str(icon_path), 1, 256, 256, 0x0010) or h_small
        if h_small:
            user32.SendMessageW(ctypes.c_void_p(hwnd), 0x0080, 0, ctypes.c_void_p(h_small))  # WM_SETICON, ICON_SMALL
        if h_big:
            user32.SendMessageW(ctypes.c_void_p(hwnd), 0x0080, 1, ctypes.c_void_p(h_big))  # WM_SETICON, ICON_BIG
    except Exception:
        pass


def load_bundled_html() -> str:
    """Inline local CSS/JS into one offline HTML string (avoids WebView2 file:// quirks and open ports)."""
    wdir = web_dir()
    html = (wdir / "index.html").read_text(encoding="utf-8")
    css = (wdir / "styles.css").read_text(encoding="utf-8")
    i18n_js = (wdir / "i18n.js").read_text(encoding="utf-8")
    log_poller_js = (wdir / "log_poller.js").read_text(encoding="utf-8")
    draft_auth_js = (wdir / "draft_auth.js").read_text(encoding="utf-8")
    app_js = (wdir / "app.js").read_text(encoding="utf-8")
    html = html.replace('<link rel="stylesheet" href="styles.css" />', f"<style>\n{css}\n</style>")
    html = html.replace('<script src="i18n.js"></script>', f"<script>\n{i18n_js}\n</script>")
    html = html.replace('<script src="log_poller.js"></script>', f"<script>\n{log_poller_js}\n</script>")
    html = html.replace('<script src="draft_auth.js"></script>', f"<script>\n{draft_auth_js}\n</script>")
    html = html.replace('<script src="app.js"></script>', f"<script>\n{app_js}\n</script>")
    return html


class _PopoutMonitorApi:
    """Least-privilege JS API exposed to the popout monitor window (M01)."""

    def __init__(self, bridge: StudioBridge) -> None:
        self._bridge = bridge

    def poll_monitor(self, last_seq: int = 0) -> dict[str, Any]:
        return self._bridge.poll_monitor(last_seq=last_seq)

    def set_monitor_paused(self, paused: bool) -> dict[str, Any]:
        return self._bridge.set_monitor_paused(paused)

    def close_popout_monitor(self) -> dict[str, Any]:
        return self._bridge.close_popout_monitor()


def launch_studio(
    *,
    width: int = 1180,
    height: int = 720,
    min_size: tuple[int, int] = (850, 620),
    hidden: bool = False,
    bridge: StudioBridge | None = None,
    on_loaded_probe: Callable[[Any], None] | None = None,
    timeout_s: float = 15.0,
) -> int:
    wv2 = detect_webview2()
    if not wv2["available"]:
        print(wv2["guidance"], file=sys.stderr)
        return 2

    try:
        import webview
    except ImportError:
        print("缺少 pywebview 依赖。请安装 muv-standalone[ui] 后重试；CLI 基础命令仍可用。", file=sys.stderr)
        return 2

    icon_path = _resolve_app_icon()
    _set_windows_app_id()

    api = StudioBridge() if bridge is None else bridge
    try:
        bundled_html = load_bundled_html()
    except OSError as exc:
        print(f"缺少 Studio 前端文件: {exc}", file=sys.stderr)
        return 2

    popout_ref: dict[str, Any] = {"win": None}

    def _open_popout() -> dict[str, Any]:
        if popout_ref["win"] is not None:
            try:
                popout_ref["win"].restore()
                popout_ref["win"].show()
                return {"ok": True, "already_open": True}
            except Exception:
                popout_ref["win"] = None
        pw = webview.create_window(
            "Muv-Luv Studio — Monitor",
            html=POPOUT_HTML,
            js_api=_PopoutMonitorApi(api),
            width=640,
            height=400,
            min_size=(360, 240),
            on_top=True,
        )

        def _on_pop_closed() -> None:
            popout_ref["win"] = None

        pw.events.closed += _on_pop_closed
        pw.events.loaded += lambda: _apply_win32_window_icon(pw, icon_path)
        popout_ref["win"] = pw
        return {"ok": True, "opened": True}

    def _close_popout() -> dict[str, Any]:
        pw = popout_ref["win"]
        popout_ref["win"] = None
        if pw is not None:
            try:
                pw.destroy()
            except Exception:
                pass
        return {"ok": True}

    api.register_popout_hooks(_open_popout, _close_popout)

    if sys.platform == "win32" and not hidden:
        from ctypes.wintypes import RECT

        work = RECT()
        user32 = ctypes.windll.user32
        if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0):
            # The webview centers on the screen, including the taskbar.
            margin_x = max(work.left, user32.GetSystemMetrics(0) - work.right)
            margin_y = max(work.top, user32.GetSystemMetrics(1) - work.bottom)
            width = min(width, max(min_size[0], user32.GetSystemMetrics(0) - 2 * margin_x - 16))
            height = min(height, max(min_size[1], user32.GetSystemMetrics(1) - 2 * margin_y - 16))

    window = webview.create_window(
        "Muv-Luv Studio",
        html=bundled_html,
        js_api=api,
        width=width,
        height=height,
        min_size=min_size,
        hidden=hidden,
    )
    window.events.closed += api.shutdown
    window.events.loaded += lambda: _apply_win32_window_icon(window, icon_path)

    timer: threading.Timer | None = None
    if on_loaded_probe is not None:
        def _probe_wrapper() -> None:
            try:
                on_loaded_probe(window)
            finally:
                try:
                    window.destroy()
                except Exception:
                    pass

        window.events.loaded += _probe_wrapper
        timer = threading.Timer(timeout_s, lambda: window.destroy())
        timer.daemon = True
        timer.start()

    try:
        start_kwargs: dict[str, Any] = {"gui": "edgechromium", "private_mode": True}
        if icon_path is not None:
            start_kwargs["icon"] = str(icon_path)
        webview.start(**start_kwargs)
    finally:
        if timer is not None:
            timer.cancel()
        api.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="muv-studio", description="Muv-Luv Studio 独立桌面工作台")
    parser.add_argument("--width", type=int, default=1180)
    parser.add_argument("--height", type=int, default=720)
    args = parser.parse_args(argv)
    return launch_studio(width=args.width, height=args.height)


if __name__ == "__main__":
    raise SystemExit(main())
