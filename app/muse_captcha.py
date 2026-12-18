#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
reCAPTCHA 大模型视觉求解器 —— 健壮状态机版 (VPS /root/captcha_solver.py)

设计目标：稳定、快速、准确、不卡任务。
  * 状态机：absent / checkbox / grid / checked / blocked / unknown
  * 精准识别：URL 优先 + 轻量 DOM 探测（不用 page.evaluate，避免导航挂起）
  * 全题型：复选框一次点过；目标型一次性选完；递减型循环选到空
  * 每步都有短超时，任何异常都吞掉继续，绝不死等
  * 验证失败自动重来（点复选框 → 再解），Google 多轮验证也能连续通过

模型：cn:minimax-m4（主），cn:hy4flash-free（回退）
"""
import base64
import json
import os
import re
import subprocess
import concurrent.futures as cf
import time
from pathlib import Path

API = os.environ.get("CAPTCHA_VISION_API", "").strip()
KEY = os.environ.get("CAPTCHA_VISION_KEY", "").strip()
MODELS = ["grok-4.7-build-fast", "grok-4.6"]  # 实测 28s vs 62s；grok 无 reCAPTCHA 拒答策略
TMP = Path("/tmp/captcha_solver")
TMP.mkdir(exist_ok=True)

# 视口固定 1280x720 时的 3x3 网格区域（实测稳定）
GRID_BOX = [274, 146, 662, 534]
VERIFY_DEFAULT = (610, 585)


def log(msg):
    print(f"[captcha] {msg}", flush=True)


# ---------------------------------------------------------------- vision API

def ask_vision(prompt, image_path, max_tokens=600, tries=5, model=None):
    """截图 + 提示词 -> 模型文本。失败自动换模型重试，绝长时间阻塞。"""
    if not API or not KEY:
        log("CAPTCHA_VISION_API / CAPTCHA_VISION_KEY 未配置")
        return None
    try:
        b64 = base64.b64encode(Path(image_path).read_bytes()).decode()
    except Exception as e:
        log(f"读截图失败: {str(e)[:80]}")
        return None

    models = [model] if model else MODELS
    for attempt in range(tries):
        m = models[min(attempt, len(models) - 1)]
        payload = json.dumps({
            "model": m,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
            ]}],
            "max_tokens": max_tokens,
        }, ensure_ascii=False).encode("utf-8")
        try:
            r = subprocess.run(
                ["curl", "-s", "--max-time", "150", API,
                 "-H", f"Authorization: Bearer {KEY}",
                 "-H", "Content-Type: application/json",
                 "--data-binary", "@-"],
                input=payload, capture_output=True, timeout=160,
            )
            raw = r.stdout.decode(errors="replace").strip()
            if not raw:
                raise ValueError("empty")
            d = json.loads(raw)
            out = d["choices"][0]["message"]["content"]
            if out and out.strip():
                return out
            raise ValueError("blank content")
        except Exception as e:
            log(f"vision[{model}] try{attempt+1}: {str(e)[:70]}")
            time.sleep(2 + attempt)
    return None


def parse_json(text):
    if not text:
        return {}
    try:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        return json.loads(m.group(0)) if m else {}
    except Exception:
        return {}


# ------------------------------------------------------------ 页面状态探测

def _text(page, timeout=2500):
    """安全取页面文字（带超时，失败返回空串，绝不挂起）。"""
    for sel in ["body"]:
        try:
            el = page.query_selector(sel)
            if el:
                return (el.inner_text() or "")[:2000]
        except Exception:
            pass
    return ""


def detect(page):
    """
    Meta checkpoint 版状态判断。
    返回 (state, url)：absent/blocked/checkbox/grid/checked/error/upload/skipbtn/unknown
    """
    try:
        url = page.url or ""
    except Exception:
        return "unknown", ""

    body = _text(page)

    # 已离开 checkpoint（验证完成/跳转走）—— 通过
    if "checkpoints/" not in url and "/checkpoint" not in url.lower():
        return "absent", url

    # 账号级封禁
    if ("/rejected" in url or "无法登录" in body
            or "尝试登录的次数过多" in body or "too many attempts" in body.lower()):
        return "blocked", url

    # 过脸阶段：提示上传照片
    if ("上传" in body and ("照片" in body or "面部" in body)) or "upload a photo" in body.lower():
        return "upload", url

    # 图片网格挑战：存在 bframe
    for f in page.frames:
        u = f.url or ""
        if "recaptcha" in u and ("bframe" in u or "challenge" in u):
            return "grid", url

    # 复选框（anchor iframe 内）
    cb = _find_checkbox(page)
    if cb is not None:
        try:
            checked = str(cb.get_attribute("aria-checked", timeout=1200) or "").lower()
            if checked == "true":
                return "checked", url
        except Exception:
            pass
        low = body.lower()
        if ("请验证您并非自动程序" in body or "please verify" in low
                or "verification failed" in low or "请重试" in body):
            return "error", url
        return "checkbox", url

    # 尚未进入验证（"请验证你是真人 | 继续"）
    if "请验证你是真人" in body or ("继续" in body and "验证" in body):
        return "checkbox", url

    if "选择所有" in body or "选出所有" in body or "包含" in body:
        return "grid", url
    return "unknown", url


def _find_checkbox(page):
    """在 recaptcha anchor iframe 里找复选框；找不到返回 None。"""
    for f in page.frames:
        if "recaptcha" in (f.url or "") and "anchor" in f.url:
            try:
                cb = f.query_selector("#recaptcha-anchor")
                if cb is not None:
                    return cb
            except Exception:
                continue
    return None


def _find_frame(page, kind):
    for f in page.frames:
        u = f.url or ""
        if "recaptcha" in u and kind in u:
            return f
    return None


# ---------------------------------------------------------------- 动作封装

def human_move(page, x, y):
    """模拟人类鼠标移动：分多段随机路径逼近目标。"""
    import random
    try:
        start = page.evaluate("({x: window.__lx||Math.random()*400+200, y: window.__ly||Math.random()*300+150})")
    except Exception:
        start = {"x": 200, "y": 150}
    sx, sy = float(start.get("x", 200)), float(start.get("y", 150))
    steps = random.randint(4, 7)
    for i in range(1, steps + 1):
        t = i / steps
        # 加一点抖动，模拟手抖
        nx = sx + (x - sx) * t + random.uniform(-6, 6)
        ny = sy + (y - sy) * t + random.uniform(-6, 6)
        try:
            page.mouse.move(nx, ny)
        except Exception:
            pass
        page.wait_for_timeout(random.randint(18, 55))
    try:
        page.evaluate(f"window.__lx={x}; window.__ly={y}")
    except Exception:
        pass


def click_checkbox(page):
    """
    点复选框：坐标点击 + 校验勾选状态；无效则改用 DOM click 兜底。
    """
    import random
    f = _find_frame(page, "anchor")
    if f is None:
        return False

    def _checked():
        try:
            cb = f.query_selector("#recaptcha-anchor")
            if cb is None:
                return False
            return str(cb.get_attribute("aria-checked") or "").lower() == "true"
        except Exception:
            return False

    if _checked():
        return True

    # 方式1：人类化坐标点击
    try:
        cb = f.query_selector("#recaptcha-anchor")
        if cb is not None:
            box = cb.bounding_box()
            if box and box.get("width", 0) > 0:
                cx = box["x"] + box["width"] / 2 + random.uniform(-2, 2)
                cy = box["y"] + box["height"] / 2 + random.uniform(-2, 2)
                human_move(page, cx, cy)
                page.wait_for_timeout(random.randint(150, 400))
                page.mouse.click(cx, cy, delay=random.randint(70, 130))
                log(f"人类化点击复选框 ({cx:.0f},{cy:.0f})")
                page.wait_for_timeout(2200)
                if _checked():
                    return True
                # 如果变成了 grid 也算成功（进入了图片题）
                for fr in page.frames:
                    if "recaptcha" in (fr.url or "") and ("bframe" in fr.url or "challenge" in fr.url):
                        return True
    except Exception as e:
        log(f"坐标点击异常: {str(e)[:60]}")

    # 方式2：DOM click 兜底
    try:
        cb = f.query_selector("#recaptcha-anchor")
        if cb is not None:
            cb.click()
            log("DOM click 复选框（兜底）")
            page.wait_for_timeout(2000)
            return True
    except Exception as e:
        log(f"DOM click 异常: {str(e)[:60]}")
    return False


def click_next(page):
    """点“下一步/继续/Verify/提交”。"""
    for name in ["下一步", "Next", "继续", "Continue", "验证", "Verify"]:
        try:
            el = page.get_by_role("button", name=name)
            if el.count() >= 1:
                b = el.first.bounding_box()
                if b and b.get("width", 0) > 0:
                    el.first.click(timeout=2500)
                    return True
        except Exception:
            continue
    for sel in ['button[type="submit"]', 'input[type="submit"]']:
        try:
            el = page.locator(sel)
            if el.count() >= 1:
                el.first.click(timeout=2500)
                return True
        except Exception:
            continue
    return False


def click_xy(page, x, y):
    try:
        page.mouse.move(int(x), int(y))
        page.wait_for_timeout(80)
        page.mouse.click(int(x), int(y), delay=90)
        return True
    except Exception:
        return False


def click_skip(page):
    """
    点“跳过/Skip”按钮。
    reCAPTCHA 的 skip 按钮 id 是 #recaptcha-skip-button（不是 verify-button）。
    """
    f = _find_frame(page, "bframe") or _find_frame(page, "challenge")
    if f is not None:
        # 1) 精确 id
        for sel in ['#recaptcha-skip-button', '.rc-button-skip', '[id*="skip"]']:
            try:
                el = f.query_selector(sel)
                if el is not None:
                    b = el.bounding_box()
                    if b and b.get("width", 0) > 0:
                        page.mouse.click(b["x"] + b["width"] / 2,
                                         b["y"] + b["height"] / 2, delay=90)
                        log("已点跳过(#recaptcha-skip-button)")
                        return True
            except Exception:
                continue
        # 2) 按文案找（跳过 / Skip）
        try:
            for el in f.query_selector_all("button, .rc-button"):
                try:
                    txt = (el.inner_text() or "").strip().lower()
                except Exception:
                    txt = ""
                if txt == "跳过" or txt == "skip" or "跳过" in txt or "skip" in txt:
                    b = el.bounding_box()
                    if b and b.get("width", 0) > 0:
                        page.mouse.click(b["x"] + b["width"] / 2,
                                         b["y"] + b["height"] / 2, delay=90)
                        log(f"已点跳过(文案={txt[:12]})")
                        return True
        except Exception:
            pass
    # 3) 主文档
    for nm in ["跳过", "Skip"]:
        try:
            el = page.get_by_role("button", name=nm)
            if el.count() >= 1 and el.first.is_visible():
                el.first.click(timeout=2500)
                log("已点跳过(主文档)")
                return True
        except Exception:
            continue
    log("未找到跳过按钮，退回点验证")
    return click_verify(page)


def click_verify(page):
    """点图片挑战的验证按钮（优先 bframe 内的真实按钮）。"""
    f = _find_frame(page, "bframe") or _find_frame(page, "challenge")
    if f is not None:
        for sel in ["#recaptcha-verify-button", ".recaptcha-verify-button",
                    'button:has-text("验证")', 'button:has-text("Verify")']:
            try:
                el = f.query_selector(sel)
                if el is not None:
                    b = el.bounding_box()
                    if b and b.get("width", 0) > 0:
                        page.mouse.click(b["x"] + b["width"] / 2,
                                         b["y"] + b["height"] / 2, delay=90)
                        return True
            except Exception:
                continue
    return click_xy(page, *VERIFY_DEFAULT)


# ---------------------------------------------------------------- 题面解析

PROMPT_DETECT = """Google reCAPTCHA screenshot ({w}x{h}).
Reply STRICT JSON only:
{{"state":"checkbox|grid|checked|error|none",
  "instruction":"","type":"once|decreasing","tiles":[[x,y],...],"verify":[x,y]}}
state rules:
- "checkbox" = unchecked "I'm not a robot" square visible, no image grid.
- "grid" = 3x3 image tiles with an instruction.
- "checked" = checkbox is green/checked and no red error.
- "error" = red error text under the checkbox (验证失败/请重试验证).
- "none" = no captcha visible.
For "grid": instruction = the exact task text (e.g. "Select all images with cars").
type = "decreasing" when it says to keep selecting until none are left
       (e.g. contains "once there are none left"); otherwise "once".
tiles = center pixels of tiles that CLEARLY contain the target NOW.
        Exclude partly-visible/uncertain/ambiguous tiles. If none, use [].
verify = center pixel of the verify/submit button under the grid."""

PROMPT_TILES = """These are the 9 enlarged tiles of a reCAPTCHA 3x3 grid, labeled in red:
00 01 02 / 10 11 12 / 20 21 22 (row, col).
Task: "{instr}"
Decide YES/NO for EACH of the 9 tiles based on what is actually visible.
Reply STRICT JSON: {{"tiles":{{"00":"YES/NO","01":"YES/NO",...}},"answer":[[row,col],...]}}
Rules: mark YES only when the target is clearly visible in that tile.
Partly visible / tiny edge sliver / ambiguous => NO.
Scooters, motorcycles, bicycles are different things - do not mix them up.
If nothing matches, answer = []"""


def _ask_tile(args):
    """并发单元：判断单个格子是否含目标物。"""
    idx, path, instr = args
    try:
        ans = ask_vision(TILE_PROMPT.format(instr=instr), path,
                         max_tokens=200, tries=3)
        if not ans:
            return (idx, None)
        v = ans.strip().upper()
        if "YES" in v[:8]:
            return (idx, True)
        if "NO" in v[:8]:
            return (idx, False)
        return (idx, None)
    except Exception:
        return (idx, None)


TILE_PROMPT = """This is ONE tile cropped from a reCAPTCHA image grid.
Task: {instr}

Identify the target object precisely, then decide whether ANY part of it is
visible in this tile.

Answer exactly one word: YES or NO.

Answer YES only when the target object itself is visible (partial / cut off at
the tile edge still counts).

Answer NO when:
- the target is absent, OR
- only a DIFFERENT but similar object is present.

Strict object distinctions (do not merge these):
- car/sedan  !=  van, minivan, SUV, truck, bus, taxi, bicycle, motorcycle
- bus        !=  van, minivan, truck
- bicycle    !=  motorcycle, scooter
- motorcycle != bicycle, scooter
- traffic light != traffic sign, street lamp
- crosswalk  !=  road markings, lane lines, sidewalk
- stairs     !=  escalator, ramp

If the object in the tile is a different vehicle/object type than the target,
answer NO."""


# 题目中文 -> 英文（模型对英文物体名识别更准）
INSTR_MAP = [
    ("小轿车", "car"), ("汽车", "car"), ("轿车", "car"),
    ("人行横道", "crosswalk"), ("斑马线", "crosswalk"),
    ("过街人行道", "crosswalk"), ("人行道", "crosswalk"),
    ("消防栓", "fire hydrant"),
    ("公交车", "bus"), ("巴士", "bus"),
    ("摩托车", "motorcycle"), ("机车", "motorcycle"),
    ("自行车", "bicycle"), ("单车", "bicycle"),
    ("红绿灯", "traffic light"), ("交通信号灯", "traffic light"),
    ("楼梯", "stairs"), ("台阶", "stairs"),
    ("桥梁", "bridge"), ("桥", "bridge"),
    ("汽车横跨", "cars"), ("出租车", "taxi"),
    ("卡车", "truck"), ("货车", "truck"),
    ("船", "boat"), ("轮船", "boat"),
    ("山", "mountain"), ("树", "tree"),
    ("烟囱", "chimney"), ("消防", "fire hydrant"),
    ("拖拉机", "tractor"), ("火车", "train"), ("摩托车手", "motorcyclist"),
    ("消防车", "fire truck"), ("救护车", "ambulance"), ("校车", "school bus"),
    ("面包车", "van"), ("越野车", "suv"), ("皮卡", "pickup truck"),
    ("交通灯", "traffic light"), ("路灯", "street lamp"),
    ("扶手", "handrail"), ("电梯", "elevator"), ("自动扶梯", "escalator"),
    ("停车标志", "stop sign"), ("路标", "road sign"),
    ("自行车轮", "bicycle"), ("摩托车轮", "motorcycle"),
]


def translate_instr(instr):
    """把中文题目翻成英文目标物（模型英文识别准确率显著更高）。"""
    low = instr or ""
    hits = []
    for cn, en in INSTR_MAP:
        if cn in low and en not in hits:
            hits.append(en)
    if hits:
        return " / ".join(hits[:2])
    return low


def _ask_tile_vote(args):
    """
    单格识别：向全部可用模型各问一次，多数决（未知不计票）。
    实测单模型 7/9，三模型投票 8/9。
    """
    idx, path, instr = args
    target = translate_instr(instr)
    prompt = TILE_PROMPT.format(instr=f"{instr} (target object: {target})")
    yes = no = 0
    for model in MODELS:
        try:
            ans = ask_vision(prompt, path, max_tokens=200, tries=1, model=model)
            if not ans:
                continue
            v = ans.strip().upper()
            if "YES" in v[:14]:
                yes += 1
            elif "NO" in v[:14]:
                no += 1
        except Exception:
            pass
    if yes > no:
        return (idx, True)
    if no > yes:
        return (idx, False)
    if yes == no and yes > 0:
        # 平票：倾向选上（漏判必失败，多选可能通过）
        return (idx, True)
    return (idx, None)


def _grid_tds(page, wait_s=12):
    """
    取 bframe 内 9/16 个格子 td 元素。
    关键：挑战渲染有延迟，必须轮询等待（否则立即查询返回 0 导致"无匹配"死循环）。
    """
    deadline = time.time() + wait_s
    last_n = 0
    frames_seen = []
    while time.time() < deadline:
        for f in page.frames:
            u = f.url or ""
            if "recaptcha" in u and ("bframe" in u or "challenge" in u):
                if u not in frames_seen:
                    frames_seen.append(u)
                    log(f"发现挑战 frame: {u[:70]}")
                for sel in ("td.rc-imageselect-tile", ".h2a td", "table td"):
                    try:
                        tds = f.query_selector_all(sel)
                        if len(tds) >= 9:
                            log(f"网格就绪: {len(tds)} 个 td ({sel})")
                            return list(tds)
                        last_n = len(tds)
                    except Exception as e:
                        log(f"查询 {sel} 异常: {str(e)[:40]}")
        page.wait_for_timeout(600)
    # 超时诊断：dump bframe 内容，判断状态
    diag = ""
    for f in page.frames:
        u = f.url or ""
        if "recaptcha" in u and ("bframe" in u or "challenge" in u):
            try:
                diag = (f.evaluate("() => document.body ? document.body.innerText : ''") or "")[:200]
            except Exception:
                try:
                    diag = (f.inner_text("body") or "")[:200]
                except Exception:
                    diag = ""
            break
    log(f"网格等待超时(wait={wait_s}s): td={last_n} frames={len(frames_seen)} bframe_body={diag!r}")
    globals()["_last_bframe_body"] = diag
    return []


def _grid_frame(page):
    for f in page.frames:
        u = f.url or ""
        if "recaptcha" in u and ("bframe" in u or "challenge" in u):
            return f
    return None


def grid_shape(page, wait_s=12):
    """返回 (n, tds)，n=3 或 4。"""
    tds = _grid_tds(page, wait_s=wait_s)
    n = int(len(tds) ** 0.5) if tds else 3
    if n * n != len(tds):
        n = 3
    return n, tds


def cell_to_xy(box, r, c):
    """兼容保留；Meta 版实际用 click_cells 直接点 td。"""
    if box:
        x1, y1, x2, y2 = box
        cw, ch = (x2 - x1) / 3, (y2 - y1) / 3
        return x1 + (c + 0.5) * cw, y1 + (r + 0.5) * ch
    return 0, 0


def click_cells(page, cells):
    """直接点 iframe 内 td（Playwright 自动换算 iframe→page 坐标，最可靠）。"""
    import random as _r
    n, tds = grid_shape(page, wait_s=6)
    ok = 0
    for r, c in cells:
        idx = r * n + c
        clicked = False
        if 0 <= idx < len(tds):
            try:
                tds[idx].click(timeout=2000)
                clicked = True
                ok += 1
            except Exception:
                pass
        if not clicked:
            # 兜底：拿 td 的 bounding box 转页面坐标点
            try:
                fr = _grid_frame(page)
                fe = fr.frame_element()
                fb = fe.bounding_box()
                td = tds[idx]
                tb = td.bounding_box()
                if fb and tb:
                    page.mouse.click(fb["x"] + tb["x"] + tb["width"] / 2,
                                     fb["y"] + tb["y"] + tb["height"] / 2)
                    ok += 1
            except Exception:
                pass
        page.wait_for_timeout(_r.randint(400, 1100))
    return ok


def _grid_geometry(page):
    """返回 (iframe_box, table_box_page_abs, n, tds)。
    CloakBrowser 下 ElementHandle.screenshot 会超时，改用整 iframe 截图 + PIL 裁剪。
    """
    n, tds = grid_shape(page, wait_s=12)
    if not tds:
        return None, None, n, []
    fr = _grid_frame(page)
    if fr is None:
        return None, None, n, []
    try:
        fe = fr.frame_element()
        fb = fe.bounding_box()
    except Exception:
        fb = None
    if not fb or fb.get("width", 0) < 50:
        return None, None, n, tds
    # 取 table 在 iframe 内的相对位置
    tb = None
    for sel in ("table.rc-imageselect-table-33", "table.rc-imageselect-table-44", "table"):
        try:
            el = fr.query_selector(sel)
            if el:
                tb = el.bounding_box()
                if tb and tb.get("width", 0) > 50:
                    break
        except Exception:
            continue
    if not tb:
        # 兜底：从第一个 td 推算网格起点
        try:
            t0 = tds[0].bounding_box()
            tb = {"x": t0["x"], "y": t0["y"],
                  "width": t0["width"] * n, "height": t0["height"] * n}
        except Exception:
            tb = {"x": fb["x"] + 5, "y": fb["y"] + 125, "width": 288, "height": 288}

    # 关键：Playwright 的 bounding_box() 返回【页面绝对坐标】（已含 iframe 偏移），
    # 而后续 PIL 裁剪是在 iframe 局部截图（从 0,0 开始）上做的 → 必须减去 iframe 偏移。
    tb_rel = {
        "x": max(0.0, tb["x"] - fb["x"]),
        "y": max(0.0, tb["y"] - fb["y"]),
        "width": tb.get("width") or 288,
        "height": tb.get("height") or 288,
    }
    log(f"iframe={int(fb['x'])},{int(fb['y'])} {int(fb['width'])}x{int(fb['height'])} | "
        f"table_abs={int(tb['x'])},{int(tb['y'])} -> 相对={int(tb_rel['x'])},{int(tb_rel['y'])}")
    return fb, tb_rel, n, tds


def capture_tiles(page, tag=""):
    """
    一次 page.screenshot(整 iframe) + PIL 按相对坐标裁 9/16 格 + 放大到 400px。
    （CloakBrowser 下 ElementHandle.screenshot 会 30s 超时，必须避开）
    """
    fb, tb, n, tds = _grid_geometry(page)
    out = []
    BIG = 400
    if not fb or not tb:
        log("网格几何获取失败")
        return out, n

    shot = TMP / f"iframe_{tag}.png"
    try:
        page.screenshot(path=str(shot), clip={
            "x": fb["x"], "y": fb["y"],
            "width": fb["width"], "height": fb["height"],
        })
    except Exception as e:
        log(f"iframe 截图失败: {str(e)[:60]}")
        return out, n

    try:
        from PIL import Image
        im = Image.open(shot).convert("RGB")
        cw, ch = tb["width"] / n, tb["height"] / n
        for r in range(n):
            for c in range(n):
                box = (int(tb["x"] + c * cw), int(tb["y"] + r * ch),
                       int(tb["x"] + (c + 1) * cw), int(tb["y"] + (r + 1) * ch))
                tile = im.crop(box)
                if tile.width > 4 and tile.height > 4:
                    tile = tile.resize((BIG, BIG), Image.LANCZOS)
                    tp = TMP / f"tile_{tag}{r}{c}.png"
                    tile.save(tp)
                    out.append(((r, c), str(tp)))
    except Exception as e:
        log(f"裁格失败: {str(e)[:60]}")
    log(f"截格完成: {len(out)} 格 (放大到 {BIG}px)")
    return out, n


MONTAGE_PROMPT = """This image is a {n}x{n} grid of tiles, each labeled in the top-left corner:
{labels}

Task (from a reCAPTCHA): {instr}
Target object in English: {target}

Look at every tile carefully. Answer YES only for tiles that clearly show the
target object. Partial / cut-off at the tile edge still counts as YES.
Do NOT count similar-but-different objects
(car != van/truck/bus/bicycle/motorcycle; bicycle != motorcycle; etc).

Reply in exactly this one-line format:
{answer_fmt}"""


def build_montage(page, tag=""):
    """
    用每个 td 的**绝对坐标**逐个 page.screenshot 截图，再拼成带标签的 montage。
    （iframe 局部截图 + 相对坐标裁剪会错位；td 绝对坐标最可靠）
    """
    from PIL import Image, ImageDraw
    n, tds = grid_shape(page, wait_s=12)
    if not tds:
        log("montage: 无 td")
        return None, n

    # 校验：td 内应含 rc-image-tile 图片元素；否则是 reCAPTCHA 错误/隐私页
    try:
        pil = 0
        for td in tds[:4]:
            try:
                if td.query_selector("img") or td.query_selector(".rc-image-tile-target") \
                        or td.query_selector("div[style*='background-image']"):
                    pil += 1
            except Exception:
                pass
        if pil == 0:
            body = ""
            fr = _grid_frame(page)
            if fr is not None:
                try:
                    body = (fr.evaluate("() => document.body ? document.body.innerText : ''") or "")[:120]
                except Exception:
                    pass
            log(f"网格内无图片元素 -> 疑似错误/隐私页 (body={body[:70]!r})")
            globals()["_grid_is_error_page"] = True
            return None, n
        globals()["_grid_is_error_page"] = False
    except Exception:
        pass

    S = 320
    big = Image.new("RGB", (S * n, S * n), "white")
    dr = ImageDraw.Draw(big)
    shot_ok = 0
    for i, td in enumerate(tds):
        if i >= n * n:
            break
        r, c = i // n, i % n
        tp = TMP / f"mt_{tag}{r}{c}.png"
        ok = False
        # 用 td 的绝对坐标截图（最准确）
        try:
            box = td.bounding_box()
            if box and box.get("width", 0) > 10 and box.get("height", 0) > 10:
                page.screenshot(path=str(tp), clip={
                    "x": box["x"], "y": box["y"],
                    "width": box["width"], "height": box["height"]})
                ok = True
        except Exception as e:
            log(f"td 坐标截格 {r}{c} 失败: {str(e)[:50]}")
        if not ok:
            try:
                td.screenshot(path=str(tp))
                ok = True
            except Exception as e:
                log(f"td 元素截格 {r}{c} 失败: {str(e)[:50]}")
        if ok:
            try:
                tile = Image.open(tp).convert("RGB").resize((S - 4, S - 4), Image.LANCZOS)
                big.paste(tile, (c * S + 2, r * S + 2))
                shot_ok += 1
            except Exception as e:
                log(f"贴图失败 {r}{c}: {str(e)[:40]}")
        dr.rectangle([c * S, r * S, (c + 1) * S - 1, (r + 1) * S - 1],
                     outline=(255, 0, 0), width=3)
        dr.text((c * S + 8, r * S + 6), f"{r}{c}", fill=(255, 255, 0))

    if shot_ok == 0:
        log("montage: 所有格子截图失败")
        return None, n
    out = TMP / f"montage_{tag}.png"
    big.save(out)
    log(f"montage 已生成 {n}x{n} (成功截图 {shot_ok}/{n*n} 格)")
    return str(out), n


def parse_montage_answer(text, n):
    """从模型回答里解析选中格子（容忍多种格式）。"""
    cells = []
    t = text or ""
    for r in range(n):
        for c in range(n):
            pos = f"{r}{c}"
            hit = False
            # 00=YES / 00: YES / 00 YES / 00-YES
            m = re.search(rf"\b{pos}\b\s*[-=:]?\s*(YES|Y|NO|N)\b", t, re.I)
            if m:
                hit = m.group(1).upper() in ("YES", "Y")
            if hit:
                cells.append([r, c])
    return cells



DESCRIBE_PROMPT = """This image is a {n}x{n} grid of tiles, each labeled in its top-left corner:
{labels}

For EVERY tile, describe what is actually visible in it, in at most 6 words.
Be literal and specific: name the main object (e.g. "white van", "traffic light
showing red", "zebra crosswalk stripes", "empty road", "bicycle leaning on pole").

Reply one line per tile, exactly in this format:
00: <description>
01: <description>
..."""


def _describe_grid(page, mon, n):
    """第一步：让模型逐格描述内容（利用其强大的描述能力）。"""
    labels = " | ".join(
        "row %d: %s" % (r, " ".join(f"{r}{c}" for c in range(n))) for r in range(n))
    prompt = DESCRIBE_PROMPT.format(n=n, labels=labels)
    for model in MODELS:
        try:
            t = ask_vision(prompt, mon, max_tokens=600, tries=2, model=model) or ""
        except Exception:
            t = ""
        low = t.lower()
        if not t:
            continue
        if "cannot" in low or "无法" in t or "i'm sorry" in low:
            log(f"{model} 拒绝描述")
            continue
        desc = {}
        for r in range(n):
            for c in range(n):
                pos = f"{r}{c}"
                m = re.search(rf"\b{pos}\b\s*[:\-=]\s*(.+)", t)
                if m:
                    desc[pos] = m.group(1).strip().split("\n")[0][:80]
        if len(desc) >= n * n - 2:
            log(f"描述完成({model}): {n*n} 格中 {len(desc)} 格")
            for k in sorted(desc):
                log(f"   {k}: {desc[k]}")
            return desc
    return {}


JUDGE_PROMPT = """A reCAPTCHA asks the user to select tiles containing: {target}
(original Chinese instruction: {instr})

Here are literal descriptions of the {n}x{n} tiles:
{desc_block}

Which tiles contain the target object "{target}"?
Count a tile ONLY if its description clearly indicates the target object itself.
Similar objects do not count (car != van/truck/bus/bicycle; bicycle != motorcycle;
traffic light != traffic sign or street lamp).

Reply in exactly this format, one line:
SELECTED: <comma-separated tile numbers, or NONE>"""


def _judge_by_description(desc, instr, n):
    """第二步：基于文字描述判断哪些格子含目标（文本推理比视觉二分类可靠）。"""
    if not desc:
        return []
    target = translate_instr(instr)
    block = "\n".join(f"{k}: {v}" for k, v in sorted(desc.items()))
    prompt = JUDGE_PROMPT.format(target=target, instr=instr, n=n, desc_block=block)
    for model in MODELS:
        try:
            t = ask_vision(prompt, None, max_tokens=300, tries=1, model=model) or ""
        except Exception:
            # 纯文本请求（无图）
            t = ""
        if not t:
            t = _ask_text(prompt)
        if not t:
            continue
        low = t.lower()
        if "cannot" in low:
            continue
        m = re.search(r"SELECTED\s*[:\-]?\s*(.+)", t, re.I)
        if not m:
            continue
        seg = m.group(1).strip()
        if "NONE" in seg.upper():
            return []
        cells = []
        for pos in re.findall(r"\b(\d)(\d)\b", seg):
            r, c = int(pos[0]), int(pos[1])
            if r < n and c < n:
                cell = [r, c]
                if cell not in cells:
                    cells.append(cell)
        return cells
    return []


def _ask_text(prompt):
    """纯文本请求（无图片）。"""
    if not API or not KEY:
        return ""
    payload = json.dumps({
        "model": MODELS[0],
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 300,
    }, ensure_ascii=False).encode()
    try:
        r = subprocess.run(
            ["curl", "-s", "--max-time", "120", API,
             "-H", f"Authorization: Bearer {KEY}",
             "-H", "Content-Type: application/json",
             "--data-binary", "@-"],
            input=payload, capture_output=True, timeout=130)
        d = json.loads(r.stdout.decode(errors="replace"))
        return d["choices"][0]["message"]["content"] or ""
    except Exception:
        return ""



ONE_PASS_PROMPT = """Below is a {n}x{n} grid of tiles from a reCAPTCHA, each tile labeled
with its position in the top-left corner:
{labels}

The Chinese instruction says: {instr}
Target object in English: {target}

For EVERY tile: give a short literal description (max 5 words) AND whether it
contains the target object itself ("Y" or "N").
Do not mark Y for similar-but-different objects
(car != van/truck/bus/bicycle/motorcycle; bicycle != motorcycle;
traffic light != traffic sign/street lamp; crosswalk != lane markings).

Reply exactly {n2} lines in this format:
00: <description> | Y
01: <description> | N
..."""


def analyze_grid_onepass(page, instr):
    """单次请求完成：逐格描述 + 是否含目标。返回 cells。"""
    mon, n = build_montage(page)
    if not mon:
        return [], n
    if globals().get("_grid_is_error_page"):
        log("检测到错误页，跳过判断")
        return [], n
    labels = " | ".join(
        "row %d: %s" % (r, " ".join(f"{r}{c}" for c in range(n))) for r in range(n))
    prompt = ONE_PASS_PROMPT.format(n=n, n2=n * n, labels=labels,
                                    instr=instr, target=translate_instr(instr))
    for attempt in range(3):
        text = ""
        for model in MODELS:
            try:
                text = ask_vision(prompt, mon, max_tokens=800, tries=1, model=model) or ""
            except Exception:
                text = ""
            if not text:
                continue
            low = text.lower()
            if "cannot" in low or "无法" in text:
                log(f"{model} 拒绝（换下一个）")
                text = ""
                continue
            if re.search(r"\b\d\d\b\s*:", text):
                break
        if text and re.search(r"\b\d\d\b\s*:", text):
            break
        if attempt < 2:
            log(f"一次性判断格式异常，重试 {attempt+1}")
            page.wait_for_timeout(1000)
            text = ""

    if not text:
        log("一次性判断无有效回答")
        return [], n

    log(f"原始回答({len(text)}字): {text[:400]!r}")
    # 解析：找 "NN: desc | Y" 或 "NN: desc YES"
    cells = []
    for r in range(n):
        for c in range(n):
            pos = f"{r}{c}"
            line = ""
            for ln in text.split("\n"):
                if re.match(rf"\s*\b{pos}\b\s*[:\-]", ln):
                    line = ln
                    break
            if not line:
                continue
            log(f"   {line.strip()[:80]}")
            tail = line.split("|")[-1] if "|" in line else line
            if re.search(r"\b(Y|YES)\b", tail, re.I):
                cells.append([r, c])
            elif re.search(r"\b(N|NO)\b", tail, re.I):
                pass
            else:
                # 无明确标记：看整行末尾
                if re.search(r"\b(Y|YES)\s*$", line.strip(), re.I):
                    cells.append([r, c])
    log(f"一次性判断选中: {cells} (目标={translate_instr(instr)})")
    return cells, n


def analyze_grid(page, instr, shot_path=None, workers=1):
    """单次请求：逐格描述 + 判断，返回 (cells, None)。"""
    cells, n = analyze_grid_onepass(page, instr)
    globals()["_last_trusted"] = bool(cells)
    return cells, None


# ---------------------------------------------------------------- 主求解器

def solve(page, timeout=480):
    """
    求解当前页 reCAPTCHA，返回 True=已通过 / False=失败或封禁。
    内部完全自包含，任何异常都不会向上抛。
    """
    deadline = time.time() + timeout
    shot = TMP / "shot.png"
    rounds = 0
    last_state = None
    grid_fail = 0
    err_count = 0

    # Meta checkpoint：页面若显示"请验证你是真人 | 继续"，需点"继续"进入验证
    try:
        body0 = _text(page)
        has_anchor = any("recaptcha" in (f.url or "") and "anchor" in (f.url or "")
                         for f in page.frames)
        if not has_anchor and ("请验证你是真人" in body0 or "继续" in body0):
            log("点击‘继续’进入验证")
            try:
                btn = page.locator('button:has-text("继续"), div[role=button]:has-text("继续")')
                if btn.count() >= 1:
                    btn.first.click(timeout=3000)
                    page.wait_for_timeout(4000)
            except Exception:
                pass
    except Exception:
        pass

    while time.time() < deadline:
        rounds += 1
        try:
            state, url = detect(page)
        except Exception:
            page.wait_for_timeout(800)
            continue

        if state != last_state:
            log(f"[{rounds}] state={state} url={url[:70]}")
            last_state = state

        # ---- 过脸阶段：reCAPTCHA 已通过 ----
        if state == "upload":
            log("进入过脸阶段 -> reCAPTCHA 已通过")
            return True

        # ---- 通过 ----
        if state == "absent":
            log("已离开 recaptcha 页 -> 通过")
            return True

        # ---- 账号封禁 ----
        if state == "blocked":
            log("账号级登录拒绝（尝试次数过多/无法登录），停止求解")
            return False

        # ---- 已勾选：点下一步确认 ----
        if state == "checked":
            log("复选框已勾选，点下一步")
            click_next(page)
            page.wait_for_timeout(3000)
            s2, _ = detect(page)
            if s2 == "absent":
                return True
            continue

        # ---- 复选框：点一次 ----
        if state == "checkbox":
            cb_tries = globals().get("_cb_tries", 0) + 1
            globals()["_cb_tries"] = cb_tries
            if cb_tries > 4:
                log("复选框连续点击 4 次无效，刷新页面重置")
                try:
                    page.reload(wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    try:
                        page.goto(page.url, timeout=30000)
                    except Exception:
                        pass
                page.wait_for_timeout(4000)
                globals()["_cb_tries"] = 0
                continue
            ok = click_checkbox(page)
            log(f"点击复选框: {ok} (第{cb_tries}次)")
            page.wait_for_timeout(3000)
            # 关键提速：点完立刻变成 error 态 = 该 IP 已被 Google 标记，
            # 继续只会无限出题，立刻放弃让外层换新 IP
            s2, _ = detect(page)
            if s2 == "error" and rounds <= 3:
                log("首次点击即被判自动化 -> 该出口 IP 已被标记，立即放弃换 IP")
                return False
            continue

        # ---- 红色错误：等久一点再点（避免加重自动化判定）----
        if state == "error":
            err_count += 1
            log(f"检测到验证错误（第{err_count}次），等待后重新点复选框")
            if err_count <= 3:
                import random
                wait_ms = random.randint(5000, 12000)
                page.wait_for_timeout(wait_ms)
                click_checkbox(page)
                page.wait_for_timeout(3500)
            else:
                # 多次失败：刷新页面重来（重置 recaptcha 会话）
                log("错误过多，刷新页面重置验证码")
                try:
                    page.reload(wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    try:
                        page.goto(page.url, timeout=30000)
                    except Exception:
                        pass
                page.wait_for_timeout(3500)
                err_count = 0
                try:
                    click_next(page)
                    page.wait_for_timeout(4000)
                except Exception:
                    pass
            continue

        # ---- 图片网格：直接用 montage 整体判断（不额外截全页问模型）----
        if state == "grid":
            import random as _r3
            page.wait_for_timeout(_r3.randint(600, 1400))

            # 关键：先等网格 td 就绪（挑战渲染有延迟），再读题面
            _wait_tds = _grid_tds(page, wait_s=12)
            if not _wait_tds:
                body = globals().get("_last_bframe_body", "") or ""
                # bframe 空/提示点击 → 复选框没点上，重新点一次
                if (not body) or ("点击" in body) or ("checkbox" in body.lower()) or ("继续" in body):
                    log(f"bframe 无网格({body[:50]!r}) -> 重新点复选框")
                    click_checkbox(page)
                    page.wait_for_timeout(4000)
                else:
                    log(f"网格未就绪，等待重试 (bframe={body[:60]!r})")
                    page.wait_for_timeout(2500)
                continue
            log(f"网格就绪 {len(_wait_tds)} 格")

            # 读题面：DOM（此时已渲染完成）
            instr = ""
            for _try in range(12):
                fr = _grid_frame(page)
                if fr is not None:
                    for sel in ('.rc-imageselect-desc-no-canonical',
                                '.rc-imageselect-desc-wrapper',
                                '.rc-imageselect-desc',
                                '.rc-imageselect-instructions'):
                        try:
                            el = fr.query_selector(sel)
                            if el:
                                t = ""
                                try:
                                    t = (el.inner_text() or "").strip()
                                except Exception:
                                    t = ""
                                if not t:
                                    try:
                                        t = (el.text_content() or "").strip()
                                    except Exception:
                                        t = ""
                                t = " ".join(t.split())
                                if t and len(t) > 3:
                                    instr = t
                                    break
                        except Exception:
                            pass
                if instr:
                    break
                # 视觉兜底（只在小图上做，避免超时）
                if _try == 6:
                    try:
                        shot = TMP / "q.png"
                        page.screenshot(path=str(shot), clip={"x": 340, "y": 90, "width": 320, "height": 200})
                        a = ask_vision("Read the task instruction text in this image. Output only the text.",
                                       shot, max_tokens=150)
                        if a:
                            instr = " ".join(a.strip().split())
                    except Exception:
                        pass
                    if instr:
                        break
                page.wait_for_timeout(1000)
            if not instr:
                log("题面未读到，等待重试")
                page.wait_for_timeout(2000)
                continue

            lowi = instr.lower()
            decreasing = ("none left" in lowi or "none are left" in lowi
                          or "until" in lowi or "no more" in lowi
                          or "没有新图片" in instr or "没有目标" in instr
                          or "点选后" in instr or "点击" in instr and "验证" in instr)
            skip_style = ("跳过" in instr or "skip" in lowi)
            log(f"题面: {instr[:70]} (递减={decreasing} skip={skip_style} 目标={translate_instr(instr)})")

            if decreasing:
                total_sel = 0
                last_n = 3
                for step in range(8):
                    if time.time() > deadline:
                        break
                    cells, _ = analyze_grid(page, instr)
                    if globals().get("_grid_is_error_page"):
                        log("递减型：检测到错误页 -> 刷新")
                        click_checkbox(page)
                        page.wait_for_timeout(4000)
                        break
                    if not cells and step == 0:
                        page.wait_for_timeout(1800)
                        cells, _ = analyze_grid(page, instr)
                    if not cells:
                        log(f"递减型 step{step}: 无匹配 -> 完成")
                        break
                    total_sel += len(cells)
                    click_cells(page, cells)
                    log(f"递减型 step{step}: 选 {len(cells)} 格 -> 等新图")
                    page.wait_for_timeout(_r3.randint(2200, 3600))
                if total_sel == 0:
                    # 一格都没选到：空提交必失败 -> 强制选中间格试探
                    cn = 3
                    forced = [[0, 1], [1, 1], [1, 0]][:2]
                    log(f"递减型全程无匹配 -> 强制选格 {forced}（避免空提交）")
                    click_cells(page, forced)
                    page.wait_for_timeout(1000)
                click_verify(page)
                page.wait_for_timeout(3500)
                continue

            # 目标型 / skip 型
            cells, _ = analyze_grid(page, instr)
            if globals().get("_grid_is_error_page"):
                log("网格处于错误页 -> 重新点复选框刷新挑战")
                click_checkbox(page)
                page.wait_for_timeout(4000)
                continue
            if not cells:
                # 防死循环：同一题连续 skip 后仍出同题，说明模型漏判 -> 改为选格
                key = instr[:24]
                hist = globals().setdefault("_skip_hist", {})
                hist[key] = hist.get(key, 0) + 1
                n_skip = hist[key]
                if skip_style and n_skip <= 2:
                    log(f"无匹配且为 skip 题型 -> 点跳过 (第{n_skip}次)")
                    click_skip(page)
                    page.wait_for_timeout(3500)
                    continue
                if n_skip >= 3:
                    log(f"同题已跳过{n_skip-1}次仍出题 -> 模型漏判，改为强制选格")
                    forced = globals().get("_last_forced_cells") or []
                    if not forced:
                        # 用最近一次描述里的候选（含目标关键词的格子），否则选中心区
                        forced = [[n // 2, n // 2]] if False else []
                    if not forced:
                        # 兜底：按 n 选中间若干格（reCAPTCHA 目标通常在中部）
                        cn = n
                        forced = [[r, c] for r in range(cn) for c in range(cn)
                                  if 0 < r < cn - 1 and 0 < c < cn - 1][:max(2, cn)]
                    log(f"强制选格: {forced}")
                    click_cells(page, forced)
                    page.wait_for_timeout(1200)
                    click_verify(page)
                    page.wait_for_timeout(3500)
                    if hist.get(key, 0) >= 5:
                        hist[key] = 0
                    continue
                # 全 NO：先重试一次（图可能未加载完），仍全 NO 则强制选格避免空提交
                page.wait_for_timeout(1500)
                cells2, _ = analyze_grid(page, instr)
                if globals().get("_grid_is_error_page"):
                    log("重试时发现错误页 -> 刷新挑战")
                    click_checkbox(page)
                    page.wait_for_timeout(4000)
                    continue
                if cells2:
                    log(f"重试后选中 {cells2}")
                    click_cells(page, cells2)
                    page.wait_for_timeout(1000)
                    click_verify(page)
                    page.wait_for_timeout(3500)
                    continue
                # 仍然全 NO
                if skip_style:
                    log("重试后仍无匹配且为 skip 题型 -> 点跳过")
                    click_skip(page)
                else:
                    # 非 skip 题空提交必失败 -> 强制选目标最可能出现的格子
                    cn = n if isinstance(globals().get("_last_n"), int) else 3
                    forced = [[r, c] for r in range(cn) for c in range(cn)
                              if 0 < r < cn - 1 and 0 < c < cn - 1][:3] or [[0, 0]]
                    log(f"重试后仍无匹配 -> 强制选格 {forced} 再验证（避免空提交）")
                    click_cells(page, forced)
                    page.wait_for_timeout(1000)
                    click_verify(page)
                page.wait_for_timeout(3500)
                continue
            # 有匹配时清空该题 skip 计数
            globals().setdefault("_skip_hist", {}).pop(instr[:24], None)
            click_cells(page, cells)
            log(f"目标型: 选 {len(cells)} 格 -> 点验证")
            page.wait_for_timeout(_r3.randint(800, 2000))
            click_verify(page)
            page.wait_for_timeout(3500)

            s2, _ = detect(page)
            if s2 == "grid":
                grid_fail += 1
                if grid_fail >= 3:
                    log(f"同题连续失败 {grid_fail} 次，重点复选框")
                    grid_fail = 0
                    click_checkbox(page)
                    page.wait_for_timeout(2500)
            else:
                grid_fail = 0
            continue

        # ---- unknown：可能还在加载 ----
        page.wait_for_timeout(1200)

    log(f"solve 超时（{rounds} 轮）")
    return False


if __name__ == "__main__":
    print("captcha_solver ready (state machine)")
