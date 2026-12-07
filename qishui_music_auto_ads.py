"""汽水音乐自动看广告工具的核心脚本。

原理：adb 截屏 → RapidOCR 读文字 → 匹配目标词 → adb 点击。
不注入 App、不读内存，App 改版后只要按钮文字还在就能用。
"""

import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime

import cv2
import numpy as np
from rapidocr_onnxruntime import RapidOCR

from device_backend import create_backend
from live_screen import LiveScreen

# 平台后端：Android 走 adb，iPhone 走 pymobiledevice3 CoreDevice。
# 控制台启动子进程时会通过 SODA_PLATFORM / SODA_DEVICE 指定。
BACKEND = create_backend()

# ================== 配置区 ==================
# 汽水音乐包名：Android 是 com.luna.music，iOS 是 com.soda.music
APP_PACKAGE = os.environ.get("SODA_APP_ID") or BACKEND.app_id

# 目标文字（按优先级：先点靠前的）
TARGETS = ["领取奖励", "继续观看", "领取成功", "立即解锁", "明日畅听", "提前领"]
OCR_SCORE = 0.5                # 置信度下限
FUZZY = True                   # 允许轻微识别误差
POLL_INTERVAL = 0.5            # 整屏 OCR 轮询间隔（秒）
CLICK_COOLDOWN = 2.0           # 点击中央按钮后的冷却
MISS_LIMIT = 60                # 连续多少轮未命中判定异常页
SUCCESS_MAX_REPEAT = 1         # 「领取成功」连点上限（弹窗残影只点一次）

# ===== 快速通道：只盯右上角，不等整屏 OCR =====
FAST_CHECK = True
FAST_ROI = {"x": (0.60, 1.0), "y": (0.0, 0.09)}
FAST_INTERVAL = 0.25           # 快速通道轮询间隔
FULL_OCR_GAP = 2.0             # 整屏 OCR 最小间隔
FAST_GRAY = True               # 小图先转灰度，省 30% 时间

# ===== 倒计时预测：算准归零时刻再醒 =====
COUNTDOWN_KEY = "秒"
TIGHT_COUNTDOWN = 3            # 剩余几秒进入紧轮询
TIGHT_INTERVAL = 0.05          # 紧轮询间隔
PREDICT_MARGIN = 1.0           # 提前多少秒进入窗口
SLEEP_CAP = 8.0                # 空闲单次最长睡眠

# ===== 盲点加速：归零瞬间直接按坐标点，省掉一次截图 =====
ENABLE_BLIND_TAP = True
BLIND_X_RATIO = 0.813          # 「领取成功」固定位置（实测）
BLIND_Y_RATIO = 0.061
BLIND_AHEAD = 0.15             # 提前多少秒开始盲点
BLIND_SETTLE = 0.35            # 盲点后等多久再截图验证

# ===== 直播弹窗：点右上角 × 关掉 =====
CLOSE_FAIL_LIMIT = 3           # 连续几次没找到 × 才用返回键
CLOSE_WAIT = 1.2               # 点完 × 等弹窗关闭
CLOSE_Y_RATIO = 0.07           # 右上角 × 搜索区域高度（占屏幕比例）

# iPhone 点完右上角「领取成功」后，中间「领取奖励」弹窗位置固定；
# 盲点一下可以省掉一次 1 秒左右的 CoreDevice 截图 + OCR。
IOS_BLIND_REWARD = True
IOS_REWARD_X_RATIO = 0.50
IOS_REWARD_Y_RATIO = 0.57

# ===== 自动入口：进 App 后自己点开「免费听」，不用手动开广告 =====
# 歌曲播放页右下角有个「免费听29天」胶囊，点它才会进激励广告流程。
# 脚本进来后如果一直停在播放页找不到目标，就会主动去点这个入口。
AUTO_LAUNCH_APP = True
AUTO_ENTER_AD = True
# 入口按钮要匹配的文字（「免费听29天」「免费听30天」都算）
AD_ENTRY_KEYS = ("免费听", "免费享")
# OCR 认不出入口时的兜底坐标（实测 vivo X100 1260x2800 上就是这儿）
# 关闭它可设为 None，只用 OCR 定位。
AD_ENTRY_BLIND = (0.750, 0.816)
# 连续未命中多少次才开始尝试点入口。
# 原来是 8 次，配上 ~3 秒的轮询要等 20 多秒才动手，太慢了。
# 现在 1 次即可：只要这一屏没认出任何广告目标（也没倒计时），
# 就认为人停在播放页，立刻去点「免费听」。
AD_ENTRY_AFTER_MISS = 1
# 点了入口之后等多久才允许再点（防止连点把广告点没了）
AD_ENTRY_RETRY = 8.0

# iOS 上「免费听」入口和「领取成功」都没有安卓那样的固定实测坐标，
# 默认关闭盲点，只靠 OCR 定位，避免点错位置。
if BACKEND.kind != "android":
    AD_ENTRY_BLIND = None
    ENABLE_BLIND_TAP = False

# ===== 其他 =====
# 是否让 scrcpy 在启动时关掉手机屏幕（真熄屏，仍能推流）
SCREEN_OFF_RUN = False

ENABLE_RANDOM_SWIPE = False
SWIPE_PROB = 0.12
SAVE_CLICK_DEBUG = True
OCR_MAX_WIDTH = 720

# ===== 点击调试图的留存策略 =====
# 原来每点一次存一张全屏 PNG，平均 1.4MB，跑一晚能攒几百 MB 还不清理。
# 改成：存 JPG（体积约 1/10）+ 默认只保留最近 N 张。
DEBUG_KEEP = 60          # 最多保留多少张调试图，0 表示不清理
DEBUG_JPEG_QUALITY = 72  # 调试图压缩质量（原图仅用于排查，不需要无损）

TARGET_ROI = {
    "领取奖励": {"x": (0.25, 0.75), "y": (0.35, 0.70)},
    "继续观看": {"x": (0.25, 0.75), "y": (0.35, 0.70)},
    "领取成功": {"x": (0.0, 1.0), "y": (0.01, 0.97)},
}
CENTER_TARGETS = {"领取奖励", "继续观看"}
NO_COOLDOWN_TARGETS = {"领取成功"}

# ===== 控制台覆盖：server.py 通过环境变量 SODA_CFG 传入 =====
try:
    _override = json.loads(os.environ.get("SODA_CFG", "") or "{}")
except Exception:
    _override = {}

EVENT_MODE = bool(_override.get("EVENT_MODE", False)) if isinstance(_override, dict) else False
if isinstance(_override, dict):
    for _k in ("TARGETS", "OCR_SCORE", "POLL_INTERVAL", "CLICK_COOLDOWN", "MISS_LIMIT",
               "FAST_CHECK", "FAST_INTERVAL", "FULL_OCR_GAP", "TIGHT_COUNTDOWN",
               "TIGHT_INTERVAL", "SUCCESS_MAX_REPEAT", "CLOSE_FAIL_LIMIT",
               "SAVE_CLICK_DEBUG", "FAST_GRAY", "ENABLE_BLIND_TAP",
               "DEBUG_KEEP", "AUTO_LAUNCH_APP", "AUTO_ENTER_AD", "AD_ENTRY_RETRY",
               "AD_ENTRY_AFTER_MISS", "BLIND_X_RATIO", "BLIND_Y_RATIO",
               "AD_ENTRY_BLIND", "TARGET_ROI"):
        if _k in _override:
            globals()[_k] = _override[_k]

# iPhone / iPhone 镜像的「看广告领时长」页面：卡片上的按钮文字是「领时长」。
# 安卓端没有这个文案，所以只在非 Android 平台把它加到目标列表最前面。
if BACKEND.kind != "android":
    TARGETS = list(TARGETS)
    if "跳过" not in TARGETS:
        TARGETS.insert(0, "跳过")
    if "领时长" not in TARGETS:
        TARGETS.insert(1, "领时长")
    # 广告顶部倒计时在 iPhone 上大约 y=10~15%，比安卓的 9% 更低一点
    FAST_ROI = {"x": (0.50, 1.0), "y": (0.0, 0.16)}
    # iPhone 广告/直播间的 × 在顶部约 12% 的位置，安卓是 7%
    CLOSE_Y_RATIO = 0.16
    SUCCESS_MAX_REPEAT = 1
    # iOS 视频页右下角有「免费听4天」，点它同样会直接进入激励广告，
    # 所以保持自动入口，不需要用户手动点。
    AUTO_ENTER_AD = True

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEBUG_DIR = os.path.join(SCRIPT_DIR, "debug_clicks")
ocr_engine = None
click_seq = 0


# ================== 基础工具 ==================

ADB = getattr(BACKEND, "adb_path", "ios-coredevice")


def log(msg):
    print(msg, flush=True)


SERVER_URL = os.environ.get("SODA_SERVER", "").rstrip("/")
_preview_last = 0.0


def push_preview(frame):
    """把脚本当前画面推给网页控制台，避免预览和脚本抢 iPhone 隧道。"""
    global _preview_last
    if BACKEND.kind == "android" or not SERVER_URL or frame is None:
        return
    now = time.time()
    if now - _preview_last < 0.2:
        return
    _preview_last = now
    try:
        h, w = frame.shape[:2]
        if w > 480:
            frame = cv2.resize(frame, (480, int(480 * h / w)),
                               interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame,
                               [cv2.IMWRITE_JPEG_QUALITY, 62])
        if not ok:
            return
        req = urllib.request.Request(
            SERVER_URL + "/api/script/frame",
            data=buf.tobytes(),
            headers={"Content-Type": "image/jpeg"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=0.8).read()
    except Exception:
        pass


def get_ocr():
    global ocr_engine
    if ocr_engine is None:
        log("⏳ 加载 OCR 模型...")
        ocr_engine = RapidOCR()
        log("✅ OCR 就绪")
    return ocr_engine


# ================== 画面来源 ==================
# 优先 scrcpy 实时流（30+ FPS，支持真熄屏），失败自动回退 adb 截图。
_live = None
_live_last_seq = -1


def start_live(screen_off=False):
    """启动实时画面源。脚本开始运行时调用一次。"""
    global _live
    if BACKEND.kind != "android":
        # iOS 的 CoreDevice 截图是原生接口，直接在 screenshot() 里调用即可
        return None
    if _live and _live.is_alive():
        return _live
    _live = LiveScreen(
        ADB, serial=BACKEND.serial, screen_off=screen_off,
        on_log=lambda m: log(f"   [影像] {m}"),
    )
    _live.start()
    # 等首帧，最多 8 秒；等不到就用截图兜底
    for _ in range(80):
        if _live.latest() is not None:
            log(f"✅ 实时画面就绪（{_live.mode}）")
            return _live
        time.sleep(0.1)
    log("⚠️ 实时流未出帧，改用截图模式")
    return _live


def stop_live():
    global _live
    if _live:
        _live.stop()
        _live = None


def screenshot():
    """取一帧画面。

    实时流有帧就直接用（几十毫秒）；没有才退回 adb 截图。
    """
    if _live is not None:
        f = _live.latest()
        if f is not None:
            push_preview(f)
            return f
    frame = BACKEND.screenshot()
    push_preview(frame)
    return frame


# ================== 文字处理 ==================

def normalize_text(s):
    if not s:
        return ""
    s = s.strip().replace(" ", "").replace("\u3000", "")
    s = re.sub(r"[×xX✕✖·•\|丨\[\]【】()（）\d:：]+$", "", s)
    s = re.sub(r"^[×xX✕✖·•\|丨]+", "", s)
    s = s.replace("领収", "领取").replace("领职", "领取").replace("领敢", "领取")
    s = s.replace("奨", "奖").replace("奬", "奖").replace("勵", "励")
    return s


def text_match(recognized, target):
    a = normalize_text(recognized)
    b = normalize_text(target)
    if not a:
        return False
    # 排除倒计时/标题类文字，防止误点
    if any(k in a for k in ("秒", "解锁", "后可领取", "第")):
        return False
    if a == b or b in a:
        return True
    if not FUZZY:
        return False
    return sum(1 for ch in b if ch in a) >= len(b)


def box_center(box):
    pts = np.array(box, dtype=np.float32)
    return float(pts[:, 0].mean()), float(pts[:, 1].mean())


def in_roi(cx, cy, sw, sh, target):
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    return (roi["x"][0] * sw <= cx <= roi["x"][1] * sw
            and roi["y"][0] * sh <= cy <= roi["y"][1] * sh)


# ================== OCR ==================

def run_ocr(screen, region=None, gray=False):
    """返回 [(text, score, cx, cy, right_x), ...]，坐标为原图像素。

    region=(x0,y0,x1,y1) 时只识别该区域，坐标按整屏还原。
    right_x 是识别框右边界，用于定位倒计时胶囊右边的 ×。
    """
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
        img = cv2.resize(img, (int(iw * scale), int(ih * scale)),
                         interpolation=cv2.INTER_AREA)

    try:
        result, _ = get_ocr()(img)
    except Exception:
        return []
    if not result:
        return []

    inv = 1.0 / scale
    items = []
    for row in result:
        if not row or len(row) < 3:
            continue
        box, text, score = row[0], row[1], float(row[2])
        if score < OCR_SCORE:
            continue
        cx, cy = box_center(box)
        cx = cx * inv + off_x
        cy = cy * inv + off_y
        right_x = max(p[0] for p in box) * inv + off_x
        items.append((str(text), score, cx, cy, right_x))
    return items


def fast_roi_px(screen):
    sh, sw = screen.shape[:2]
    return (int(FAST_ROI["x"][0] * sw), int(FAST_ROI["y"][0] * sh),
            int(FAST_ROI["x"][1] * sw), int(FAST_ROI["y"][1] * sh))


# ================== 点击与日志 ==================

def save_click_debug(screen, x, y, target, seq):
    if not SAVE_CLICK_DEBUG:
        return None
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        vis = screen.copy()
        cv2.drawMarker(vis, (x, y), (0, 0, 255), cv2.MARKER_CROSS, 60, 3)
        cv2.circle(vis, (x, y), 28, (0, 0, 255), 3)

        # 存 JPG 而不是 PNG：这类调试图只是给人眼排查用的，
        # 无损保存会把单张顶到 1.5MB 以上，没必要。
        path = os.path.join(
            DEBUG_DIR,
            f"{datetime.now():%Y%m%d_%H%M%S}_{seq:04d}_{target}_{x}_{y}.jpg")
        ok, buf = cv2.imencode(
            ".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, DEBUG_JPEG_QUALITY])
        if not ok:
            return None
        with open(path, "wb") as f:
            f.write(buf.tobytes())

        prune_debug_dir()
        return path
    except Exception:
        return None


def prune_debug_dir():
    """只保留最近 DEBUG_KEEP 张调试图，其余按时间从旧到新删掉。

    不清的话跑一晚就是几百 MB，而且越积越多。
    """
    if DEBUG_KEEP <= 0:
        return
    try:
        files = [
            os.path.join(DEBUG_DIR, n) for n in os.listdir(DEBUG_DIR)
            if n.lower().endswith((".png", ".jpg", ".jpeg"))
        ]
    except Exception:
        return

    if len(files) <= DEBUG_KEEP:
        return

    files.sort(key=lambda p: os.path.getmtime(p))
    for p in files[:-DEBUG_KEEP]:
        try:
            os.remove(p)
        except Exception:
            pass


def log_click(screen, target, x, y):
    """点一次就输出一行；控制台模式下附带结构化事件供 server 统计。"""
    global click_seq
    click_seq += 1
    if EVENT_MODE:
        log("@@EVENT@@" + json.dumps(
            {"type": "click", "target": target, "seq": click_seq},
            ensure_ascii=False))
        log(f"✅ 第 {click_seq} 次点击 · 「{target}」")
    else:
        log(f"✅ [{click_seq}] 「{target}」 @({x},{y})")
    save_click_debug(screen, x, y, target, click_seq)


def tap(x, y):
    BACKEND.tap(x, y)


# ================== 目标识别 ==================

def pick_success(items, sw, sh):
    """挑「领取成功」候选，返回 (x, y, text) 或 None。"""
    best = None
    for it in items:
        norm = normalize_text(it[0])
        if "成功" not in norm:
            continue
        if "领取" not in norm and "已领" not in norm:
            continue
        if not in_roi(it[2], it[3], sw, sh, "领取成功"):
            continue
        if best is None or it[1] > best[1]:
            best = it
    if best is None:
        return None
    return int(round(best[2])), int(round(best[3])), best[0]


def parse_countdown(items):
    """读倒计时秒数；没有返回 None。"""
    for it in items:
        norm = normalize_text(it[0])
        if COUNTDOWN_KEY not in norm:
            continue
        m = re.search(r"(\d{1,2})\s*秒", norm)
        if m:
            return int(m.group(1))
    return None


def has_center_popup(screen):
    """检测屏幕中央是否有弹窗卡片。

    旧做法只看中央亮度，广告是白墙或浅色画面时会误判，把真正的
    「领取成功」也跳过。现在要求同时满足两个特征：
      1. 中央是明亮卡片（亮度高）
      2. 卡片四周有明显暗边（弹窗外面的蒙层）
    这样浅色广告画面不会被误认成弹窗。
    """
    h, w = screen.shape[:2]
    inner = screen[int(h * 0.32):int(h * 0.68), int(w * 0.18):int(w * 0.82)]
    if inner.size == 0:
        return False
    if float(inner.mean()) <= 175.0:
        return False

    # 弹窗外的蒙层：左右两侧靠近屏幕边缘的竖条
    left = screen[int(h * 0.32):int(h * 0.68), 0:int(w * 0.06)]
    right = screen[int(h * 0.32):int(h * 0.68), int(w * 0.94):w]
    edge = (float(left.mean()) + float(right.mean())) / 2.0

    # 卡片明显比外侧亮，才认为是弹窗
    return (float(inner.mean()) - edge) > 55.0


def find_close_x(screen):
    """在右上角找关闭用的 ×，纯图像识别，不依赖任何文字。

    直播间弹窗、普通广告的关闭按钮都在右上角，是白色细线交叉。
    取右侧 16% 宽、顶部 7% 高的区域，白色像素的重心就是 × 中心。
    """
    h, w = screen.shape[:2]
    # 取最右侧一条窄带：× 永远贴在屏幕右边缘，往左会撞到文字
    x0, x1 = int(w * 0.90), w
    y0, y1 = 0, int(h * CLOSE_Y_RATIO)
    if x1 <= x0 or y1 <= y0:
        return None

    roi = screen[y0:y1, x0:x1]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    _, th = cv2.threshold(gray, 195, 255, cv2.THRESH_BINARY)

    # 找连通块，取最靠右那一个，避免被左侧文字带偏
    n, labels, stats, cents = cv2.connectedComponentsWithStats(th, 8)
    if n <= 1:
        return None

    best = None
    for i in range(1, n):
        x, y, cw, ch, area = stats[i]
        if area < 15:
            continue
        # × 的形状接近正方形，长宽比在 0.5~2 之间
        if ch == 0:
            continue
        ratio = cw / float(ch)
        if not (0.4 <= ratio <= 2.5):
            continue
        if best is None or x > best[0]:
            best = (x, i)

    if best is None:
        return None

    i = best[1]
    cx = x0 + cents[i][0]
    cy = y0 + cents[i][1]
    return int(cx), int(cy)


def tap_close_x(screen):
    pt = find_close_x(screen)
    if not pt:
        return False
    x, y = pt
    log("⚡ 关闭弹窗")
    tap(x, y)
    time.sleep(CLOSE_WAIT)
    return True


def find_and_click(screen, items):
    """在整屏识别结果里找目标并点击，返回命中的目标名或 None。"""
    sw = screen.shape[1]
    sh = screen.shape[0]

    for target in TARGETS:
        cands = []
        for it in items:
            if not text_match(it[0], target):
                continue
            if not in_roi(it[2], it[3], sw, sh, target):
                continue
            cands.append(it)
        if not cands:
            continue

        if target in CENTER_TARGETS:
            mx, my = sw * 0.5, sh * 0.5
            cands.sort(key=lambda c: (-c[1], (c[2] - mx) ** 2 + (c[3] - my) ** 2))
        else:
            cands.sort(key=lambda c: (-c[1], c[3], -c[2]))

        best = cands[0]
        x, y = int(round(best[2])), int(round(best[3]))
        log_click(screen, target, x, y)
        tap(x, y)
        return target
    return None


def blind_tap_success(sw, sh):
    """倒计时归零瞬间直接按固定坐标点，省掉一次截图 + OCR。"""
    x, y = int(sw * BLIND_X_RATIO), int(sh * BLIND_Y_RATIO)
    tap(x, y)
    return x, y


def is_ad_entry_text(text):
    """判断一段 OCR 文字是不是「免费听」入口。

    实测页面上的形态有：
        免费听29天 / 免费听30天 / 免费听 / 免费享30天
    OCR 偶尔会把「听」认成形近字，所以再兜几个常见误识别。
    """
    t = normalize_text(text)
    if not t:
        return False

    # 入口胶囊本身很短：「免费听29天」最长也就 6~7 个字。
    # 一旦识别结果很长，多半是日志行、说明文字，直接排除，
    # 否则会把「自动进入广告：开（入口关键词【免费听…】）」也当成按钮。
    if len(t) > 10:
        return False

    for k in AD_ENTRY_KEYS:
        if k in t:
            return True

    # 形近兜底：「免费」开头且带个位数天数，比如「免费斤29天」
    if t.startswith("免费") and any(ch.isdigit() for ch in t):
        return True
    return False


def find_ad_entry(items, sw=None, sh=None):
    """在 OCR 结果里找「免费听」入口胶囊。

    歌曲播放页右下角显示「免费听29天」，点它才进激励广告流程。
    返回 (x, y, 命中文字) 或 None。

    打分规则：优先页面下半部（入口固定在歌曲信息那一行）、
    再优先靠右（右下角），最后看 OCR 置信度。
    """
    best = None
    for it in items:
        if not is_ad_entry_text(it[0]):
            continue
        x, y = it[2], it[3]
        # 位置权重：下半屏 + 靠右 得高分
        pos = 0.0
        if sh:
            pos += (y / float(sh)) * 2.0
        if sw:
            pos += (x / float(sw))
        score = (pos, it[1])
        if best is None or score > best[0]:
            best = (score, it)

    if best is None:
        return None
    it = best[1]
    return int(round(it[2])), int(round(it[3])), it[0]


def find_reward_center_entry(items, sw, sh):
    """找 iPhone 顶部「听歌已赚 xxx 金币」胶囊，点它进「看广告领时长」页面。"""
    best = None
    for it in items:
        t = normalize_text(it[0])
        if "听歌已赚" not in t and not ("听歌" in t and "金币" in t):
            continue
        x, y = it[2], it[3]
        # 胶囊固定在右上角：越靠右、越靠上越优先
        score = (x / float(sw)) + (1.0 - y / float(sh))
        if best is None or score > best[0]:
            best = (score, it)
    if best is None:
        return None
    it = best[1]
    return int(round(it[2])), int(round(it[3])), it[0]


def enter_ad(screen, items, allow_blind=False):
    """点开「免费听」入口。成功返回 True。

    allow_blind=True 时，OCR 认不出就按实测坐标直接点，
    保证无论如何都能进广告（手机横竖屏/字号一致时位置是固定的）。
    """
    sh, sw = screen.shape[:2]

    hit = find_ad_entry(items, sw, sh)
    if hit:
        x, y, txt = hit
        log_click(screen, "免费听入口", x, y)
        log(f"🎬 自动点开「{txt}」进入广告")
        tap(x, y)
        return True

    if allow_blind and AD_ENTRY_BLIND:
        bx, by = AD_ENTRY_BLIND
        x, y = int(sw * bx), int(sh * by)
        log_click(screen, "免费听入口(坐标)", x, y)
        log(f"🎬 没认到入口文字，按固定坐标点「免费听」({x},{y})")
        tap(x, y)
        return True

    return False


def launch_app():
    """把汽水音乐拉到前台。"""
    BACKEND.launch_app(APP_PACKAGE)
    log("▶️ 已在设备上打开汽水音乐")


# ================== 主循环 ==================

def main():
    log("🚀 汽水音乐自动看广告工具已启动（OCR 识别 + 自动点击）")
    log(f"   平台: {BACKEND.kind}   设备接口: {ADB}")
    log(f"   目标: {TARGETS}")
    log(f"   快速通道: {'开' if FAST_CHECK else '关'}  "
        f"盲点: {'开' if ENABLE_BLIND_TAP else '关'}")

    # 启动先清一次历史调试图，避免之前攒下的几百 MB 一直占着盘
    if SAVE_CLICK_DEBUG:
        prune_debug_dir()
        log(f"   调试图保留最近 {DEBUG_KEEP} 张（超出自动清理）")

    # 把汽水音乐拉到前台，省得用户先手动打开
    if AUTO_LAUNCH_APP:
        try:
            launch_app()
        except Exception as e:
            log(f"   ⚠️ 启动 App 失败: {e}")

    if AUTO_ENTER_AD:
        log(f"   自动进入广告: 开（入口关键词 {list(AD_ENTRY_KEYS)}）")

    if BACKEND.kind != "android":
        log(f"⏳ 正在连接 {BACKEND.kind} 设备（首次连接需要几秒）…")
        if not BACKEND.start():
            log(f"   ⚠️ 设备连接失败: {BACKEND.init_error}")
    start_live(screen_off=SCREEN_OFF_RUN and BACKEND.kind == "android")

    miss_count = 0
    close_fail = 0
    success_repeat = 0
    last_full = 0.0
    countdown = None
    cd_target = None
    blind_done = False
    tight_noted = False
    ad_miss = 0            # 连续多少次没找到广告目标
    last_ad_entry = 0.0    # 上次尝试点「免费听」入口的时间
    last_reward_center = 0.0

    while True:
        try:
            loop_start = time.time()
            screen = screenshot()
            if screen is None:
                log("⚠️ 截图失败，检查连接")
                time.sleep(1.0)
                continue

            sh, sw = screen.shape[:2]

            # ---------- 1. 右上角快速通道 ----------
            items_fast = run_ocr(screen, region=fast_roi_px(screen), gray=FAST_GRAY)

            # 中央有弹窗时，右上角的「领取成功」只是背景残影，不要去点它
            popup = has_center_popup(screen)
            hit = None if popup else pick_success(items_fast, sw, sh)

            if hit and success_repeat < SUCCESS_MAX_REPEAT:
                x, y, _ = hit
                log_click(screen, "领取成功", x, y)
                tap(x, y)
                success_repeat += 1
                miss_count = 0
                countdown = None
                cd_target = None
                blind_done = False
                if BACKEND.kind != "android" and IOS_BLIND_REWARD:
                    # 点完「领取成功」后弹窗里一定有「领取奖励」；直接按屏幕比例点，
                    # 少一次截图（iPhone CoreDevice 截图约 1 秒，能明显减少延迟）。
                    time.sleep(0.75)
                    tap(sw * IOS_REWARD_X_RATIO, sh * IOS_REWARD_Y_RATIO)
                    log("⚡ 盲点「领取奖励」")
                    success_repeat = 0
                continue

            cd = parse_countdown(items_fast)
            if cd is not None and cd != countdown:
                countdown = cd
                cd_target = time.time() + cd
                blind_done = False

            if success_repeat >= SUCCESS_MAX_REPEAT:
                success_repeat = 0

            # ---------- 2. 盲点：预测时刻一到直接点 ----------
            if ENABLE_BLIND_TAP and cd_target and not blind_done:
                if time.time() >= cd_target - BLIND_AHEAD:
                    blind_tap_success(sw, sh)
                    blind_done = True
                    log("⚡ 盲点领取")
                    time.sleep(BLIND_SETTLE)
                    continue

            # ---------- 3. 整屏 OCR ----------
            clicked = None
            items = []
            do_full = (time.time() - last_full) >= FULL_OCR_GAP or miss_count == 0
            if do_full:
                last_full = time.time()
                items = run_ocr(screen)
                # iOS 广告顶部的「xx 秒后可领奖励」可能落在快速通道边缘，
                # 整屏 OCR 再补一次倒计时解析，避免把广告误判成弹窗而点 ×。
                cd_full = parse_countdown(items)
                if cd_full is not None and cd_full != countdown:
                    countdown = cd_full
                    cd_target = time.time() + cd_full
                    blind_done = False
                clicked = find_and_click(screen, items)

            if clicked:
                miss_count = 0
                ad_miss = 0
                if clicked not in NO_COOLDOWN_TARGETS:
                    time.sleep(CLICK_COOLDOWN)
                continue

            # ---------- 3.2 iOS：自动进入「看广告领时长」页面 ----------
            # 参考 qishuiAScriptProject：视频页右上角有「听歌已赚 xxx 金币」胶囊，
            # 点它进入「看广告 免费听VIP / 领时长」卡片。
            if BACKEND.kind != "android" and do_full and countdown is None:
                hit_center = find_reward_center_entry(items, sw, sh)
                if hit_center and time.time() - last_reward_center >= 6:
                    x, y, txt = hit_center
                    last_reward_center = time.time()
                    log_click(screen, "金币入口", x, y)
                    log(f"🎁 打开「{txt}」进入看广告领时长页面")
                    tap(x, y)
                    time.sleep(1.5)
                    continue

            # ---------- 3.5 自动点开「免费听」入口 ----------
            # 放在「点 × 关闭弹窗」之前：一进来就判断，
            # 不然会先傻点好几次 × 再轮到入口，白白拖十几秒。
            #
            # 触发条件很宽松：这一屏既没有倒计时、也没认出任何广告目标，
            # 就认为人还停在歌曲播放页，直接点「免费听29天」进广告。
            if AUTO_ENTER_AD and countdown is None and do_full:
                # 屏幕上要是真能看到入口文字，立刻点，不用等计数
                has_entry_text = bool(find_ad_entry(items, sw, sh))
                if has_entry_text or ad_miss >= AD_ENTRY_AFTER_MISS:
                    if time.time() - last_ad_entry >= AD_ENTRY_RETRY:
                        last_ad_entry = time.time()
                        if enter_ad(screen, items, allow_blind=not has_entry_text):
                            ad_miss = 0
                            miss_count = 0
                            close_fail = 0
                            log("🎬 已点开入口，等待广告开始…")
                            time.sleep(1.5)
                            continue
                        ad_miss = 0
                else:
                    ad_miss += 1

            # ---------- 4. 找不到目标时判断是否该点 × ----------
            # 关键：只要读到倒计时，说明广告正在正常播放，
            # 此时绝不能点 ×（那是在关闭广告，会触发「继续观看」挽留弹窗）。
            playing = countdown is not None

            # iPhone 广告结束会自动进入直播间。直播间右上角有「更多直播」，
            # 用文字信号定位后按固定比例点 ×；不能像安卓那样扫描右上角
            # 白色像素，否则会把 iPhone 状态栏的时间/电量当成交叉按钮。
            if BACKEND.kind != "android" and not playing and do_full:
                if any("更多直播" in normalize_text(it[0]) for it in items):
                    log("⚡ 关闭直播广告")
                    tap(sw * 0.97, sh * 0.115)
                    close_fail = 0
                    miss_count = 0
                    time.sleep(CLOSE_WAIT)
                    continue

            # 另一个关键：如果屏幕上有「免费听」入口，说明这是歌曲播放页，
            # 不是被弹窗挡住 —— 之前这里会把右上角的搜索图标当成 ×，
            # 一路猛点，白等二十多秒才轮到真正的入口。
            on_song_page = bool(find_ad_entry(items, sw, sh))

            if not playing and not on_song_page and BACKEND.kind == "android":
                # 没有倒计时、也不是歌曲页，才算「可能被挡住了」
                if tap_close_x(screen):
                    close_fail = 0
                    miss_count = 0
                    countdown = None
                    cd_target = None
                    blind_done = False
                    continue

                close_fail += 1
                if close_fail >= CLOSE_FAIL_LIMIT:
                    log("⚠️ 页面无响应，按返回键")
                    BACKEND.back()
                    close_fail = 0
                    time.sleep(CLOSE_WAIT)
                    continue
            else:
                # 广告播放中 / 歌曲页：什么都不做，别乱点
                close_fail = 0

            # ---------- 5. 按倒计时决定睡眠 ----------
            elapsed = time.time() - loop_start
            now = time.time()
            if cd_target:
                remain = cd_target - now
                if remain > PREDICT_MARGIN + 1:
                    sleep_for = min(remain - PREDICT_MARGIN, SLEEP_CAP)
                    tight_noted = False
                else:
                    sleep_for = max(0.0, TIGHT_INTERVAL - elapsed)
                    if not tight_noted:
                        log("🎯 倒计时归零窗口")
                        tight_noted = True
            elif countdown is not None and countdown <= TIGHT_COUNTDOWN:
                sleep_for = max(0.0, TIGHT_INTERVAL - elapsed)
            else:
                sleep_for = max(0.0, FAST_INTERVAL - elapsed)
            time.sleep(sleep_for)

            miss_count += 1
            if miss_count >= MISS_LIMIT:
                log("⚠️ 长时间未命中，按返回键")
                BACKEND.back()
                miss_count = 0
                time.sleep(1.5)

        except KeyboardInterrupt:
            log("\n已停止")
            break
        except Exception as e:
            log(f"⚠️ 错误: {e}")
            time.sleep(3)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        main()
    finally:
        stop_live()
        if BACKEND.kind != "android":
            try:
                BACKEND.close()
            except Exception:
                pass
