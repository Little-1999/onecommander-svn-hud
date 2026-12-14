# -*- coding: utf-8 -*-
"""SvnClip —— 给 OneCommander / 资源管理器右键菜单用的静默小命令。

三个动作（由右键静态项调用，一个文件一次）：
    SvnClip.exe --copy-name "%1"    复制文件名（含后缀）
    SvnClip.exe --copy-stem "%1"    复制文件名（不含后缀）
    SvnClip.exe --copy-url  "%1"    复制该文件/目录在 SVN 上的 URL（未纳入版本库则报错）

多选时系统会对每个文件各调一次，这里用队列文件 + 短延迟聚合，
最后一次性写入剪贴板，避免「只剩最后一个文件名」。

安装/卸载右键菜单：
    SvnClip.exe --install
    SvnClip.exe --remove
"""
from __future__ import annotations

import ctypes
import json
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

APP_NAME = "SvnHud"
APP_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
QUEUE_DIR = os.path.join(APP_DIR, "clipq")
NOTIFY_PATH = os.path.join(APP_DIR, "notify.json")

FIRST_WAIT = 0.13   # 抢锁宽限（其它实例陆续启动）
SECOND_WAIT = 0.07  # 抢到锁后再等一小会儿，收齐尾巴
QUIET_WAIT = 0.40   # 静默判定：连续这么久没有新文件入队，才认为这批收齐了
MAX_COLLECT = 15.0  # 兜底上限，防止极端情况下一直等
LOCK_STALE = 8.0
STICKY_SEC = 25.0   # 上一批写完多久内算同一批（晚到的实例走追加而不是覆盖）
STATE_PATH = os.path.join(APP_DIR, "clipstate.json")

NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# ---------------------------------------------------------------- svn
def find_svn() -> str:
    """按优先级找 svn.exe：PATH → TortoiseSVN 注册表/默认路径 → 常见便携目录。"""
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


def url_of(path: str, svn: str) -> str | None:
    """取单个路径的 SVN URL；不在版本库返回 None。"""
    try:
        p = subprocess.run([svn, "info", "--show-item", "url", path],
                           capture_output=True, timeout=8,
                           creationflags=NO_WINDOW)
    except Exception:
        return None
    if p.returncode != 0:
        return None
    raw = p.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return None
    # svn 输出的是百分号编码，转回可读的中文
    return urllib.parse.unquote(raw, encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- clipboard
def set_clipboard(text: str) -> bool:
    """不依赖 Qt/win32com，直接走 Win32 剪贴板。"""
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
    # 64 位下句柄必须显式声明，否则会被截成 int32 导致 GlobalLock 失败
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    for _ in range(20):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return False
    try:
        u32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        ptr = k32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        k32.GlobalUnlock(h)
        if not u32.SetClipboardData(CF_UNICODETEXT, h):
            return False
    finally:
        u32.CloseClipboard()
    return True


def get_clipboard() -> str | None:
    """读当前剪贴板文本，用于判断能不能把新一批追加到上一批后面。"""
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.GetClipboardData.restype = ctypes.c_void_p
    u32.GetClipboardData.argtypes = [ctypes.c_uint]
    for _ in range(20):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return None
    try:
        h = u32.GetClipboardData(13)
        if not h:
            return None
        p = k32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


# ---------------------------------------------------------------- 通知条（有 HUD 就让它冒泡，没有就弹框）
def notify(text: str, color: str = "#F87171", ms: int = 5000, modal: bool = True):
    os.makedirs(APP_DIR, exist_ok=True)
    try:
        with open(NOTIFY_PATH, "w", encoding="utf-8") as f:
            json.dump({"text": text, "color": color, "ms": ms, "ts": time.time()}, f)
    except OSError:
        pass
    if not modal:
        return
    if os.environ.get("SVNCLIP_NO_MODAL"):
        try:
            os.remove(NOTIFY_PATH)
        except OSError:
            pass
        return
    time.sleep(0.25)
    if os.path.exists(NOTIFY_PATH):   # 没人取走 → HUD 没在跑
        try:
            os.remove(NOTIFY_PATH)
        except OSError:
            pass
        try:
            ctypes.windll.user32.MessageBoxW(None, text, "SVN 工具", 0x40)
        except Exception:
            pass


# ---------------------------------------------------------------- 多选聚合
def _enqueue(mode: str, path: str) -> str:
    qd = os.path.join(QUEUE_DIR, mode)
    os.makedirs(qd, exist_ok=True)
    fn = os.path.join(qd, f"{time.time_ns():020d}_{os.getpid()}_{random.randrange(9999):04d}.p")
    with open(fn, "w", encoding="utf-8") as f:
        f.write(path)
    return qd


def _drain(qd: str, lock: str) -> list[str]:
    paths: list[str] = []
    try:
        names = [n for n in os.listdir(qd) if n.endswith(".p")]
    except OSError:
        names = []
    names.sort()
    for n in names:
        fp = os.path.join(qd, n)
        try:
            with open(fp, encoding="utf-8") as f:
                v = f.read().strip()
            if v:
                paths.append(v)
        except OSError:
            pass
        try:
            os.remove(fp)
        except OSError:
            pass
    try:
        os.remove(lock)
    except OSError:
        pass
    # 去重但保留顺序
    seen, out = set(), []
    for p in paths:
        k = p.lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _count_p(qd: str) -> int:
    try:
        return sum(1 for n in os.listdir(qd) if n.endswith(".p"))
    except OSError:
        return 0


def collect(mode: str, first_path: str) -> list[str] | None:
    """返回整批路径（只有抢到锁的实例返回，其它返回 None 直接退出）。"""
    qd = _enqueue(mode, first_path)
    lock = os.path.join(QUEUE_DIR, mode + ".lock")

    # 1) 抢锁：先等 FIRST_WAIT 让同批实例都有机会入队，再抢
    time.sleep(FIRST_WAIT)
    got = False
    for _ in range(25):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            got = True
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > LOCK_STALE:   # 上次崩了留下的死锁
                    os.remove(lock)
                    continue
            except OSError:
                pass
            return None
        except OSError:
            return None
    if not got:
        return None

    # 2) 静默检测：shell 是逐个文件起进程的，26 个可能要好几秒才起完，
    #    所以不能靠固定延时，要一直等到「连续 QUIET_WAIT 没有新文件进来」。
    last_n, last_change = -1, time.time()
    hard = time.time() + MAX_COLLECT
    while time.time() < hard:
        try:
            os.utime(lock, None)   # 心跳：告诉后来者锁还活着，别当死锁抢走
        except OSError:
            pass
        n = _count_p(qd)
        if n != last_n:
            last_n, last_change = n, time.time()
        elif time.time() - last_change >= QUIET_WAIT:
            break
        time.sleep(0.05)

    time.sleep(SECOND_WAIT)
    return _drain(qd, lock)


# ---------------------------------------------------------------- 右键菜单
# 收成一个级联子菜单：黄框里只占一行，点开是三条
VERB_PARENT = "SvnHudCopy"
VERB_TITLE = "复制（SVN）"
CHILDREN = [
    ("01CopyName", "复制文件名（含后缀）", "--copy-name"),
    ("02CopyStem", "复制文件名（不含后缀）", "--copy-stem"),
    ("03CopyUrl", "复制 SVN 链接", "--copy-url"),
]
# 旧版平铺的三条，安装时顺手清掉
LEGACY = ("SvnHud.CopyName", "SvnHud.CopyStem", "SvnHud.CopySvnUrl")
SHELL_BASE = r"Software\Classes\AllFilesystemObjects\shell"
ICON_FILES = {
    VERB_PARENT: "copy.ico",
    "01CopyName": "copy.ico",
    "02CopyStem": "copy-stem.ico",
    "03CopyUrl": "link.ico",
}


def _base_dir() -> str:
    return (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.abspath(__file__)))


def _icon(name: str) -> str | None:
    """图标放在程序同级的 icons\\ 下（由 make_icons.py 生成）。"""
    p = os.path.join(_base_dir(), "icons", name)
    return p if os.path.isfile(p) else None


def self_cmd() -> str:
    """当前程序的可执行命令行（打包后是 exe，开发时是 python + 脚本）。"""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{sys.executable}" "{os.path.abspath(__file__)}"'


def _del_tree(rel: str):
    """递归删注册表键（winreg 只能删空键）。"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rel, 0, winreg.KEY_ALL_ACCESS) as k:
            subs, i = [], 0
            while True:
                try:
                    subs.append(winreg.EnumKey(k, i))
                    i += 1
                except OSError:
                    break
    except OSError:
        return
    for s in subs:
        _del_tree(rel + "\\" + s)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rel)
    except OSError:
        pass


def install_verbs() -> bool:
    import winreg
    cmd = self_cmd()
    for name in LEGACY:
        _del_tree(f"{SHELL_BASE}\\{name}")
    ok = True
    try:
        parent = f"{SHELL_BASE}\\{VERB_PARENT}"
        _del_tree(parent + "\\command")     # 父项一旦有 command 就变成可点击项，不能留
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, parent) as k:
            winreg.SetValueEx(k, "MUIVerb", 0, winreg.REG_SZ, VERB_TITLE)
            winreg.SetValueEx(k, "SubCommands", 0, winreg.REG_SZ, "")   # 空串 = 用下级 shell 建子菜单
            # 父项也要 Player：默认的 Document 模式在选中超过 15 个文件时会被 shell 隐藏
            winreg.SetValueEx(k, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
            ic = _icon(ICON_FILES[VERB_PARENT])
            if ic:
                winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, f'"{ic}"')
        for key, label, flag in CHILDREN:
            base = f"{parent}\\shell\\{key}"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as k:
                winreg.SetValueEx(k, "MUIVerb", 0, winreg.REG_SZ, label)
                winreg.SetValueEx(k, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
                ic = _icon(ICON_FILES.get(key, ""))
                if ic:
                    winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, f'"{ic}"')
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + "\\command") as k:
                winreg.SetValueEx(k, None, 0, winreg.REG_SZ, f'{cmd} {flag} "%1"')
    except OSError:
        ok = False
    return ok


def remove_verbs() -> bool:
    for name in LEGACY:
        _del_tree(f"{SHELL_BASE}\\{name}")
    _del_tree(f"{SHELL_BASE}\\{VERB_PARENT}")
    return not verbs_installed()


def verbs_installed() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{SHELL_BASE}\\{VERB_PARENT}"):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- 动作
def do_copy_name(paths: list[str]):
    names = [os.path.basename(p.rstrip("\\/")) or p for p in paths]
    _finish(names, "个文件名")


def do_copy_stem(paths: list[str]):
    """去掉扩展名；目录保持原名（目录名里的点不算后缀）。"""
    out = []
    for p in paths:
        name = os.path.basename(p.rstrip("\\/")) or p
        if os.path.isdir(p):
            out.append(name)
        else:
            out.append(os.path.splitext(name)[0] or name)
    _finish(out, "个文件名（不含后缀）")


def _write_batch(items: list[str], what: str):
    """写剪贴板。若上一批刚写过且剪贴板没被动过，就把本批追加到后面而不是覆盖，
    这样即便 shell 把多选拆成了好几批，最终也能凑齐。"""
    if not items:
        return
    text = "\r\n".join(items)
    merged = items
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    prev_text = st.get("text") or ""
    prev_t = float(st.get("t") or 0)
    if prev_text and (time.time() - prev_t) < STICKY_SEC and get_clipboard() == prev_text:
        prev = [x for x in prev_text.split("\r\n") if x]
        seen = {x.lower() for x in prev}
        merged = prev + [x for x in items if x.lower() not in seen]
        text = "\r\n".join(merged)
    if not set_clipboard(text):
        notify("写入剪贴板失败（可能被其它程序占用）")
        return
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"t": time.time(), "text": text}, f)
    except OSError:
        pass
    if len(merged) > 1:
        notify(f"已复制 {len(merged)} {what}", "#4ADE80", 2000, modal=False)


def _finish(items: list[str], what: str):
    if not items:
        return
    _write_batch(items, what)


def do_copy_url(paths: list[str]):
    svn = find_svn()
    if len(paths) > 1:
        # 逐个查但并发，避免 26 个文件串行调 svn 卡十几秒；
        # 每个路径独立进程，不会出现「链接错配到别的文件」。
        with ThreadPoolExecutor(max_workers=min(8, len(paths))) as ex:
            res = list(ex.map(lambda p: url_of(p, svn), paths))
    else:
        res = [url_of(p, svn) for p in paths]
    urls = [u for u in res if u]
    if not urls:
        notify("该文件未纳入 SVN 版本库，没有可复制的链接")
        return
    _write_batch(urls, "个 SVN 链接")


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return 0

    if "--install" in args:
        return 0 if install_verbs() else 1
    if "--remove" in args:
        return 0 if remove_verbs() else 1

    mode = None
    flag = None
    for f, m in (("--copy-name", "name"), ("--copy-stem", "stem"), ("--copy-url", "url")):
        if f in args:
            flag, mode = f, m
            break
    if not mode:
        return 0

    i = args.index(flag)
    paths = [a for a in args[i + 1:] if a.strip()]
    if not paths:
        return 0
    # 同一个进程可能一次拿到多个路径（比如我们自己测试时）
    first = paths[0]
    for extra in paths[1:]:
        _enqueue(mode, extra)

    batch = collect(mode, first)
    if not batch:
        return 0
    if mode == "name":
        do_copy_name(batch)
    elif mode == "stem":
        do_copy_stem(batch)
    else:
        do_copy_url(batch)
    return 0


if __name__ == "__main__":
    sys.exit(main())
