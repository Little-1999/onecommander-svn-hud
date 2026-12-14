# -*- coding: utf-8 -*-
"""SVN HUD —— 挂在 OneCommander 活跃窗格左下角的 SVN 更新/提交浮动条。

原理：
  * 通过 UI Automation 读取 OneCommander 的活跃目录（AutomationId=CurrentPathGet）
    与两个窗格的位置（AutomationId=flb）；
  * 该目录不在 SVN 工作副本内时自动隐藏；
  * 按钮调用 svn.exe，全程非交互（--non-interactive）。

启动：pythonw svn_hud.py       自检：python svn_hud.py --selftest
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sys
import threading
import time
from ctypes import wintypes

from PySide6 import QtCore, QtGui, QtWidgets

APP_NAME = "SvnHud"
CONFIG_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME, "config.json")
OC_PROCESS_NAMES = ("OneCommanderX.exe", "OneCommander.exe")


def find_svn() -> str:
    """按优先级找 svn.exe：PATH → TortoiseSVN 自带 → 常见便携目录。"""
    p = shutil.which("svn") or shutil.which("svn.exe")
    if p and os.path.isfile(p):
        return p
    cands = [r"C:\Program Files\TortoiseSVN\bin\svn.exe",
             r"C:\Program Files (x86)\TortoiseSVN\bin\svn.exe"]
    try:
        import winreg
        for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\TortoiseSVN"),
                          (winreg.HKEY_CURRENT_USER, r"SOFTWARE\TortoiseSVN")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    d, _ = winreg.QueryValueEx(k, "Directory")
                    if d:
                        cands.insert(0, os.path.join(d, "bin", "svn.exe"))
            except OSError:
                continue
    except Exception:
        pass
    cands += [r"C:\temp\svn\bin\svn.exe", r"D:\svn\bin\svn.exe", r"D:\tools\svn\bin\svn.exe"]
    for c in cands:
        if os.path.isfile(c):
            return c
    return "svn.exe"


SVN_EXE = find_svn()


def find_tortoise_proc() -> str | None:
    """从注册表 / 常见安装位置找 TortoiseProc.exe。"""
    try:
        import winreg
        for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\TortoiseSVN"),
                          (winreg.HKEY_CURRENT_USER, r"SOFTWARE\TortoiseSVN")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    p, _ = winreg.QueryValueEx(k, "ProcPath")
                    if p and os.path.isfile(p):
                        return p
            except OSError:
                continue
    except Exception:
        pass
    for p in (r"C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe",
              r"C:\Program Files (x86)\TortoiseSVN\bin\TortoiseProc.exe"):
        if os.path.isfile(p):
            return p
    return None


TORTOISE_EXE = find_tortoise_proc()

HUD_H = 30
MARGIN_X = 6
MARGIN_Y = 8
MIN_W = 150            # 条最小宽度
LABEL_MAX_W = 340      # 条最大宽度（路径文本超出则左侧省略）
BUBBLE_MAX_W = 340
BUBBLE_GAP = 8

TICK_MS = 100          # UIA 轮询间隔：缓存元素后单次读取 < 3ms
DISCOVER_EVERY = 5.0   # 每隔几秒重建一次 UIA 元素引用（防元素失效）
IDLE_TICK_MS = 400     # 无窗口/失焦时的降频间隔
HOLD_SECS = 2.0        # 状态瞬间取不到时沿用上一次结果的宽限（防条闪烁）
TAB_PAD = 44           # 窗格上方标签栏高度：点标签也算点在该窗格

# TortoiseSVN 原生弹窗一律不自动关闭（弹出来就由你手动关）
CLOSE_UPDATE = 0
CLOSE_COMMIT = 0
CLOSE_LOG = 0

# 后台查询（是否真有更新 / 改动）的超时，超时就退回原生弹窗
CHECK_TIMEOUT_MS = 10000


def startup_lnk_path() -> str:
    base = os.environ.get("APPDATA", os.path.expanduser("~"))
    return os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "SVN HUD.lnk")


# ---------------------------------------------------------------- win32 helpers
u32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi
k32 = ctypes.windll.kernel32

EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _proc_name(hwnd: int) -> str:
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        k32.CloseHandle(h)


def _proc_path(hwnd: int) -> str:
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        k32.CloseHandle(h)


def _file_version(path: str) -> str:
    """读 exe 的文件版本号，用于判断 OneCommander 版本。"""
    if not path:
        return ""
    try:
        ver = ctypes.WinDLL("version", use_last_error=True)
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        ln = wintypes.UINT()
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(ln)):
            return ""

        class FI(ctypes.Structure):
            _fields_ = [("sig", wintypes.DWORD), ("struc", wintypes.DWORD),
                        ("fvMS", wintypes.DWORD), ("fvLS", wintypes.DWORD),
                        ("pvMS", wintypes.DWORD), ("pvLS", wintypes.DWORD),
                        ("pad1", wintypes.DWORD), ("pad2", wintypes.DWORD),
                        ("pad3", wintypes.DWORD), ("pad4", wintypes.DWORD),
                        ("pad5", wintypes.DWORD), ("pad6", wintypes.DWORD),
                        ("pad7", wintypes.DWORD), ("pad8", wintypes.DWORD)]

        f = ctypes.cast(ptr, ctypes.POINTER(FI)).contents
        return f"{f.fvMS >> 16}.{f.fvMS & 0xFFFF}.{f.fvLS >> 16}.{f.fvLS & 0xFFFF}"
    except Exception:
        return ""


def probe_report() -> str:
    """诊断信息：OC 版本、窗口、两条取路径来源的明细。出问题时让用户跑 --probe 回传。"""
    lines = [f"SvnHud 诊断  {time.strftime('%Y-%m-%d %H:%M:%S')}",
             f"Python {sys.version.split()[0]}  OS {os.name}"]
    hwnd = find_oc_window()
    lines.append(f"OC 窗口句柄: {hwnd}")
    if not hwnd:
        lines.append("结论: 没找到 OneCommander 主窗口（进程名需为 "
                     + " / ".join(OC_PROCESS_NAMES) + "）")
        return "\n".join(lines)
    exe = _proc_path(hwnd)
    lines.append(f"OC 路径: {exe}")
    lines.append(f"OC 版本: {_file_version(exe) or '未知'}")
    title = _win_title(hwnd)
    lines.append(f"窗口标题: {title!r}")
    lines.append(f"窗口矩形: {window_bounds(hwnd)}")
    try:
        st = read_oc_state(hwnd) or {}
    except Exception as exc:
        lines.append(f"读取异常: {exc}")
        return "\n".join(lines)

    path = st.get("path")
    panes = st.get("panes") or []
    lines.append("")
    lines.append(f"窗格数: {len(panes)}  {panes}")
    lines.append(f"焦点窗格: {st.get('focused_pane')}   "
                 f"活跃窗格提示: {st.get('pane_hint')}")
    lines.append(f"路径来源: {st.get('src') or '无'}")
    lines.append(f"取到的路径: {path!r}")

    # UIA 候选明细：哪些被否、为什么
    meta = st.get("uia") or {}
    cands = meta.get("cands") or []
    if cands:
        lines.append("")
        lines.append("UIA 候选（in_strip=落在窗格顶部条内，title_ok=与窗口标题相符）:")
        for c in cands[:12]:
            lines.append(f"  {c['value']!r}  via {c['how']}  "
                         f"in_strip={c['in_strip']}  title_ok={c['title_ok']}  "
                         f"rect={c['rect']}")
    else:
        lines.append("")
        lines.append("UIA 候选: 无（地址栏在 UIA 树里没有可用文本）")

    # 会话文件明细
    info = st.get("settings") or {}
    if info.get("dir"):
        lines.append("")
        lines.append(f"Settings 目录: {info['dir']}")
        lines.append(f"ActiveBrowserNumber: {info.get('active_browser')}")
        for p, pane, src, mt in (info.get("items") or [])[:12]:
            lines.append(f"  SortOrder=0  pane={pane}  {src}  "
                         f"{time.strftime('%H:%M', time.localtime(mt))}  {p!r}")
    else:
        lines.append("")
        lines.append("Settings 目录: 未找到（已试安装目录与 %LOCALAPPDATA%）")

    lines.append("")
    if path:
        if os.path.isdir(path):
            wc = wc_root_of(path)
            lines.append(f"路径存在: 是   工作副本: {wc or '否（状态条会隐藏，属正常）'}")
            lines.append("结论: 正常")
        else:
            lines.append(f"路径存在: 否 —— {path!r} 不是有效目录，状态条会隐藏")
            lines.append("结论: 取到的路径不可用，请把本文件发给维护者")
    else:
        t = (title or "").strip()
        rootish = t in ("\\", "/") or bool(re.fullmatch(r"[A-Za-z]:[\\/]?", t))
        if rootish:
            lines.append("结论: 正常（当前在根目录 / 此电脑，不属于工作副本，状态条隐藏是对的）")
        else:
            lines.append("结论: 未取到路径，请把本文件发给维护者")
    return "\n".join(lines)


def _win_title(hwnd: int) -> str:
    n = u32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def find_oc_window() -> int:
    """找到 OneCommander 主窗口句柄。

    只按「进程名 + 面积」判定，不强制 IsWindowVisible：部分环境（虚拟桌面、
    DWM 特殊窗口）里主窗口的 visible 标志为 0，强制判断会导致完全找不到窗口。
    """
    found: list[tuple[int, int]] = []

    def cb(hwnd, _lparam):
        n = _proc_name(hwnd)
        if n.lower() not in (x.lower() for x in OC_PROCESS_NAMES):
            return True
        if u32.IsIconic(hwnd):
            return True
        r = wintypes.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        if w < 400 or h < 300:
            return True
        title = _win_title(hwnd).strip().lower()
        if title in ("hidden window", "mode indicator", "onecommander connector"):
            return True
        score = w * h
        if u32.IsWindowVisible(hwnd):
            score += 1 << 40          # 可见的优先，但不可见的也不排除
        found.append((score, hwnd))
        return True

    u32.EnumWindows(EnumWindowsProc(cb), 0)
    if not found:
        return 0
    found.sort(reverse=True)
    return found[0][1]


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


DWMWA_EXTENDED_FRAME_BOUNDS = 9


def window_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
    r = RECT()
    got = False
    try:
        if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r),
                                        ctypes.sizeof(r)) == 0:
            got = True
    except Exception:
        pass
    if not got:
        if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
    if r.right - r.left <= 0:
        return None
    return (r.left, r.top, r.right, r.bottom)


def is_foreground(hwnd: int) -> bool:
    fg = u32.GetForegroundWindow()
    if not fg:
        return False
    root = u32.GetAncestor(fg, 2)  # GA_ROOT
    return root == hwnd


def is_minimized(hwnd: int) -> bool:
    return bool(u32.IsIconic(hwnd))


class ClickSampler(threading.Thread):
    """20ms 采一次左键，记录每次按下的坐标——主轮询 100ms 会漏掉快速点击。"""

    def __init__(self):
        super().__init__(daemon=True)
        self._stop_flag = False
        self.last: tuple[int, int, float] | None = None
        self._consumed = 0.0

    def run(self):
        down_before = False
        while not self._stop_flag:
            down = bool(u32.GetAsyncKeyState(0x01) & 0x8000)
            if down and not down_before:
                pt = wintypes.POINT()
                if u32.GetCursorPos(ctypes.byref(pt)):
                    self.last = (pt.x, pt.y, time.time())
            down_before = down
            time.sleep(0.02)

    def stop(self):
        self._stop_flag = True

    def take(self) -> tuple[int, int, float] | None:
        """取出尚未处理的最新一次点击。"""
        cur = self.last
        if cur is None or cur[2] <= self._consumed:
            return None
        self._consumed = cur[2]
        return cur


# ---------------------------------------------------------------- UIA helpers
_TLS = threading.local()


def _uia():
    """每线程一份 UIA 实例（comtypes 对象不能跨线程复用）。"""
    u = getattr(_TLS, "uia", None)
    if u is None:
        import comtypes.client as cc
        cc.GetModule(r"C:\Windows\System32\UIAutomationCore.dll")
        import comtypes.gen.UIAutomationClient as UIA
        _TLS.types = UIA
        u = cc.CreateObject("{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=UIA.IUIAutomation)
        _TLS.uia = u
    return u


def _types():
    _uia()
    return _TLS.types


def _rect_of(el) -> tuple[int, int, int, int]:
    r = el.CurrentBoundingRectangle
    return (r.left, r.top, r.right, r.bottom)


# ---------------------------------------------------------------- 元素定位（跨版本）
# 不同 OneCommander 版本的 UI 框架不同，AutomationId 不保证一致：
#   3.108（当前验证版本）：地址栏 CurrentPathGet，文件列表 flb
#   3.3.6：地址栏只剩类型名（Rapidrive.PathData），无可用 AutomationId
# 所以先按候选 id 找，找不到再按控件类型扫描（扫描结果还需几何 + 标题校验）。
PATH_AIDS = ("CurrentPathGet", "CurrentPath", "CurrentPathSet",
             "AddressBar", "PathBar", "PathBox", "FilePathBox")
PANE_AIDS = ("flb", "FileList", "files", "ListView")
CT_EDIT = 50004      # ControlType Edit
CT_LIST = 50008      # ControlType List
CT_DATAGRID = 50029  # ControlType DataGrid
CT_TEXT = 50020      # ControlType Text
PANE_TOP_STRIP = 70  # 地址栏在窗格上沿以上的高度范围（排除驱动器面板的关键）


def _value_of(el, UIA) -> str:
    try:
        vp = el.GetCurrentPattern(UIA.UIA_ValuePatternId).QueryInterface(
            UIA.IUIAutomationValuePattern)
        return (vp.CurrentValue or "").strip()
    except Exception:
        return ""


def _name_of(el) -> str:
    try:
        return (el.CurrentName or "").strip()
    except Exception:
        return ""


def _pathlike(v: str) -> bool:
    """语法上像路径即可（不要求存在）——用于判断候选，是否存在另行判断。"""
    if not v:
        return False
    v = v.strip().strip('"')
    if len(v) < 2:
        return False
    return bool(re.match(r"^[A-Za-z]:[\\/]", v) or v.startswith("\\\\")
                or v.startswith("/"))


def _looks_like_dir(v: str) -> bool:
    if not _pathlike(v):
        return False
    return os.path.isdir(v.strip().strip('"'))


def _title_ok(val: str, title: str) -> bool:
    """OneCommander 的标题就是活跃目录名（根目录时就是路径本身）。

    用于否掉驱动器面板、最近访问列表这类"看着像路径"的文本。
    """
    t = (title or "").strip()
    if not t:
        return True
    tl = t.lower()
    v = (val or "").strip().strip('"')
    if v.lower() == tl:                      # 根目录：标题就是 "\" 或 "E:\"
        return True
    stem = v.rstrip("\\/")
    if not stem:
        return False
    b = os.path.basename(stem).lower()
    if not b:
        return False
    return b == tl or tl.startswith(b + " ")


def _alive(el) -> bool:
    """comtypes 在元素为空时会返回内部指针为 NULL 的包装对象，访问属性即抛异常。"""
    if el is None:
        return False
    try:
        el.CurrentControlType
        return True
    except Exception:
        return False


def _iter_desc(root, uia, max_nodes: int = 5000, max_depth: int = 16):
    """深度优先遍历整棵 UIA 树。

    不用 FindFirst/FindAll：不同 comtypes 与 UIA 组合下这两个方法会返回空包装
    对象（内部指针为 NULL），而 RawViewWalker 在各版本上表现一致。
    """
    walker = uia.RawViewWalker
    count = 0

    def walk(el, depth):
        nonlocal count
        while el is not None:
            if count >= max_nodes or not _alive(el):
                return
            count += 1
            yield el, depth
            if depth < max_depth:
                try:
                    child = walker.GetFirstChildElement(el)
                except Exception:
                    child = None
                if child is not None:
                    yield from walk(child, depth + 1)
            try:
                el = walker.GetNextSiblingElement(el)
            except Exception:
                return

    try:
        start = walker.GetFirstChildElement(root)
    except Exception:
        return
    if start is not None:
        yield from walk(start, 1)


def _in_pane_strip(rect, panes) -> int | None:
    """候选是否落在某个窗格的顶部条（地址栏/面包屑所在的那一条）内。

    OneCommander 的地址栏位于窗格上沿以上；驱动器信息面板、侧栏的文本
    y 坐标都在别处，据此可以把它们排除掉。
    """
    if rect is None or not panes:
        return None
    x0, y0, x1, y1 = rect
    for i, (l, t, r, b) in enumerate(panes):
        if (l - 6 <= x0 and x1 <= r + 6
                and (t - PANE_TOP_STRIP) <= y0 and y1 <= t + 14):
            return i
    return None


def scan_oc(root, uia, UIA, title: str = ""):
    """一次遍历：定位两个窗格 + 候选地址栏元素。

    返回 (path_el, pane_els, meta)。meta 记录选中原因与所有候选的否决理由，
    供 --probe 输出——「取到了路径」不等于「取对了路径」。
    """
    pane_aid, pane_ct = [], []
    cands = []          # (value, rect, how, el)

    for el, _depth in _iter_desc(root, uia):
        try:
            aid = (el.CurrentAutomationId or "")
            ct = el.CurrentControlType
        except Exception:
            continue
        r = _safe_rect(el)
        if r is not None:
            w, h = r[2] - r[0], r[3] - r[1]
            if aid in PANE_AIDS and w > 80 and h > 80:
                pane_aid.append(el)
            elif (ct in (CT_LIST, CT_DATAGRID) and aid != "pathlistbox"
                  and w > 120 and h > 120):
                pane_ct.append(el)

        # 候选地址栏：已知 id / 值为路径的 Edit / 名字为路径的 Text
        if aid in PATH_AIDS:
            v = (_value_of(el, UIA) or _name_of(el)).strip()
            if _pathlike(v):
                cands.append((v, r, f"id:{aid}", el))
        elif ct == CT_EDIT:
            v = _value_of(el, UIA).strip()
            if _pathlike(v):
                cands.append((v, r, "edit", el))
        elif ct == CT_TEXT:
            v = _name_of(el).strip()
            if _pathlike(v):
                cands.append((v, r, "text", el))

    panes = pane_aid or pane_ct
    uniq, seen = [], set()
    for el in panes:
        r = _safe_rect(el)
        if r is None or r in seen:
            continue
        seen.add(r)
        uniq.append((el, r))
    if len(uniq) > 2:
        uniq.sort(key=lambda x: (x[1][2] - x[1][0]) * (x[1][3] - x[1][1]), reverse=True)
        uniq = uniq[:2]
    uniq.sort(key=lambda x: x[1][0])
    pane_rects = [r for _el, r in uniq]

    meta = {"path": None, "pane": None, "verified": False,
            "loose": None, "cands": []}
    best = None
    for v, r, how, el in cands:
        idx = _in_pane_strip(r, pane_rects)
        ok_geo = idx is not None
        ok_title = _title_ok(v, title)
        meta["cands"].append({"value": v, "rect": r, "how": how,
                              "in_strip": ok_geo, "title_ok": ok_title})
        if ok_geo and ok_title:
            score = 2 + (1 if len(v.rstrip("\\/")) > 3 else 0)
            if best is None or score > best[0]:
                best = (score, el, v, idx)
        elif ok_title and meta["loose"] is None:
            meta["loose"] = v            # 仅标题对得上，几何没验过

    if best is not None:
        _s, path_el, v, idx = best
        meta.update(path=v, pane=idx, verified=True)
    else:
        path_el = None
    return path_el, [el for el, _r in uniq], meta


def find_path_element(root, uia, UIA):
    """兼容旧调用：只取地址栏元素。"""
    return scan_oc(root, uia, UIA)[0]


def find_pane_elements(root, uia, UIA) -> list:
    """兼容旧调用：只取窗格元素。"""
    return scan_oc(root, uia, UIA)[1]


# ---------------------------------------------------------------- 设置文件来源
TABS_RE = re.compile(r"^Tabs(Personal)?([0-9A-Za-z]*)\.json$", re.I)


def oc_settings_dirs(hwnd: int = 0) -> list[str]:
    """OneCommander 的 Settings 目录候选。

    3.3.6 放在安装目录下（…\\OneCommander\\Settings），新版放在
    %LOCALAPPDATA%\\OneCommander\\Settings，两种都试。
    """
    out: list[str] = []
    if hwnd:
        exe = _proc_path(hwnd)
        if exe:
            out.append(os.path.join(os.path.dirname(exe), "Settings"))
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")):
        if base:
            out.append(os.path.join(base, "OneCommander", "Settings"))
    seen, res = set(), []
    for d in out:
        k = os.path.normcase(d)
        if k in seen or not os.path.isdir(d):
            continue
        seen.add(k)
        res.append(d)
    return res


def _load_json(path: str):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def settings_paths(hwnd: int = 0) -> dict:
    """从 OC 的会话文件里读活跃目录。

    3.3.6：TabsPersonal1.json / TabsPersonal2.json，SortOrder==0 的那条是
    该窗格当前标签；Window-Personal.json 的 ActiveBrowserNumber 指出哪个窗格活跃。
    新版：单一 Tabs<id>.json，同样按 SortOrder==0 取。
    """
    out = {"dir": None, "active_browser": None, "items": [], "stamp": None}
    for d in oc_settings_dirs(hwnd):
        names = set(os.listdir(d))
        tabs = sorted(n for n in names if TABS_RE.match(n))
        if not tabs:
            continue
        win = None
        for wn in ("Window-Personal.json", "Window.json"):
            if wn in names:
                win = _load_json(os.path.join(d, wn))
                break
        ab = win.get("ActiveBrowserNumber") if isinstance(win, dict) else None
        items, stamps = [], []
        for n in tabs:
            p = os.path.join(d, n)
            try:
                stamps.append(os.path.getmtime(p))
            except OSError:
                pass
            data = _load_json(p)
            if not isinstance(data, list):
                continue
            m = TABS_RE.match(n)
            pane = None
            if m.group(1) and m.group(2).isdigit():
                pane = int(m.group(2)) - 1      # TabsPersonal1 -> 左窗格
            for e in data:
                if not isinstance(e, dict) or e.get("SortOrder") != 0:
                    continue
                fp = (e.get("FullPath") or "").strip()
                if _pathlike(fp):
                    items.append((fp, pane, n, stamps[-1] if stamps else 0.0))
        if not items:
            continue
        out.update(dir=d, items=items,
                   active_browser=ab if isinstance(ab, int) else None,
                   stamp=(max(stamps) if stamps else 0.0, len(items)))
        break
    return out


def pick_settings_path(info: dict, title: str = ""):
    """在会话文件的候选里挑一条。

    标题就是活跃目录名，所以：只要标题看着像目录名，就必须有候选对得上，
    否则宁可返回 None（状态条隐藏），也不拿一个陈旧路径去显示——
    这正是 3.3.6 上「显示错误目录」的根源。
    """
    items = info.get("items") or []
    if not items:
        return None
    strict = bool((title or "").strip())
    best, best_key = None, None
    for path, pane, src, mt in items:
        ok_title = _title_ok(path, title)
        if strict and not ok_title:
            continue
        key = (1 if ok_title else 0, 1 if os.path.isdir(path) else 0, mt)
        if best_key is None or key > best_key:
            best, best_key = (path, pane, src), key
    if best is None:
        return None
    path, pane, src = best
    if pane is None:
        pane = info.get("active_browser")
    return path, pane, src



def _safe_rect(el):
    try:
        r = _rect_of(el)
    except Exception:
        return None
    if r[2] <= r[0] or r[3] <= r[1]:
        return None
    return r


def read_oc_state(hwnd: int) -> dict | None:
    """返回 {path, src, panes, focused_pane, uia, settings, title}（整树遍历，仅自检用）。

    取路径顺序：UIA 且几何+标题都通过 → OC 会话文件 → UIA 仅标题通过。
    """
    uia = _uia()
    UIA = _types()
    try:
        root = uia.ElementFromHandle(hwnd)
    except Exception:
        return None
    if not _alive(root):
        return None
    title = _win_title(hwnd)
    out: dict = {"path": None, "src": None, "panes": [], "focused_pane": None,
                 "title": title, "uia": None, "settings": None, "pane_hint": None}

    # 活跃目录与窗格（一次遍历）
    path_el, pane_els, meta = scan_oc(root, uia, UIA, title)
    out["uia"] = meta

    panes = []
    for el in pane_els:
        r = _safe_rect(el)
        if r and r[2] - r[0] > 80 and r[3] - r[1] > 80:
            panes.append(r)
    panes.sort(key=lambda r: r[0])
    out["panes"] = panes

    if path_el is not None and meta.get("verified"):
        out["path"] = meta["path"]
        out["src"] = "uia"
        out["pane_hint"] = meta.get("pane")
    else:
        info = settings_paths(hwnd)
        out["settings"] = info
        pick = pick_settings_path(info, title)
        if pick is not None:
            out["path"], out["pane_hint"], _src = pick
            out["src"] = "settings"
        elif meta.get("loose"):
            out["path"] = meta["loose"]
            out["src"] = "uia-loose"

    # 焦点落在哪个窗格（用中心点判定，窗口边缘的元素也能落到正确窗格）
    try:
        foc = uia.GetFocusedElement()
        fr = _rect_of(foc)
        cx, cy = (fr[0] + fr[2]) // 2, (fr[1] + fr[3]) // 2
        for idx, (l, t, r, b) in enumerate(panes):
            if l <= cx < r and t <= cy < b:
                out["focused_pane"] = idx
                break
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- watcher
class OcWatcher(QtCore.QThread):
    """后台线程读 OneCommander 状态。

    树遍历（FindAll）单次约 230ms，是「切换窗口要等一下才跳过去」的根因。
    所以只发现一次元素引用，之后每 tick 只读缓存元素（<3ms），引用失效或到点才重建，
    并且整个查询都在工作线程跑，界面线程不会被卡住。
    """

    updated = QtCore.Signal(object)

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.hwnd = 0
        self._stop = False
        self._force = False
        self._path_el = None
        self._pane_els: list = []
        self._last_panes: list = []
        self._disc_at = 0.0
        self._click_pane: int | None = None
        self._was_down = False
        self._wc_cache: dict = {}
        self._last_key = None
        self._last_path: str | None = None
        self._active_idx: int | None = None
        self._last_focus: int | None = None
        self._evid_at = 0.0
        self._path_pane: dict = {}     # 目录 -> 上次出现在哪个窗格
        self._meta: dict = {}
        self._path_rect = None
        self._title = ""
        self._settings: dict = {}
        self._set_at = 0.0
        self._loose: str | None = None
        self.clicker: ClickSampler | None = None
        self._good = None              # (上一轮有效状态, 时间戳)：抖动时沿用
        self._thr: dict = {}           # 日志节流：key -> 上次打印时间

    # -------------------------------------------------- 外部接口
    def refresh_now(self):
        self._force = True

    def stop(self):
        self._stop = True
        if self.clicker is not None:
            self.clicker.stop()

    # -------------------------------------------------- 主循环
    def run(self):
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            pass
        self.clicker = ClickSampler()
        self.clicker.start()
        while not self._stop:
            t0 = time.perf_counter()
            try:
                st = self._tick()
            except Exception:
                st = {"visible": False}
            try:
                self.updated.emit(st)
            except RuntimeError:
                return
            cost = (time.perf_counter() - t0) * 1000.0
            idle = not st.get("visible") and not self.hwnd
            gap = IDLE_TICK_MS if idle else TICK_MS
            self.msleep(max(15, int(gap - cost)))

    def _tick(self) -> dict:
        if not self.hwnd or not u32.IsWindow(self.hwnd):
            self.hwnd = find_oc_window()
            self._path_el = None
            self._pane_els = []
            self._settings = {}
            self._loose = None
            self._last_focus = None      # 换了窗口，旧焦点结论作废
            self._active_idx = None
            self._last_path = None
            self._good = None            # 换了窗口，旧状态作废
            if not self.hwnd:
                self._log_throttled("no-hwnd", "未找到 OneCommander 主窗口")
                return {"visible": False}
        if is_minimized(self.hwnd):
            return {"visible": False}
        if self.cfg.get("only_when_active", True) and not is_foreground(self.hwnd):
            return {"visible": False}

        self._track_click()
        if not self._ensure_refs():
            return self._hold("窗格元素未就绪")
        panes = self._read_panes()
        if not panes:
            return self._hold("窗格矩形未取到")
        path, src, pane_hint = self._read_path()
        if not path:
            return self._hold("活跃路径未取到")

        # 换目录那一刻鼠标所在的窗格，就是刚被激活的窗格（比焦点可靠：OC 经常把键盘焦点
        # 留在旧窗格的列表里，读出来永远是同一个值，不能当真相）
        evid_fresh = False
        # ① 最近一次真实左键按下落在哪个窗格 —— 最硬的证据（点列表空白处不换目录也准）
        clk = self.clicker.take() if self.clicker else None
        if clk is not None:
            at = self._pane_at_xy(panes, clk[0], clk[1], TAB_PAD)
            if at is not None:
                self._active_idx = at
                self._click_pane = at
                evid_fresh = True
                self._evid_at = clk[2]
        # ② 换目录那一刻光标所在的窗格
        if path != self._last_path:
            self._last_path = path
            if not evid_fresh:
                at = self._pane_at_cursor(panes, top_pad=TAB_PAD)
                if at is not None:
                    self._active_idx = at
                    self._click_pane = at
                    evid_fresh = True
                    self._evid_at = time.time()

        focus_idx = self._active_pane(panes)
        focus_changed = focus_idx is not None and focus_idx != self._last_focus
        if focus_idx is not None:
            self._last_focus = focus_idx

        if evid_fresh and self._active_idx is not None:
            idx = self._active_idx        # 刚换过目录：光标所在窗格为准
        elif (focus_changed and focus_idx is not None
              and time.time() - self._evid_at > 0.6):
            idx = focus_idx               # 焦点真的换窗格了（键盘切换）
            self._active_idx = focus_idx
        elif (self._path_pane.get(path) is not None
              and self._path_pane[path] < len(panes)):
            idx = self._path_pane[path]   # 这个目录以前在哪个窗格出现过
        elif self._active_idx is not None and self._active_idx < len(panes):
            idx = self._active_idx        # 保持上次判定，别被残留焦点拽回旧窗格
        elif focus_idx is not None:
            idx = focus_idx
            self._active_idx = focus_idx
        elif self._click_pane is not None and self._click_pane < len(panes):
            idx = self._click_pane
        else:
            idx = self._pane_at_cursor(panes, top_pad=0) or 0
        self._active_idx = idx
        # 设置文件来源自带「哪个窗格活跃」的答案（ActiveBrowserNumber），比光标/焦点更硬
        if src == "settings" and pane_hint is not None and 0 <= pane_hint < len(panes):
            idx = pane_hint
            self._active_idx = idx
            self._remember_path(path, idx)
        # 高置信度结论记进「目录 -> 窗格」表，以后同一目录不用再猜
        if evid_fresh or focus_changed:
            self._remember_path(path, idx)
        rect = panes[idx]
        key = (path, idx, rect)
        if key != self._last_key:
            self._last_key = key
            self._log(f"src={src} path={path} pane={idx}/{len(panes)} focus={focus_idx} "
                      f"focuschg={focus_changed} evid={evid_fresh} "
                      f"clk={clk[:2] if clk else None} rect={rect}")
        return {"visible": bool(self._wc_root(path)), "path": path,
                "right": rect[2], "bottom": rect[3], "pane": idx}

    def _hold(self, why: str) -> dict:
        """本轮没取到状态时，先沿用上一轮的结果，别让条闪没。

        OneCommander 保存会话文件不是原子操作：滚动、切目录、算文件夹大小时
        都会重写 Tabs*.json，正好读到写了一半的文件就会短暂取不到路径。
        这种抖动不该被用户看见，给 HOLD_SECS 的宽限；超过宽限才真的隐藏。
        """
        now = time.time()
        if self._good and now - self._good[1] <= HOLD_SECS:
            st = dict(self._good[0])
            st["held"] = why
            return st
        self._log_throttled("hide:" + why, f"隐藏：{why}")
        return {"visible": False}

    def _log_throttled(self, key: str, msg: str, secs: float = 5.0):
        """同一条原因 5 秒内只写一次，避免 10Hz 轮询把日志刷爆。"""
        now = time.time()
        if now - self._thr.get(key, 0.0) < secs:
            return
        self._thr[key] = now
        self._log(msg)

    def _log(self, msg: str):
        """cfg 里 debug=true 时把状态变化写进 hud.log，便于排查「没跟过去」这类问题。"""
        if not self.cfg.get("debug"):
            return
        try:
            d = os.path.dirname(CONFIG_PATH)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "hud.log"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + msg + "\n")
        except Exception:
            pass

    # -------------------------------------------------- 元素引用
    def _ensure_refs(self) -> bool:
        now = time.time()
        if (self._pane_els and (self._path_el is not None or self._settings)
                and not self._force and now - self._disc_at < DISCOVER_EVERY):
            return True
        self._force = False
        try:
            uia, UIA = _uia(), _types()
            root = uia.ElementFromHandle(self.hwnd)
            self._title = _win_title(self.hwnd)
            path_el, pane_els, meta = scan_oc(root, uia, UIA, self._title)
            self._path_el = path_el
            self._meta = meta
            # 只过了标题、没过几何的候选（OC 的地址栏元素常常没有 BoundingRectangle，
            # rect 为 None 时几何校验必然失败）。以前只存在 meta 里、没落到实例上，
            # 导致「UIA 读到了文本但取不到路径」，会话文件一抖动条就消失。
            self._loose = (meta or {}).get("loose")
            if pane_els:
                self._pane_els = pane_els
            else:
                # 扫不到窗格多半是 OC 正在滚动/重建列表（UIA 树暂时不完整），
                # 保留上一轮的元素，别把条直接掐掉
                self._log_throttled("no-panes", "本次扫描未找到窗格元素，沿用上一轮")
            self._path_rect = None
            if self._path_el is not None:
                self._path_rect = _safe_rect(self._path_el)
            self._settings = self._scan_settings()
            self._set_at = now
            self._disc_at = now
            if self._path_el is None:
                cands = (self._meta or {}).get("cands") or []
                brief = "；".join(
                    f"{c['value'][:36]} geo={c['in_strip']} title={c['title_ok']}"
                    for c in cands[:4]) or "无候选"
                self._log("UIA 未取到地址栏（已试 "
                          + "/".join(PATH_AIDS) + " 与控件扫描），候选："
                          + brief + "，改用会话文件："
                          + f"{self._settings.get('dir') or '未找到 Settings 目录'}")
            return bool(self._pane_els)
        except Exception as exc:
            self._path_el = None
            self._pane_els = []
            self._meta = {}
            self._log(f"UIA 定位失败：{exc}")
            return False

    def _scan_settings(self) -> dict:
        """读会话文件；读到空结果视为撞上 OC 正在重写，隔一拍再读一次。"""
        info = settings_paths(self.hwnd)
        if not info.get("items"):
            self.msleep(40)
            again = settings_paths(self.hwnd)
            if again.get("items"):
                info = again
        return info

    def _read_settings(self) -> dict:
        now = time.time()
        if now - self._set_at < 2.0:
            return self._settings
        self._settings = self._scan_settings()
        self._set_at = now
        return self._settings

    def _read_path(self):
        """返回 (path, 来源, 窗格提示)。来源：uia / settings / uia-loose。"""
        title = _win_title(self.hwnd)
        if title != self._title:
            self._force = True        # 标题变了说明换了目录，立刻重扫一次
        # ① UIA：几何（窗格顶部条内）+ 标题双重校验
        el = self._path_el
        if el is not None:
            UIA = _types()
            try:
                v = (_value_of(el, UIA) or _name_of(el)).strip()
            except Exception:
                v = ""
                self._path_el = None
            if v and _pathlike(v):
                r = _safe_rect(el)
                if r is not None:
                    self._path_rect = r
                if (_in_pane_strip(self._path_rect, self._last_panes) is not None
                        and _title_ok(v, title)):
                    return v, "uia", None
                if _title_ok(v, title):
                    self._loose = v
            elif v:
                self._path_el = None      # 元素失效，下一轮重建
        # ② OC 会话文件（3.3.6 的地址栏在 UIA 里读不到，只能靠它）
        info = self._read_settings()
        pick = pick_settings_path(info, title)
        if pick is not None:
            return pick[0], "settings", pick[1]
        self._log_throttled(
            "no-pick",
            f"会话文件无匹配：dir={info.get('dir') or '未找到 Settings'} "
            f"items={len(info.get('items') or [])} 标题={title!r}")
        # ③ 仅标题对得上的 UIA 文本（OC 的地址栏元素常常没有 BoundingRectangle）
        loose = getattr(self, "_loose", None)
        if loose and _title_ok(loose, title):
            return loose, "uia-loose", None
        return None, None, None

    def _read_panes(self) -> list:
        out = []
        for el in self._pane_els:
            try:
                r = _rect_of(el)
            except Exception:
                self._pane_els = []
                return []
            if r[2] - r[0] > 80 and r[3] - r[1] > 80:
                out.append(r)
        out.sort(key=lambda r: r[0])
        self._last_panes = out
        return out

    # -------------------------------------------------- 活跃窗格
    def _active_pane(self, panes: list) -> int | None:
        try:
            f = _uia().GetFocusedElement()
        except Exception:
            return None
        if f is None:
            return None
        try:
            r = _rect_of(f)
        except Exception:
            return None
        cx, cy = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
        for i, (l, t, rr, b) in enumerate(panes):
            if l <= cx < rr and t <= cy < b:
                return i
        return None

    def _pane_at_xy(self, panes: list, x: int, y: int,
                    top_pad: int = 0) -> int | None:
        for i, (l, t, r, b) in enumerate(panes):
            if l <= x < r and (t - top_pad) <= y < b:
                return i
        return None

    def _pane_at_cursor(self, panes: list, top_pad: int = 0) -> int | None:
        """光标落在哪个窗格；top_pad>0 时把窗格上方的标签栏区域也算进去。"""
        try:
            pt = wintypes.POINT()
            if not u32.GetCursorPos(ctypes.byref(pt)):
                return None
        except Exception:
            return None
        return self._pane_at_xy(panes, pt.x, pt.y, top_pad)

    def _remember_path(self, path: str, idx: int):
        if not path:
            return
        if len(self._path_pane) > 300:
            self._path_pane.clear()
        self._path_pane[path] = idx

    def _track_click(self):
        """焦点拿不到时（例如点的是空列表区），用鼠标点击位置兜底。"""
        down = bool(u32.GetAsyncKeyState(1) & 0x8000)
        if down and not self._was_down and self._last_panes:
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            for i, (l, t, r, b) in enumerate(self._last_panes):
                if l <= pt.x < r and t <= pt.y < b:
                    self._click_pane = i
                    break
        self._was_down = down

    # -------------------------------------------------- 工作副本判定（带缓存）
    def _wc_root(self, path: str):
        if path in self._wc_cache:
            return self._wc_cache[path]
        root = wc_root_of(path)
        if len(self._wc_cache) > 200:
            self._wc_cache.clear()
        self._wc_cache[path] = root
        return root


# ---------------------------------------------------------------- svn helpers
def wc_root_of(path: str) -> str | None:
    """向上找 .svn 目录，纯文件系统判断，零开销。"""
    try:
        if not os.path.isdir(path):
            p = os.path.dirname(path)
        else:
            p = path
    except Exception:
        return None
    cur = os.path.abspath(p)
    for _ in range(64):
        if os.path.isdir(os.path.join(cur, ".svn")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return None


def _decode(b: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


class SvnJob(QtCore.QObject):
    done = QtCore.Signal(str, int, str)  # mode, code, output

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc: QtCore.QProcess | None = None

    def run(self, mode: str, args: list[str]):
        if self.proc is not None:
            return False
        p = QtCore.QProcess(self)
        p.setProgram(SVN_EXE)
        p.setArguments(args)
        env = QtCore.QProcessEnvironment.systemEnvironment()
        env.insert("LC_ALL", "C")
        p.setProcessEnvironment(env)
        p.setProcessChannelMode(QtCore.QProcess.MergedChannels)
        p.finished.connect(lambda code, _st: self._on_finish(mode, code, p))
        self.proc = p
        p.start()
        if not p.waitForStarted(3000):
            self.proc = None
            self.done.emit(mode, -1, "无法启动 svn.exe：" + SVN_EXE)
            return False
        return True

    def _on_finish(self, mode: str, code: int, p: QtCore.QProcess):
        try:
            out = _decode(bytes(p.readAll().data()))
        except RuntimeError:  # 程序正在退出，QProcess 已销毁
            out = ""
        self.proc = None
        try:
            self.done.emit(mode, code, out)
        except RuntimeError:  # 程序退出中，信号对象已销毁
            pass

    def kill(self):
        p = self.proc
        self.proc = None
        if p is None:
            return
        try:
            p.kill()
            p.waitForFinished(1500)
        except RuntimeError:
            pass


# ---------------------------------------------------------------- config
NOTIFY_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME, "notify.json")
SHELL_BASE = r"Software\Classes\AllFilesystemObjects\shell"
CLIP_VERB_KEY = "SvnHudCopy"      # 级联子菜单「复制（SVN）」


def find_clip_cmd() -> list[str] | None:
    """定位 SvnClip（右键「复制文件名 / 复制 SVN 链接」的执行体）。"""
    base = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(base, "SvnClip.exe"),
                 os.path.join(base, "SvnClip", "SvnClip.exe")):
        if os.path.isfile(cand):
            return [cand]
    py = os.path.join(base, "svn_clip.py")
    if os.path.isfile(py):
        return [sys.executable, py]
    return None


def clip_verbs_installed() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{SHELL_BASE}\\{CLIP_VERB_KEY}"):
            return True
    except Exception:
        return False


def clip_verbs_apply(install: bool) -> bool:
    cmd = find_clip_cmd()
    if not cmd:
        return False
    try:
        p = QtCore.QProcess()
        p.setProgram(cmd[0])
        p.setArguments(cmd[1:] + ["--install" if install else "--remove"])
        p.startDetached()
        return True
    except Exception:
        return False


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg: dict):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------- autostart
def autostart_enabled() -> bool:
    return os.path.isfile(startup_lnk_path())


def set_autostart(on: bool) -> bool:
    lnk = startup_lnk_path()
    try:
        if not on:
            if os.path.isfile(lnk):
                os.remove(lnk)
            return True
        import win32com.client
        sh = win32com.client.Dispatch("WScript.Shell")
        sc = sh.CreateShortcut(lnk)
        if getattr(sys, "frozen", False):      # 打包成 exe：直接指向自身
            sc.TargetPath = sys.executable
            sc.Arguments = ""
            sc.WorkingDirectory = os.path.dirname(sys.executable)
        else:
            exe = sys.executable
            pw = os.path.join(os.path.dirname(exe), "pythonw.exe")
            sc.TargetPath = pw if os.path.isfile(pw) else exe
            sc.Arguments = '"' + os.path.abspath(__file__) + '"'
            sc.WorkingDirectory = os.path.dirname(os.path.abspath(__file__))
        sc.WindowStyle = 7
        sc.Description = "SVN HUD for OneCommander"
        sc.Save()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- commit dialog
class CommitDialog(QtWidgets.QDialog):
    def __init__(self, target: str, status_text: str, last_msg: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("SVN 提交")
        self.setMinimumWidth(620)
        self.setWindowFlag(QtCore.Qt.WindowStaysOnTopHint, True)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 10)
        lay.setSpacing(8)

        head = QtWidgets.QLabel(f"<b>目标</b>　{target}")
        head.setWordWrap(True)
        head.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        lay.addWidget(head)

        self.status = QtWidgets.QPlainTextEdit(status_text.strip() or "（无改动）")
        self.status.setReadOnly(True)
        self.status.setFixedHeight(220)
        self.status.setStyleSheet("font-family:Consolas,monospace;font-size:12px;")
        lay.addWidget(self.status, 1)

        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("提交说明"))
        self.msg = QtWidgets.QLineEdit(last_msg)
        self.msg.setPlaceholderText("必填：本次修改内容")
        row.addWidget(self.msg, 1)
        lay.addLayout(row)

        btns = QtWidgets.QHBoxLayout()
        self.info = QtWidgets.QLabel("")
        self.info.setStyleSheet("color:#888;")
        btns.addWidget(self.info, 1)
        cancel = QtWidgets.QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QtWidgets.QPushButton("提交")
        ok.setDefault(True)
        ok.clicked.connect(self._ok)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

    def _ok(self):
        if not self.msg.text().strip():
            self.info.setText("提交说明不能为空")
            self.msg.setFocus()
            return
        self.accept()

    def showEvent(self, e):
        super().showEvent(e)
        # 父窗口不抢焦点，这里主动把自己提到前面，避免输入落到 OneCommander
        self.raise_()
        self.activateWindow()
        self.msg.setFocus()

    def message(self) -> str:
        return self.msg.text().strip()


# ---------------------------------------------------------------- bubble
class Bubble(QtWidgets.QWidget):
    """贴在悬浮条上方的气泡提示。

    条本身宽度固定、只显示当前目录；「已是最新 / 无内容可以提交」这类消息走气泡，
    出现和消失都不改变条的几何，避免文字一变就左右挪。
    """

    def __init__(self):
        super().__init__(None,
                         QtCore.Qt.FramelessWindowHint
                         | QtCore.Qt.WindowStaysOnTopHint
                         | QtCore.Qt.Tool
                         | QtCore.Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground, True)
        self.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(11, 6, 11, 7)
        self.lbl = QtWidgets.QLabel("")
        self.lbl.setWordWrap(True)
        self.lbl.setStyleSheet("color:#E6E9EF;font-size:12px;")
        lay.addWidget(self.lbl)

        self.anchor_right = 0
        self.anchor_top = 0

        self.timer = QtCore.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.hide)

    def paintEvent(self, e):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        r = self.rect().adjusted(0, 0, -1, -1)
        p.setBrush(QtGui.QColor(21, 24, 29, 246))
        p.setPen(QtGui.QPen(QtGui.QColor(70, 79, 96, 255), 1))
        p.drawRoundedRect(r, 7, 7)
        super().paintEvent(e)

    def show_text(self, text: str, color: str, ms: int,
                  anchor_right: int, anchor_top: int):
        self.anchor_right = anchor_right
        self.anchor_top = anchor_top
        self.lbl.setStyleSheet(f"color:{color};font-size:12px;")
        self.lbl.setText(text)
        fm = self.lbl.fontMetrics()
        w = min(fm.horizontalAdvance(text) + 2, BUBBLE_MAX_W - 22)
        self.lbl.setFixedWidth(max(20, w))
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        if ms > 0:
            self.timer.start(ms)
        else:
            self.timer.stop()

    def reposition(self):
        if not self.anchor_right:
            return
        x = self.anchor_right - self.width()
        y = self.anchor_top - self.height() - BUBBLE_GAP
        scr = (QtWidgets.QApplication.screenAt(QtCore.QPoint(self.anchor_right - 4, y + 4))
               or QtWidgets.QApplication.primaryScreen())
        geo = scr.availableGeometry()
        if y < geo.top():  # 上方放不下就翻到条下方
            y = self.anchor_top + HUD_H + BUBBLE_GAP
        x = max(geo.left(), min(x, geo.right() - self.width() - 2))
        y = max(geo.top(), min(y, geo.bottom() - self.height() - 2))
        self.move(x, y)

    def move_anchor(self, anchor_right: int, anchor_top: int):
        self.anchor_right = anchor_right
        self.anchor_top = anchor_top
        if self.isVisible():
            self.reposition()


# ---------------------------------------------------------------- HUD
class Hud(QtWidgets.QWidget):
    def __init__(self):
        super().__init__(None,
                         QtCore.Qt.FramelessWindowHint
                         | QtCore.Qt.WindowStaysOnTopHint
                         | QtCore.Qt.Tool
                         | QtCore.Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground, True)
        self.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)
        self.setFixedHeight(HUD_H)

        self.cfg = load_config()
        self.job = SvnJob(self)
        self.job.done.connect(self.on_job_done)

        self.hwnd = 0
        self.path: str | None = None
        self.pane_rect = None
        self.pane_idx: int | None = None
        self.busy = False
        self._last_launch: dict = {}
        self._check_fallback = "update"
        self._check_token = 0
        self._path_text = ""
        self._anchor_right = None   # 右边界锚点（逻辑像素）
        self._anchor_bottom = None
        self._raw_rect = None       # 已生效的窗格矩形（去抖基准）
        self._pending_rect = None   # 等待稳定的新矩形
        self._pending_at = 0.0
        self.bubble = Bubble()

        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(8, 0, 8, 0)
        row.setSpacing(4)

        self.btn_update = self._mk_btn("↻ 更新")
        self.btn_update.clicked.connect(self.do_update)
        self.btn_commit = self._mk_btn("↑ 提交")
        self.btn_commit.clicked.connect(self.do_commit)
        self.btn_log = self._mk_btn("≡ 日志")
        self.btn_log.clicked.connect(self.do_log)
        self.lbl = QtWidgets.QLabel("")
        self.lbl.setStyleSheet("color:#9AA4B2;font-size:11px;")
        self.lbl.setMinimumWidth(0)
        self.lbl.setSizePolicy(QtWidgets.QSizePolicy.Ignored,
                               QtWidgets.QSizePolicy.Preferred)
        row.addWidget(self.btn_update)
        row.addWidget(self.btn_commit)
        row.addWidget(self.btn_log)
        row.addWidget(self.lbl, 1)

        # 按钮区固定宽度（用于按文本算总宽），先量一次
        self.lbl.setText("")
        self.layout().activate()
        self._base_w = self.layout().sizeHint().width()
        self.setFixedWidth(MIN_W)

        self.dpr = QtWidgets.QApplication.primaryScreen().devicePixelRatio()

        self.watcher = OcWatcher(self.cfg, self)
        self.watcher.updated.connect(self.on_state)
        self.watcher.start()

        # 右键「复制文件名 / SVN 链接」默认装上（SvnClip 自己写注册表，可随时从菜单移除）
        if (self.cfg.get("shell_menu", True) and not clip_verbs_installed()
                and "--selftest" not in sys.argv):
            clip_verbs_apply(True)

        # 轮询 SvnClip 留下的反馈消息
        self.notify_timer = QtCore.QTimer(self)
        self.notify_timer.setInterval(500)
        self.notify_timer.timeout.connect(self._check_notify)
        self.notify_timer.start()

    def _mk_btn(self, text: str) -> QtWidgets.QPushButton:
        b = QtWidgets.QPushButton(text)
        b.setCursor(QtCore.Qt.PointingHandCursor)
        b.setFocusPolicy(QtCore.Qt.NoFocus)
        b.setFixedHeight(22)
        b.setStyleSheet(
            "QPushButton{background:#2E3440;color:#E6E9EF;border:1px solid #3F4757;"
            "border-radius:4px;padding:0 9px;font-size:12px;}"
            "QPushButton:hover{background:#3B4353;}"
            "QPushButton:pressed{background:#4A5468;}"
            "QPushButton:disabled{color:#6B7280;border-color:#333A45;}")
        return b

    # -------------------------------------------------- painting
    def paintEvent(self, e):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        r = self.rect().adjusted(0, 0, -1, -1)
        p.setBrush(QtGui.QColor(26, 29, 34, 238))
        p.setPen(QtGui.QPen(QtGui.QColor(63, 71, 87, 255), 1))
        p.drawRoundedRect(r, 6, 6)
        super().paintEvent(e)

    # -------------------------------------------------- text / sizing
    def set_path(self, text: str):
        if text == self._path_text:
            return
        self._path_text = text
        self._apply_path()

    def _apply_path(self):
        """条宽贴合内容（按钮 + 文本），右边界锚定不动；只有换目录时才重算宽度。"""
        fm = self.lbl.fontMetrics()
        txt = self._path_text
        room = max(40, LABEL_MAX_W - self._base_w)
        if fm.horizontalAdvance(txt) > room:
            txt = fm.elidedText(txt, QtCore.Qt.ElideLeft, room)
        if txt != self.lbl.text():
            self.lbl.setText(txt)
        w = self._base_w + min(fm.horizontalAdvance(txt) + 2, room)
        w = max(MIN_W, min(w, LABEL_MAX_W))
        if w != self.width():
            self.setFixedWidth(w)   # 触发 resizeEvent -> 只挪左边界
        self._apply_anchor()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._apply_anchor()

    def _apply_anchor(self):
        if self._anchor_right is None:
            return
        x = self._anchor_right - self.width()
        y = self._anchor_bottom - self.height()
        pt = QtCore.QPoint(x + self.width() // 2, y + self.height() // 2)
        scr = (QtWidgets.QApplication.screenAt(pt)
               or QtWidgets.QApplication.primaryScreen())
        geo = scr.availableGeometry()
        x = max(geo.left(), min(x, geo.right() - self.width() - 2))
        y = max(geo.top(), min(y, geo.bottom() - self.height() - 2))
        if self.pos() != QtCore.QPoint(x, y):
            self.move(x, y)
        self.bubble.move_anchor(self._anchor_right, self.y())

    def set_busy(self, busy: bool):
        self.busy = busy
        self.btn_update.setEnabled(not busy)
        self.btn_commit.setEnabled(not busy)

    def flash(self, text: str, color: str = "#9AA4B2", ms: int = 4000):
        """消息一律走气泡，条上的目录文本保持不动。条不可见时不起气泡。"""
        if self._anchor_right is None or not self.isVisible():
            return
        self.bubble.show_text(text, color, ms, self._anchor_right, self.y())

    def hold(self, text: str, color: str = "#8AB4F8"):
        """任务进行中的占位气泡；结束后由 flash 覆盖掉。"""
        self.flash(text, color, 60000)

    # -------------------------------------------------- 状态应用
    def poll(self):
        """右键「立即刷新」用：让后台重新发现元素引用。"""
        self.watcher.refresh_now()

    def on_state(self, st: dict):
        if not st or not st.get("visible"):
            if self.isVisible():
                self.hide()
            if self.bubble.isVisible():
                self.bubble.hide()
            return
        self.hwnd = self.watcher.hwnd
        self.path = st["path"]
        self.pane_rect = (0, 0, st["right"], st["bottom"])
        self.pane_idx = st.get("pane")
        self.set_path(self._short(self.path))
        self._place_settled(self.pane_rect)
        if not self.isVisible():
            self.show()
            self.place(self.pane_rect)

    def _place_settled(self, rect):
        """窗格矩形在滚动时会被 UIA 报成十几像素的抖动，稳定 150ms 再跟随。

        否则条会跟着滚动条一路抖，看起来像「忽隐忽现」。
        """
        r, b = int(rect[2]), int(rect[3])
        now = time.monotonic()
        if self._raw_rect is None:
            self._raw_rect = (r, b)
            self.place(rect)
            return
        if abs(r - self._raw_rect[0]) <= 4 and abs(b - self._raw_rect[1]) <= 4:
            return
        if self._pending_rect != (r, b):
            self._pending_rect = (r, b)
            self._pending_at = now
            return
        if now - self._pending_at < 0.15:
            return
        self._raw_rect = (r, b)
        self._pending_rect = None
        self.place((0, 0, r, b))

    def _check_notify(self):
        """SvnClip 的反馈：条可见就取走并冒泡；不可见就留着让它自己弹框。"""
        if not self.isVisible():
            return
        try:
            with open(NOTIFY_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            return
        try:
            os.remove(NOTIFY_PATH)
        except OSError:
            pass
        if time.time() - float(d.get("ts", 0)) > 10:
            return
        self.flash(str(d.get("text", "")), d.get("color", "#9AA4B2"), int(d.get("ms", 4000)))

    def _short(self, path: str) -> str:
        tail = path
        for sep in ("\\", "/"):
            if sep in tail:
                tail = tail.rstrip("\\/").split(sep)[-1]
        if len(tail) > 26:
            tail = tail[:25] + "…"
        return "…\\" + tail

    def place(self, edges):
        """只记右/下边界，位置恒由「锚点 - 条宽」算出；条宽固定，不会再左右挪。"""
        d = self.dpr or 1
        self._anchor_right = int(edges[2] / d) - MARGIN_X
        self._anchor_bottom = int(edges[3] / d) - MARGIN_Y
        self._apply_anchor()

    # -------------------------------------------------- actions
    def _tortoise_update(self) -> bool:
        """开关只管【更新】：提交一律走原生弹窗，不受此开关影响。"""
        return bool(self.cfg.get("use_tortoise", True)) and bool(TORTOISE_EXE)

    def _launch_tortoise(self, command: str, path: str, closeonend: int, hint: str) -> bool:
        """调起 TortoiseSVN 原生对话框；同一命令 0.5s 内重复点击忽略（防双击开两个窗）。"""
        p = path.replace("/", "\\").rstrip("\\") or path
        if len(p) == 2 and p[1] == ":":
            p = p + "\\"
        key = (command, p.lower())
        now = time.time()
        if now - self._last_launch.get(key, 0) < 0.5:
            return False
        self._last_launch[key] = now
        ok = QtCore.QProcess.startDetached(
            TORTOISE_EXE,
            [f"/command:{command}", f"/path:{p}", f"/closeonend:{closeonend}"])
        if ok:
            self.flash(hint, "#9AA4B2", 2500)
        else:
            self.flash("无法启动 TortoiseProc", "#F87171", 6000)
        return ok

    def do_update(self):
        if self.busy or not self.path:
            return
        if self._tortoise_update():
            # 先静默判断服务器上有没有新版本：没有就只提示，不弹窗
            self._start_check("check_update",
                              ["status", "-u", "--non-interactive", self.path], "update")
            return
        self.set_busy(True)
        self.hold("更新中…")
        args = ["update", self.path, "--non-interactive", "--accept", "postpone"]
        if not self.job.run("update", args):
            self.set_busy(False)

    def _start_check(self, mode: str, args: list[str], fallback_cmd: str):
        """后台跑 svn 查询；超时或出错就直接退回 TortoiseSVN 弹窗。"""
        self.set_busy(True)
        self.hold("检查中…")
        self._check_fallback = fallback_cmd
        if not self.job.run(mode, args):
            self.set_busy(False)
            return
        self._check_token += 1
        tok = self._check_token
        QtCore.QTimer.singleShot(CHECK_TIMEOUT_MS, lambda: self._check_timeout(tok))

    def _check_timeout(self, tok: int):
        if tok != self._check_token or not self.busy:
            return
        self.job.kill()
        self.set_busy(False)
        self._launch_tortoise(self._check_fallback, self.path, CLOSE_UPDATE, "已调起更新")

    def do_log(self):
        if not self.path:
            return
        if not TORTOISE_EXE:
            self.flash("未找到 TortoiseProc.exe", "#F87171", 6000)
            return
        self._launch_tortoise("log", self.path, CLOSE_LOG, "已调起日志")

    def do_status_then_commit(self):
        if self.busy or not self.path:
            return
        self.set_busy(True)
        self.hold("读取改动…")
        if not self.job.run("status", ["status", self.path, "--non-interactive"]):
            self.set_busy(False)

    def do_commit(self):
        if self.busy or not self.path:
            return
        # 提交固定走原生弹窗（开关只作用于更新）；找不到 TortoiseProc 才退回内置窗口
        if TORTOISE_EXE:
            # 干净目录不弹窗；有改动才调原生提交窗口
            self._start_check("check_commit",
                              ["status", "--non-interactive", self.path], "commit")
            return
        self.do_status_then_commit()

    def on_job_done(self, mode: str, code: int, out: str):
        self.set_busy(False)
        if code == -1:
            self.flash(out[:40] or "启动失败", "#F87171", 6000)
            return
        txt = out.replace("\r", "")

        if mode == "check_update":
            if code != 0:
                self._launch_tortoise("update", self.path, CLOSE_UPDATE, "已调起更新")
                return
            remote, head = self._parse_remote(txt)
            if remote == 0:
                self.flash(f"已是最新 r{head}".strip(), "#9AA4B2", 4000)
            else:
                self._launch_tortoise("update", self.path, CLOSE_UPDATE, "已调起更新")
            return

        if mode == "check_commit":
            if code != 0:
                self.flash(self._err(txt), "#F87171", 8000)
                return
            if [l for l in txt.splitlines() if l.strip()]:
                self._launch_tortoise("commit", self.path, CLOSE_COMMIT, "已调起提交")
            else:
                self.flash("无内容可以提交", "#9AA4B2", 4000)
            return

        if mode == "update":
            self._report_update(code, txt)
        elif mode == "status":
            self._open_commit_dialog(txt)
        elif mode == "commit":
            m = re.search(r"Committed revision (\d+)", txt)
            if m:
                self.flash(f"已提交 r{m.group(1)}", "#4ADE80", 6000)
            elif "nothing to commit" in txt.lower():
                self.flash("无内容可以提交", "#9AA4B2")
            elif code != 0:
                self.flash(self._err(txt), "#F87171", 8000)
            else:
                self.flash("已提交", "#4ADE80", 6000)

    @staticmethod
    def _parse_remote(txt: str) -> tuple[int, str]:
        """统计服务器端有新版本的项目数，并取 HEAD 版本号。

        svn status -u 的输出里 '*' 落在前 13 列内（真实样例：
        '        *    51892   D:\\X6\\...json'），路径从第 21 列起，不会误判。
        """
        m = re.search(r"Status against revision:\s*(\d+)", txt)
        head = m.group(1) if m else ""
        remote = sum(1 for line in txt.splitlines()
                     if line.startswith("Status against") is False and "*" in line[:13])
        return remote, head

    def _err(self, txt: str) -> str:
        for pat, msg in (("E170001", "认证失败"), ("E215004", "认证失败"),
                         ("E155007", "非工作副本"), ("E155015", "存在冲突"),
                         ("E205900", "需要先更新"), ("E160013", "路径不在版本库")):
            if pat in txt:
                return msg
        first = [l for l in txt.splitlines() if l.strip()]
        return (first[-1] if first else "失败")[:60]

    def _report_update(self, code: int, txt: str):
        rev = re.search(r"(?:Updated to|At) revision (\d+)", txt)
        rev_s = f"r{rev.group(1)}" if rev else ""
        conflicts = 0
        m = re.search(r"Text conflicts:\s*(\d+)", txt)
        if m:
            conflicts += int(m.group(1))
        conflicts += len(re.findall(r"(?m)^\s{0,3}C\s{4}", txt))
        changed = len(re.findall(r"(?m)^\s{0,3}[ADURG]\s{2,4}", txt))
        if conflicts:
            self.flash(f"更新完成 {rev_s} · 冲突 {conflicts}", "#F87171", 10000)
        elif code != 0:
            self.flash(self._err(txt), "#F87171", 8000)
        elif changed:
            self.flash(f"已更新 {rev_s} · {changed} 项", "#4ADE80", 5000)
        else:
            self.flash(f"已是最新 {rev_s}".strip(), "#9AA4B2")

    def _open_commit_dialog(self, status_text: str):
        lines = [l for l in status_text.splitlines() if l.strip() and not l.startswith("?")]
        if not lines:
            self.flash("无改动可提交", "#9AA4B2")
            return
        body = "\n".join(lines[:400])
        if len(lines) > 400:
            body += f"\n… 共 {len(lines)} 行"
        dlg = CommitDialog(self.path, body, self.cfg.get("last_message", ""), self)
        self.cfg.setdefault("only_when_active", True)
        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return
        msg = dlg.message()
        self.cfg["last_message"] = msg
        save_config(self.cfg)
        self.set_busy(True)
        self.hold("提交中…")
        self.job.run("commit", ["commit", self.path, "-m", msg, "--non-interactive"])

    # -------------------------------------------------- context menu
    def contextMenuEvent(self, e):
        m = QtWidgets.QMenu(self)
        m.addAction("立即刷新", self.poll)
        a1 = m.addAction("更新时使用 TortoiseSVN 原生弹窗")
        a1.setCheckable(True)
        a1.setChecked(self._tortoise_update())
        a1.setToolTip("仅影响【更新】；【提交】始终使用原生弹窗")
        a1.toggled.connect(self._toggle_tortoise)
        a2 = m.addAction("OneCommander 在前台时显示")
        a2.setCheckable(True)
        a2.setChecked(bool(self.cfg.get("only_when_active", True)))
        a2.toggled.connect(self._toggle_active_only)
        a3 = m.addAction("随 Windows 登录启动")
        a3.setCheckable(True)
        a3.setChecked(autostart_enabled())
        a3.toggled.connect(self._toggle_autostart)
        a4 = m.addAction("记录调试日志")
        a4.setCheckable(True)
        a4.setChecked(bool(self.cfg.get("debug")))
        a4.toggled.connect(self._toggle_debug)
        a5 = m.addAction("右键菜单：复制文件名 / SVN 链接")
        a5.setCheckable(True)
        a5.setChecked(clip_verbs_installed())
        a5.setToolTip("在 OneCommander / 资源管理器右键里加入这两个命令")
        a5.toggled.connect(self._toggle_shell_menu)
        m.addSeparator()
        m.addAction("退出", QtWidgets.QApplication.quit)
        m.exec(e.globalPos())

    def shutdown(self):
        """退出前先把后台线程收干净，避免 QThread 被析构时崩溃。"""
        try:
            self.timer.stop()
        except Exception:
            pass
        try:
            self.notify_timer.stop()
        except Exception:
            pass
        try:
            self.watcher.stop()
            self.watcher.wait(3000)
        except Exception:
            pass
        try:
            if self.watcher.clicker is not None:
                self.watcher.clicker.join(1.0)
        except Exception:
            pass

    def _toggle_tortoise(self, on: bool):
        """只切更新；提交恒定原生弹窗。"""
        self.cfg["use_tortoise"] = bool(on)
        save_config(self.cfg)
        self.flash("更新：原生弹窗" if on else "更新：仅提示（提交仍原生）", "#9AA4B2", 2500)

    def _toggle_active_only(self, on: bool):
        self.cfg["only_when_active"] = bool(on)
        save_config(self.cfg)

    def _toggle_autostart(self, on: bool):
        if not set_autostart(bool(on)):
            self.flash("快捷方式写入失败", "#F87171", 5000)

    def _toggle_debug(self, on: bool):
        self.cfg["debug"] = bool(on)
        save_config(self.cfg)
        if on:
            self.flash("调试日志已开启", "#9AA4B2", 2500)

    def _toggle_shell_menu(self, on: bool):
        self.cfg["shell_menu"] = bool(on)
        save_config(self.cfg)
        if not clip_verbs_apply(on):
            self.flash("找不到 SvnClip.exe（需与 SvnHud.exe 放同一目录）", "#F87171", 6000)
            return
        self.flash("右键菜单已加入" if on else "右键菜单已移除", "#9AA4B2", 2500)


def main():
    if "--probe" in sys.argv:
        txt = probe_report()
        path = os.path.join(os.path.dirname(CONFIG_PATH), "probe.txt")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(txt + "\n")
        except Exception:
            path = "(写入失败)"
        print(txt)
        print("\n已保存:", path)
        # 打包成 --noconsole 后没有控制台，用弹窗把结果交出去
        try:
            if sys.stdout is None or getattr(sys, "frozen", False):
                ctypes.windll.user32.MessageBoxW(
                    0, txt + "\n\n已保存到:\n" + path, "SvnHud 诊断", 0x40)
        except Exception:
            pass
        return

    if os.name == "nt":
        # PySide6 打包后 Qt 不再自带字体目录，显式指向系统字体
        os.environ.setdefault("QT_QPA_FONTDIR",
                              os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"))
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    QtWidgets.QApplication.setApplicationName(APP_NAME)

    if "--selftest" in sys.argv:
        hwnd = find_oc_window()
        print("hwnd:", hwnd, "bounds:", window_bounds(hwnd) if hwnd else None)
        if hwnd:
            st = read_oc_state(hwnd)
            print("state:", st)
            if st and st.get("path"):
                print("wc_root:", wc_root_of(st["path"]))
        hud = Hud()
        print("hud size:", hud.size().toTuple(), "dpr:", hud.dpr)
        app.aboutToQuit.connect(hud.shutdown)
        QtCore.QTimer.singleShot(1200, app.quit)
        app.exec()
        print("pos:", hud.pos().toTuple(), "visible:", hud.isVisible(),
              "label:", hud.lbl.text())
        print("UI OK")
        return

    hud = Hud()
    app.aboutToQuit.connect(hud.shutdown)
    app.exec()


if __name__ == "__main__":
    main()
