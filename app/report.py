# -*- coding: utf-8 -*-
"""把群 @所有人 数据渲染成一个自包含的 HTML 看板。

布局：**左右两列** —— 左 QQ、右微信，各列独立，绝不混排。
功能：搜索 / 按群筛 / 只看带截止时间 / 标记已完成 / 隐藏已完成。

「已完成」状态的持久化
----------------------
服务在跑时以 data/board_state.json 为唯一真相；直接双击打开 HTML（没有服务）时
退回 localStorage + cookie（cookie 用 path=/，跨端口有效），因为预览面板每次的
127.0.0.1:<随机端口> 会换源，单靠 localStorage 会丢。

标记过「完成」的，重出看板时直接不写进 HTML —— 见 collect() 里的 done 过滤。

模板用 %%占位符%% 替换，避免 f-string 与 CSS、JS 大括号互相打架。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

import ctx
import settings
from version import __version__ as VERSION

BASE = Path(__file__).resolve().parent
DATA = settings.data_dir()
SRC = DATA / "群公告_最新.json"      # 兜底名，正常会由 pick_src() 找到最新那份
OUT = settings.board_file()


ASSETS = settings.assets_dir()
BRAND = "小贾AI群看板"
TAGLINE = "QQ · 微信 双通道 @所有人 汇总"

_uri_cache: dict[str, str] = {}


def asset_uri(name: str) -> str:
    """把 assets 里的图转成 data: URI —— 看板始终是单文件，发给别人也能带图。"""
    if name in _uri_cache:
        return _uri_cache[name]
    p = ASSETS / name
    if not p.exists():
        _uri_cache[name] = ""
        return ""
    mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    uri = f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode()
    _uri_cache[name] = uri
    return uri

from digest import extract_deadlines, pick_src, topic_of  # noqa: E402

SRC_CLS = {"QQ": "bqq", "微信": "bwx"}


# --------------------------------------------------------- 七段数码管（更新时间）
# 把 "2026-10-30 19:41" 画成电子表那种横竖杠。纯静态 SVG：
# 不引网络字体、不靠 JS，单文件发给别人也一样能看。
def _hseg(x0: float, x1: float, y: float, t: float = 3.6) -> str:
    """横杠：两端削尖的六边形，像真数码管的笔画（直角会显得很呆）。"""
    d = t / 2
    return (f"{x0:.2f},{y:.2f} {x0 + t:.2f},{y - d:.2f} {x1 - t:.2f},{y - d:.2f} "
            f"{x1:.2f},{y:.2f} {x1 - t:.2f},{y + d:.2f} {x0 + t:.2f},{y + d:.2f}")


def _vseg(x: float, y0: float, y1: float, t: float = 3.6) -> str:
    """竖杠：同理，上下削尖。"""
    d = t / 2
    return (f"{x:.2f},{y0:.2f} {x + d:.2f},{y0 + t:.2f} {x + d:.2f},{y1 - t:.2f} "
            f"{x:.2f},{y1:.2f} {x - d:.2f},{y1 - t:.2f} {x - d:.2f},{y0 + t:.2f}")


# 单个数字占 22 宽、38 高；a 顶 / b 右上 / c 右下 / d 底 / e 左下 / f 左上 / g 中
_SEG_PTS = {
    "a": _hseg(2.8, 19.2, 3.4),
    "b": _vseg(20.2, 4.6, 17.2),
    "c": _vseg(20.2, 20.8, 33.4),
    "d": _hseg(2.8, 19.2, 34.6),
    "e": _vseg(1.8, 20.8, 33.4),
    "f": _vseg(1.8, 4.6, 17.2),
    "g": _hseg(2.8, 19.2, 19.0),
}
_SEG_ORDER = "abcdefg"
_SEG_ON = {
    "0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg",
    "5": "acdfg", "6": "acdefg", "7": "abc", "8": "abcdefg", "9": "abcdfg",
}


def sev_seg(text: str) -> str:
    """时间戳 → 一段七段数码管 SVG。没亮的笔画也画出来（压暗），才有电子表的味道。"""
    if not text:
        return ""
    groups: list[str] = []
    x = 0.0
    # 画笔的右边界要单独记：不同字符的落墨宽度不一样（数字到 22、冒号到 13），
    # 按"字宽减一点"算总宽会把最后一个字切掉 —— 之前就是这么缺了一角的。
    xr = 10.0
    for ch in str(text):
        if ch in _SEG_ON:
            on = _SEG_ON[ch]
            polys = "".join(
                f'<polygon class="{"on" if s in on else "off"}" points="{_SEG_PTS[s]}"/>'
                for s in _SEG_ORDER)
            groups.append(f'<g transform="translate({x:.1f} 0)">{polys}</g>')
            xr = x + 22
            x += 25
        elif ch == ":":
            groups.append(f'<g transform="translate({x:.1f} 0)">'
                          '<rect class="on" x="9" y="9.6" width="4" height="4"/>'
                          '<rect class="on" x="9" y="24.4" width="4" height="4"/></g>')
            xr = x + 13
            x += 13
        elif ch == "-":                     # 减号就是中间那根 g
            groups.append(f'<g transform="translate({x:.1f} 0)">'
                          f'<polygon class="on" points="{_SEG_PTS["g"]}"/></g>')
            xr = x + 19.2
            x += 20
        elif ch == " ":
            x += 9
        else:
            x += 22
    # 再留 0.8 的余量：SVG 边缘抗锯齿，贴着边画会缺一像素
    w = max(xr + 0.8, 10)
    label = html.escape(str(text))
    return (f'<svg class="seg" viewBox="0 0 {w:.1f} 38" role="img" '
            f'aria-label="{label}"><title>{label}</title>'
            + "".join(groups) + "</svg>")


# --------------------------------------------------------------------------- 数据
def pick_wx_src() -> Path | None:
    """最新的微信侧抓取结果（没有就返回 None，看板照常只显示 QQ）。"""
    files = sorted(DATA.glob("微信群公告_*.json"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def collect(today: date, days: int = 30, sources=None) -> list[dict]:
    if sources is None:
        sources = [(pick_src(), "QQ")]      # 每天文件名带日期，必须取最新那份
        wx = pick_wx_src()
        if wx and wx.exists():
            sources.append((wx, "微信"))

    rows: list[dict] = []
    dropped_old = dropped_expired = dropped_bare = 0
    for path, label in sources:
        path = Path(path)
        if not path.exists():
            print(f"[跳过] 找不到 {path.name} —— {label} 侧还没抓过")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        for gkey, msgs in data.items():
            m = re.match(r"^(.*?)\s*\(([^)]+)\)$", gkey)
            gname, gid = (m.group(1).strip(), m.group(2)) if m else (gkey, "")
            for rec in msgs:
                try:
                    dt = datetime.strptime(rec["time"], "%Y-%m-%d %H:%M")
                except (ValueError, KeyError):
                    continue
                if days and (today - dt.date()).days > days:
                    dropped_old += 1
                    continue                                   # 一个月以前的不展示
                raw = (rec.get("text") or "").replace("「@所有人」", "").strip()
                text = re.sub(r"\s+", " ", raw)
                ctx_text = re.sub(r"\s+", " ", (rec.get("ctx") or "").strip())
                bare = not (ctx.body_of(text) or ctx_text)
                if bare:
                    dropped_bare += 1                          # 只喊了 @所有人，上文也找不到
                analysis = ctx_text or text
                dls = [d for d in extract_deadlines(analysis, dt.date()) if d >= dt.date()]
                dl = dls[-1].isoformat() if dls else None
                if dl and date.fromisoformat(dl) < today:
                    dropped_expired += 1

                rows.append(
                    {
                        "bare": bare,
                        "g": gname,
                        "gid": gid,
                        "t": rec["time"],
                        "s": rec.get("sender", ""),
                        "x": text if ctx.body_of(text) else "",
                        "c": ctx_text,
                        "cf": rec.get("ctx_from", ""),
                        "d": dl,
                        "n": (date.fromisoformat(dl) - today).days if dl else None,
                        "k": topic_of(analysis),
                        "src": label,
                    }
                )
    rows.sort(key=lambda r: r["t"], reverse=True)

    # 稳定 id：只用「不会随重跑变化」的字段。正文取前 40 字，避免同人同分钟撞车。
    seen: dict[str, int] = {}
    for r in rows:
        seed = f"{r['src']}|{r['gid']}|{r['t']}|{r['s']}|{r['x'][:40]}"
        base = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
        n = seen.get(base, 0)
        seen[base] = n + 1
        r["i"] = base if n == 0 else f"{base}-{n}"

    # 已标记「完成」的，默认收起来 —— 但**仍然发给页面**。
    # 以前的写法是把它们直接从 rows 里剔掉，于是前端那句「已完成 · 显示中」成了空话：
    # 用户点开数字卡取消隐藏，一条都出不来（2026-11-01 报的）。要能"收起来再看回来"，
    # 数据就得在页面里，只是默认被 hideDone 挡住。
    # 统计口径不动：总数 / 群数 / 临近截止仍旧只算没完成的，默认视图看起来和以前一样。
    try:
        import board_state
        done_ids = set(board_state.load().get("done") or [])
    except Exception:
        done_ids = set()
    collect.done_ids = done_ids
    dropped_done = sum(1 for r in rows if r["i"] in done_ids)
    ghost: dict[str, dict] = {}
    if done_ids:
        for r in rows:
            if r["i"] in done_ids:
                k = f"{r['src']}|{r['gid']}|{r['g']}"
                g = ghost.setdefault(k, {"src": r["src"], "g": r["g"],
                                         "gid": r["gid"], "n": 0})
                g["n"] += 1

    # 整个群都被收起来的，留个空壳。否则用户看到的是「群怎么少了」，
    # 而不是「这几条我标记过了」—— 同一个事实，两种读法，得选对的那个。
    # 判"这个群还有没有没被收起来的条目"要按可见行算，不能按 rows（rows 现在是全量）。
    alive = {f"{r['src']}|{r['gid']}|{r['g']}" for r in rows if r["i"] not in done_ids}
    collect.shadow = [v for k, v in ghost.items() if k not in alive]
    collect.dropped = (dropped_old, dropped_expired, dropped_bare, dropped_done)
    return rows


def esc(s: str) -> str:
    return html.escape(str(s))


# --------------------------------------------------------------------------- 模板
TPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%%BRAND%% · %%TODAY%%</title>
<link rel="icon" href="%%FAVICON%%">
<script>
/* 首屏定主题 + 定字号：必须排在样式表之前，否则深色用户会先看到一帧白底再翻黑，
   放大字号的人也会先看到一整页小字再整体跳一下。 */
(function () {
  var t = '', fs = 0;
  try {
    var o = JSON.parse(localStorage.getItem('qad_prefs_v1') || '{}') || {};
    t = o.theme || ''; fs = o.fs || 0;
  } catch (e) {}
  if (t !== 'light' && t !== 'dark') {
    try {
      var m = document.cookie.match(/(?:^|;\\s*)qadp=([^;]*)/);
      if (m) {
        var c = JSON.parse(decodeURIComponent(m[1])) || {};
        t = t || c.theme || '';
        fs = fs || c.fs || 0;
      }
    } catch (e) {}
  }
  if (t === 'light' || t === 'dark' || t === 'apple')
    document.documentElement.setAttribute('data-theme', t);
  if (fs >= 0.95 && fs <= 1.45)
    document.documentElement.style.setProperty('--fscale', String(fs));
})();
</script>
<style>
*{box-sizing:border-box}
:root{
  /* 字号倍率：整套排版的总开关。所有 font-size 都写成 calc(NNpx*var(--fscale))，
     按钮高度、卡片最小宽度这些"跟着字长大"的尺寸也乘它，缩放时才不会文字撑破容器。
     顶栏的 A− / A+ 直接改这个变量，档位落在偏好里，刷新还在。默认 1.1：
     12.5px 的正文在 1080p 上确实偏小，别让用户还要先点一下才算「正常」。 */
  --fscale:1.1;
  --bg:#060a12;--bg2:#0b1220;--bg3:#101a2c;--bg4:#16233a;
  --line:rgba(126,166,255,.14);--line2:rgba(126,166,255,.28);
  --tx:#e9eefb;--tx2:#94a4c0;--tx3:#5f6d87;
  --ac:#4c9aff;--brand:#16e3a5;--brand2:#0aa8ff;
  --hot:#ff5f6d;--warn:#ffb020;--ok:#2fe3a4;
  --qq:#4c9aff;--wx:#22d39a;
  --shadow:0 18px 48px rgba(0,0,0,.45);
  --glass:rgba(11,18,32,.72);
  --on-brand:#04120d;          /* 渐变主按钮上的字：深色主题下用深字才够亮 */
  --hover:rgba(255,255,255,.07);
  --brand-rgb:22,227,165;      /* 品牌色的三通道，光晕/淡底/描边都从这里拼 */
  --brand2-rgb:10,168,255;
  --seg-off:rgba(var(--brand-rgb),.12);   /* 数码管没亮的笔画 */
  --brand-tint:rgba(var(--brand-rgb),.10); /* 「数据源」按钮的淡底 */
  --brand-edge:rgba(var(--brand-rgb),.36);
}
:root[data-theme=light]{
  --bg:#f3f6fb;--bg2:#ffffff;--bg3:#f7f9fd;--bg4:#eef3fb;
  --line:#e2e8f2;--line2:#cbd5e6;
  --tx:#101828;--tx2:#5a677d;--tx3:#8b96a9;
  --ac:#2563eb;--brand:#0f9d6e;--brand2:#0b7fe0;
  --hot:#dc2626;--warn:#ea580c;--ok:#16a34a;
  --qq:#2563eb;--wx:#0f9d6e;
  --shadow:0 14px 40px rgba(16,24,40,.12);
  --glass:rgba(255,255,255,.78);
  --on-brand:#ffffff;          /* 浅色主题的渐变更饱和，深字会糊，改用白字 */
  --hover:rgba(16,24,40,.05);
  --brand-rgb:15,157,110;
  --brand2-rgb:11,127,224;
  --seg-off:rgba(var(--brand-rgb),.14);
  --brand-tint:rgba(var(--brand-rgb),.09);
  --brand-edge:rgba(var(--brand-rgb),.38);
}

/* ===== 苹果风（macOS Sonoma 那一套）=====================================
   只换变量 + 少量结构细节，不另写布局 —— 三套主题共用同一份骨架，
   改一处布局三套一起生效，不会分叉。
   取色依据（下面变量里才是真值）：页面底 f5f5f7、卡片纯白、正文 1d1d1f、次级 6e6e73、
   强调色 0071e3（Apple 蓝）、语义色沿用系统色板（红 ff3b30 / 橙 ff9500 / 绿 34c759）。
   圆角和阴影比另外两套更"软"：按钮做成胶囊、卡片 14px、阴影几乎看不见但撑得住层次。 */
:root[data-theme=apple]{
  --bg:#f5f5f7;--bg2:#ffffff;--bg3:#ffffff;--bg4:#ececf0;
  --line:rgba(0,0,0,.07);--line2:rgba(0,0,0,.16);
  --tx:#1d1d1f;--tx2:#6e6e73;--tx3:#86868b;
  --ac:#0071e3;--brand:#0071e3;--brand2:#4a9eff;
  --hot:#ff3b30;--warn:#ff9500;--ok:#34c759;
  --qq:#007aff;--wx:#34c759;
  --shadow:0 1px 2px rgba(0,0,0,.04),0 12px 32px rgba(0,0,0,.06);
  --glass:rgba(255,255,255,.72);
  --on-brand:#ffffff;
  --hover:rgba(0,0,0,.04);
  --brand-rgb:0,113,227;
  --brand2-rgb:74,158,255;
  --seg-off:rgba(var(--brand-rgb),.13);
  --brand-tint:rgba(var(--brand-rgb),.11);
  --brand-edge:rgba(var(--brand-rgb),.30);
}
/* 底：一层几乎看不见的顶光，苹果页面从不铺满颜色 */
:root[data-theme=apple] body::before{
  background:
    radial-gradient(760px 440px at 50% -12%,rgba(var(--brand-rgb),.05),transparent 62%),
    linear-gradient(180deg,var(--bg2),transparent 42%)}
/* 顶栏：真做毛玻璃（另外两套是实色玻璃），滚动时能透出下面的内容 */
:root[data-theme=apple] header{
  background:rgba(255,255,255,.72);
  -webkit-backdrop-filter:saturate(180%) blur(18px);
  backdrop-filter:saturate(180%) blur(18px)}
:root[data-theme=apple] header::after{background:var(--line);opacity:1}
/* 标题：苹果不用渐变字，纯色 + 更紧的字距 */
:root[data-theme=apple] h1{background:none;-webkit-text-fill-color:currentColor;
  font-weight:600;letter-spacing:-.2px}
:root[data-theme=apple] h1 .tag{background:var(--bg4);border-color:transparent;
  color:var(--tx2);font-weight:500;letter-spacing:.2px}
/* 按钮：胶囊形。
   注意用 :not(.primary):not(.src) 圈定范围 —— `:root[data-theme=apple] .btn-act`
   的特异性(0,3,0) 高于 `.btn-act.primary`(0,2,0)，直接写会连主按钮的渐变底都吃掉，
   结果就是白底配白字：屏幕上只剩一个空胶囊。这一版就是这么踩的。 */
:root[data-theme=apple] .btn-act:not(.primary):not(.src){
  border-radius:980px;background:var(--bg2);border-color:var(--line2)}
:root[data-theme=apple] .btn-act:not(.primary):not(.src):hover{
  background:var(--bg4);border-color:var(--line2)}
:root[data-theme=apple] .btn-act.primary{border-radius:980px;
  background:rgba(var(--brand-rgb),.13);color:var(--brand);
  border-color:rgba(var(--brand-rgb),.34);
  box-shadow:none}   /* 那圈 18px 的外扩投影会让它看起来比旁边大一号 */
:root[data-theme=apple] .btn-act.primary:hover{background:rgba(var(--brand-rgb),.19);
  filter:none}
:root[data-theme=apple] .btn-act.src{border-radius:980px;
  background:var(--bg2);border-color:var(--line2);color:var(--tx)}
:root[data-theme=apple] .btn-act.ic{min-width:34px}
/* 卡片：圆角放大一档，阴影极淡但有两层（近影定边、远影给层高） */
:root[data-theme=apple] .stat{background:var(--bg2);border-color:transparent;
  border-radius:14px;box-shadow:var(--shadow)}
:root[data-theme=apple] .stat b{font-weight:600;letter-spacing:-.5px}
:root[data-theme=apple] .grp{border-color:transparent;border-radius:14px;
  box-shadow:0 1px 2px rgba(0,0,0,.04)}
:root[data-theme=apple] .grp>summary{border-radius:14px}
/* 数码管：苹果风不要霓虹光晕，纯色笔画更干净 */
:root[data-theme=apple] .clock svg.seg{filter:none}
:root[data-theme=apple] .brand img{border-radius:15px;
  box-shadow:0 1px 3px rgba(0,0,0,.08);border-color:transparent}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--tx);min-height:100vh;
  font:14px/1.68 "Inter",-apple-system,"Segoe UI","HarmonyOS Sans SC","Microsoft YaHei UI",
       "Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
  font-variant-numeric:tabular-nums}
/* 背景：一层极淡的网格 + 两团色晕，深色下才开，浅色不抢戏 */
body::before{content:'';position:fixed;inset:0;z-index:-1;pointer-events:none;
  background:
    radial-gradient(900px 520px at 12% -8%,rgba(var(--brand-rgb),.16),transparent 62%),
    radial-gradient(820px 480px at 92% 4%,rgba(var(--brand2-rgb),.14),transparent 60%),
    linear-gradient(180deg,rgba(255,255,255,.03),transparent 30%);}
:root:not([data-theme=light]):not([data-theme=apple]) body::before{
  background:
    radial-gradient(900px 520px at 12% -8%,rgba(var(--brand-rgb),.18),transparent 62%),
    radial-gradient(820px 480px at 92% 4%,rgba(var(--brand2-rgb),.16),transparent 60%),
    linear-gradient(rgba(126,166,255,.045) 1px,transparent 1px) 0 0/56px 56px,
    linear-gradient(90deg,rgba(126,166,255,.045) 1px,transparent 1px) 0 0/56px 56px,
    linear-gradient(180deg,rgba(255,255,255,.03),transparent 30%);}
::selection{background:rgba(var(--brand-rgb),.3)}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:var(--line2);border-radius:8px;border:2px solid transparent;
  background-clip:padding-box}
::-webkit-scrollbar-thumb:hover{background:var(--tx3);background-clip:padding-box}
::-webkit-scrollbar-track{background:transparent}

/* ================= 顶栏 =================
   注意：这里**不做 position:sticky**。顶栏含品牌区 + 数字卡 + 筛选条，
   撑到 190px 左右，一吸顶就吃掉五分之一屏幕，往下翻消息时反而更难用。 */
header{padding:15px 30px 13px;background:var(--glass);border-bottom:1px solid var(--line);
  position:relative;z-index:20}
header::after{content:'';position:absolute;left:0;right:0;bottom:-1px;height:1px;
  background:linear-gradient(90deg,transparent,rgba(var(--brand-rgb),.55),rgba(var(--brand2-rgb),.5),transparent);
  opacity:.55}
/* 顶栏内容跟下面的两列对齐：main 是 max-width 1680 含左右各 30 的 padding，
   内容盒正好 1620 —— 这里就照这个数，宽屏上标题和第一张卡片会落在同一条竖线上 */
.hin{max-width:1620px;margin:0 auto}
.brand{display:flex;align-items:center;justify-content:center;gap:13px;flex-wrap:wrap}
.brand img{width:44px;height:44px;border-radius:13px;object-fit:cover;flex:none;
  border:1px solid var(--line2);box-shadow:0 0 0 3px rgba(var(--brand-rgb),.08),0 8px 24px rgba(0,0,0,.35)}
h1{margin:0;font-size:calc(20px*var(--fscale));font-weight:680;letter-spacing:.3px;line-height:1.28;
  background:linear-gradient(92deg,var(--tx) 20%,var(--brand) 120%);
  -webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
h1 .tag{display:inline-block;margin-left:8px;padding:1.5px 8px;border-radius:999px;
  font-size:calc(10px*var(--fscale));font-weight:650;letter-spacing:.6px;vertical-align:2px;
  color:var(--brand);background:rgba(var(--brand-rgb),.1);border:1px solid rgba(var(--brand-rgb),.28);
  -webkit-text-fill-color:currentColor}
.sub{color:var(--tx2);font-size:calc(12.5px*var(--fscale));letter-spacing:.1px;
  display:inline-flex;align-items:center;gap:4px;white-space:nowrap;margin-left:2px}

/* ---- 更新时间：标题右边的七段数码管 ----
   没亮的笔画也画（压暗），才有电子表那种"底纹"的味道。 */
.clock{display:inline-flex;align-items:center;gap:8px;flex:none;margin-left:4px}
.clock .lbl{font-size:calc(11.5px*var(--fscale));color:var(--tx3);letter-spacing:.6px;white-space:nowrap}
svg.seg{height:21px;width:auto;display:block;flex:none}
svg.seg polygon,svg.seg rect{fill:var(--seg-off)}
svg.seg .on{fill:var(--brand)}
/* 发光只在深色下开：浅色主题上一圈薄荷绿光晕会显脏 */
:root:not([data-theme=light]):not([data-theme=apple]) .clock svg.seg{filter:drop-shadow(0 0 5px rgba(var(--brand-rgb),.32))}
/* 「近 N 天」的 N 是能直接改的：数字框平时看着像普通文字，hover / 聚焦才显出输入框的样子 */
.sub .days{display:inline-block;vertical-align:-2px;width:3.2em;margin:0 2px;padding:1px 4px;
  border:1px solid transparent;border-radius:6px;background:transparent;color:var(--tx);
  font:inherit;font-weight:650;font-variant-numeric:tabular-nums;text-align:center;
  outline:none;transition:.15s;cursor:text;-moz-appearance:textfield}
.sub .days::-webkit-outer-spin-button,.sub .days::-webkit-inner-spin-button{
  -webkit-appearance:none;margin:0}
.sub .days:hover{border-color:var(--line2);background:var(--bg3)}
.sub .days:focus{border-color:var(--brand);background:var(--bg2);
  box-shadow:0 0 0 3px rgba(var(--brand-rgb),.13)}
.sub .days:disabled{opacity:.75;cursor:not-allowed}
.sub .days:disabled:hover{border-color:transparent;background:transparent}

.stats{display:flex;gap:10px;margin-top:12px;flex-wrap:wrap;justify-content:center}
.stat{position:relative;padding:8px calc(14px*var(--fscale)) 8px calc(13px*var(--fscale));
  border-radius:11px;min-width:calc(96px*var(--fscale));
  background:var(--bg3);border:1px solid var(--line);cursor:default;
  transition:border-color .18s,transform .18s,background .18s}
.stat::before{content:'';position:absolute;left:0;top:8px;bottom:8px;width:2px;border-radius:2px;
  background:linear-gradient(180deg,var(--brand),var(--brand2));opacity:.75}
.stat b{font-size:calc(19px*var(--fscale));display:block;line-height:1.15;font-weight:700;
  font-family:ui-monospace,"SF Mono",Consolas,monospace;letter-spacing:-.3px}
.stat span{color:var(--tx2);font-size:calc(11px*var(--fscale));letter-spacing:.2px}
.stat.click{cursor:pointer}
.stat.click:hover{border-color:var(--line2);background:var(--bg4);transform:translateY(-1px)}
.stat[title]:hover{border-color:var(--line2)}

.bar{display:flex;gap:9px;margin-top:12px;flex-wrap:wrap;align-items:center;justify-content:center}
input[type=search],select{padding:7px 12px;border:1px solid var(--line);border-radius:9px;
  font-size:calc(13px*var(--fscale));background:var(--bg3);color:var(--tx);outline:none;font-family:inherit;
  transition:border-color .15s,box-shadow .15s,background .15s}
/* 宽度跟着字号走：不放大的话，140% 时占位提示会被裁掉半句 */
input[type=search]{width:min(calc(300px*var(--fscale)),100%)}
input[type=search]::placeholder{color:var(--tx3)}
input[type=search]:focus,select:focus{border-color:var(--brand);
  box-shadow:0 0 0 3px rgba(var(--brand-rgb),.13);background:var(--bg2)}
select{cursor:pointer}
label.chk{display:inline-flex;align-items:center;gap:7px;font-size:calc(12.5px*var(--fscale));color:var(--tx2);
  cursor:pointer;user-select:none;white-space:nowrap;padding:5px 10px;border-radius:8px;
  border:1px solid transparent;transition:.15s}
label.chk:hover{color:var(--tx);background:var(--bg3)}
label.chk input{accent-color:var(--brand);width:13px;height:13px;cursor:pointer}
label.chk:has(input:checked){color:var(--brand)}
.saver{font-size:calc(11px*var(--fscale));padding:2.5px 9px;border-radius:999px;border:1px solid var(--line);
  color:var(--tx2);background:var(--bg3);white-space:nowrap}
.saver.ok{color:var(--ok);background:rgba(47,227,164,.1);border-color:rgba(47,227,164,.3)}
.saver.bad{color:var(--warn);background:rgba(255,176,32,.1);border-color:rgba(255,176,32,.32)}

/* ---- 顶部动作按钮 ---- */
.acts{display:flex;gap:8px;align-items:center;flex:none;flex-wrap:wrap;justify-content:center}
.btn-act{display:inline-flex;align-items:center;gap:calc(6px*var(--fscale));
  padding:0 calc(13px*var(--fscale));border-radius:10px;
  min-height:calc(34px*var(--fscale));   /* 高度写在盒子上，不靠 padding + 行高凑：图标、字号一变就会差几像素 */
  line-height:1;     /* 行盒也钉死：`↻` 这类符号的行高度和汉字不一样，不锁就高低不齐 */
  border:1px solid var(--line);background:var(--bg3);color:var(--tx);
  font-size:calc(12.5px*var(--fscale));font-weight:600;   /* 三个按钮同一套字号字重，主次只靠底色和阴影区分 */
  font-family:inherit;cursor:pointer;white-space:nowrap;transition:.16s;letter-spacing:.2px}
.btn-act:hover{border-color:var(--line2);background:var(--bg4);transform:translateY(-1px)}
.btn-act:active{transform:translateY(0)}
.btn-act.primary{background:linear-gradient(135deg,var(--brand),var(--brand2));
  border-color:transparent;color:var(--on-brand);
  box-shadow:0 6px 20px rgba(var(--brand-rgb),.28)}
.btn-act.primary:hover{filter:brightness(1.08);box-shadow:0 8px 26px rgba(var(--brand-rgb),.4)}
.btn-act:disabled{opacity:.6;cursor:default;transform:none}
.btn-act.ic{padding:0 calc(10px*var(--fscale));font-size:calc(15px*var(--fscale));
  line-height:1;min-width:calc(34px*var(--fscale));justify-content:center}
.btn-act.ic span{display:block;transition:transform .35s cubic-bezier(.2,.9,.3,1.4)}
.btn-act.ic:hover span{transform:rotate(-18deg) scale(1.08)}
/* 「数据源」排在最后，用一点品牌色把它从其它按钮里拎出来 —— 改设置是低频但重要的动作 */
.btn-act.src{background:var(--brand-tint);border-color:var(--brand-edge)}
.btn-act.src svg{color:var(--brand)}
.btn-act svg{width:calc(14px*var(--fscale));height:calc(14px*var(--fscale));flex:none;display:block}
.btn-act .spin{width:12px;height:12px;border:2px solid rgba(0,0,0,.25);
  border-top-color:currentColor;border-radius:50%;animation:sp .7s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}

/* ---- 字号调节：A− [110%] A+ -------------------------------------------
   做成一个连体小条，和旁边按钮同一行、同一高度。中间的百分比可以点，点一下复位 100%。
   为什么不用「点一下循环档位」：档位有五档，循环着点找不回来，用户会以为坏了。 */
.fsbox{display:inline-flex;align-items:center;flex:none;overflow:hidden;
  height:calc(34px*var(--fscale));border:1px solid var(--line);border-radius:10px;
  background:var(--bg3)}
.fsbox button{display:inline-flex;align-items:center;justify-content:center;
  height:100%;padding:0 calc(9px*var(--fscale));border:0;background:none;
  color:var(--tx);font-family:inherit;font-weight:600;line-height:1;
  font-size:calc(12.5px*var(--fscale));cursor:pointer;transition:.15s}
.fsbox button:hover{background:var(--bg4)}
.fsbox button:disabled{opacity:.35;cursor:default;background:none}
.fsbox .fspct{min-width:calc(44px*var(--fscale));color:var(--tx2);
  font-variant-numeric:tabular-nums;letter-spacing:.2px}
.fsbox .fspct:hover{color:var(--tx)}
.fsbox .fsicon{font-size:calc(13px*var(--fscale));letter-spacing:-.5px}
:root[data-theme=apple] .fsbox{border-radius:980px;border-color:var(--line2);background:var(--bg2)}
:root[data-theme=apple] .fsbox button{border-radius:980px}

/* ---- 底部控制台 ---- */
.console{position:fixed;right:16px;bottom:16px;width:min(660px,calc(100vw - 32px));
  max-height:46vh;background:rgba(6,10,18,.94);color:#cfe0f5;border-radius:14px;z-index:60;
  border:1px solid var(--line2);box-shadow:var(--shadow);
  -webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);
  display:none;flex-direction:column;overflow:hidden}
.console.show{display:flex}
.console .ch{display:flex;align-items:center;gap:9px;padding:10px 14px;
  background:linear-gradient(180deg,rgba(255,255,255,.06),transparent);
  font-size:calc(12.5px*var(--fscale));font-weight:600;color:#eaf2ff;border-bottom:1px solid var(--line)}
.console .ch .dot{width:7px;height:7px;border-radius:50%;background:var(--ok);flex:none;
  box-shadow:0 0 8px var(--ok)}
.console .ch .dot.run{background:var(--warn);box-shadow:0 0 8px var(--warn);animation:bl 1s infinite}
@keyframes bl{50%{opacity:.3}}
.console .ch .x{margin-left:auto;cursor:pointer;color:#7d8ba3;font-size:calc(15px*var(--fscale));line-height:1}
.console .ch .x:hover{color:#fff}
.console .cbody{padding:11px 14px;overflow:auto;
  font:12px/1.62 ui-monospace,"SF Mono",Consolas,"Courier New",monospace;
  white-space:pre-wrap;word-break:break-all}
.console .cbody span{display:block}

/* ---- 演示横幅 ---- */
.demobar{background:linear-gradient(90deg,rgba(255,176,32,.16),rgba(255,176,32,.06));
  border-bottom:1px solid rgba(255,176,32,.28);color:var(--warn);
  font-size:calc(12.5px*var(--fscale));padding:8px 30px;display:flex;gap:10px;align-items:center}
.demobar b{font-weight:650}
.demobar a{margin-left:auto;color:var(--warn);font-weight:600;text-decoration:none}
.demobar a:hover{text-decoration:underline}

/* ---- 数据陈旧提示条 ----
   为什么要这条：QQ 那一侧断过一次（QQ 热更新到 NapCat 不认识的 build），
   页面照常显示、数字照常统计，只是少了一路的新消息 —— 用户根本看不出来。
   「数据旧了但页面不说」是最坏的一种沉默，比报错还坏。 */
.stalebar{background:linear-gradient(90deg,rgba(255,176,32,.13),rgba(255,176,32,.04));
  border-bottom:1px solid rgba(255,176,32,.24);color:var(--tx);
  font-size:calc(12.5px*var(--fscale));padding:8px 30px;display:flex;gap:10px;align-items:center;
  flex-wrap:wrap}
.stalebar .sb-ic{color:var(--warn);font-weight:700;flex:none}
.stalebar .sb-src{color:var(--tx2)}
.stalebar b{font-weight:650;color:var(--warn);white-space:nowrap}
.stalebar .sb-why{margin-left:auto;color:var(--tx3);font-size:calc(11.5px*var(--fscale))}

/* ---- 更新提示条 ---- */
.updbar{background:linear-gradient(90deg,rgba(var(--brand-rgb),.16),rgba(var(--brand2-rgb),.12));
  border-bottom:1px solid rgba(var(--brand-rgb),.26);color:var(--tx);
  font-size:calc(12.5px*var(--fscale));padding:9px 30px;display:none;gap:11px;align-items:center}
.updbar.show{display:flex}
.updbar b{font-weight:650;white-space:nowrap;color:var(--brand)}
.updbar .ub-ic{display:inline-flex;width:18px;height:18px;border-radius:50%;flex:none;
  background:rgba(var(--brand-rgb),.18);color:var(--brand);border:1px solid rgba(var(--brand-rgb),.35);
  align-items:center;justify-content:center;font-size:calc(11px*var(--fscale))}
.updbar .ub-sub{color:var(--tx2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.updbar .ub-btn{padding:4px 11px;border-radius:8px;border:1px solid var(--line2);
  background:transparent;color:var(--tx);font-size:calc(12px*var(--fscale));font-family:inherit;cursor:pointer;flex:none;
  transition:.15s}
.updbar .ub-btn:hover{background:var(--hover)}
.updbar .ub-btn.primary{background:linear-gradient(135deg,var(--brand),var(--brand2));
  color:var(--on-brand);font-weight:700;border-color:transparent}
.updbar .ub-x{margin-left:auto;cursor:pointer;opacity:.6;font-size:calc(15px*var(--fscale));line-height:1;flex:none}
.updbar .ub-x:hover{opacity:1}

/* ---- 弹层 ---- */
.modal{position:fixed;inset:0;background:rgba(3,6,12,.62);z-index:80;
  display:none;align-items:center;justify-content:center;padding:24px;
  -webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px)}
.modal.show{display:flex;animation:fade .18s ease}
@keyframes fade{from{opacity:0}to{opacity:1}}
.modal .mbox{background:var(--bg2);border:1px solid var(--line2);border-radius:16px;
  width:min(620px,100%);max-height:78vh;display:flex;flex-direction:column;overflow:hidden;
  box-shadow:var(--shadow);animation:pop .2s cubic-bezier(.2,.9,.3,1.2)}
@keyframes pop{from{transform:translateY(8px) scale(.985);opacity:0}to{transform:none;opacity:1}}
.modal .mh{display:flex;align-items:center;gap:8px;padding:14px 18px;font-size:calc(14px*var(--fscale));
  border-bottom:1px solid var(--line);font-weight:650}
.modal .mh span{margin-left:auto;cursor:pointer;color:var(--tx3);font-size:calc(16px*var(--fscale));line-height:1}
.modal .mh span:hover{color:var(--tx)}
.modal .mb{padding:12px 18px;overflow:auto;font-size:calc(13px*var(--fscale));line-height:1.75}
.modal .mb .row{padding:7px 0;border-bottom:1px dashed var(--line);display:flex;gap:10px}
.modal .mb .row:last-child{border-bottom:0}
.modal .mb .cd{color:var(--tx3);font-size:calc(11.5px*var(--fscale));flex:none;
  width:calc(78px*var(--fscale));padding-top:2px;
  font-family:ui-monospace,Consolas,monospace}
.modal .mb .cm{flex:1;min-width:0;word-break:break-word}
/* 提交说明的正文要点：小一号、灰一档，别跟标题抢 */
.modal .mb .pts{margin:5px 0 0;padding-left:15px;list-style:disc}
.modal .mb .pts li{font-size:calc(11.5px*var(--fscale));line-height:1.7;color:var(--tx2);margin:1px 0}
.updmeta{display:flex;align-items:baseline;gap:7px;flex-wrap:wrap;
  background:rgba(var(--brand-rgb),.07);border:1px solid rgba(var(--brand-rgb),.22);border-radius:10px;
  padding:9px 12px;margin-bottom:10px;font-size:calc(12.5px*var(--fscale));color:var(--brand)}
.updmeta b{font-size:calc(13px*var(--fscale));font-weight:650;color:var(--brand);
  font-family:ui-monospace,Consolas,monospace}
.updmeta span{color:var(--tx2);font-size:calc(11.5px*var(--fscale))}
.updmeta i{font-style:normal;color:var(--tx3)}
.updmeta em{margin-left:auto;font-style:normal;font-size:calc(11.5px*var(--fscale));color:var(--brand);
  background:rgba(var(--brand-rgb),.14);border-radius:20px;padding:1px 9px}
.modal .mf{padding:12px 18px;border-top:1px solid var(--line);display:flex;
  gap:10px;align-items:center}
.modal .mf a{color:var(--ac);font-size:calc(12.5px*var(--fscale));text-decoration:none}
.modal .mf a:hover{text-decoration:underline}
.modal .mf .ub-btn{margin-left:auto;padding:6px 14px;border-radius:9px;font-size:calc(13px*var(--fscale));
  border:1px solid var(--line);background:var(--bg3);color:var(--tx);font-family:inherit;
  cursor:pointer;transition:.15s}
.modal .mf .ub-btn:hover{border-color:var(--line2);background:var(--bg4)}
.modal .mf .ub-btn.primary{background:linear-gradient(135deg,var(--brand),var(--brand2));
  border-color:transparent;color:var(--on-brand);font-weight:700}
/* 版本号是个按钮：点开「更新内容」。没有提示条的时候，这是唯一能回看改动的地方 */
.ver{color:var(--tx3);font-size:calc(11.5px*var(--fscale));font-family:ui-monospace,Consolas,monospace;
  background:none;border:0;padding:0;font-weight:inherit;cursor:pointer;
  text-decoration:underline dotted;text-underline-offset:3px;transition:.15s}
.ver:hover{color:var(--brand);border-color:currentColor}

/* ---- 数据源面板 ---- */
.offtag{font-size:calc(10px*var(--fscale));padding:1.5px 8px;border-radius:20px;
  background:rgba(255,95,109,.12);color:var(--hot);border:1px solid rgba(255,95,109,.3);
  cursor:pointer;white-space:nowrap;transform:translateY(-1px);letter-spacing:.3px}
.offtag:hover{background:rgba(255,95,109,.2)}
#srcModal .mbox{width:min(680px,100%)}
.srcblk{border:1px solid var(--line);border-radius:13px;padding:13px 15px;margin-bottom:12px;
  background:var(--bg3)}
.srcblk.off{background:transparent}
/* 只淡化说明和表单，开关要保持清晰 —— 否则看不出"还能再打开" */
.srcblk.off .desc,.srcblk.off .fld{opacity:.45}
.srcblk .sh{display:flex;align-items:center;gap:10px;margin-bottom:2px}
.srcblk .sh b{font-size:calc(13.5px*var(--fscale));font-weight:650}
.srcblk .sh .st{font-size:calc(11.5px*var(--fscale));color:var(--tx3);margin-left:auto;margin-right:2px}
.srcblk.off .sh .st{color:var(--hot)}
.srcblk .desc{font-size:calc(11.5px*var(--fscale));color:var(--tx2);line-height:1.65;margin:3px 0 10px}
/* 打开 QQ 之前的风险说明：不跟着 .off 一起淡下去 —— 越是关着的时候越该看清 */
.risk{margin:8px 0 10px;padding:10px 12px;border-radius:10px;font-size:calc(11.5px*var(--fscale));
  line-height:1.72;color:var(--tx2);
  background:rgba(255,176,32,.07);border:1px solid rgba(255,176,32,.26)}
.risk .rh{font-size:calc(12px*var(--fscale));font-weight:700;color:var(--warn)}
.risk .rh2{font-size:calc(12px*var(--fscale));font-weight:700;color:var(--warn);margin:9px 0 2px}
.risk .rb b{color:var(--tx);font-weight:650}
.risk .rb2{margin-top:7px;font-size:calc(11px*var(--fscale));color:var(--tx3);line-height:1.65}
.fld{display:flex;gap:9px;align-items:center;margin:8px 0 0}
.fld>label{flex:none;width:calc(64px*var(--fscale));font-size:calc(12px*var(--fscale));color:var(--tx2)}
.fld select,.fld input[type=text]{flex:1;min-width:0;font-family:inherit;font-size:calc(12.5px*var(--fscale));
  padding:7px 10px;border:1px solid var(--line);border-radius:9px;background:var(--bg2);
  color:var(--tx);outline:none;text-overflow:ellipsis;transition:.15s}
.fld select:focus,.fld input[type=text]:focus{border-color:var(--brand);
  box-shadow:0 0 0 3px rgba(var(--brand-rgb),.12)}
.fld .mini{flex:none;font-size:calc(11.5px*var(--fscale));color:var(--tx3);white-space:nowrap}
.fld .pick{padding:6px 11px;border-radius:9px;border:1px solid var(--line);background:var(--bg2);
  color:var(--tx2);font-family:inherit;font-size:calc(12px*var(--fscale));cursor:pointer;flex:none;transition:.15s}
.fld .pick:hover{border-color:var(--brand);color:var(--brand)}
/* 开关 */
.sw{position:relative;display:inline-flex;width:40px;height:22px;flex:none;cursor:pointer}
.sw input{position:absolute;opacity:0;width:0;height:0}
.sw i{position:absolute;inset:0;background:var(--bg4);border:1px solid var(--line2);
  border-radius:22px;transition:background .18s,border-color .18s}
.sw i::after{content:'';position:absolute;left:2px;top:2px;width:16px;height:16px;border-radius:50%;
  background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.4);transition:transform .18s}
.sw input:checked+i{background:linear-gradient(135deg,var(--brand),var(--brand2));
  border-color:transparent;box-shadow:0 0 14px rgba(var(--brand-rgb),.35)}
.sw input:checked+i::after{transform:translateX(18px)}
.sw input:focus-visible+i{box-shadow:0 0 0 3px rgba(var(--brand-rgb),.25)}
.srchint{background:rgba(255,176,32,.08);border:1px solid rgba(255,176,32,.26);color:var(--warn);
  border-radius:10px;padding:10px 13px;font-size:calc(12.5px*var(--fscale));line-height:1.68;margin-bottom:12px}
.srchint b{display:block;margin-bottom:3px;color:var(--warn)}
.srchint .h{display:flex;gap:7px}
.srchint .h::before{content:'›';flex:none;opacity:.7}
.srcmsg{font-size:calc(12px*var(--fscale));border-radius:9px;padding:9px 12px;margin-top:4px;display:none}
.srcmsg.show{display:block}
.srcmsg.ok{background:rgba(47,227,164,.09);color:var(--ok);border:1px solid rgba(47,227,164,.28)}
.srcmsg.err{background:rgba(255,95,109,.09);color:var(--hot);border:1px solid rgba(255,95,109,.3)}

/* ================= 两列 ================= */
main{padding:20px 30px 64px;max-width:1680px;margin:0 auto}
/* 自适应：两列的最小宽度跟着字号走。字放大到 140% 时，两栏各要 ~560px，
   窗口不够就自动落成一列 —— 不要靠媒体查询，那个和字号无关，放大后照样挤。 */
.cols{display:grid;gap:24px;align-items:start;
  grid-template-columns:repeat(auto-fit,minmax(min(calc(430px*var(--fscale)),100%),1fr))}
.col{background:transparent;min-width:0}
.col-h{display:flex;align-items:center;gap:9px;padding:0 2px 10px;
  border-bottom:1px solid var(--line);margin-bottom:14px;position:relative}
.col-h::after{content:'';position:absolute;left:0;bottom:-1px;width:56px;height:2px;
  border-radius:2px;background:linear-gradient(90deg,var(--brand),transparent)}
.col-h .ttl{font-size:calc(15px*var(--fscale));font-weight:700;letter-spacing:.3px}
.col-h .n{font-size:calc(11.5px*var(--fscale));color:var(--tx3);margin-left:auto;white-space:nowrap;
  font-family:ui-monospace,Consolas,monospace}
/* 徽章类名一律带 msrc 前缀。别图省事写成裸 `.src` —— 顶栏的「数据源」按钮就是
   `<button class="btn-act src">`，一个 0,1,0 的 `.src{font-size:calc(10px*var(--fscale))}` 会把它
   12.5px 的字号、13px 的内边距、10px 的圆角全部静默改掉（v1.4.7 修） */
.msrc{font-size:calc(10px*var(--fscale));padding:2px 8px;border-radius:6px;font-weight:700;letter-spacing:.5px}
.msrc.bqq{background:rgba(76,154,255,.14);color:var(--qq);border:1px solid rgba(76,154,255,.3)}
.msrc.bwx{background:rgba(34,211,154,.13);color:var(--wx);border:1px solid rgba(34,211,154,.3)}
.col-none{color:var(--tx3);font-size:calc(12.5px*var(--fscale));padding:22px;text-align:center;
  border:1px dashed var(--line);border-radius:12px;background:var(--bg2)}

.cards{display:grid;grid-template-columns:1fr;gap:10px;margin-bottom:18px}
.card{background:var(--bg2);border:1px solid var(--line);border-radius:12px;
  padding:13px 15px;border-left:3px solid var(--ac);transition:.2s;position:relative;
  animation:rise .32s ease both}
.card:hover{transform:translateY(-2px);border-color:var(--line2);box-shadow:var(--shadow)}
.card.hot{border-left-color:var(--hot)}
.card.warn{border-left-color:var(--warn)}
.card-h{display:flex;align-items:center;gap:8px;margin-bottom:7px}
/* 「这张卡是哪个群的」必须第一眼看到。群名原来缩在卡片最底下那行 10.5px 灰字里，
   和发送人挤在一条线上，等于没写。现在提到头部做成带通道色的标签：
   QQ 蓝 .bqq / 微信绿 .bwx，前面一个小圆点，扫一眼就能分清来源。 */
.cfr{display:inline-block;max-width:min(70%,calc(260px*var(--fscale)));
  font-size:calc(11px*var(--fscale));font-weight:650;letter-spacing:.2px;
  padding:2px 8px;border-radius:6px;vertical-align:middle;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cfr::before{content:'';display:inline-block;width:5px;height:5px;border-radius:50%;
  background:currentColor;margin-right:5px;vertical-align:1.5px}
.cfr.bqq{background:rgba(76,154,255,.14);color:var(--qq);border:1px solid rgba(76,154,255,.28)}
.cfr.bwx{background:rgba(34,211,154,.13);color:var(--wx);border:1px solid rgba(34,211,154,.28)}
.card-h .badge{margin-left:auto;max-width:36%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge{display:inline-block;font-size:calc(10px*var(--fscale));padding:2px 8px;border-radius:6px;
  background:rgba(76,154,255,.13);
  color:var(--ac);border:1px solid rgba(76,154,255,.24);letter-spacing:.3px}
.dl{font-size:calc(11.5px*var(--fscale));font-weight:700;color:var(--hot);white-space:nowrap;
  font-family:ui-monospace,Consolas,monospace}
.card.warn .dl{color:var(--warn)}
.card-t{font-size:calc(12.5px*var(--fscale));line-height:1.65;display:-webkit-box;-webkit-line-clamp:3;
  -webkit-box-orient:vertical;overflow:hidden;color:var(--tx)}
.card-f{margin-top:9px;font-size:calc(10.5px*var(--fscale));color:var(--tx3);display:flex;
  justify-content:space-between;align-items:flex-end;gap:8px}
.card-f .who{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card.done{opacity:.45;border-left-color:var(--tx3);background:transparent}
.card.done .card-t{text-decoration:line-through;text-decoration-color:var(--tx3);color:var(--tx2)}

.btn-done,.btn-reset{flex:none;border:1px solid var(--line);background:var(--bg3);color:var(--tx2);
  font:inherit;font-size:calc(11px*var(--fscale));line-height:1.4;padding:3px 9px;border-radius:7px;
  cursor:pointer;white-space:nowrap;transition:.15s}
.btn-done:hover{border-color:var(--ok);color:var(--ok);background:rgba(47,227,164,.1)}
.btn-done.on{background:rgba(47,227,164,.16);border-color:rgba(47,227,164,.5);color:var(--ok)}
.btn-done.on:hover{background:rgba(47,227,164,.24);color:var(--ok)}
.btn-reset{margin-left:6px}
.btn-reset:hover{border-color:var(--line2);color:var(--tx)}

/* ---- 群卡片（details）---- */
.grp{background:var(--bg2);border:1px solid var(--line);border-radius:12px;
  margin-bottom:10px;overflow:hidden;transition:.18s;animation:rise .32s ease both}
.grp:hover{border-color:var(--line2)}
.grp[open]{box-shadow:var(--shadow);border-color:var(--line2)}
.grp>summary{padding:11px 14px;cursor:pointer;display:flex;justify-content:space-between;
  gap:10px;align-items:baseline;list-style:none;font-weight:600;font-size:calc(13px*var(--fscale));transition:.15s}
.grp>summary::-webkit-details-marker{display:none}
.grp>summary:hover{background:var(--bg3)}
.grp[open]>summary{background:linear-gradient(180deg,rgba(var(--brand-rgb),.05),transparent)}
.gname{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gmeta{font-size:calc(10.5px*var(--fscale));color:var(--tx3);font-weight:400;white-space:nowrap;
  font-family:ui-monospace,Consolas,monospace}
/* 整个群都被「已完成」收起来之后的空壳：群还在，只是个提示 */
.grp.ghost{background:transparent;border-style:dashed;opacity:.75}
.grp.ghost>summary{font-weight:500;color:var(--tx3)}
.grp.ghost>summary:hover{background:var(--bg3)}
.ghost-body{padding:10px 14px;border-top:1px dashed var(--line);
  font-size:calc(12px*var(--fscale));color:var(--tx2);line-height:1.72}
.ghost-body b{color:var(--ok);font-weight:600}

/* ---- 消息行 ---- */
.msg{padding:10px 14px;border-top:1px solid var(--line);transition:.15s;position:relative}
.msg:hover{background:var(--bg3)}
.msg:hover::before{content:'';position:absolute;left:0;top:0;bottom:0;width:2px;
  background:var(--brand);opacity:.55}
.msg-h{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;
  font-size:calc(11px*var(--fscale));color:var(--tx3);margin-bottom:4px}
.msg-h b{color:var(--tx2);font-weight:600;font-size:calc(11.5px*var(--fscale))}
.msg-h .btn-done{margin-left:auto}
.msg-x{font-size:calc(12.5px*var(--fscale));line-height:1.66;white-space:pre-wrap;word-break:break-word;color:var(--tx)}
/* 「先发正文、再单独 @所有人」的补全：正文是从上文捞回来的，得让人看得出来 */
.msg-c{margin-top:4px;padding:6px 10px;border-left:2px solid var(--line2);border-radius:0 6px 6px 0;
  background:var(--bg3);color:var(--tx2);font-size:calc(12px*var(--fscale));line-height:1.62;
  white-space:pre-wrap;word-break:break-word}
.msg-c span{display:block;margin-top:2px;color:var(--tx3);font-size:calc(10.5px*var(--fscale))}
.msg-cf{margin-top:4px;color:var(--tx3);font-size:calc(10.5px*var(--fscale))}
.msg.done{opacity:.4}
.msg.done .msg-x{text-decoration:line-through;text-decoration-color:var(--tx3)}
.tag{font-size:calc(10px*var(--fscale));padding:1.5px 7px;border-radius:5px;background:var(--bg4);color:var(--tx2);
  border:1px solid var(--line);letter-spacing:.2px}
.dtag{font-size:calc(10px*var(--fscale));padding:1.5px 7px;border-radius:5px;background:rgba(255,95,109,.12);
  color:var(--hot);font-weight:700;border:1px solid rgba(255,95,109,.28)}
mark{background:rgba(255,214,10,.28);color:inherit;padding:0 2px;border-radius:3px;
  box-shadow:0 0 0 1px rgba(255,214,10,.18)}
.empty{color:var(--tx3);padding:26px;text-align:center;background:var(--bg2);
  border:1px dashed var(--line);border-radius:12px;font-size:calc(12.5px*var(--fscale))}
.warn{margin:14px 30px 0;padding:11px 14px;background:rgba(255,176,32,.08);
  border:1px solid rgba(255,176,32,.26);border-radius:10px;color:var(--warn);
  font-size:calc(12.5px*var(--fscale));line-height:1.75}
.warn b{color:var(--warn)}
.warn code{background:var(--hover);padding:1px 6px;border-radius:5px;
  font-family:ui-monospace,Consolas,monospace;font-size:calc(11.5px*var(--fscale))}

/* ---- 取消关注 ---- */
.btn-mute{flex:none;border:1px solid transparent;background:transparent;color:var(--tx3);
  font:inherit;font-size:calc(11px*var(--fscale));line-height:1;padding:4px 7px;border-radius:6px;
  cursor:pointer;transition:.15s;opacity:.5}
.grp>summary:hover .btn-mute{opacity:1}
.btn-mute:hover{color:var(--hot);border-color:rgba(255,95,109,.3);background:rgba(255,95,109,.1)}
/* details 自己当定位祖先 —— 顶栏是 position:relative，不这样写的话
   下拉面板会跑到顶栏左上角去，而不是贴着按钮底下 */
.mutedbox{margin-left:2px;position:relative}
.mutedbox>summary{cursor:pointer;list-style:none;font-size:calc(12px*var(--fscale));color:var(--tx2);
  padding:5px 11px;border:1px solid var(--line);border-radius:999px;background:var(--bg3);
  white-space:nowrap;transition:.15s}
.mutedbox>summary::-webkit-details-marker{display:none}
.mutedbox>summary:hover{border-color:var(--line2);color:var(--tx)}
.mutedbox[open]>summary{border-color:rgba(var(--brand-rgb),.4);color:var(--brand)}
.mutedpanel{position:absolute;right:0;left:auto;margin-top:6px;background:var(--bg2);
  border:1px solid var(--line2);
  border-radius:12px;box-shadow:var(--shadow);padding:8px;min-width:280px;
  max-height:320px;overflow:auto;z-index:30;max-width:calc(100vw - 60px)}
.mutedpanel .mrow{display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:8px;
  font-size:calc(12.5px*var(--fscale))}
.mutedpanel .mrow:hover{background:var(--bg3)}
.mutedpanel .mrow span.mn{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;
  white-space:nowrap}
.mutedpanel .none{color:var(--tx3);font-size:calc(12px*var(--fscale));padding:9px 8px}
.btn-back{flex:none;border:1px solid var(--line);background:var(--bg3);color:var(--tx2);
  font:inherit;font-size:calc(11px*var(--fscale));padding:3px 9px;border-radius:7px;cursor:pointer;transition:.15s}
.btn-back:hover{border-color:var(--ok);color:var(--ok);background:rgba(47,227,164,.1)}
/* 页脚：服务在后台跑，这里给个低调的停止入口 */
.foot{max-width:1680px;margin:-8px auto 34px;padding:0 30px;display:none;
  align-items:center;justify-content:center;gap:10px;flex-wrap:wrap;
  color:var(--tx3);font-size:calc(12px*var(--fscale));line-height:1.75}
.foot .sp{opacity:.5}
.foot a{color:var(--tx3);text-decoration:none;border-bottom:1px dashed currentColor;
  cursor:pointer;transition:color .15s}
.foot a:hover{color:var(--hot);border-bottom-color:var(--hot)}
.bye{max-width:560px;margin:120px auto;padding:0 24px;text-align:center;
  color:var(--tx);font-size:calc(19px*var(--fscale));font-weight:640;line-height:2.2}
.bye span{display:block;color:var(--tx2);font-size:calc(13.5px*var(--fscale));font-weight:400}
@keyframes rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
@media(max-width:900px){
  .cols{grid-template-columns:1fr}
  main,header{padding-left:16px;padding-right:16px}
  .warn,.demobar,.updbar{padding-left:16px;padding-right:16px}
  input[type=search]{width:100%}
  .gmeta{display:none}
  .foot{padding-left:16px;padding-right:16px}
  .stats{gap:8px}
  .stat{min-width:calc(50% - 4px)}
  /* 窄屏上「更新时间」这个标签先省掉，数码管本身留着 */
  .clock .lbl{display:none}
  svg.seg{height:19px}
}

</style></head><body>
%%DEMOBAR%%
%%STALEBAR%%
<div class="updbar" id="updbar">
  <span class="ub-ic">↑</span>
  <b>有新版本</b>
  <span class="ub-sub" id="updSub"></span>
  <button class="ub-btn" id="updWhat">更新了什么</button>
  <button class="ub-btn primary" id="updGo">立即更新</button>
  <span class="ub-x" id="updSkip" title="这次不提醒">✕</span>
</div>
<header>
  <div class="hin">
  <div class="brand">
    <img src="%%LOGO%%" alt="小贾">
    <h1>%%BRAND%%<span class="tag">QQ · 微信</span></h1>
    <div class="clock" title="上次抓取完成于 %%NOW%%">
      <span class="lbl">更新时间</span>%%CLOCK%%
    </div>
    <div class="sub">查看最近 <input type="number" id="daysIn" class="days"
      min="1" max="365" step="1" value="%%DAYSN%%" title="%%DROPTIP%%"> 天</div>
    <div class="acts" id="acts">
      <div class="fsbox" id="fsBox"
           title="字号：字小了就点 A+，按钮、卡片、栏宽会跟着一起放大">
        <button id="fsMinus" title="字号小一档" aria-label="字号小一档"><span class="fsicon">A−</span></button>
        <button class="fspct" id="fsPct" title="点一下回到 100%">110%</button>
        <button id="fsPlus" title="字号大一档" aria-label="字号大一档"><span class="fsicon">A+</span></button>
      </div>
      <button class="btn-act ic" id="btnTheme" title="切换主题：深色 / 浅色 / 苹果风"><span id="thIc">☾</span></button>
      <button class="btn-act primary" id="btnRefresh">↻ 刷新数据</button>
      <button class="btn-act" id="btnDoctor">环境体检</button>
      <button class="btn-act src" id="btnSrc" title="读不读 QQ / 微信、读哪个号，都在这里改">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
             stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <ellipse cx="12" cy="5.5" rx="7.5" ry="2.8"/>
          <path d="M4.5 5.5v6c0 1.55 3.36 2.8 7.5 2.8s7.5-1.25 7.5-2.8v-6"/>
          <path d="M4.5 11.5v6c0 1.55 3.36 2.8 7.5 2.8s7.5-1.25 7.5-2.8v-6"/>
        </svg>
        数据源</button>
    </div>
  </div>
  <div class="stats">
    <div class="stat"><b id="visibleTotal">%%TOTAL%%</b><span>@所有人 消息</span></div>
    <div class="stat"><b>%%GN%%</b><span>有喊话的群</span></div>
    <div class="stat click" id="stSoon" title="点一下：只看带截止时间的"><b style="color:var(--hot)">%%SOON%%</b><span>14 天内到期</span></div>
    <div class="stat click" id="stDone" title="点一下：显示 / 收起已完成的条目"><b id="doneN" style="color:var(--ok)">0</b><span id="doneLbl">已完成</span></div>
  </div>
  <div class="bar">
    <input type="search" id="q" placeholder="搜内容 / 发件人 / 群名，空格分隔多个词">
    <select id="gsel"><option value="">全部群</option></select>
    <label class="chk"><input type="checkbox" id="onlyTodo"> 只看带截止时间的</label>
    <label class="chk"><input type="checkbox" id="showArchive"> 含过期及缺正文</label>
    <button id="lastRefresh" hidden>上次刷新日志</button>
    <label class="chk"><input type="checkbox" id="hideDone"> 隐藏已完成</label>
    <span class="saver" id="saver">状态检测中…</span>
    <details class="mutedbox" id="mutedBox">
      <summary>已取消关注 <b id="muteN">0</b> 个群</summary>
      <div class="mutedpanel" id="mutedList"></div>
    </details>
    <button class="btn-reset" id="resetDone">重置已完成</button>
  </div>
  </div>
</header>
<div class="warn" id="warn" style="display:none">
  <b>⚠️ 这个环境存不住「已完成」标记</b>（浏览器禁止沙箱页面写本地存储），刷新就会丢。<br>
  请关掉预览，直接双击打开 <code>%%BOARDFILE%%</code>，在正常浏览器窗口里标记就能记住。
</div>
<main>
  <div class="cols">
    <section class="col" id="colQQ">
      <div class="col-h"><span class="msrc bqq">QQ</span><span class="ttl">QQ 群</span>
        <span class="offtag" id="offQQ" style="display:none">读取已关闭</span>
        <span class="n" id="nQQ"></span></div>
      <div class="cards" id="soonQQ"></div>
      <div id="listQQ"></div>
    </section>
    <section class="col" id="colWX">
      <div class="col-h"><span class="msrc bwx">微信</span><span class="ttl">微信群</span>
        <span class="offtag" id="offWX" style="display:none">读取已关闭</span>
        <span class="n" id="nWX"></span></div>
      <div class="cards" id="soonWX"></div>
      <div id="listWX"></div>
    </section>
  </div>
</main>

<footer class="foot" id="foot">
  <span>数据只在你本机 · 关掉这个页面不会停服务 ·
    <button class="ver" id="verBtn" title="看看最近改了什么">v%%VERSION%%</button></span>
  <span class="sp">|</span>
  <a id="btnQuit">停止看板服务</a>
</footer>

<div class="modal" id="srcModal">
  <div class="mbox">
    <div class="mh"><b id="srcTitle">数据源</b><span id="srcClose">✕</span></div>
    <div class="mb">
      <div class="srchint" id="srcHint" style="display:none"></div>

      <div class="srcblk" id="blkQQ">
        <div class="sh">
          <label class="sw"><input type="checkbox" id="qqOn"><i></i></label>
          <b>QQ 群</b>
          <span class="st" id="qqSt">已开启</span>
        </div>
        <div class="risk">
          <div class="rh">⚠ 开之前先看完这段</div>
          <div class="rb">QQ 这路是让 NapCat 用你的账号读本机消息，<b>不是官方接入</b>。
            被腾讯判定「登录环境异常」、限制登录的风险是真实存在的。</div>
          <div class="rh2">万一被限制了 —— 别去走官方申诉</div>
          <div class="rb">官方申诉流程长、成功率低，不建议在那儿耗。直接拿手机在应用商店搜
            <b>「国家网络身份认证」</b>，装公安部那个 App，按提示刷身份证 + 人脸申领网号/网证，
            做完核验再登录，一般当天就解开。</div>
          <div class="rb2">只从应用商店装：App Store、华为、小米、vivo、荣耀、应用宝。
            别人发的下载链接不要点，「代办解封」一律是诈骗。</div>
        </div>
        <div class="desc">关掉就完全不碰 QQ —— 不启动 NapCat、不拉起 QQ 进程。<b>默认是关的</b>，要用再打开。</div>
        <div class="fld">
          <label>QQ 程序</label>
          <select id="qqExe"></select>
          <button class="pick" id="qqExePick" title="手动选 QQ.exe">选…</button>
        </div>
        <div class="fld">
          <label>用哪个号</label>
          <select id="qqUin"></select>
        </div>
      </div>

      <div class="srcblk" id="blkWX">
        <div class="sh">
          <label class="sw"><input type="checkbox" id="wxOn"><i></i></label>
          <b>微信</b>
          <span class="st" id="wxSt">已开启</span>
        </div>
        <div class="desc">直接从本机微信数据库解密读群消息，不登录第三方、不走网络。</div>
        <div class="fld">
          <label>用哪个号</label>
          <select id="wxDir"></select>
          <button class="pick" id="wxDirPick" title="手动选数据目录">选…</button>
        </div>
        <div class="fld">
          <label>实际路径</label>
          <input type="text" id="wxPathShow" readonly placeholder="（还没选）">
        </div>
      </div>

      <div class="srcmsg" id="srcMsg"></div>
      <div id="srcTip" style="font-size:calc(11.5px*var(--fscale));color:var(--tx2);line-height:1.7;margin-top:4px">
        改完点「保存」，再点一次 <b>↻ 刷新数据</b> 才会按新设置去读。<br>
        这些设置写在本机 <code>config.json</code> 里，不上传。
      </div>
    </div>
    <div class="mf">
      <a href="#" id="srcOpenCfg" style="display:none"></a>
      <button class="ub-btn" id="srcCancel">取消</button>
      <button class="ub-btn primary" id="srcSave">保存</button>
    </div>
  </div>
</div>

<div class="modal" id="updModal">
  <div class="mbox">
    <div class="mh"><b id="updTitle">更新内容</b><span id="updClose">✕</span></div>
    <div class="mb" id="updList"></div>
    <div class="mf">
      <a id="updGit" target="_blank" rel="noopener">在 GitHub 上看 →</a>
      <button class="ub-btn primary" id="updGo2">立即更新</button>
    </div>
  </div>
</div>

<div class="console" id="console">
  <div class="ch"><span class="dot" id="cDot"></span><span id="cTitle">输出</span>
    <span class="x" id="cClose">✕</span></div>
  <div class="cbody" id="cBody"></div>
</div>
<script>
const DATA = %%DATA%%;
/* 页面上真实存在的 id。用来回答「标记了几条、其中几条已经过期看不到了」 */
const DATA_IDS = new Set(DATA.map(r => r.i));
const GROUPS = %%GROUPSJSON%%;
const SHADOW = %%SHADOW%%;
const SRCOFF = %%SRCOFF%%;
const SERVED = %%SERVED%%;
const DEMO = %%DEMO%%;
const CUR_DAYS = %%DAYSN%%;          // 当前「近 N 天」，改之前先记着，改失败要还原
const KEY = 'qq_at_done_v3';
const CKEY = 'qad3';

const q = document.getElementById('q');
const gsel = document.getElementById('gsel');
const onlyTodo = document.getElementById('onlyTodo');
const showArchive = document.getElementById('showArchive');
showArchive.addEventListener('change', () => { savePrefs(); render(); });
const hideDone = document.getElementById('hideDone');
const doneN = document.getElementById('doneN');
const doneLbl = document.getElementById('doneLbl');
const btnTheme = document.getElementById('btnTheme');
const thIc = document.getElementById('thIc');
const saver = document.getElementById('saver');

/* ---------- 状态存储：localStorage ∪ cookie ---------- */
let lsOK = false, ckOK = false;
try {
  const p = '__probe_' + Date.now();
  localStorage.setItem(p, '1'); localStorage.removeItem(p);
  lsOK = true;
} catch (e) {}

function readCookie() {
  const m = document.cookie.match(/(?:^|;\\s*)qad3=([^;]*)/);
  if (!m) return [];
  try { return JSON.parse(decodeURIComponent(m[1])) || []; } catch (e) { return []; }
}
function writeCookie(ids) {
  try {
    const v = encodeURIComponent(JSON.stringify(ids));
    if (v.length > 3500) return false;            // 超长就不写，避免浏览器截断
    document.cookie = CKEY + '=' + v + ';path=/;max-age=63072000;SameSite=Lax';
    return document.cookie.indexOf(CKEY + '=') !== -1;
  } catch (e) { return false; }
}

/* ---------- 界面偏好：隐藏已完成 / 只看带日期的 ----------
   这两项是"设一次就一直这样"的东西，刷新、重开、换端口都得记住。
   cookie 走 path=/ 在整台机器上共享（预览面板换随机端口也不会丢），
   localStorage 有就用它的（更及时），两边都写。 */
const PKEY = 'qad_prefs_v1';
function readPrefs() {
  let o = {};
  try { o = JSON.parse(localStorage.getItem(PKEY) || '{}') || {}; } catch (e) {}
  const m = document.cookie.match(/(?:^|;\\s*)qadp=([^;]*)/);
  if (m) {
    try { o = Object.assign(JSON.parse(decodeURIComponent(m[1])) || {}, o); } catch (e) {}
  }
  return o;
}
function savePrefs() {
  const s = JSON.stringify({
    showArchive: showArchive.checked, hideDone: hideDone.checked, onlyTodo: onlyTodo.checked, theme: themeNow(), fs: FS
  });
  try { localStorage.setItem(PKEY, s); } catch (e) {}
  try {
    document.cookie = 'qadp=' + encodeURIComponent(s) + ';path=/;max-age=63072000;SameSite=Lax';
  } catch (e) {}
}
const PREF = readPrefs();
/* 默认：隐藏已完成 = 勾上（标完就不想再看见它），只看带日期的 = 不勾 */
showArchive.checked = !!PREF.showArchive;
hideDone.checked = PREF.hideDone === undefined ? true : !!PREF.hideDone;
onlyTodo.checked = !!PREF.onlyTodo;

/* ---------- 字号：档位固定，改了就生效，和主题存在同一份偏好里 ----------
   只改 --fscale 一个变量：所有 font-size 都是 calc(NNpx*var(--fscale))，
   按钮高度、卡片最小宽、两栏的最小宽度也都乘它 —— 所以放大的是"整套排版"，
   不会出现字顶着卡片边、或者两栏挤成一团。 */
const FS_STEPS = [0.95, 1, 1.1, 1.2, 1.3, 1.4];
const FS_DEFAULT = 1.1;
const fsBox = document.getElementById('fsBox');
const fsMinus = document.getElementById('fsMinus');
const fsPct = document.getElementById('fsPct');
const fsPlus = document.getElementById('fsPlus');
let FS = FS_STEPS.filter(v => Math.abs(v - (PREF.fs || 0)) < 0.001)[0] || FS_DEFAULT;
function fsApply() {
  document.documentElement.style.setProperty('--fscale', String(FS));
  fsPct.textContent = Math.round(FS * 100) + '%';
  fsMinus.disabled = FS <= FS_STEPS[0] + 1e-6;
  fsPlus.disabled = FS >= FS_STEPS[FS_STEPS.length - 1] - 1e-6;
  fsBox.title = '当前 ' + Math.round(FS * 100) + '% —— A− 调小、A+ 调大，点中间的百分比回到 100%';
}
function fsStep(d) {
  const i = FS_STEPS.findIndex(v => Math.abs(v - FS) < 0.001);
  const nx = FS_STEPS[Math.max(0, Math.min(FS_STEPS.length - 1, i + d))];
  if (Math.abs(nx - FS) < 0.001) return;
  FS = nx;
  fsApply();
  savePrefs();
}
fsApply();
fsMinus.onclick = () => fsStep(-1);
fsPlus.onclick = () => fsStep(1);
fsPct.onclick = () => { if (Math.abs(FS - 1) > 0.001) { FS = 1; fsApply(); savePrefs(); } };

/* ---------- 主题：深色为默认，浅色存进同一份偏好 ----------
   <head> 里那段内联脚本已经把 data-theme 定好了（防首屏闪白），
   这里只负责按钮图标与状态同步。 */
const THEMES = ['dark', 'light', 'apple'];
const THEME_META = {
  dark:  { ic: '☾', name: '深色' },
  light: { ic: '☀', name: '浅色' },
  apple: { ic: '⌘', name: '苹果风' }
};
function themeNow() {
  const t = document.documentElement.getAttribute('data-theme');
  return THEMES.indexOf(t) >= 0 ? t : 'dark';
}
function paintTheme() {
  const t = themeNow(), nx = THEMES[(THEMES.indexOf(t) + 1) % THEMES.length];
  thIc.textContent = THEME_META[t].ic;
  btnTheme.title = '当前' + THEME_META[t].name + ' —— 点一下换' + THEME_META[nx].name;
  btnTheme.setAttribute('aria-label', btnTheme.title);
}
function setTheme(t) {
  if (t === 'dark') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.setAttribute('data-theme', THEMES.indexOf(t) >= 0 ? t : 'dark');
  paintTheme();
}
/* 偏好里存了主题、但 <head> 没读到（极端情况：storage 被清了一半）→ 补一次 */
if (PREF.theme && THEMES.indexOf(PREF.theme) >= 0) setTheme(PREF.theme);
paintTheme();
btnTheme.onclick = () => {
  const i = THEMES.indexOf(themeNow());
  setTheme(THEMES[(i + 1) % THEMES.length]);
  savePrefs();
};

/* ---------- 「近 N 天」可改 ----------
   天数决定服务端筛哪一段数据（不是纯前端过滤 —— 超出范围的行服务端根本没发下来），
   所以改完必须存进 config.json 再整页重取，不能只在前端改个数字。 */
const daysIn = document.getElementById('daysIn');
if (daysIn) {
  if (!SERVED || DEMO) {
    /* 直接双击 html 打开的，或者在看示例：没有服务可以改配置，别让人白改一场 */
    daysIn.disabled = true;
    daysIn.title = DEMO ? '示例数据固定最近 30 天' : '要改天数，请用「启动看板.cmd」打开';
  } else {
    daysIn.addEventListener('change', () => {
      let n = parseInt(daysIn.value, 10);
      if (!isFinite(n) || n < 1) n = 1;
      if (n > 365) n = 365;
      daysIn.value = n;
      if (n === CUR_DAYS) return;
      daysIn.disabled = true;
      fetch('/api/days', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ days: n })
      }).then(r => r.json()).then(d => {
        if (d && d.ok) { location.reload(); return; }
        throw new Error((d && d.error) || '服务没接受');
      }).catch(e => {
        daysIn.disabled = false;
        daysIn.value = CUR_DAYS;
        alert('天数没改成：' + e.message);
      });
    });
  }
}

/* 初始状态由服务端直接注入，不用异步拉取，页面不闪 */
let done = new Set(%%DONE%% || []);
let muted = new Map();
(%%MUTED%% || []).forEach(m => muted.set(m.src + '|' + m.gid, m));

/* 群抽屉的展开状态。<details open> 是模板里算出来的，而「标记完成」会全量重画列表
   （innerHTML 重建），算出来的结果跟眼前的不一样 —— 于是点一下完成，用户正看着的
   那个群就塌了，还得再点开一次。这里按「源|群号」记住用户手动开/关过的群，
   重画时以它为准。只记手动操作，不记自动展开：否则搜索一次就把全部群钉成常开。 */
let openMem = new Map();

/* 服务在跑的时候，data/board_state.json 就是唯一真相，不再合并浏览器里的旧标记
   —— 否则「重置已完成」清完，本机残留的 id 又会被合回来，标过的条目反而一直显示成划掉。 */
if (!SERVED) {
  if (lsOK) {
    try { (JSON.parse(localStorage.getItem(KEY) || '[]') || []).forEach(x => done.add(x)); } catch (e) {}
  }
  readCookie().forEach(x => done.add(x));
}
ckOK = writeCookie([...done]);

function refreshSaver() {
  if (SERVED) {
    saver.className = 'saver ok';
    saver.textContent = '已写入本机文件 · 爬虫会跳过已取消的群';
  } else if (lsOK || ckOK) {
    saver.className = 'saver bad';
    saver.textContent = '仅本浏览器有效 · 取消关注不生效，请用「启动看板.cmd」';
  } else {
    saver.className = 'saver bad';
    saver.textContent = '标记仅本次有效';
    document.getElementById('warn').style.display = 'block';
  }
}
refreshSaver();

function save() {
  const st = { done: [...done], muted: [...muted.values()] };
  if (SERVED) {
    fetch('/api/state', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(st)
    }).catch(() => {});
    return;
  }
  const ids = [...done];
  if (lsOK) { try { localStorage.setItem(KEY, JSON.stringify(ids)); } catch (e) { lsOK = false; } }
  ckOK = writeCookie(ids);
  refreshSaver();
}

/* ---------- 取消关注 ---------- */
function muteGroup(src, gid, name) {
  muted.set(src + '|' + gid, { src: src, gid: gid, name: name });
  save(); render(); renderMuted();
}
function unmuteGroup(k) {
  muted.delete(k);
  save(); render(); renderMuted();
}
function renderMuted() {
  document.getElementById('muteN').textContent = muted.size;
  const box = document.getElementById('mutedList');
  if (!muted.size) {
    box.innerHTML = '<div class="none">还没有取消关注的群</div>';
    return;
  }
  box.innerHTML = [...muted.entries()]
    .sort((a, b) => (a[1].name > b[1].name ? 1 : -1))
    .map(([k, m]) =>
      '<div class="mrow"><span class="msrc ' + (m.src === '微信' ? 'bwx' : 'bqq') + '">' +
        m.src + '</span><span class="mn" title="' + esc(m.name) + '">' + esc(m.name) +
        '</span><button class="btn-back" data-un="' + k + '">恢复</button></div>').join('');
}

Object.keys(GROUPS).sort((a, b) => GROUPS[b].n - GROUPS[a].n).forEach(g => {
  const o = document.createElement('option');
  o.value = g; o.textContent = g + ' (' + GROUPS[g].n + ')' +
    (GROUPS[g].ghost ? ' · 已收起' : '');
  gsel.appendChild(o);
});

const esc = s => String(s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));

function hl(s, qs) {
  let out = esc(s);
  qs.forEach(t => {
    if (!t) return;
    const safe = t.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
    out = out.replace(new RegExp('(' + safe + ')', 'gi'), '<mark>$1</mark>');
  });
  return out;
}

function btnHTML(i) {
  const on = done.has(i);
  return '<button class="btn-done' + (on ? ' on' : '') + '" data-b="' + i + '">' +
         (on ? '✓ 已完成' : '标记完成') + '</button>';
}

function cardHTML(r) {
  const dn = r.n, cls = dn <= 1 ? 'hot' : (dn <= 3 ? 'warn' : '');
  const when = dn === 0 ? '今天' : (dn === 1 ? '明天' : dn + ' 天后');
  const g = r.g || '（群名缺失）';
  const wx = (r.src || 'QQ') === '微信';
  const from = (wx ? '微信群' : 'QQ 群');
  return '<div class="card ' + cls + '">' +
    '<div class="card-h">' +
      '<span class="cfr ' + (wx ? 'bwx' : 'bqq') + '" title="来自' + from + '：' + esc(g) + '">' +
        esc(g) + '</span>' +
      '<span class="badge">' + esc(r.k || '通知') + '</span>' +
      '<span class="dl">' + r.d.slice(5) + ' · ' + when + '</span></div>' +
    '<div class="card-t">' + esc((r.x || r.c || '').slice(0, 260)) + '</div>' +
    '<div class="card-f"><span class="who" title="' + from + ' · ' + esc(g) +
      ' · 发送人：' + esc(r.s || '未知') + '">' + esc(r.s || '未署名') + '</span>' +
      btnHTML(r.i) + '</div></div>';
}

function groupHTML(g, rs, qs) {
  const last = rs.reduce((m, r) => r.t > m ? r.t : m, '');
  const src = rs[0].src || 'QQ', gid = rs[0].gid || '';
  const k = src + '|' + gid;
  // 「隐藏已完成」不再参与这里的判断 —— 它现在默认就是勾上的，
  // 算进来的话每张卡都会默认展开，页面长得没法看。
  // 反过来说：用户主动取消勾选（要看已完成的），就顺手展开，别再让他一个个点开找。
  // 后一条是「筛选条件让人必须看见」的情形，优先于手动记忆；默认浏览状态下则听用户的。
  const must = !!(qs.length || onlyTodo.checked || gsel.value || !hideDone.checked);
  const open = (must || openMem.get(k) === true) ? ' open' : '';
  const body = rs.map(r => {
    const main = r.x || r.c || '@所有人（未找到关联正文）';
    const extra = (r.x && r.c)
      ? '<div class="msg-c">↑ 上下文：' + hl(r.c, qs) + '<span>' + esc(r.cf) + '</span></div>'
      : ((!r.x && r.c) ? '<div class="msg-cf">↑ 这条只发了 @所有人，正文取自上下文 · ' +
                          esc(r.cf) + '</div>' : '');
    return '<div class="msg' + (done.has(r.i) ? ' done' : '') + '">' +
      '<div class="msg-h"><b>' + esc(r.s || '未知') + '</b><span>' + r.t + '</span>' +
        '<span class="tag">' + r.k + '</span>' +
        (r.d ? '<span class="dtag">截止 ' + r.d + (r.n < 0 ? ' · 已过期' : '') + '</span>' : '') +
        btnHTML(r.i) + '</div>' +
      '<div class="msg-x">' + hl(main, qs) + '</div>' + extra + '</div>';
  }).join('');
  return '<details class="grp" data-k="' + esc(k) + '"' + open + '><summary>' +
    '<span class="gname">' + esc(g) + '</span>' +
    '<span class="gmeta">' + rs.length + ' 条 · 最新 ' + last.slice(0, 10) + '</span>' +
    '<button class="btn-mute" title="取消关注：以后不再扫描这个群" ' +
      'data-src="' + esc(src) + '" data-gid="' + esc(gid) + '" data-name="' + esc(g) + '">✕</button>' +
    '</summary>' + body + '</details>';
}

function ghostHTML(s) {
  const k = (s.src || 'QQ') + '|' + (s.gid || '');
  return '<details class="grp ghost" data-k="' + esc(k) + '"' +
    (openMem.get(k) === true ? ' open' : '') + '><summary>' +
    '<span class="gname">' + esc(s.g) + '</span>' +
    '<span class="gmeta">' + s.n + ' 条已完成 · 已收起</span>' +
    '</summary><div class="ghost-body">' +
    '这个群的 @所有人 <b>' + s.n + ' 条</b>已经标记成「完成」，所以不再列出来（群还在，不用慌）。' +
    '想找回来：点上方「重置已完成」，再点一次「刷新数据」。</div></details>';
}

const SUF = { 'QQ': 'QQ', '微信': 'WX' };

function renderCol(src, qs, gv, ot, hd) {
  const sfx = SUF[src] || src;
  const rows = DATA.filter(r => (r.src || 'QQ') === src)
    .filter(r => !muted.has(src + '|' + r.gid))
    .filter(r => {
      if (!showArchive.checked && (r.bare || r.n < 0)) return false;
      if (gv && r.g !== gv) return false;
      if (ot && !r.d) return false;
      if (hd && done.has(r.i)) return false;
      if (qs.length) {
        const hay = (r.x + ' ' + (r.c || '') + ' ' + r.s + ' ' + r.g + ' ' + r.k).toLowerCase();
        if (!qs.every(t => hay.includes(t))) return false;
      }
      return true;
    });

  const soon = rows.filter(r => r.n !== null && r.n >= 0 && r.n <= 14)
    .sort((a, b) => (a.d < b.d ? -1 : a.d > b.d ? 1 : (a.t < b.t ? -1 : 1)));
  const buckets = new Map();
  for (const r of rows) {
    if (!buckets.has(r.g)) buckets.set(r.g, []);
    buckets.get(r.g).push(r);
  }
  const order = [...buckets.keys()].sort((a, b) => buckets.get(b).length - buckets.get(a).length);

  /* 空壳群：整群都被「已完成」收起来了。群得留着，不然看板上就是"群怎么少了"。
     但这一侧读取关着的时候不画 —— 一个已经不读的源还挂着「N 条已完成」的卡片很费解。 */
  const offSide = !!SRCOFF[src === 'QQ' ? 'qq' : 'wechat'];
  const ghosts = offSide ? [] : SHADOW.filter(s => (s.src || 'QQ') === src)
    .filter(s => !muted.has(src + '|' + s.gid))
    .filter(s => !gv || s.g === gv)
    .filter(s => {
      if (ot) return false;                     // 只看带截止时间的，空壳没意义
      if (!qs.length) return true;
      const hay = (s.g || '').toLowerCase();
      return qs.every(t => hay.includes(t));
    })
    .map(ghostHTML);

  const nGrp = order.length + ghosts.length;
  /* 这一侧到底有没有数据、有没有被"已完成"全挡住的 —— 空列时说哪句话取决于这个 */
  const sideAll = DATA.some(r => (r.src || 'QQ') === src);
  const sideVis = DATA.some(r => (r.src || 'QQ') === src && (!hd || !done.has(r.i)));
  document.getElementById('soon' + sfx).innerHTML =
    soon.length ? soon.map(cardHTML).join('') : '';
  document.getElementById('list' + sfx).innerHTML = nGrp
    ? order.map(g => groupHTML(g, buckets.get(g), qs)).join('') + ghosts.join('')
    : '<div class="col-none">' + (
        SRCOFF[src === 'QQ' ? 'qq' : 'wechat']
          ? '这一路的读取是关着的 —— 点顶上的「数据源」可以打开，开之前先看一眼那段风险说明'
        : (sideAll && !sideVis)
          ? '这一侧都标记成「完成」了 —— 取消勾选「隐藏已完成」（或点上面的数字卡）就回来了'
        : sideAll ? '没有匹配的记录'
        : (SERVED ? '还没有数据 —— 点右上角「刷新数据」抓一次'
                  : '还没有数据 —— 双击「启动看板.cmd」后点「刷新数据」')
      ) + '</div>';

  const nEl = document.getElementById('n' + sfx);
  nEl.textContent = rows.length + ' 条 · ' + nGrp + ' 群' +
                    (soon.length ? ' · ' + soon.length + ' 条临近截止' : '');
  return rows.length;
}

function render() {
  const qs = q.value.trim().toLowerCase().split(/\\s+/).filter(Boolean);
  const gv = gsel.value, ot = onlyTodo.checked, hd = hideDone.checked;
  renderCol('QQ', qs, gv, ot, hd);
  renderCol('微信', qs, gv, ot, hd);
  /* 标记过的都算「已完成」，哪怕它已经被收起来 */
  document.getElementById('visibleTotal').textContent = document.querySelectorAll('.grp .msg').length;
  doneN.textContent = done.size;
  doneLbl.textContent = done.size ? (hd ? '已完成 · 已收起' : '已完成 · 显示中') : '已完成';
  /* 「42 已完成」但点开只看见 37 条，会像丢数据 —— 差额是已经过期 / 超出近 N 天的，
     本来就不在看板上。说清楚，省得再来问一次。 */
  if (!done.size) return;
  const stale = [...done].filter(i => !DATA_IDS.has(i)).length;
  document.getElementById('stDone').title = '点一下：显示 / 收起已完成的条目' +
    (stale ? '（其中 ' + stale + ' 条已过期或超出近 ' + CUR_DAYS + ' 天，看板上本来就不显示）' : '');
}

/* 手动开/关过哪个群，记下来。toggle 不冒泡，所以走捕获阶段 —— 捕获是从上往下走，
   不冒泡的事件同样能收到。 */
document.addEventListener('toggle', e => {
  const d = e.target;
  if (!d || d.tagName !== 'DETAILS' || !d.classList.contains('grp')) return;
  const k = d.dataset.k;
  if (k) openMem.set(k, !!d.open);
}, true);

document.addEventListener('click', e => {
  const mb = e.target.closest('.btn-mute');
  if (mb) {
    e.preventDefault(); e.stopPropagation();
    const name = mb.dataset.name, src = mb.dataset.src, gid = mb.dataset.gid;
    const tip = SERVED ? '' : '⚠️ 当前是直接打开的网页文件，这里取消关注只影响显示，\\n不会让爬虫跳过。要真正生效请用「启动看板.cmd」打开。\\n\\n';
    if (confirm(tip + '取消关注「' + name + '」？\\n\\n以后不再扫描这个群，看板上也不再显示它。\\n随时可以在「已取消关注」里恢复。')) {
      muteGroup(src, gid, name);
    }
    return;
  }
  const bk = e.target.closest('.btn-back');
  if (bk) {
    e.preventDefault(); e.stopPropagation();
    unmuteGroup(bk.dataset.un);
    return;
  }
  const b = e.target.closest('.btn-done');
  if (!b) return;
  e.preventDefault();
  const i = b.dataset.b;
  if (done.has(i)) done.delete(i); else done.add(i);
  save();
  render();
});

document.getElementById('resetDone').addEventListener('click', () => {
  if (!done.size) return;
  if (!confirm('清除全部 ' + done.size + ' 条「已完成」标记？\\n\\n清完点「刷新数据」，它们会重新出现在看板上。')) return;
  done.clear(); save(); render();
});

q.addEventListener('input', render);
gsel.addEventListener('change', render);
onlyTodo.addEventListener('change', () => { savePrefs(); render(); });
hideDone.addEventListener('change', () => { savePrefs(); render(); });

/* 顶上两张数字卡直接当开关用：点「已完成」收起 / 放开，点「14 天内到期」只看带日期的 */
document.getElementById('stDone').onclick = () => {
  hideDone.checked = !hideDone.checked; savePrefs(); render();
};
document.getElementById('stSoon').onclick = () => {
  onlyTodo.checked = !onlyTodo.checked; savePrefs(); render();
};
renderMuted();
render();

// ================= 服务端动作：刷新 / 体检 / 安装依赖 =================
const btnRefresh = document.getElementById('btnRefresh');
const btnDoctor = document.getElementById('btnDoctor');
const acts = document.getElementById('acts');
const con = document.getElementById('console');
const cBody = document.getElementById('cBody');
const cDot = document.getElementById('cDot');
const cTitle = document.getElementById('cTitle');
document.getElementById('cClose').onclick = () => con.classList.remove('show');

const lastRefresh = document.getElementById('lastRefresh');
function loadRefreshLog() {
  try {
    const saved = JSON.parse(sessionStorage.getItem('lastRefresh'));
    if (!saved) return;
    lastRefresh.hidden = false;
    lastRefresh.textContent = saved.failed ? '上次刷新有异常 · 查看日志' : '上次刷新日志';
    lastRefresh.onclick = () => {
      conClear();
      conLine(saved.log);
      conShow(saved.title, false);
    };
  } catch {}
}
loadRefreshLog();
let pollTimer = null;
let closeRefresh = null;
function finishRefresh(title, failed, reload) {
  conShow(title, false);
  try {
    sessionStorage.setItem('lastRefresh', JSON.stringify({title, failed, log: cBody.innerText}));
    loadRefreshLog();
  } catch {}
  closeRefresh = setTimeout(() => {
    con.classList.remove('show');
    if (reload) location.reload();
  }, failed ? 2500 : 700);
}

function conShow(title, running) {
  clearTimeout(closeRefresh);
  cTitle.textContent = title;
  cDot.className = 'dot' + (running ? ' run' : '');
  con.classList.add('show');
}
function conClear() { cBody.textContent = ''; }
function conLine(text, color) {
  const sp = document.createElement('span');
  sp.textContent = text;
  if (color) sp.style.color = color;
  cBody.appendChild(sp);
  cBody.scrollTop = cBody.scrollHeight;
  return sp;
}

function pollRefresh() {
  fetch('/api/refresh').then(r => r.json()).then(s => {
    conClear();
    s.lines.forEach(l => {
      let c = '';
      if (l.indexOf('返回') >= 0 || l.indexOf('出错') >= 0 || l.indexOf('失败') >= 0) c = '#fca5a5';
      else if (l.indexOf('完成') >= 0 || l.indexOf('OK') >= 0) c = '#86efac';
      else if (l.indexOf('──') >= 0) c = '#93c5fd';
      conLine(l, c);
    });
    if (s.running) {
      conShow('刷新中… ' + s.elapsed + ' 秒', true);
      pollTimer = setTimeout(pollRefresh, 800);
      return;
    }
    btnRefresh.disabled = false;
    btnRefresh.textContent = '↻ 刷新数据';
    const failed = s.rc !== 0 || s.lines.some(l => l.includes('抓取不完整') || /解析失败 [1-9]/.test(l));
    finishRefresh(failed ? '刷新有异常，可查看上次刷新日志' : '刷新完成', failed, s.rc === 0 || s.rebuilt);
  }).catch(refreshUnavailable);
}

function refreshUnavailable() {
  btnRefresh.disabled = false;
  btnRefresh.textContent = '↻ 刷新数据';
  finishRefresh('无法连接刷新服务，请检查看板服务是否运行', true, false);
}

btnRefresh.onclick = () => {
  clearTimeout(pollTimer);
  btnRefresh.disabled = true;
  btnRefresh.textContent = '刷新中…';
  conClear();
  conShow('准备刷新…', true);
  fetch('/api/refresh', { method: 'POST' }).then(r => r.json()).then(() => {
    pollRefresh();
  }).catch(refreshUnavailable);
};



function renderDoctor(d) {
  conClear();
  d.checks.forEach(c => {
    const mark = c.ok ? '✓ ' : (c.level === 'fail' ? '✕ ' : '! ');
    conLine(mark + c.name + '　' + c.detail,
            c.ok ? '#86efac' : (c.level === 'fail' ? '#fca5a5' : '#fcd34d'));
    if (!c.ok && c.fix === 'napcat') addNapcatFix();
  });
  if (d.checks.some(c => !c.ok && c.fix === 'deps')) {
    const sp = conLine('→ 点这里安装 / 修复依赖', '#7dd3fc');
    sp.style.cursor = 'pointer';
    sp.style.textDecoration = 'underline';
    sp.onclick = () => {
      sp.textContent = '正在安装，请稍候…';
      fetch('/api/install', { method: 'POST' }).then(r => r.json()).then(x => {
        sp.textContent = x.ok ? '安装完成，再点「环境体检」复查一次' : '安装失败，输出见下';
        if (x.output) conLine(x.output, '#94a3b8');
      });
    };
  }
  conShow(d.ok ? '体检通过' : ('有 ' + d.fails + ' 项待处理'), false);
}

// NapCat 一键下载：POST 起任务，GET 轮询进度，装完自动复查体检
let napTimer = null;

function addNapcatFix() {
  /* 上游 2026-11-12 终止后，这个按钮基本只会立刻失败。留着是因为：万一哪天有镜像，
     或者别人接手的地址还能下，点一下仍然是条路；失败时会把"上游停了"说清楚。 */
  const sp = conLine('   ⬇ 换成 SnowCat 才是正路；想试试还能不能下到旧包点这里（多半会失败）', '#7dd3fc');
  sp.style.cursor = 'pointer';
  sp.style.textDecoration = 'underline';
  sp.onclick = () => {
    if (napTimer) return;
    sp.textContent = '   正在连接 GitHub…';
    sp.style.cursor = 'default';
    sp.style.textDecoration = 'none';
    fetch('/api/napcat', { method: 'POST' }).then(r => r.json()).then(x => {
      if (!x.ok) conLine('   已经有一个下载在跑了，等它结束。', '#fcd34d');
      pollNapcat();
      napTimer = setInterval(pollNapcat, 800);
    }).catch(() => conLine('   接口调不通（是不是直接双击打开了 html？）', '#fca5a5'));
  };
}

function pollNapcat() {
  fetch('/api/napcat').then(r => r.json()).then(s => {
    conClear();
    s.lines.forEach(l => {
      let c = '#cbd5e1';
      if (l.indexOf('失败') >= 0) c = '#fca5a5';
      else if (l.indexOf('完成') >= 0 || l.indexOf('就绪') >= 0) c = '#86efac';
      else if (l.indexOf('版本') >= 0) c = '#93c5fd';
      conLine('   ' + l, c);
    });
    if (s.running) { conShow('正在下载 NapCat…', true); return; }
    if (napTimer) { clearInterval(napTimer); napTimer = null; }
    if (s.ok) {
      conShow('NapCat 装好了，复查中…', false);
      setTimeout(() => {
        fetch('/api/doctor').then(r => r.json()).then(renderDoctor).catch(() => {});
      }, 500);
    } else {
      conShow('NapCat 下载失败', false);
      /* 上游 2026-11-12 终止了，release 全撤 —— 别再指人去那个已经没有东西的页面。 */
      conLine('   这个通道的上游已经停了，下不到新包。真要修 QQ 那一路，', '#7dd3fc');
      conLine('   改成 SnowCat：在 config.json 里填上 qq.snowcat_dir（见 README 那一节）。', '#7dd3fc');
      conLine('   微信不受影响，照常用。', '#7dd3fc');
    }
  }).catch(() => { if (napTimer) { clearInterval(napTimer); napTimer = null; } });
}

btnDoctor.onclick = () => {
  conShow('体检中…', true);
  fetch('/api/doctor').then(r => r.json()).then(renderDoctor)
    .catch(() => conShow('体检接口不可用（是不是直接双击打开了 html？）', false));
};

/* 「看示例」不再占顶栏一个按钮：示例数据混在真实看板里最容易被当成真数据，
   而且第一次装好已经会弹「数据源」面板、空列表也有指路，不需要它来救场。
   想看还是能看：地址后面加 ?demo=1。示例模式里给一个明显的退出口。 */
if (DEMO && acts) {
  const b = document.createElement('button');
  b.className = 'btn-act';
  b.textContent = '退出示例';
  b.onclick = () => { location.href = '/'; };
  acts.appendChild(b);
}

if (!SERVED) {
  acts.style.display = 'none';
} else {
  const foot = document.getElementById('foot');
  const btnQuit = document.getElementById('btnQuit');
  foot.style.display = 'flex';
  btnQuit.onclick = () => {
    if (!confirm('停掉之后这个页面就打不开了，下次双击「启动看板.cmd」重新开。确定要停？')) return;
    btnQuit.textContent = '正在停止…';
    fetch('/api/quit', { method: 'POST' }).then(() => {
      document.body.innerHTML = '<div class=bye>看板服务已停止' +
        '<span>这个页面可以关掉，下次双击「启动看板.cmd」再开。</span></div>';
    }).catch(() => {
      btnQuit.textContent = '停止看板服务';
      conShow('停不掉 —— 服务可能已经不在跑了', false);
    });
  };
  // 第一次打开先自查一遍，有问题直接把面板弹出来
  fetch('/api/doctor').then(r => r.json()).then(d => {
    if (!d.ok) renderDoctor(d);
  }).catch(() => {});
}

/* ---------- 数据源面板（QQ / 微信 开关 + 位置 + 多账号） ---------- */
const srcModal = document.getElementById('srcModal');
const srcHint = document.getElementById('srcHint');
const srcMsg = document.getElementById('srcMsg');
const qqOn = document.getElementById('qqOn');
const wxOn = document.getElementById('wxOn');
const qqSt = document.getElementById('qqSt');
const wxSt = document.getElementById('wxSt');
const qqExe = document.getElementById('qqExe');
const qqUin = document.getElementById('qqUin');
const wxDir = document.getElementById('wxDir');
const wxPathShow = document.getElementById('wxPathShow');
let SRC = null;

/* 第一次用：配置里还没有过任何人的选择时，页面一打开就把面板弹出来。
   选完点「保存」，面板自己关掉，之后不再弹。 */
let SRC_FIRST = false;

function srcMode() {
  document.getElementById('srcTitle').textContent =
    SRC_FIRST ? '先确认一下数据源' : '数据源';
  document.getElementById('srcCancel').style.display = SRC_FIRST ? 'none' : '';
  document.getElementById('srcTip').innerHTML = SRC_FIRST
    ? '第一次用，确认完点 <b>保存</b> —— 存完这个面板会自己关掉，' +
      '再点右上角 <b>↻ 刷新数据</b> 抓第一次。'
    : '改完点「保存」，再点一次 <b>↻ 刷新数据</b> 才会按新设置去读。<br>' +
      '这些设置写在本机 <code>config.json</code> 里，不上传。';
}

function srcOpen(on) {
  srcModal.classList.toggle('show', !!on);
  if (on) { srcMsg.className = 'srcmsg'; srcLoad(); }
  // 首次面板被手动关掉：同一个标签页里别再弹，不然每次刷新都糊一脸
  else if (SRC_FIRST) {
    try { sessionStorage.setItem('srcdismiss', '1'); } catch (e) {}
  }
}

function srcMsgShow(text, kind) {
  srcMsg.textContent = text;
  srcMsg.className = 'srcmsg show ' + (kind || 'ok');
}

function srcSt(blk, sw, lab) {
  document.getElementById(blk).classList.toggle('off', !sw.checked);
  lab.textContent = sw.checked ? '已开启' : '已关闭';
}

function opt(v, t, extra) {
  const o = document.createElement('option');
  o.value = v; o.textContent = t;
  if (extra) o.dataset.extra = extra;
  return o;
}

function srcRender(d) {
  SRC = d;

  // 提示（多账号 / 找不到）
  if (d.hints && d.hints.length) {
    srcHint.style.display = 'block';
    srcHint.innerHTML = '<b>需要你确认一下</b>' +
      d.hints.map(h => '<div class="h">' + esc(h) + '</div>').join('');
  } else {
    srcHint.style.display = 'none';
  }

  // QQ 开关
  qqOn.checked = !!d.qq.enabled;
  srcSt('blkQQ', qqOn, qqSt);

  // QQ 程序位置
  qqExe.textContent = '';
  qqExe.appendChild(opt('', '自动找（推荐）'));
  (d.qq.exe_list || []).forEach(p => qqExe.appendChild(opt(p, p)));
  const curExe = d.qq.exe || (d.qq.exe_list || [])[0] || '';
  if (curExe && !(d.qq.exe_list || []).includes(curExe)) qqExe.appendChild(opt(curExe, curExe));
  qqExe.value = curExe;
  document.getElementById('qqExePick').style.display = '';

  // QQ 号（多个也默认选上最近用的那个，不再逼用户选）
  qqUin.textContent = '';
  const uins = d.qq.uin_list || [];
  if (!uins.length) qqUin.appendChild(opt('', '这台机器还没登录过 QQ'));
  uins.forEach(u => qqUin.appendChild(opt(u, u)));
  qqUin.value = d.qq.default || d.qq.uin || (uins[0] || '');

  // 微信开关
  wxOn.checked = !!d.wechat.enabled;
  srcSt('blkWX', wxOn, wxSt);

  // 微信账号
  wxDir.textContent = '';
  const cands = d.wechat.candidates || [];
  if (!cands.length) wxDir.appendChild(opt('', '没找到微信数据目录'));
  cands.forEach(c => wxDir.appendChild(opt(
    c.path,
    c.account + ' · ' + c.db_count + ' 个库 · ' + c.mtime_txt + (c.official ? '' : '（旧位置）')
  )));
  // 默认选上：配置里存的 > 自动探测到的那个。选了就存进 config.json，刷新不会再变
  wxDir.value = d.wechat.default || d.wechat.db_dir || d.wechat.current || '';
  wxPathShow.value = wxDir.value || '';

  SRC_FIRST = !!d.first;
  srcMode();
  srcMsg.className = 'srcmsg';
}

function srcLoad() {
  if (!SERVED) {
    srcMsgShow('这个面板要用服务模式打开才生效 —— 双击「启动看板.cmd」再进来看。', 'err');
    return;
  }
  fetch('/api/sources').then(r => r.json()).then(srcRender)
    .catch(() => srcMsgShow('读不到设置，服务可能刚重启，刷新一下页面。', 'err'));
}

// 手动填路径：浏览器给不了真实路径，只能让人粘
function srcPickPath(kind) {
  const cur = kind === 'exe' ? (qqExe.value || '') : (wxDir.value || wxPathShow.value || '');
  const tip = kind === 'exe'
    ? '把 QQ.exe 的完整路径粘进来。\\n\\n找法：资源管理器里找到 QQ.exe → 按住 Shift 右键 → 「复制文件地址」。'
    : '把微信数据文件夹的完整路径粘进来（里面要有 message 目录）。\\n\\n找法：资源管理器里打开该文件夹 → 点一下地址栏 → Ctrl+C。';
  const v = prompt(tip, cur);
  if (v === null) return;
  const path = v.trim().replace(/^"|"$/g, '');
  if (!path) return;
  if (kind === 'exe') {
    if (!/qq[.]exe$/i.test(path)) {
      srcMsgShow('要的是 QQ.exe 本身，不是文件夹。', 'err');
      return;
    }
    if (![...qqExe.options].some(o => o.value === path)) qqExe.appendChild(opt(path, path));
    qqExe.value = path;
    srcMsgShow('已经填成：' + path + '　记得点保存。', 'ok');
  } else {
    if (![...wxDir.options].some(o => o.value === path)) wxDir.appendChild(opt(path, path));
    wxDir.value = path;
    wxPathShow.value = path;
    srcMsgShow('已经填成：' + path + '　记得点保存。', 'ok');
  }
}

function srcBody() {
  return {
    qq: { enabled: qqOn.checked, uin: qqUin.value || '', exe: qqExe.value || '' },
    wechat: { enabled: wxOn.checked, db_dir: wxDir.value || '' }
  };
}

/* quiet=true 是"改一下就记住"：开关和账号下拉不等人点保存，
   省得下次刷新又变成别的号 —— 但只给一句轻提示，不打断操作 */
function srcSave(quiet) {
  if (!SRC) { srcMsgShow('还没读到当前设置，等一下再点保存。', 'err'); return; }
  const body = srcBody();
  // 只有人点「保存」才算做完首次设置；拨开关走的静默保存不算
  body.setup = !quiet;
  const wasFirst = SRC_FIRST && !quiet;
  if (!body.qq.uin && (SRC.qq.uin_list || []).length) {
    srcMsgShow('QQ 号没选上，重新点一下下拉框。', 'err');
    return;
  }
  const btn = document.getElementById('srcSave');
  if (!quiet) { btn.disabled = true; btn.textContent = '保存中…'; }
  fetch('/api/sources', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  }).then(r => r.json()).then(x => {
    if (!quiet) { btn.disabled = false; btn.textContent = '保存'; }
    if (!x.ok) { srcMsgShow(x.error || '没保存成功', 'err'); return; }
    srcRender(x.info);
    if (wasFirst) {
      /* 首次设置：说一句"存好了，下一步点刷新"，然后面板自己关掉 ——
         用户要的是"选完就完事"，不该再让他自己找 ✕ */
      srcMsgShow('已保存 —— 接着点右上角「↻ 刷新数据」抓第一次', 'ok');
      setTimeout(() => srcOpen(false), 1100);
      return;
    }
    srcMsgShow(quiet
      ? '已记住。点「↻ 刷新数据」按新设置读一次。'
      : '已保存。点右上角「↻ 刷新数据」按新设置读一次，看板上就会跟着变。', 'ok');
  }).catch(() => {
    if (!quiet) { btn.disabled = false; btn.textContent = '保存'; }
    srcMsgShow('保存失败，服务可能已经停了。', 'err');
  });
}

if (document.getElementById('btnSrc')) {
  document.getElementById('btnSrc').onclick = () => srcOpen(true);
  document.getElementById('srcClose').onclick = () => srcOpen(false);
  document.getElementById('srcCancel').onclick = () => srcOpen(false);
  srcModal.onclick = e => { if (e.target === srcModal) srcOpen(false); };
  document.getElementById('srcSave').onclick = () => srcSave(false);
  document.getElementById('qqExePick').onclick = () => srcPickPath('exe');
  document.getElementById('wxDirPick').onclick = () => srcPickPath('dir');
  // 开关和账号：改一下就落盘，下次刷新还是这个
  qqOn.onchange = () => { srcSt('blkQQ', qqOn, qqSt); srcSave(true); };
  wxOn.onchange = () => { srcSt('blkWX', wxOn, wxSt); srcSave(true); };
  qqUin.onchange = () => srcSave(true);
  wxDir.onchange = () => { wxPathShow.value = wxDir.value || ''; srcSave(true); };

  // 列头「读取已关闭」小标签，点一下直接开面板
  const offQQ = document.getElementById('offQQ');
  const offWX = document.getElementById('offWX');
  if (SRCOFF.qq) { offQQ.style.display = ''; offQQ.onclick = () => srcOpen(true); }
  if (SRCOFF.wechat) { offWX.style.display = ''; offWX.onclick = () => srcOpen(true); }
  // 平时不主动弹面板 —— 默认值已经选好，天天弹等于天天问同一句话。
  // 只有"这台机器还没人做过选择"时弹一次，见下面的 srcFirstCheck

  /* 首次使用：一进来就把数据源面板摆出来，选完保存它自己关掉 */
  let srcDismissed = false;
  try { srcDismissed = sessionStorage.getItem('srcdismiss') === '1'; } catch (e) {}
  if (SERVED && !DEMO) {
    fetch('/api/sources').then(r => r.json()).then(d => {
      SRC = d; srcRender(d);
      if (d.first && !srcDismissed) srcOpen(true);
    }).catch(() => {});
  }
}

/* ---------- 更新提示（每天一次心跳，结果由服务端缓存） ---------- */
const updbar = document.getElementById('updbar');
const updModal = document.getElementById('updModal');
const updList = document.getElementById('updList');
let UPD = null, updTimer = null;

function updModalShow(on) { updModal.classList.toggle('show', !!on); }

function updRow(x) {
  /* 首行是标题，正文按行拆成要点 —— 提交说明里那些「- 」开头的行就是改动清单 */
  const body = (x.body || []).filter(l => l && !/^rem |^#/.test(l)).slice(0, 6);
  return '<div class="row"><div class="cd">' + esc(x.date || '') + '</div>' +
    '<div class="cm">' + esc(x.msg || '') +
    (body.length ? '<ul class="pts">' + body.map(l =>
      '<li>' + esc(l.replace(/^[-*·]\\s*/, '')) + '</li>').join('') + '</ul>' : '') +
    '</div></div>';
}

function updRender() {
  if (!UPD) return;
  const has = !!UPD.has_update;
  const diff = has ? (UPD.notes || []) : [];
  /* 有差异列差异；差异拿不到（老缓存 / 老格式）就退到"最近几次改动"。
     弹层最不该出现的东西就是一句「没写提交说明」—— 提交说明一直都有。 */
  const list = diff.length ? diff
    : ((UPD.recent && UPD.recent.length) ? UPD.recent : (UPD.notes || []));
  const n = list.length, fromDiff = diff.length > 0;
  const em = n ? '<em>' + (fromDiff ? n + ' 条改动' : '最近 ' + n + ' 次改动') + '</em>' : '';
  const meta = '<div class="updmeta">' +
    (has
      ? '<b>v' + esc(UPD.version || '') + '</b><span>你的版本</span><i>→</i>' +
        '<b>' + esc(UPD.latest || '') + '</b>' +
        '<span>' + esc(UPD.latest_date || '远端最新') + '</span>'
      : '<b>v' + esc(UPD.version || '') + '</b><span>已经是最新版</span>' +
        (UPD.latest_date ? '<span>最新提交 ' + esc(UPD.latest_date) + '</span>' : '')) +
    em + '</div>';
  updList.innerHTML = meta + (list.map(updRow).join('')
    || '<div class="row"><div class="cm">这次没写提交说明 —— 可以直接更，' +
       '想先看改了什么就点下面「在 GitHub 上看」。</div></div>');
  document.getElementById('updGit').href = UPD.url || '#';
  const ttl = document.getElementById('updTitle');
  if (ttl) ttl.textContent = fromDiff ? '更新内容' : '最近的改动';
  const go = document.getElementById('updGo2');
  if (go) go.style.display = has ? '' : 'none';
}

function updLoad(force) {
  if (!SERVED || DEMO) { updRender(); return; }
  fetch('/api/update' + (force ? '?force=1' : ''))
    .then(r => r.json()).then(d => {
      UPD = d;
      if (d.has_update) {
        const n = (d.notes || []).length;
        document.getElementById('updSub').textContent =
          '远端 ' + d.latest + (d.latest_date ? ' · ' + d.latest_date : '') +
          (n ? '，' + n + ' 条改动' : '') +
          '（你这里是 ' + (d.version || '') + '）';
        updbar.classList.add('show');
      } else {
        updbar.classList.remove('show');
      }
      /* 提示条只管"有新版本"这件事；弹层随时点开都得有内容 */
      updRender();
    }).catch(() => {});
}

function updApply() {
  updModalShow(false);
  if (!confirm('现在更新到最新版？\\n\\n只覆盖程序文件，config.json、data/、napcat/ 都不会动。\\n更完会自动重启看板。')) return;
  conClear();
  conShow('正在更新…', true);
  fetch('/api/update/apply', { method: 'POST' }).then(r => r.json()).then(x => {
    if (!x.ok) conLine('已经有一个更新在跑了，等它结束。', '#fcd34d');
    updPoll();
    updTimer = setInterval(updPoll, 700);
  }).catch(() => conShow('更新接口不可用（是不是直接双击打开了 html？）', false));
}

function updPoll() {
  fetch('/api/update/apply').then(r => r.json()).then(s => {
    conClear();
    (s.lines || []).forEach(l => {
      let c = '#cbd5e1';
      if (l.indexOf('失败') >= 0 || l.indexOf('没成功') >= 0) c = '#fca5a5';
      else if (l.indexOf('已更新') >= 0 || l.indexOf('完成') >= 0) c = '#86efac';
      else if (l.indexOf('下载') >= 0 || l.indexOf('覆盖') >= 0) c = '#93c5fd';
      conLine(l, c);
    });
    if (s.running) { conShow('正在更新…', true); return; }
    if (updTimer) { clearInterval(updTimer); updTimer = null; }
    if (s.result && s.result.ok) {
      conShow('更新完成，正在重启看板…', false);
      restartBoard();
    } else {
      conShow('更新失败', false);
      if (s.result && s.result.error) conLine('   ' + s.result.error, '#fca5a5');
      conLine('   也可以手动处理：' + (UPD ? UPD.url : ''), '#7dd3fc');
    }
  }).catch(() => { if (updTimer) { clearInterval(updTimer); updTimer = null; } });
}

function restartBoard() {
  conShow('正在重启看板…', true);
  fetch('/api/restart', { method: 'POST' }).catch(() => {});
  let n = 0;
  const t = setInterval(() => {
    n++;
    if (n > 45) {
      clearInterval(t);
      conShow('重启超时了，请双击「启动看板.cmd」', false);
      return;
    }
    fetch('/api/health').then(r => r.json()).then(() => {
      clearInterval(t);
      location.reload();
    }).catch(() => {});
  }, 700);
}

if (updbar) {
  document.getElementById('updWhat').onclick = () => { updModalShow(true); updRender(); };
  document.getElementById('updGo').onclick = updApply;
  document.getElementById('updSkip').onclick = () => {
    updbar.classList.remove('show');
    fetch('/api/update/ignore', { method: 'POST' }).catch(() => {});
  };
  setTimeout(() => updLoad(false), 1200);
}

/* 弹层本身不依赖提示条：底栏那个版本号是常驻入口，
   更新完提示条一消失，也还能点开看看刚才改了什么。 */
if (updModal) {
  document.getElementById('updClose').onclick = () => updModalShow(false);
  updModal.onclick = e => { if (e.target === updModal) updModalShow(false); };
  document.getElementById('updGo2').onclick = updApply;
}
const verBtn = document.getElementById('verBtn');
if (verBtn) verBtn.onclick = () => {
  updModalShow(true);
  if (UPD) { updRender(); return; }
  updList.innerHTML = '<div class="row"><div class="cm">' +
    ((SERVED && !DEMO) ? '正在读取提交记录…'
      : '直接打开的文件 / 示例模式读不到提交记录，点下面去 GitHub 看。') +
    '</div></div>';
  updLoad(false);
};
</script>
</body></html>"""


# --------------------------------------------------------------------------- 组装
def build(today: date, days: int = 30, sources=None,
          served: bool = False, demo: bool = False) -> str:
    rows = collect(today, days, sources)
    # 已完成的条目也在 rows 里（页面要能"取消隐藏再看回来"），但顶部那些数字
    # 仍旧按"看不见它们"来算 —— 不然标记一条完成，总数还不动，人会以为没生效。
    done_ids = getattr(collect, "done_ids", set())
    vis_rows = [r for r in rows if r["i"] not in done_ids] if done_ids else rows
    dropped = getattr(collect, "dropped", (0, 0, 0))
    n_old, n_exp = dropped[0], dropped[1]
    n_bare = dropped[2] if len(dropped) > 2 else 0
    n_done = dropped[3] if len(dropped) > 3 else 0
    hide_parts = []
    if n_done:
        hide_parts.append(f"{n_done} 条已标记完成")
    if n_old:
        hide_parts.append(f"{n_old} 条超过 {days} 天")
    if n_exp:
        hide_parts.append(f"{n_exp} 条已过期")
    if n_bare:
        hide_parts.append(f"{n_bare} 条只喊了 @所有人、上下文也找不到正文")
    # 隐藏了多少条：不再摆在标题下面当文字，改成「近 N 天」那个框的 tooltip ——
    # 想知道的人悬停一下就有，不想知道的人眼前就是干净的一行。
    dropped_txt = ("已隐藏：" + "，".join(hide_parts)) if hide_parts else "没有隐藏任何条目"
    groups: dict[str, dict] = {}
    for r in vis_rows:
        c = groups.setdefault(r["g"], {"gid": r["gid"], "n": 0, "last": ""})
        c["n"] += 1
        c["last"] = max(c["last"], r["t"])

    # 空壳群也算「有喊话的群」，不然统计数字会跟着掉，看着像抓漏了
    shadow = getattr(collect, "shadow", [])
    for s in shadow:
        cur = groups.get(s["g"])
        if cur is None:
            groups[s["g"]] = {"gid": s["gid"], "n": s["n"], "last": "", "ghost": 1}
        else:
            cur["n"] += s["n"]          # 同名群（QQ 和微信各有一个）就并起来数

    soon = sum(1 for r in vis_rows if r["n"] is not None and 0 <= r["n"] <= 14)

    # 数据源状态：哪一侧被关掉了（列头挂个「读取已关闭」标签）
    src_off = {"qq": False, "wechat": False}
    try:
        src_off["qq"] = not bool(settings.get("qq", "enabled", False))
        src_off["wechat"] = not bool(settings.get("wechat", "enabled", True))
    except Exception:
        pass

    # 哪一路的数据不是今天的？文件名叫 群公告_2026-11-03.json，日期就在名字里，
    # 不用额外记账。落后一天以上就摆一条提示 —— 页面照常显示、数字照常统计，
    # 只是少了一路的新消息，不说的话没人看得出来（2026-11-11 就栽在这）。
    stale_parts: list[str] = []
    for _p, _lb in (sources or []):
        _m = re.search(r"(\d{4})-(\d{2})-(\d{2})", Path(_p).name)
        if not _m:
            continue
        try:
            _d = date(int(_m.group(1)), int(_m.group(2)), int(_m.group(3)))
        except ValueError:
            continue
        _lag = (today - _d).days
        if _lag >= 1:
            stale_parts.append(
                f'<span class="sb-src">{_lb} 的数据停在 <b>{_d:%m-%d}</b>'
                f'（{_lag} 天前）</span>')
    # QQ 那一路停着，最常见的两个原因是：① QQ 版本比 NapCat 支持的新；② 抓的时候
    # 你开着 QQ。前者刷一百次也没用 —— 页面必须自己把话说出来，否则用户只会
    # 一遍遍点「刷新数据」，然后把「这破看板又不更新」记在心里。
    # 2026-11-16 补充：NapCat 已于 11-12 宣告 Ending（仓库只剩一行 README），
    # 所以这里不能再承诺"等更新后会自动恢复" —— 那是一句永远不会兑现的话。
    # 同日再补：配了 SnowCat 就不提偏移表了。它挂的是 V8 编译器，QQ 版本多新都能注入，
    # 再拿"NapCat 只认到哪个 build"去解释停滞，等于把人往"退 QQ 版本"这条死路上引。
    why_qq = ""
    if any("QQ" in p for p in stale_parts):
        try:
            if not settings.snowcat_dir():
                import qq_compat
                _cp = qq_compat.check()
                if _cp.get("ok") is False and _cp.get("newest"):
                    why_qq = (f"QQ 已经是 {_cp['qq']}，NapCat 只认到 {_cp['newest']}"
                              "；而 NapCat 已于 11-12 停止更新 —— 刷多少次也不会自己好")
        except Exception:
            pass
    stalebar = ""
    if stale_parts:
        stalebar = (
            '<div class="stalebar"><span class="sb-ic">!</span>'
            '<span class="sb-src">有一路没更新到：</span>'
            + "".join(stale_parts)
            + '<span class="sb-why">' + (html.escape(why_qq) if why_qq else
              '点右上角「刷新数据」再抓一次，抓不到时控制台会写明原因') + '</span></div>')

    try:
        import board_state
        st = board_state.load()
    except Exception:
        st = {"done": [], "muted": []}

    # 取一次时间，纯文本和数码管用的是同一个 —— 分两次取可能跨过整分钟，
    # 出现"悬停显示 19:41、数码管却是 19:42"这种对不上的情况
    _now = f"{datetime.now():%Y-%m-%d %H:%M}"

    subs = {
        "%%BRAND%%": BRAND,
        "%%LOGO%%": asset_uri("logo-112.png"),
        "%%FAVICON%%": asset_uri("favicon.png"),
        "%%BOARDFILE%%": settings.board_file().name,
        "%%TODAY%%": f"{today:%Y-%m-%d}",
        "%%NOW%%": _now,
        "%%CLOCK%%": sev_seg(_now),
        "%%DAYSN%%": str(days if days and days > 0 else 30),
        "%%DROPTIP%%": dropped_txt,
        "%%TOTAL%%": str(len(vis_rows)),
        "%%GN%%": str(len(groups)),
        "%%SOON%%": str(soon),
        "%%GROUPSJSON%%": json.dumps(groups, ensure_ascii=False, separators=(",", ":")),
        "%%DATA%%": json.dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("<", r"<"),
        "%%DONE%%": json.dumps(st.get("done") or [], ensure_ascii=False, separators=(",", ":")),
        "%%MUTED%%": json.dumps(st.get("muted") or [], ensure_ascii=False, separators=(",", ":")),
        "%%SHADOW%%": json.dumps(shadow, ensure_ascii=False, separators=(",", ":")),
        "%%SRCOFF%%": json.dumps(src_off, ensure_ascii=False, separators=(",", ":")),
        "%%SERVED%%": "true" if served else "false",
        "%%DEMO%%": "true" if demo else "false",
        "%%VERSION%%": VERSION,
        "%%DEMOBAR%%": (
            '<div class="demobar"><b>示例模式</b>　现在显示的是 demo/ 里的假数据，'
            '不会动你的真实群。<a href="/">回到我的看板 →</a></div>'
        ) if demo else "",
        "%%STALEBAR%%": stalebar,
    }
    out = TPL
    for k, v in subs.items():
        out = out.replace(k, v)
    return out


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="", help="基准日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--days", type=int, default=30, help="只看最近 N 天（0=不限）")
    ap.add_argument("--src", default="", help="QQ 侧输入 json，默认取最新的 群公告_*.json")
    ap.add_argument("--src-wx", default="", help="微信侧输入 json，默认取最新的 微信群公告_*.json")
    ap.add_argument("--no-wx", action="store_true", help="只渲染 QQ，不合并微信")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    sources = []
    if a.src:
        SRC = Path(a.src)
    else:
        SRC = pick_src()
    sources.append((SRC, "QQ"))

    wx = None if a.no_wx else (Path(a.src_wx) if a.src_wx else pick_wx_src())
    if wx and Path(wx).exists():
        sources.append((Path(wx), "微信"))

    today = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else date.today()
    out = Path(a.out) if a.out else OUT
    out.write_text(build(today, a.days, sources=sources), encoding="utf-8")
    names = " + ".join(f"{p.name}({lb})" for p, lb in sources)
    print(f"OK -> {out.name}  {out.stat().st_size / 1024:.0f} KB  (源 {names})")
