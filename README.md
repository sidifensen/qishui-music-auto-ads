# 汽水音乐自动看广告工具

通过 ADB（安卓）或 Apple CoreDevice（iPhone）连接手机，在本地网页控制台点「启动」，
脚本就会自动进入激励视频广告、识别领取按钮并领取免费听歌时长。

现在同一套 OCR / 点击逻辑支持三种组合：

| 主机 | 目标设备 | 状态 | 连接方式 |
|------|----------|------|----------|
| Windows 10 / 11 | Android 7.0+ | ✅ 原版能力 | USB / 无线 ADB |
| macOS | Android 7.0+ | ✅ 新增 | USB / 无线 ADB |
| macOS | iPhone（iOS 17+） | ✅ 新增，免越狱 | USB（CoreDevice） |

![汽水音乐自动看广告工具的网页控制台，包含手机预览、领取统计和运行日志](shots/ui_new.png)

---

## 多重优化一览

| 优化点 | 做法 | 效果 |
|--------|------|------|
| **快速通道** | 只对右上角约 9% 区域做小图 OCR | 从「领取成功」出现到点下去约 **0.3 秒** |
| **实时推流** | 走 scrcpy H.264 推流，不再反复截图 | 取一帧只要几毫秒，10~30 FPS |
| **假熄屏** | scrcpy 关闭屏幕背光但保持系统唤醒 | 屏幕全黑看不见，脚本照常点击 |
| **无线连接** | mDNS 自动发现 + 一键连接 + 端口记忆 | 换端口也不用重新填地址 |
| **多设备去重** | 按 product+model 归并同一条手机 | 避免 `more than one device` 报错 |
| **调试图瘦身** | JPG 压缩 + 只留最近 60 张 | 单张 1467 KB → **55 KB**，不再堆积几百 MB |
| **OCR 提速** | 灰度预处理 + 目标 ROI 限定 | 整屏识别耗时明显下降 |

> iPhone 模式通过苹果 CoreDevice 的原生截图 / HID 接口工作，
> 没有 scrcpy 推流和假熄屏，但同样支持快速通道、OCR、盲点领取，
> 具体见下方「iPhone（iOS）使用说明」。

---

## 功能特点

- **OCR 文字识别驱动**：用 RapidOCR 读取屏幕上的文字来定位按钮，不依赖控件 ID，App 改版后只要按钮文字还在就能继续用
- **右上角快速通道**：只对右上角约 9% 高度的区域做小图 OCR，从「领取成功」出现到点下去约 0.3 秒
- **整屏兜底识别**：每 2 秒做一次全屏 OCR，负责找中央的「领取奖励」等按钮，并判断是否误入直播间
- **防误点**：按区域（ROI）限定每个目标可点击的范围，并过滤「再看 38 秒后可领取奖励」这类倒计时文字，避免把提示语当按钮点
- **防卡死**：广告播放期间（30~40 秒无目标）有 72 秒容忍度，不会中途乱按返回键；连续未命中超时后自动上滑刷新
- **直播广告自救**：识别到页面顶部出现「关注 / 更多直播」就退；返回键被 App 拦截时自动改走上滑，划不走再重启 App
- **可回溯**：每次点击都会把带红十字标记和 ROI 框的截图存进 `debug_clicks/`，点错能一眼看出原因（自动限流，不会撑爆硬盘）
- **安卓工具箱自带**：`tools/platform-tools/` 内嵌 Windows 版 adb，`tools/scrcpy/` 内嵌 Windows 版 scrcpy；macOS 用 Homebrew 安装

---

## 目录结构

```
qishui-music-auto-ads/
├── server.py                  # Web 控制台后端（FastAPI）
├── qishui_music_auto_ads.py   # 核心自动化脚本（OCR / 点击 / 主循环）
├── device_backend.py          # 跨平台设备层：Android(adb) / iOS(CoreDevice)
├── doctor.py                  # 环境自检（adb / scrcpy / iPhone）
├── live_screen.py             # scrcpy 实时推流（Windows 命名管道 / macOS FIFO）
├── ui/index.html              # 网页控制台界面
├── 启动.bat                   # Windows 一键启动
├── setup_mac.sh               # macOS 一键安装依赖
├── start_mac.command          # macOS 双击启动
├── requirements.txt           # Python 依赖
├── README.md                  # 本文件
├── tools/
│   ├── platform-tools/        # 内置 adb（Windows 版）
│   └── scrcpy/                # 内置 scrcpy（Windows 版）
└── debug_clicks/              # 运行时生成的点击标注截图
```

---

## 环境要求

| 项目 | 要求 |
|------|------|
| 主机 | Windows 10 / 11，或 macOS 13+（Apple Silicon / Intel 均可） |
| Python | 3.9 及以上（推荐 3.12） |
| Android 手机 | Android 7.0 及以上 |
| iPhone | iOS 17.0 及以上，免越狱 |
| 连接方式 | Android：USB 或同 WiFi 无线调试；iPhone：USB 数据线 |
| 依赖库 | 见 requirements.txt |

### macOS 需要安装的系统工具

```bash
brew install scrcpy
brew install android-platform-tools
```

`setup_mac.sh` 会自动检查并尝试安装。iPhone 模式还需要：

```bash
./.venv/bin/pip install pymobiledevice3   # requirements.txt 已包含（macOS）
```

---

## 实时画面与熄屏运行

脚本通过 scrcpy 推流拿画面，不是反复截图：

- 帧率约 10~30 FPS（受 WiFi / USB 带宽影响），取一帧只要几毫秒
- 预览和脚本共用同一份画面流，不会互相抢带宽
- 支持**真熄屏**：`--turn-screen-off` 关掉手机屏幕背光，推流不中断

拿不到推流时会自动退回 adb 截图模式，功能不受影响，只是慢一些。

### 熄屏运行

点一下「熄屏运行」，手机屏幕会整个黑掉，但系统保持唤醒、脚本照常在后台点击。

底层是 `scrcpy --turn-screen-off`：把背光压到接近 0，同时保持 `mWakefulness=Awake`，
所以触摸坐标依然有效。再点一下就会亮回来。

> 注意：假熄屏期间 scrcpy 需要常驻。如果手动关掉 scrcpy 进程，屏幕会立刻亮回来。

---

## 快速开始

### Windows：控制 Android 手机

#### 一、手机设置（只需做一次）

1. 打开「设置 → 关于手机」，连续点击「版本号」7 次，直到提示已进入开发者模式
2. 回到设置，进入「开发者选项」，开启：
   - **USB 调试**（必须）
   - **USB 调试（安全设置）** 或 **允许模拟点击**（小米 / vivo / OPPO 等机型必须开启，否则脚本只能识别、点不下去）
3. 数据线连接电脑，手机弹出「是否允许 USB 调试」时勾选「一直允许」并确认
4. 手机 USB 连接方式选「传输文件 / 管理文件」，不要选「仅充电」

#### 二、安装依赖

首次运行 `启动.bat` 会自动安装缺少的 Python 依赖。也可以提前在项目目录安装：

```bash
pip install -r requirements.txt
```

国内网络较慢可加镜像：

```bash
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

#### 三、确认设备已连接

```bash
tools\platform-tools\adb.exe devices
```

看到设备序列号后面是 `device` 才算连好：

```
List of devices attached
<设备序列号>    device
```

#### 四、开始运行

1. 双击 `启动.bat`，首次启动时等待依赖安装完成
2. 批处理会自动打开网页控制台，也可以手动访问 **http://127.0.0.1:7788**
3. 点「一键连接」，手机弹出授权时点「允许」
4. 手机打开汽水音乐，进入「看广告领时长」页面
5. 在网页上点 **启动**

---

### macOS：控制 Android 手机

1. 安装 Homebrew（如果还没有）：<https://brew.sh>
2. 在项目目录执行：

```bash
./setup_mac.sh
```

3. 双击 `start_mac.command`（或终端执行 `./start_mac.command`；若 macOS 提示未验证开发者，右键 → 打开）
   - 可先运行 `./.venv/bin/python doctor.py` 自检 adb / scrcpy / iPhone
4. 浏览器打开 <http://127.0.0.1:7788>
5. 手机设置与 Windows 版相同（开发者选项 + USB 调试 + USB 调试安全设置）
6. 平台选择「安卓」，点「一键连接」

macOS 会自动使用 Homebrew 安装的 `adb` 和 `scrcpy`。
如果提示 `adb: command not found`，执行 `brew install android-platform-tools`。

---

### iPhone（iOS）使用说明

![iPhone 模式控制台，电脑通过 USB 控制 iPhone 观看广告领取免费听歌时长](shots/ui_ios.png)

iPhone 没有 ADB，本工具使用苹果给 Xcode / `devicectl` 用的 CoreDevice 开发者服务：
原生截屏 + 虚拟触摸（Universal HID）+ App 启动。**不需要越狱，也不需要安装 Appium。**

#### 支持范围

| 能力 | iPhone 模式 |
|------|-------------|
| 截屏 OCR | ✅ `ScreenCaptureService` |
| 点击 / 滑动 | ✅ `UniversalHIDService` |
| 启动汽水音乐 | ✅ `AppServiceService` |
| 实时 30 FPS 预览 | ❌ 通过 CoreDevice 截图，通常 1~5 FPS，够 OCR 用 |
| 假熄屏 | ❌ iOS 不支持；请保持屏幕常亮 |
| 勿扰 / 音量 / 亮度控制 | ❌ iOS 无对应开发者接口 |

#### 一次性准备

1. iPhone 系统 **iOS 17.0 或更高**
2. iPhone 打开「设置 → 隐私与安全性 → 开发者模式」，打开后按提示重启并确认
3. 数据线连接 Mac，iPhone 弹出「要信任此电脑吗？」点「信任」并输入锁屏密码
4. 执行依赖安装（`setup_mac.sh` 已包含）：

```bash
./.venv/bin/pip install pymobiledevice3
```

5. 首次挂载 Developer Disk Image（需要联网，需在 iPhone 解锁状态）：

```bash
./.venv/bin/pymobiledevice3 mounter auto-mount
```

6. 确认设备能被识别：

```bash
./.venv/bin/pymobiledevice3 usbmux list
```

#### 开始运行

1. 启动 `start_mac.command`
2. 网页左侧平台选择 **iPhone**
3. 点「一键连接」，看到 iPhone 序列号即连接成功
4. iPhone 打开汽水音乐，进入「看广告领时长」页面
5. 点「启动」

脚本会通过 `com.soda.music` 自动打开汽水音乐、跳过开屏广告，并自动点开
「免费听 X 天」入口进入广告；之后等待倒计时、点「领取成功」、点「领取奖励」循环领取。

> 脚本运行时的网页预览由脚本子进程把最新画面推送给控制台，不会额外占用
> iPhone 的 CoreDevice 连接，所以可以一边运行一边看预览。

#### iOS 常见问题

| 现象 | 处理 |
|------|------|
| `Device is not connected` | 换一根支持数据传输的线；解锁 iPhone；确认已点「信任」 |
| `Developer Mode is not enabled` | 设置 → 隐私与安全性 → 开发者模式 → 打开并重启 |
| `mounter auto-mount` 失败 | 确认 iPhone 已解锁、Mac 联网；执行 `pymobiledevice3 mounter auto-mount --replace` |
| 能截图但点不动 | 确认 App 在前台；首次触摸会自动开媒体流，等 1~2 秒；仍不行执行 `pymobiledevice3 developer core-device universal-hid-service list-connected --udid <UDID>` 检查触摸服务 |
| 点击位置偏 | iPhone 屏幕比例与安卓不同，可在 `qishui_music_auto_ads.py` 的配置区微调 `TARGET_ROI` / `BLIND_X_RATIO` / `BLIND_Y_RATIO`，或保持 `ENABLE_BLIND_TAP=False` 只用 OCR 点击 |
| 一直提示连接失败 | 先运行 `pymobiledevice3 usbmux list --simple`；如果为空，检查数据线 / 信任 / 开发者模式 |

> iOS 17.0~17.3 的设备如果不支持用户态隧道，pymobiledevice3 会在 macOS 上回退到
> `remoted` 原生隧道（免 root）。仍失败时，可在另一个终端执行
> `sudo ./.venv/bin/pymobiledevice3 remote tunneld`，再回到工具里重试。

---

## 无线调试（可选）

不想插数据线时，手机和电脑连同一 WiFi。

**Android 11 及以上**

1. 开发者选项 → 无线调试 → 打开
2. 点「使用配对码配对设备」，记下显示的 IP、端口和六位配对码
3. 在电脑上打开项目目录的终端，执行以下命令。

```bash
adb pair 192.168.1.100:37000     # 换成手机显示的配对地址
# 提示输入配对码时输入六位数字
adb connect 192.168.1.100:5555   # 换成无线调试主页显示的连接地址
```

Windows 下把 `adb` 换成 `tools\platform-tools\adb.exe`。

**通用方式（USB 中转）**

```bash
adb tcpip 5555
adb shell ip -f inet addr show wlan0   # 取得手机 IP
adb connect 192.168.1.100:5555
adb devices
```

之后可以拔掉数据线。回到 USB 模式执行 `adb usb`。

> 无线调试下建议给手机绑定静态 IP，否则路由器重新分配地址后需要重新连接。

---

## 配置说明

核心脚本配置位于 `qishui_music_auto_ads.py` 顶部的「配置区」。网页控制台也可以热改
其中大部分参数。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `TARGETS` | `["领取奖励","继续观看","领取成功","立即解锁","明日畅听","提前领"]` | 要点击的按钮文字，按优先级排序 |
| `OCR_SCORE` | `0.5` | OCR 置信度下限，识别不稳时可调高 |
| `POLL_INTERVAL` | `0.5` | 整屏识别后的轮询间隔（秒） |
| `CLICK_COOLDOWN` | `2.0` | 点击中央按钮后的冷却时间（秒） |
| `MISS_LIMIT` | `60` | 连续多少轮未命中判定为异常页面 |
| `FAST_CHECK` | `True` | 是否开启右上角快速通道 |
| `FAST_ROI` | `x: 0.60~1.0, y: 0.0~0.09` | 快速通道的识别区域（相对屏幕比例） |
| `FAST_INTERVAL` | `0.25` | 快速通道轮询间隔（秒） |
| `FULL_OCR_GAP` | `2.0` | 整屏 OCR 的最小间隔（秒） |
| `SUCCESS_MAX_REPEAT` | `2` | 「领取成功」连点上限，防残影死循环 |
| `BACK_FAIL_LIMIT` | `2` | 返回键连续无效多少次后改走上滑 |
| `SAVE_CLICK_DEBUG` | `True` | 是否保存点击标注截图 |
| `BLIND_X_RATIO` / `BLIND_Y_RATIO` | `0.813 / 0.061` | 「领取成功」盲点坐标（按屏幕比例，可校准） |
| `AD_ENTRY_BLIND` | `(0.750, 0.816)` | 安卓「免费听」入口兜底坐标；iPhone 默认关闭 |
| `ENABLE_BLIND_TAP` | Android 开 / iPhone 关 | 倒计时归零盲点；iPhone 屏幕比例不同，默认只用 OCR 点击 |

换机型时最需要调的三个值：`FAST_ROI`（屏幕比例不同）、`OCR_MAX_WIDTH`（截图太大可调小加速）、`TARGETS`（按钮文案改版时）。

---

## 工作原理

```
┌──────────┐   截图    ┌────────────────────┐  OCR   ┌───────────┐  匹配  ┌────────┐
│ Android  │ ────────▶│ adb / scrcpy 推流   │──────▶│ RapidOCR  │──────▶│ 目标词表 │
│ 或 iPhone│          │ 或 CoreDevice 截图  │        └───────────┘        └───┬────┘
└──────────┘          └────────────────────┘                                   │ 命中
     ▲                                                                        │
     │            adb input tap / CoreDevice Universal HID                    │
     └────────────────────────────────────────────────────────────────────────┘
```

每一轮循环做四件事：

1. **取帧**：Android 优先读取 scrcpy 的最新画面；iPhone 调用 CoreDevice `ScreenCaptureService`；推流不可用时都退回截图
2. **识别**：先用快速通道只看右上角小图，命中「领取成功」立即点击；未命中则按 `FULL_OCR_GAP` 节奏做整屏 OCR
3. **匹配**：文字去空格、去尾部杂符号、纠正常见误识（如「领収」→「领取」）后与目标词比对，再按 ROI 过滤区域，按置信度和位置排序取第一
4. **点击**：Android 用 `adb shell input tap`，iPhone 用 Universal HID 归一化坐标点击，并保存带标记的调试截图

异常处理顺序：顶部出现「关注 / 更多直播」→ 按返回键（iPhone 为左边缘右滑）；返回无效 2 次 → 上滑划走；上滑也无效 → 重启 App；连续 72 秒无目标 → 上滑刷新。

---

## 常见问题

| 现象 | 原因 | 处理 |
|------|------|------|
| `UnicodeEncodeError: 'gbk' codec can't encode` | 控制台编码不是 UTF-8 | 用 `启动.bat` 启动，或先执行 `set PYTHONUTF8=1` |
| `libpng error: PNG input buffer is incomplete` | adb 换行转换污染了 PNG 数据 | 本脚本已内置修复；若自行改过截图逻辑注意保留 `\r\n → \n` 还原 |
| `[WinError 2] 系统找不到指定的文件` | 找不到 adb | 确认 `tools\platform-tools\adb.exe` 存在，或把 adb 加入 PATH |
| macOS `adb: command not found` | 没装 Android platform-tools | `brew install android-platform-tools` |
| macOS `scrcpy: command not found` | 没装 scrcpy | `brew install scrcpy` |
| 一直报 `截图失败` | adb 连接断开 | 重新插拔数据线，执行 `adb kill-server` 后重试 |
| 能识别但点不动 | 没开「USB 调试（安全设置）」 | 开发者选项里打开该项（小米 / vivo 必开） |
| 反复点同一个位置没反应 | 弹窗背后残留了「领取成功」 | 已由 `SUCCESS_MAX_REPEAT` 处理，仍异常可调小该值 |
| 卡在直播间广告 | App 拦截了返回键 | 脚本会自动上滑或重启 App；也可手动划走 |
| 点错按钮 | 识别偏差 | 查看 `debug_clicks/` 里的标注截图，调整 `TARGET_ROI` 或 `OCR_SCORE` |
| iPhone 连接失败 | 未开开发者模式 / 未信任 / DDI 未挂载 | 见「iPhone（iOS）使用说明」 |

---

## 调试技巧

- `debug_clicks/` 里每张图都画了红十字（实际点击位置）、绿框（该目标的 ROI 区域）和顶部标签（OCR 原文、置信度、坐标），排查误点最直接
- 控制台会打印每帧识别到的前 12 个中文片段，可用来判断 OCR 是否读到了正确文字
- 日志里的 `快速通道 xxx ms` 表示这一轮走的是小图快通道，数字就是识别耗时
- iPhone 模式可单独测试截图：

```bash
./.venv/bin/pymobiledevice3 developer core-device screen-capture screenshot --udid <UDID> /tmp/iphone.png
```

---

## 使用须知

- 本工具仅用于个人学习自动化技术，请遵守目标应用的用户协议
- 自动化操作存在被平台识别并限制账号的可能，请自行评估
- Android 手机需保持解锁，汽水音乐需留在前台。想关闭屏幕背光时，可在控制台使用「熄屏运行」
- iPhone 模式需要保持解锁、App 前台、屏幕常亮；iOS 没有假熄屏能力

---

## 许可

个人学习使用。内附的 Android platform-tools 版权归 Google 所有，遵循其原始许可协议。
