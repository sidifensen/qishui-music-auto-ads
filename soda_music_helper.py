import cv2
import numpy as np
import subprocess
import time
import random
import re
import os
from datetime import datetime

from rapidocr_onnxruntime import RapidOCR

# ================== 配置区 ==================
# 目标文字（按优先级：先点靠前的）
TARGETS = ["领取奖励", "继续观看", "领取成功", "立即解锁", "明日畅听", "提前领"]
# 置信度下限
OCR_SCORE = 0.5
# 允许的轻微识别误差（去空格后做包含/近似）
FUZZY = True
POLL_INTERVAL = 0.5
CLICK_COOLDOWN = 2.0
# 连续多少轮未命中才判定「异常页面」并返回（广告倒计时页不会命中目标，需给足余量）
MISS_LIMIT = 60
# ===== 抢点优化：右上角「领取成功」出现即点，不再等整屏 OCR =====
FAST_CHECK = True
# 「领取成功」按钮所在的右上角区域（相对屏幕 0~1）
FAST_ROI = {"x": (0.60, 1.0), "y": (0.0, 0.09)}
# 快速检查间隔（秒），比整屏 OCR 快很多
FAST_INTERVAL = 0.25
# 快速识别不到时，多久做一次整屏 OCR 兜底（秒）
FULL_OCR_GAP = 2.0
# 判定「倒计时已结束」的替代信号：右上角文字不再含「秒」
COUNTDOWN_KEY = "秒"
# 倒计时剩余多少秒时切换紧轮询
TIGHT_COUNTDOWN = 3
# 紧轮询间隔（秒），尽可能压小「出现→点击」延迟
TIGHT_INTERVAL = 0.05
# ===== 直播广告自救 =====
# 连续按返回无效几次后，改走上滑
BACK_FAIL_LIMIT = 2
# 直接（无冷却）连续点「领取成功」的最大次数，防重复点击
SUCCESS_MAX_REPEAT = 2
# 点击后多少秒内的「领取成功」视为残影，不再点
SUCCESS_RESIDUE_SEC = 1.5
# 未命中时是否随机上滑（默认关，避免误滑干扰排查）
ENABLE_RANDOM_SWIPE = False
SWIPE_PROB = 0.12
# 各目标允许点击的区域（相对屏幕宽高 0~1）
# 「领取奖励」「继续观看」必须在屏幕中央；「领取成功」常见右上角
TARGET_ROI = {
    "领取奖励": {"x": (0.25, 0.75), "y": (0.35, 0.70)},  # 中央
    "继续观看": {"x": (0.25, 0.75), "y": (0.35, 0.70)},  # 中央
    "领取成功": {"x": (0.0, 1.0), "y": (0.01, 0.97)},    # 几乎全屏（含右上）
}
CENTER_TARGETS = {"领取奖励", "继续观看"}
# 截图过大时缩小再 OCR，加快速度（坐标会按比例还原）
OCR_MAX_WIDTH = 720
# 每次点击保存标注截图，方便排查误点
SAVE_CLICK_DEBUG = True
# ===========================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEBUG_DIR = os.path.join(SCRIPT_DIR, "debug_clicks")
ocr_engine = None
click_seq = 0


def _find_adb():
    """优先用项目 tools 目录自带的 adb，保证版本和行为一致；
    自带不存在时才回退到 PATH。"""
    bundled = os.path.join(SCRIPT_DIR, "tools", "platform-tools", "adb.exe")
    if os.path.isfile(bundled):
        return bundled
    import shutil
    path_adb = shutil.which("adb") or shutil.which("adb.exe")
    if path_adb:
        return path_adb
    return "adb"  # 兜底，让 subprocess 自己报


ADB = _find_adb()


def get_ocr():
    global ocr_engine
    if ocr_engine is None:
        print("⏳ 加载 OCR 模型...")
        ocr_engine = RapidOCR()
        print("✅ OCR 就绪")
    return ocr_engine


def adb_command(cmd):
    return subprocess.run([ADB] + cmd, capture_output=True, text=True)


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_REMOTE_PNG = "/sdcard/_soda_shot.png"
# screencap 落盘 -> cat 拉回  (~1.9s)  vs  exec-out screencap (~1.7s，受 CPU 截图拖慢)
# 遥控手机上 screencap 本身要 1.5s，所以两条路差不多；默认用落盘版更稳。
_SHOT_MODE = "file"


def _decode_png(raw: bytes):
    """把 adb 传回的字节修好再解码。Windows 下 exec-out 会把 \\n 改写成 \\r\\n，
    污染 PNG 二进制（表现为 libpng error: PNG input buffer is incomplete）。"""
    if not raw:
        return None
    for data in (raw, raw.replace(b"\r\n", b"\n")):
        idx = data.find(_PNG_MAGIC)
        if idx < 0:
            continue
        buf = data[idx:]
        img = cv2.imdecode(np.frombuffer(buf, np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            return img
    return None


def _shot_via_file():
    """方案B：先落盘再 cat 取回，避开 exec-out 的行尾转换。"""
    subprocess.run(
        [ADB, "shell", "screencap", "-p", _REMOTE_PNG],
        capture_output=True, timeout=20,
    )
    r = subprocess.run(
        [ADB, "exec-out", "cat", _REMOTE_PNG],
        capture_output=True, timeout=30,
    )
    return _decode_png(r.stdout)


def _shot_via_execout():
    """方案A：直接 exec-out 截图，失败时由 _decode_png 做 \\r\\n 还原。"""
    r = subprocess.run(
        [ADB, "exec-out", "screencap", "-p"],
        capture_output=True, timeout=30,
    )
    if r.returncode != 0:
        return None
    return _decode_png(r.stdout)


def screenshot():
    order = (_shot_via_file, _shot_via_execout) if _SHOT_MODE == "file" \
        else (_shot_via_execout, _shot_via_file)
    for fn in order:
        try:
            img = fn()
        except Exception:
            img = None
        if img is not None:
            return img
    return None


def normalize_text(s: str) -> str:
    if not s:
        return ""
    s = s.strip().replace(" ", "").replace("\u3000", "")
    # 去掉 OCR 常见尾巴符号（如「领取成功×」）
    s = re.sub(r"[×xX✕✖×·•\|丨\[\]【】()（）\d:：]+$", "", s)
    s = re.sub(r"^[×xX✕✖·•\|丨]+", "", s)
    # 常见 OCR 混淆
    s = s.replace("领収", "领取").replace("领职", "领取").replace("领敢", "领取")
    s = s.replace("奨", "奖").replace("奬", "奖")
    s = s.replace("勵", "励")
    return s


def text_match(recognized: str, target: str) -> bool:
    a = normalize_text(recognized)
    b = normalize_text(target)
    if not a:
        return False
    # 排除标题/倒计时等提示文字
    if any(k in a for k in ["秒", "解锁", "后可领取", "第"]):
        return False
    if a == b or b in a:
        return True
    if not FUZZY:
        return False
    hit = sum(1 for ch in b if ch in a)
    return hit >= len(b)


def box_center(box):
    """box: 4 点 [[x,y], ...] -> (cx, cy)"""
    pts = np.array(box, dtype=np.float32)
    cx = float(pts[:, 0].mean())
    cy = float(pts[:, 1].mean())
    return cx, cy


def in_roi(cx, cy, sw, sh, target: str):
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    x0, x1 = roi["x"]
    y0, y1 = roi["y"]
    return x0 * sw <= cx <= x1 * sw and y0 * sh <= cy <= y1 * sh


def pos_pct(cx, cy, sw, sh):
    return cx / sw * 100.0, cy / sh * 100.0


def save_click_debug(screen, x, y, target, text, score, seq, ts):
    """保存带点击标记的截图，方便对照误点"""
    if not SAVE_CLICK_DEBUG:
        return None
    os.makedirs(DEBUG_DIR, exist_ok=True)
    vis = screen.copy()
    # 大红十字 + 圆，醒目
    cv2.drawMarker(vis, (x, y), (0, 0, 255), markerType=cv2.MARKER_CROSS, markerSize=60, thickness=3)
    cv2.circle(vis, (x, y), 28, (0, 0, 255), 3)
    cv2.circle(vis, (x, y), 6, (0, 255, 255), -1)
    # 画该目标 ROI 框
    sh, sw = screen.shape[:2]
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    x0, y0 = int(roi["x"][0] * sw), int(roi["y"][0] * sh)
    x1, y1 = int(roi["x"][1] * sw), int(roi["y"][1] * sh)
    cv2.rectangle(vis, (x0, y0), (x1, y1), (0, 255, 0), 2)
    label = f"#{seq} {target} | OCR:{text} | {score:.3f} | ({x},{y})"
    cv2.rectangle(vis, (0, 0), (min(sw, 20 + 14 * len(label)), 48), (0, 0, 0), -1)
    cv2.putText(vis, label, (10, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
    safe_target = re.sub(r"[^\w\u4e00-\u9fff]+", "_", target)
    path = os.path.join(DEBUG_DIR, f"{ts}_{seq:04d}_{safe_target}_{x}_{y}.png")
    cv2.imwrite(path, vis)
    return path


def log_click(screen, target, text, score, x, y, candidates, tag=""):
    """点击时打醒目日志 + 存调试图"""
    global click_seq
    click_seq += 1
    sh, sw = screen.shape[:2]
    px, py = pos_pct(x, y, sw, sh)
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    now = datetime.now().strftime("%H:%M:%S")

    print()
    print("=" * 60)
    print(f"  >>> 点击 #{click_seq}  [{now}]  {tag}<<<")
    print("=" * 60)
    print(f"  目标关键字 : 「{target}」")
    print(f"  OCR 原文   : 「{text}」")
    print(f"  归一化文本 : 「{normalize_text(text)}」")
    print(f"  置信度     : {score:.3f}  (阈值>={OCR_SCORE})")
    print(f"  点击坐标   : ({x}, {y})   屏幕={sw}x{sh}")
    print(f"  相对位置   : 水平 {px:.1f}%  垂直 {py:.1f}%  (左上=0%, 右下=100%)")
    print(f"  允许 ROI   : x={roi['x']}  y={roi['y']}")
    print(f"  候选数量   : {len(candidates)}")
    for i, (sc, cx, cy, t) in enumerate(candidates[:8], 1):
        mark = " <-- 实际点击" if i == 1 else ""
        cpx, cpy = pos_pct(cx, cy, sw, sh)
        print(
            f"    [{i}] 「{t}」 score={sc:.3f} "
            f"@({int(cx)},{int(cy)}) ~({cpx:.1f}%,{cpy:.1f}%){mark}"
        )
    path = save_click_debug(screen, x, y, target, text, score, click_seq, ts)
    if path:
        print(f"  调试截图   : {path}")
    print("=" * 60)
    print()


def run_ocr(screen, region=None, gray=False):
    """返回 [(text, score, cx, cy), ...]，坐标为原图像素。
    region=(x0,y0,x1,y1) 像素框时只识别该区域（坐标仍按整屏还原）。
    gray=True 时先转灰度再识别，小图上能省 30~40% 时间。"""
    h, w = screen.shape[:2]
    img = screen
    off_x = off_y = 0
    if region is not None:
        x0, y0, x1, y1 = [int(v) for v in region]
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(w, x1), min(h, y1)
        if x1 <= x0 or y1 <= y0:
            return []
        img = screen[y0:y1, x0:x1]
        off_x, off_y = x0, y0

    if gray and img.ndim == 3:
        img = cv2.cvtColor(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)

    ih, iw = img.shape[:2]
    scale = 1.0
    if iw > OCR_MAX_WIDTH:
        scale = OCR_MAX_WIDTH / float(iw)
        img = cv2.resize(img, (int(iw * scale), int(ih * scale)), interpolation=cv2.INTER_AREA)

    result, _ = get_ocr()(img)
    items = []
    if not result:
        return items

    inv = 1.0 / scale
    for row in result:
        # row: [box, text, score]
        if not row or len(row) < 3:
            continue
        box, text, score = row[0], row[1], float(row[2])
        if score < OCR_SCORE:
            continue
        cx, cy = box_center(box)
        cx = cx * inv + off_x
        cy = cy * inv + off_y
        items.append((str(text), score, cx, cy))
    return items


# ---------------- 快速通道：只盯右上角「领取成功」 ----------------

_last_full_ocr = 0.0
_success_hits = 0


def fast_roi_px(screen):
    sh, sw = screen.shape[:2]
    return (
        int(FAST_ROI["x"][0] * sw),
        int(FAST_ROI["y"][0] * sh),
        int(FAST_ROI["x"][1] * sw),
        int(FAST_ROI["y"][1] * sh),
    )


def pick_success(items, sw, sh):
    """从识别结果里挑一个「领取成功」候选，返回 (x, y, text, score) 或 None"""
    best = None
    for text, score, cx, cy in items:
        norm = normalize_text(text)
        if "领取" not in norm and "已领" not in norm:
            continue
        if "成功" not in norm:
            continue
        if not in_roi(cx, cy, sw, sh, "领取成功"):
            continue
        cand = (score, cx, cy, text)
        if best is None or cand[0] > best[0]:
            best = cand
    if best is None:
        return None
    score, cx, cy, text = best
    return int(round(cx)), int(round(cy)), text, score


def parse_countdown(items):
    """从右上角识别结果里读倒计时秒数。
    「20秒后可领取奖励」「03秒后可领取奖励×」→ 20 / 3。
    找不到返回 None。"""
    for text, score, cx, cy in items:
        norm = normalize_text(text)
        if COUNTDOWN_KEY not in norm:
            continue
        m = re.search(r"(\d{1,2})\s*秒", norm)
        if m:
            return int(m.group(1))
    return None


def try_fast_success(screen):
    """只 OCR 右上角小区域。命中「领取成功」就点，否则返回读到的倒计时。

    返回值：
        ("clicked", None)  已点击
        ("waiting", 秒数)  还在倒计时
        ("idle", None)     区域里什么都没有
    """
    global _success_hits
    if not FAST_CHECK:
        return ("idle", None)
    sh, sw = screen.shape[:2]
    t0 = time.time()
    items = run_ocr(screen, region=fast_roi_px(screen), gray=True)
    hit = pick_success(items, sw, sh)
    if not hit:
        return ("waiting", parse_countdown(items))
    x, y, text, score = hit
    log_click(screen, "领取成功", text, score, x, y,
              [(score, x, y, text)], tag=f"快速通道 {int((time.time()-t0)*1000)}ms")
    adb_command(["shell", "input", "tap", str(x), str(y)])
    _success_hits += 1
    return ("clicked", None)


def find_and_click(screen, items=None):
    """识别目标文字并点击。命中返回目标字符串，未命中返回 None"""
    sh, sw = screen.shape[:2]
    if items is None:
        items = run_ocr(screen)

    if not items:
        print("· OCR 无结果")
        return None

    # 调试：打印本帧识别到的中文相关片段
    preview = [f"{t}({s:.2f})@({int(x)},{int(y)})" for t, s, x, y in items if re.search(r"[\u4e00-\u9fff]", t)]
    if preview:
        print("· 识别:", " | ".join(preview[:12]))

    for target in TARGETS:
        candidates = []
        for text, score, cx, cy in items:
            if not text_match(text, target):
                continue
            if not in_roi(cx, cy, sw, sh, target):
                px, py = pos_pct(cx, cy, sw, sh)
                print(
                    f"· 跳过非目标区域「{target}」: 「{text}」 "
                    f"@({int(cx)},{int(cy)}) ~({px:.1f}%,{py:.1f}%)"
                )
                continue
            candidates.append((score, cx, cy, text))

        if not candidates:
            continue

        if target in CENTER_TARGETS:
            # 中央目标：置信度优先，其次更靠屏幕正中
            mid_x, mid_y = sw * 0.5, sh * 0.5
            candidates.sort(
                key=lambda c: (-c[0], (c[1] - mid_x) ** 2 + (c[2] - mid_y) ** 2)
            )
        else:
            # 「领取成功」等：置信度优先；同分偏右上
            candidates.sort(key=lambda c: (-c[0], c[2], -c[1]))

        score, cx, cy, text = candidates[0]
        x, y = int(round(cx)), int(round(cy))
        log_click(screen, target, text, score, x, y, candidates)
        adb_command(["shell", "input", "tap", str(x), str(y)])
        return target

    print("· 未找到:", " / ".join(TARGETS))
    return None


# 点完这些目标后不进入冷却，立刻下一轮识别
NO_COOLDOWN_TARGETS = {"领取成功"}
# 次要目标：主目标一轮都没命中时才尝试，避免抢占广告页
LOW_PRIORITY_TARGETS = {"立即解锁", "明日畅听", "提前领"}

import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

print("🚀 Soda Music Helper 启动（OCR 文字识别 + ADB 点击）")
print(f"   adb: {ADB}")
print(f"   目标: {TARGETS}  置信度>={OCR_SCORE}  轮询={POLL_INTERVAL}s")
print(f"   点击调试图目录: {DEBUG_DIR}")
print(f"   无冷却目标: {sorted(NO_COOLDOWN_TARGETS)}")
print(f"   快速通道: {'开' if FAST_CHECK else '关'}  右上角轮询={FAST_INTERVAL}s  整屏兜底={FULL_OCR_GAP}s")


def swipe_up(screen, why=""):
    h, w = screen.shape[:2]
    x = w // 2
    y1 = int(h * 0.72)
    y2 = int(h * 0.28)
    print(f"↕ 上滑划走 {why} ({x},{y1}) -> ({x},{y2})")
    adb_command(["shell", "input", "swipe", str(x), str(y1), str(x), str(y2), "300"])


def restart_app():
    print("🔄 划不走，强制重启目标 App")
    adb_command(["shell", "am", "force-stop", "com.luna.music"])
    time.sleep(1.2)
    adb_command(["shell", "monkey", "-p", "com.luna.music",
                 "-c", "android.intent.category.LAUNCHER", "1"])
    time.sleep(6.0)


miss_count = 0          # 连续未命中轮数
back_fail = 0           # 返回键连续无效次数
swipe_fail = 0          # 上滑连续无效次数
success_repeat = 0      # 连续点「领取成功」次数（防重复点击）
last_full = 0.0
countdown = None        # 上一次读到的倒计时秒数
_tight_noted = False    # 紧轮询提示只打一次

while True:
    try:
        loop_start = time.time()
        screen = screenshot()
        if screen is None:
            print("⚠️ 截图失败，检查 adb 连接")
            time.sleep(1.0)
            continue

        sh_h, sw_w = screen.shape[:2]

        # ---------- 第一优先：右上角「领取成功」快速通道 ----------
        # 注意：弹窗阶段弹窗后面仍可能残影着「领取成功」，所以连点到上限后
        # 必须让位给中央弹窗的「领取奖励」，否则会锁死在快速通道里空转。
        fast_state, fast_cd = try_fast_success(screen)
        if fast_state == "clicked":
            if success_repeat < SUCCESS_MAX_REPEAT:
                miss_count = 0
                back_fail = swipe_fail = 0
                success_repeat += 1
                countdown = None
                print(f"⚡ 「领取成功」已点（第{success_repeat}次），立即继续")
                continue
        elif fast_state == "waiting" and fast_cd is not None:
            countdown = fast_cd

        if success_repeat >= SUCCESS_MAX_REPEAT:
            print("· 快速通道连点已达上限，转整屏识别找中央「领取奖励」")
            success_repeat = 0
            need_full = True
            time.sleep(FAST_INTERVAL)   # 让残影淡出，避免整屏又抓到同一处
        else:
            need_full = (time.time() - last_full) >= FULL_OCR_GAP or miss_count == 0

        # ---------- 第二优先：整屏 OCR（找中央按钮 / 直播特征） ----------
        clicked = None
        is_live = False
        if need_full:
            last_full = time.time()
            items = run_ocr(screen)
            is_live = any(
                text in ["关注", "更多直播"] and cy < sh_h * 0.25
                for text, score, cx, cy in items
            )
            if is_live:
                pass  # 交给下面直播逻辑
            else:
                clicked = find_and_click(screen, items=items)

        if is_live:
            print("⚡ 检测到顶部[关注/更多直播]，秒退直播间！")
            adb_command(["shell", "input", "keyevent", "4"])
            time.sleep(1.0)
            back_fail += 1
            if back_fail >= BACK_FAIL_LIMIT:
                print("⚠️ 返回键无效（App 吞掉返回事件），改走上滑")
                swipe_up(screen, "直播广告")
                back_fail = 0
                swipe_fail += 1
                if swipe_fail >= 2:
                    restart_app()
                    swipe_fail = 0
                time.sleep(1.5)
            continue

        if clicked:
            miss_count = 0
            back_fail = swipe_fail = 0
            if clicked in NO_COOLDOWN_TARGETS:
                print(f"⚡ 「{clicked}」已点，跳过等待，立即继续识别")
                continue
            time.sleep(CLICK_COOLDOWN)
            continue

        # ---------- 未命中：按倒计时决定下一轮节奏 ----------
        elapsed = time.time() - loop_start
        if countdown is not None and countdown <= TIGHT_COUNTDOWN:
            # 倒计时快结束了，进入紧轮询，把「出现→点击」的延迟压到最小
            sleep_for = max(0.0, TIGHT_INTERVAL - elapsed)
            if not _tight_noted:
                print(f"🎯 倒计时 {countdown} 秒，切换紧轮询 {TIGHT_INTERVAL}s")
                _tight_noted = True
        else:
            sleep_for = max(0.0, FAST_INTERVAL - elapsed) if not need_full else POLL_INTERVAL
            _tight_noted = False
        time.sleep(sleep_for)

        if need_full:
            miss_count += 1
            if miss_count % 20 == 0:
                print(f"· 等待中… 连续 {miss_count} 轮未命中（广告可能还在倒计时）")
            if miss_count >= MISS_LIMIT:
                print(f"⚠️ 连续 {MISS_LIMIT} 轮未匹配，判定为异常页面，上滑并返回")
                adb_command(["shell", "input", "keyevent", "4"])
                swipe_up(screen, "异常页面")
                miss_count = 0
                time.sleep(1.5)

    except KeyboardInterrupt:
        print("\n已停止")
        break
    except Exception as e:
        print(f"⚠️ 错误: {e}")
        time.sleep(5)
