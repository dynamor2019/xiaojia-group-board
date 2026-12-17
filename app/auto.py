# -*- coding: utf-8 -*-
"""一键流水线：抓近 N 天 @所有人 → 生成待办清单和看板。

吸取的教训（2026-10-29 事故）：
  NapCat 会拦住 QQ 不让它退出。一旦 QQ 窗口被关掉（点 X），主窗口销毁、进程却被留住，
  就变成「有进程 / 无窗口 / 无托盘」的死局 —— 再点 QQ 图标只会提示「已登录」然后退出。
  所以：默认「跑完就让 QQ 干净退出」，绝不留僵尸。

行为矩阵：
  NapCat 在线              → 直接抓，不碰 QQ
  QQ 版本 NapCat 不认识     → 先自动找新版 NapCat（认才换）；还认不了就停下，不动你的 QQ
                             （qq.ignore_compat 可强试，qq.auto_update_napcat 可关掉自动升级）
  QQ 在跑但 NapCat 不在线  → 默认先关掉它，再按"没在跑"处理；抓完把你自己的 QQ 开回来
                             （qq.auto_close = false 时退回老行为：跳过、不碰）
  QQ 没在跑 + --start      → 用 -q 快速登录拉起 → 抓 → 退出
  QQ 没在跑 + 无 --start   → 跳过

为什么要"先关掉"：NapCat 是在 QQ 启动时注入插件的，QQ 一旦以普通模式跑起来，
插件就没有加载的时机。只要你还开着 QQ，QQ 这一路就永远抓不到新消息 ——
而看板上不会报错，只是数据停在旧日期，用户根本看不出原因（2026-11-01 的反馈）。

为什么还要看版本：NapCat 是往 QQ 进程里按**精确 build 号的偏移**打补丁的。
QQ 热更新换了个 build，偏移全错，注入就静默失败 —— QQ 正常起来（普通模式），
但 ws 一直没人连。脚本只能干等 120 秒，报一句「NapCat 仍未连接」，
用户看了只会以为"要重装 QQ"（2026-11-11）。所以抓之前先比对，
不匹配就两秒内说清楚，并且不去动你正在用的 QQ。

为什么还要自己找新版 NapCat：偏移表只有上游能补，用户唯一的出路是
「自己去 GitHub 下 zip 解压覆盖」—— 这条路基本没人走通。所以这里替他去问一句、
**先验表再换**：认这个 build 才覆盖，不认就一个字节都不动。见 napcat_update.py。

用法：
    python auto.py --start          # 拉起 QQ 抓一次，抓完退出（自动化默认）
    python auto.py                  # 只在 NapCat 已在线时抓
    python auto.py --start --keep   # 抓完不退出（想常驻时用）
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path

import settings
import qq_compat
import napcat_update

BASE = Path(__file__).resolve().parent
NAPCAT = settings.napcat_dir()
# SnowCat 便携目录（可选）。配了就走它：挂 V8 编译器通道，不看 QQ 的二进制偏移，
# 所以 QQ 升级之后不用等上游 —— 而 NapCat 已经在 2026-11-12 终止了。
SNOWCAT = settings.snowcat_dir()
# 日志里指代"当前这条注入通道"的名字。probe 的是同一个 ws 端口、同一套流程，
# 换的只是注入方式；写死 NapCat 会让人对着 SnowCat 的日志找 NapCat 的问题。
CHAN = "SnowCat" if SNOWCAT else "NapCat"
LOGDIR = settings.data_dir() / "logs"
PY = sys.executable
QQ_EXE = settings.qq_exe()

UIN = str(settings.get("qq", "uin") or "").strip()
WS_HOST, WS_PORT = "127.0.0.1", int(settings.get("qq", "ws_port", 8765))
# 抓取时如果发现你开着 QQ（不是 NapCat 模式），要不要先关掉它。默认 true：
# 关掉 → 用 NapCat 模式拉起 → 抓 → 退出 → 再把你的 QQ 开回来。
AUTO_CLOSE = bool(settings.get("qq", "auto_close", True))
# 预检不通过时还要不要硬试。默认 false：QQ 的 build 号差一个，NapCat 的偏移就全错，
# 硬拉起来只会白等 120 秒再报一个看不出原因的失败。真遇到"表里没有但其实能跑"的
# 情况，把它改成 true 手动试。
IGNORE_COMPAT = bool(settings.get("qq", "ignore_compat", False))
# 版本对不上时，要不要去 GitHub 看一眼 NapCat 有没有出新版、并且先验证它认不认这个 QQ，
# 认才换。默认 true：不这么做的话，用户唯一的出路是「自己去 GitHub 下 zip 解压覆盖」，
# 而绝大多数人走不通那条路 —— 他们只会三周后说「这破看板又不动了」。
AUTO_UPDATE_NAPCAT = bool(settings.get("qq", "auto_update_napcat", True))

_logf = None

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# -E 会屏蔽 PYTHONIOENCODING，所以子进程要靠命令行 -X utf8 强制 UTF-8
CHILD_ENV = os.environ.copy()
CHILD_ENV["PYTHONUTF8"] = "1"
CHILD_ENV["PYTHONIOENCODING"] = "utf-8"


def log(msg: str) -> None:
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    if _logf:
        _logf.write(line + "\n")
        _logf.flush()


def open_log() -> Path:
    LOGDIR.mkdir(exist_ok=True)
    p = LOGDIR / f"run_{dt.datetime.now():%Y-%m-%d_%H%M}.log"
    global _logf
    _logf = open(p, "w", encoding="utf-8")
    return p


def _dec(b: bytes | None) -> str:
    b = b or b""
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


# ------------------------------------------------------------------ QQ 状态
def qq_pids() -> list[int]:
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq QQ.exe", "/NH", "/FO", "CSV"],
                           capture_output=True, timeout=20)
        out = _dec(r.stdout)
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        cells = [c.strip('"') for c in line.split('","')]
        if len(cells) > 1 and cells[0].lower() == "qq.exe":
            try:
                pids.append(int(cells[1]))
            except ValueError:
                pass
    return pids


def qq_has_window() -> bool:
    """有没有「可见」的主窗口。进程在但没窗口 = 僵尸态。"""
    pids = set(qq_pids())
    if not pids:
        return False
    try:
        u = ctypes.windll.user32
    except Exception:
        return True  # 判断不了就当正常，避免误判
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and u.IsWindowVisible(hwnd):
            if u.GetWindowTextLengthW(hwnd) > 0:
                found.append(hwnd)
        return True

    u.EnumWindows(cb, 0)
    return bool(found)


# ------------------------------------------------------------------ NapCat
def napcat_alive(timeout: float = 8.0) -> bool:
    """起个临时 WS 服务，看 NapCat 会不会连上来。"""
    try:
        from websockets.asyncio.server import serve
    except ImportError:
        from websockets.server import serve

    state = {"ok": False}

    async def handler(ws):
        state["ok"] = True
        try:
            await ws.wait_closed()
        except Exception:
            pass

    async def probe():
        try:
            server = await serve(handler, WS_HOST, WS_PORT, max_size=None, ping_interval=20)
        except OSError:
            return False  # 端口被占：另一个抓取进程在跑
        try:
            deadline = time.time() + timeout
            while time.time() < deadline and not state["ok"]:
                await asyncio.sleep(0.25)
            return state["ok"]
        finally:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass

    try:
        return asyncio.run(probe())
    except Exception:
        return False


def start_qq(uin: str = UIN):
    """拉起 QQ，返回启动器 PID（退出时按这棵树收，不会误伤别的 QQ）。"""
    # SnowCat 模式：QQ.exe 就在便携目录里，winmm 代理侧加载自己完成注入，
    # 不需要另起启动器。多一个进程反而会让"整棵树收"多收一层。
    if SNOWCAT:
        exe = SNOWCAT / "QQ.exe"
        if not exe.exists():
            log(f"  ! SnowCat 目录里没有 QQ.exe：{exe}")
            return None
        cmd = [str(exe), "--enable-logging"]
        if uin:
            cmd += ["-q", uin]
        try:
            proc = subprocess.Popen(cmd, cwd=str(SNOWCAT),
                                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        except Exception as e:
            log(f"  ! 启动失败: {e}")
            return None
        log(f"  已拉起 QQ（SnowCat 通道，快速登录 {uin or '无'}），PID={proc.pid}")
        return proc.pid

    launcher = NAPCAT / "NapCatWinBootMain.exe"
    inject = NAPCAT / "NapCatWinBootHook.dll"
    if not launcher.exists() or not inject.exists() or not Path(QQ_EXE).exists():
        log(f"  ! 启动所需文件缺失：{launcher} / {inject} / {QQ_EXE}")
        return None

    env = os.environ.copy()
    env.update({
        "NAPCAT_PATCH_PACKAGE": str(NAPCAT / "qqnt.json"),
        "NAPCAT_LOAD_PATH": str(NAPCAT / "loadNapCat.js"),
        "NAPCAT_INJECT_PATH": str(inject),
        "NAPCAT_LAUNCHER_PATH": str(launcher),
        "NAPCAT_MAIN_PATH": str(NAPCAT / "napcat.mjs"),
    })
    cmd = [str(launcher), QQ_EXE, str(inject)]
    if uin:
        cmd += ["-q", uin]
    try:
        proc = subprocess.Popen(cmd, cwd=str(NAPCAT), env=env,
                                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    except Exception as e:
        log(f"  ! 启动失败: {e}")
        return None
    log(f"  已拉起 QQ（快速登录 {uin or '无'}），启动器 PID={proc.pid}")
    return proc.pid


def exit_qq(launcher_pid: int | None) -> bool:
    """关掉自己拉起来的 QQ。

    NapCat 的 bot_exit 只会重启插件、不会退 QQ；QQ 又是 -q 无声登录（没窗口），
    所以没有可发 WM_CLOSE 的目标。只能按启动器这一棵树强制收，且只收这一棵。
    """
    if not launcher_pid:
        return True
    log(f"  结束本次拉起的 QQ（启动器 PID={launcher_pid} 整棵树）...")
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(launcher_pid)],
                       capture_output=True, timeout=30)
    except Exception as e:
        log(f"  ! taskkill 失败: {e}")
    for _ in range(15):
        time.sleep(1)
        if not qq_pids():
            log("  QQ 已退出，没留僵尸")
            return True
    # 启动器没了但 QQ 子进程还在：兜底按镜像名收（此时机器上只可能有我们拉起的这份）
    if not launcher_alive(launcher_pid):
        try:
            subprocess.run(["taskkill", "/F", "/T", "/IM", "QQ.exe"],
                           capture_output=True, timeout=30)
        except Exception:
            pass
        time.sleep(2)
        if not qq_pids():
            log("  QQ 已退出（兜底清理）")
            return True
    log("  ! QQ 仍未退出，请手动关掉")
    return False


def launcher_alive(pid: int) -> bool:
    try:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, timeout=15)
        return "NapCatWinBootMain" in _dec(r.stdout) or str(pid) in _dec(r.stdout)
    except Exception:
        return False


def close_user_qq() -> bool:
    """把用户自己开着的 QQ 关掉（`qq.auto_close` 打开时才会走到这里）。

    先礼后兵：`taskkill` 不带 /F 只是发 WM_CLOSE，QQ 会正常走退出流程、把登录态写回去；
    12 秒还没退干净，再 /F 整棵树收掉。为什么不能上来就强杀 —— 强杀容易留下
    「有进程 / 无窗口」的僵尸，下一次 NapCat 注入就要跟它抢登录，抓出来是空数据。
    """
    pids = qq_pids()
    if not pids:
        return True
    log(f"  先关掉你开着的 QQ（{len(pids)} 个进程）…")
    try:
        subprocess.run(["taskkill", "/IM", "QQ.exe"], capture_output=True, timeout=20)
    except Exception as e:                              # noqa: BLE001
        log(f"  ! 发送关闭请求失败: {e}")
    for _ in range(12):
        time.sleep(1)
        if not qq_pids():
            log("  QQ 已正常退出")
            return True
    log("  QQ 没理会关闭请求，强制结束…")
    try:
        subprocess.run(["taskkill", "/F", "/T", "/IM", "QQ.exe"], capture_output=True, timeout=30)
    except Exception as e:                              # noqa: BLE001
        log(f"  ! 强制结束失败: {e}")
    for _ in range(8):
        time.sleep(1)
        if not qq_pids():
            log("  QQ 已强制退出")
            return True
    log("  ! QQ 关不掉（可能弹了确认框），本次跳过")
    return False


def reopen_user_qq() -> None:
    """抓完把用户自己的 QQ 放回去 —— 是我们关的，就得我们开。

    注意不能用 NapCat 那套环境变量：那是给抓取用的临时实例，
    用户回来看到的是一个带插件的 QQ，登录态也乱了。
    """
    if not Path(QQ_EXE).exists():
        log(f"  ! 找不到 QQ 路径，请手动打开：{QQ_EXE}")
        return
    try:
        subprocess.Popen([str(QQ_EXE)], cwd=str(Path(QQ_EXE).parent))
        log("  已把你的 QQ 重新打开（普通模式）")
    except Exception as e:                              # noqa: BLE001
        log(f"  ! 重新打开 QQ 失败: {e}")


# ------------------------------------------------------------------ 子任务
def other_side_fresh(minutes: int = 30) -> bool:
    """另一侧（微信）刚刚是不是抓到了新数据？

    刷新是分两段跑的：微信 → QQ。QQ 这路失败时，微信那边可能已经抓到
    今天的新消息了。一刀切「不重新生成看板」等于把它扔掉 —— 2026-11-11
    就白了一次：微信明明抓到了 11-10 19:45 的新消息（9 个群 36 条），
    因为 QQ 这路挂了，页面还停在 11-03。

    判断依据是文件修改时间，不猜内容：刚写过的就是刚抓的。
    """
    try:
        d = settings.data_dir()
    except Exception:
        return False
    now = time.time()
    for p in d.glob("微信群公告_*.json"):
        try:
            if now - p.stat().st_mtime < minutes * 60:
                return True
        except OSError:
            continue
    return False


def rebuild_board() -> None:
    """只重新生成，不再抓。用于「这一路失败、但另一路刚抓到新鲜数据」的情况。"""
    run([PY, "-E", "-X", "utf8", "digest.py"], timeout=120, title="生成待办提醒")
    run([PY, "-E", "-X", "utf8", "report.py"], timeout=120, title="生成看板")


def run(cmd: list[str], timeout: int, title: str) -> bool:
    log(f"$ {title}")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(BASE), capture_output=True, timeout=timeout, env=CHILD_ENV)
    except subprocess.TimeoutExpired:
        log(f"  ! 超时（>{timeout}s）")
        return False
    out, err = _dec(p.stdout), _dec(p.stderr).strip()
    lines = [x for x in out.strip().splitlines() if x.strip()]
    for ln in lines[:-14]:
        if ln.startswith("!"):
            log("  " + ln)
    for ln in lines[-14:]:
        log("  " + ln)
    if err:
        for ln in err.splitlines()[-8:]:
            log("  ! " + ln)
    ok = p.returncode == 0
    log(f"  {'完成' if ok else '失败'} rc={p.returncode} 用时 {time.time() - t0:.0f}s")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--pages", type=int, default=15)
    ap.add_argument("--start", action="store_true", help="QQ 没在跑时主动拉起")
    ap.add_argument("--keep", action="store_true", help="抓完不退出 QQ（默认跑完即退）")
    ap.add_argument("--open", action="store_true", help="跑完打开看板")
    ap.add_argument("--delay", type=int, default=0)
    a = ap.parse_args()

    lp = open_log()
    log("===== 群公告自动流水线开始 =====")
    log(f"日志：{lp}")
    if a.delay > 0:
        log(f"等待 {a.delay}s ...")
        time.sleep(a.delay)

    pids = qq_pids()
    has_win = qq_has_window()
    alive = napcat_alive(6 if pids else 2)
    log(f"QQ 进程 {len(pids)} 个 ｜ 主窗口 {'有' if has_win else '无'} ｜ {CHAN} {'在线' if alive else '离线'}")

    launched = False
    launcher_pid = None
    closed_user = False          # 是不是我们关掉了用户自己的 QQ（抓完要还回去）
    if alive:
        log(f"[1/4] {CHAN} 在线，直接抓（不动你的 QQ）")
    else:
        # ── 预检：QQ 的 build 号必须在 NapCat 的偏移表里，否则注定白等 ──
        # 2026-11-11 的事故：QQ 早上自动热更到 9.9.37-54395，NapCat 的表只到
        # 9.9.36-53644。注入静默失败（QQ 起来了但不是 NapCat 模式），脚本只能
        # 干等 120 秒然后报「NapCat 仍未连接」—— 用户看到这句话只会以为要重装 QQ。
        # 预检放在「关掉用户 QQ」之前：注定抓不到就别去动人家正在用的东西。
        #
        # 2026-11-16：走 SnowCat 时这条预检没有意义 —— 它挂的是 v8::ScriptCompiler，
        # 不查 QQ 的偏移表，QQ 升级也不会失效（这也正是它比 NapCat 强的地方）。
        if SNOWCAT:
            log("      走 SnowCat 通道（V8 注入），不需要比对偏移表")
            cp = {"ok": True, "qq": "", "newest": "", "known_n": 0, "reason": "snowcat"}
        else:
            cp = qq_compat.check(NAPCAT)
        if cp["ok"] is False and not IGNORE_COMPAT:
            log(f"[1/4] QQ {cp['qq']} 和 NapCat 的偏移表对不上")
            log(f"      {cp['reason']}")
            # 对不上不等于没救：NapCat 平均比 QQ 晚几天跟上。与其让用户自己去
            # GitHub 下 zip 解压覆盖，不如这边问一句、验证一句、真能解决才换。
            if AUTO_UPDATE_NAPCAT:
                log("      看一眼 NapCat 有没有出新版本 —— 只在它真认这个 QQ 时才换")
                h = napcat_update.heal(cp["qq"], NAPCAT, say=log)
                log(f"      {h['msg']}")
                if h["ok"]:
                    cp = qq_compat.check(NAPCAT)     # 换完了重新读表，别信"我以为"
                    log(f"  QQ {cp['qq']} 现在对得上了，继续抓")
        if cp["ok"] is False and not IGNORE_COMPAT:
            log("      硬拉起来只会白等两分钟，然后留下一个假失败。所以先停在这里。")
            log("      注意：NapCat 已于 2026-11-12 宣告终止（仓库只剩一行 README：Ending），")
            log("            所以「等它出新版」这条路已经没有了，再等也不会自动好。")
            log("      现在能做的：① 把 QQ 退回它认识的版本（9.9.37-54276 或更早）")
            log("                  ② 或换一个还在维护的客户端（社区接力的是 SnowCatQQ）")
            log("                  ③ 微信那一路不受影响，点刷新照样抓微信")
            log("      非要试一次：config.json 里 qq.ignore_compat 改成 true。")
            # 微信那一路是另跑的一段，可能刚抓到新东西。别因为 QQ 挂了就把它扔掉。
            if other_side_fresh():
                log("      不过微信那一路刚抓到新数据 —— 先按微信出一次页面，")
                log("      顶部会挂一条提示，写明 QQ 的数据停在几天前")
                rebuild_board()
            return 7
        if cp["ok"] is None:
            log(f"  ! 没法判断 NapCat 支不支持这个 QQ（{cp['reason']}），照常试一次")
        elif cp["ok"] and not SNOWCAT:
            # SnowCat 分支用的是"跳过预检"的哨兵（ok=True, known_n=0），
            # 它不是真的比对过偏移表，别打那句"在支持列表里（共 0 个 build）"。
            log(f"      QQ {cp['qq']} 在 NapCat 的支持列表里（共 {cp['known_n']} 个 build）")
        if pids:
            if not has_win:
                log("[1/4] QQ 在跑但没有任何可见窗口 = 失控状态（僵尸）")
            else:
                log(f"[1/4] 检测到你开着 QQ（不是 {CHAN} 模式）")
            if AUTO_CLOSE:
                log(f"      按设置先关掉它，再用 {CHAN} 通道抓 —— 抓完会把你自己的 QQ 重新打开")
                if not close_user_qq():
                    return 4
                closed_user = True
                pids = []
            else:
                log("      跳过 QQ 这一路（qq.auto_close = false，不想动你正在用的 QQ）")
                log("      想让它自己处理：把 config.json 里的 qq.auto_close 改成 true。")
                return 0        # 主动跳过不算失败
        if not pids:
            if not a.start:
                log("[1/4] QQ 没在跑，且未指定 --start，跳过")
                if closed_user:
                    reopen_user_qq()
                return 0        # 没让启动就是跳过，同样不算失败
            if not UIN:
                log("[1/4] 还没配置 QQ 号，无法快速登录。")
                log("      请在 config.json 里填写  qq.uin = \"你的QQ号\"  后重试。")
                if closed_user:
                    reopen_user_qq()
                return 6
            log(f"[1/4] 用 {CHAN} 通道拉起 QQ")
            launcher_pid = start_qq()
            if not launcher_pid:
                if closed_user:
                    reopen_user_qq()
                return 2
            launched = True
            time.sleep(8)

    ok = run([PY, "-E", "-X", "utf8", "crawl_ws.py",
              "--days", str(a.days), "--pages", str(a.pages)],
             timeout=900, title=f"抓取近 {a.days} 天 @所有人")
    if not ok:
        # 原来这里一律"不重新生成"，理由是"别让旧数据冒充新数据"。原则没错，
        # 但太粗暴：微信那一路要是刚抓到新东西，也会被一起扔掉。所以分两种：
        # 另一侧有新鲜的 → 照样出页面，顶部提示条会写明哪一路停在几天前；
        # 另一侧也没动 → 维持原样，不动看板。
        if other_side_fresh():
            log("QQ 这路没抓到，但微信刚抓到新数据 —— 照样生成看板，")
            log("页面上会挂一条提示，写明哪一路的数据停在几天前")
            rebuild_board()
        else:
            log("抓取失败 —— 不重新生成看板，避免旧数据冒充新数据")
        if launched and not a.keep:
            exit_qq(launcher_pid)
        if closed_user:
            reopen_user_qq()
        return 3

    run([PY, "-E", "-X", "utf8", "digest.py"], timeout=120, title="生成待办提醒")
    run([PY, "-E", "-X", "utf8", "report.py"], timeout=120, title="生成看板")

    board = settings.board_file()

    if board.exists():
        log(f"看板：{board}")
        if a.open:
            try:
                os.startfile(str(board))
            except Exception as e:
                log(f"  ! 打开失败: {e}")

    if launched and not a.keep:
        exit_qq(launcher_pid)
        if closed_user:
            reopen_user_qq()
    elif launched:
        log(f"QQ 保持运行（--keep）：{CHAN} 实例还在占着，先不把普通 QQ 开回来")
    else:
        log("QQ 是你自己的实例，保持不动")

    log("===== 全部完成 =====")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        log(f"!! 未捕获异常: {type(e).__name__}: {e}")
        rc = 1
    if _logf:
        _logf.close()
    sys.exit(rc)
