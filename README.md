# InkDash

电纸书上的 coding agent 进度看板：电脑端 daemon 采集 Claude Code / Codex / 通用 harness 的会话状态，电纸书 App 通过局域网低频轮询展示。设计文档见 Obsidian 库 `01-事/小事情/电纸书Agent进度看板-InkDash设计.md`。

## 目录

- `daemon/inkdashd.py` — 电脑端 daemon 主文件（Python 3.9+，纯标准库）：状态机、HTTP、页面渲染
- `daemon/inkdash_hook.py` — Antigravity / Codex 原生生命周期 hook 适配与安装
- `daemon/inkdash_metadata.py` — Codex 标题/归档同步（本机 `codex app-server`，不读会话日志）
- `tests/` — 会话状态与页面渲染测试
- `app/` — 电纸书 Android App（Java，无 Gradle，`build.sh` 直接出 APK）

## 电脑端

```bash
# 启动 daemon（前台）
python3 daemon/inkdashd.py serve

# 查看 IP / token / 健康检查地址
python3 daemon/inkdashd.py show

# 给 Claude Code 安装 hooks（会先备份 ~/.claude/settings.json）
python3 daemon/inkdashd.py install-hooks          # 先 --dry-run 预览也行

# 通用上报（Antigravity 等任意 harness）
python3 daemon/inkdashd.py report --harness antigravity --project demo \
    --status running --detail "重构分类器"
# status: running / waiting_input / done / idle
```

Codex CLI 在 `~/.codex/config.toml` 里加（旧版 notify 兜底，与原生 hook 指向同一会话）：

```toml
notify = ["python3", "/Users/<username>/dev/inkdash/daemon/inkdashd.py", "hook-codex"]
```

### Antigravity 与 Codex 实时上报

先启动 daemon，再安装原生生命周期 hook（合并现有配置并备份）：

```bash
python3 daemon/inkdash_hook.py antigravity --install
python3 daemon/inkdash_hook.py codex --install
```

重新打开客户端或新建会话使其加载配置；Codex 需在交互式 CLI `/hooks` 里信任 InkDash 命令并启用 `hooks` 功能。只上报会话 ID、顶层会话 ID（如有）、项目目录名、状态、固定说明和白名单诊断元数据，不读会话日志、不发提示词/命令/回复正文。没有可靠的审批等待事件时不猜「待确认」；90 秒无新事件仍适用失联规则。daemon 不在线时 hook 跳过上报，不阻塞会话。子 Agent、后台压缩等诊断事件不刷新主看板运行状态。

### 会话标题与归档

同项目多会话按 ID 区分，默认显示末 8 位（悬停看全 ID）。Antigravity 提供 `rootConversationId` 时子会话归入顶层会话组；其图形+四位编号由完整 ID 固定生成，跨状态不变。Codex 标题与归档每 15 秒经本机 `codex app-server` 的 `thread/list` 同步；已归档会话及其子会话不进列表与计数，查询失败保留上次已知元数据。

### 开机常驻（launchd）

```bash
cp daemon/com.kang.inkdash.plist ~/Library/LaunchAgents/
# 先把 plist 内两处 /Users/<username> 改成自己的路径
launchctl load ~/Library/LaunchAgents/com.kang.inkdash.plist
# 日志: /tmp/inkdashd.log
```

### API

- `GET /v1/state` — 全量状态，需 `Authorization: Bearer <token>`，支持 ETag/304
- `POST /v1/event` — 事件推送（hook / CLI 使用）
- `GET /healthz` — 存活探测

状态机：`running → waiting_input ⇄ running → done`；90 秒无事件的 running 自动显示为 `stale`（失联）；非待确认会话 6 小时未更新后清理。

## 电纸书端

```bash
cd app && ./build.sh 0.2     # 产出 inkdash-v0.2.apk（约 29KB）
adb install -r inkdash-v0.2.apk
```

注意：构建固定使用 JDK 17（`~/Library/Java/JavaVirtualMachines/ms-17.0.16`）。JDK 24 的 javac 会生成空 synthetic `$1` 类，触发 build-tools 34 d8 的 NPE。

v1.3 起 App 是 **WebView 壳**：看板页面由 daemon 服务端渲染（`GET /?t=<token>`），页面内 JS 每 15s 条件刷新；改 UI 只需改 daemon 里的 HTML 模板，不用重装 APK。灭屏时 `onPause` 暂停 JS 定时器，无后台轮询服务。

### 多渠道连接（v1.5）

App 内可配置多个命名渠道（如「书房WiFi」「蓝牙」），每个渠道独立保存 host/端口/token，**页面只展示当前选用渠道**。入口：原生底栏「设置」键、长按看板页、或兜底报错页按钮；渠道列表里「使用」即切换。旧版单连接配置自动迁移为名为 WiFi 的渠道。

v1.6 起隐藏系统 ActionBar 与状态/导航栏（沉浸式全屏）；页头压缩为单行（左汇总、右更新时间）。

v1.8 起**功能栏封装在 APK 内**，原生底栏固定不随网页滚动。v2.0 起底栏为 **调试 / 卡片 / 设置** 三键：调试/卡片经 JS bridge `setView` 无刷新切换视图，选择落 SharedPreferences，**只作用于本机 App**——不改 daemon 配置、不影响浏览器；浏览器默认视图仍由 `inkdashd.py view` 配置。刷新键移除（15s 自动轮询）。网页内导航仅浏览器模式显示（卡片视图在正文下、调试页在正文上）。进入 App 先显示原生加载页（图标 + 当前渠道地址），页面加载完成或失败后自动隐藏。v2.1 起底栏移出看板面板、**设置页也常驻**：进渠道管理时「设置」键黑底白字高亮，点调试/卡片直接回看板（无可用渠道则留在设置页）。v0.2（版本线自此起重置为 0.x）修真机闪退：兜底报错页原先用 `String.format` 拼 HTML，CSS 里字面 `%` 被当格式符抛 `UnknownFormatConversionException`，改占位符替换。

App 图标源为 `app/tools/icon.svg`：圆角方形被墨水 S 曲线分成黑/白两半（电纸书双稳态），一根圆头横条跨曲线反色（InkDash 的 dash），外描边保证白底启动器上轮廓完整。改图标后跑 `app/tools/render-icon.sh` 重生成五档 mipmap。

**蓝牙渠道**走 Bluetooth PAN（蓝牙组网），复用同一套 HTTP 协议，daemon 零改动：

1. Mac：系统设置 → 通用 → 共享 → 互联网共享，来源选 Wi-Fi（或以太网），共享给「蓝牙 PAN」。
2. 电纸书与 Mac 蓝牙配对，并在蓝牙设置里允许通过该电脑访问互联网。
3. Mac 执行 `python3 daemon/inkdashd.py ips` 查看 PAN 网卡地址（常见 `bridge100 192.168.2.1`）。
4. App 新增渠道：类型选「蓝牙 PAN」，IP 填上一步地址，端口/token 与 WiFi 渠道相同。

WiFi 与蓝牙渠道可随时互切；蓝牙带宽低但状态 JSON 仅几百字节，足够。

### 连接失败兜底（v1.5）

主页面加载失败不再显示浏览器报错页，而是黑白兜底页：按错误类型给出原因（连不上电脑 / 连接超时 / 地址解析失败 / token 不正确 / HTTP 错误码），附排查清单（daemon 是否在跑、是否同局域网、蓝牙是否配对、IP/token 核对），以及「重试连接 / 切换渠道 / 渠道管理」三个按钮。v1.9 起兜底页整体**居中**显示；运行中轮询失败则页面中央提示「与电脑失联（渠道 X），重试中…」，恢复后自动消失。

### 展示形式（电脑端配置）

四种视图：浏览器默认由发送端配置，App 本机由底栏在卡片/调试间切换（v2.0 起）：

```bash
python3 daemon/inkdashd.py view cards     # 卡片（默认）：分区卡片，活跃组横屏双列
python3 daemon/inkdashd.py view big       # 大字：只留运行/待确认的会话组，远看告警
python3 daemon/inkdashd.py view paper     # 报刊：衬线报纸风，宽屏信息排同一行
python3 daemon/inkdashd.py view debug     # 调试：完整 ID/关联/诊断字段 + Codex Hook 选择器
```

旧 `compact` / `grid` 链接自动回到卡片。

### 页面结构（浏览器与电纸书共用）

- **顶部概览**：运行 / 待确认 / 今日完成，存在失联时追加「失联」；小字为最近成功刷新时间、间隔与缓存说明。
- **会话区**：卡片视图按「待确认 / 运行中 / 失联 / 其他会话 / 最近完成」分区，空分区隐藏；分区由主会话与子会话共同决定。卡头 = 客户端 logo+名称（左）+状态标签+会话时长（右，标签放大）；卡身两栏：标识行（项目标签+标题（Antigravity 为图形编号）+短 ID）在左，状态说明与摘要在右（竖分隔线，窄屏自动堆叠）；子会话条直显待确认/运行/失联，其余可展开（展开状态跨刷新保留）。运行中黑底卡头、待确认双线边框、失联虚线；「最近完成」为紧凑清单，有摘要/子会话的行可展开。视口 ≥640px 且横向时分区卡片双列，单卡片跨满整行不留空列。
- **视图导航**：正文下方四入口，当前项黑底白字；调试页导航移到正文上方。App 内页内导航隐藏，改由 APK 底栏三键（调试/卡片/设置）控制，且只作用于本机 App。
- **失联横幅**：轮询失败时页面顶部黑底横幅「与电脑失联（渠道 X），重试中…」，会话列表继续显示；卡片上的「失联」则描述该会话事件上报状态。加载失败的兜底页仍居中（App 原生）。
- **调试页**：「Codex Hook 事件」选择器默认「最近收到的 Hook」，可单选 14 种原生事件；每条会话显示该事件最近接收时间、次数与白名单字段，未收到明确标注。诊断经 `GET /v1/state?view=debug` 返回，受 token 保护。

刷新间隔用 URL 参数 `every`（毫秒，5000~600000）调整，如 `/?t=xxx&view=big&every=30000`。浏览器模式下页内导航随正文（卡片视图在正文下、调试页在正文上）；App 内底栏三键调试/卡片/设置，视图切换只作用于本机。

### harness logo

会话行会按 harness 名显示对应单色 logo（黑白电纸书约束）：Claude、Codex/OpenAI、Antigravity、Qoder、Cursor、Gemini，未匹配的 harness 不显示图标。Antigravity 用单色 PNG，运行中黑底卡头内加白底框衬出轮廓。

- 图标文件在 `daemon/logos/`（svg/png），随 daemon 一起部署，走与 CSS/JS 相同的 immutable 缓存——设备端同样只下载一次。
- 新增图标：把文件放进 `daemon/logos/`，再在 `inkdashd.py` 的 JS `LOGO` 表里加「harness 名子串 → 文件名」映射即可，无需重装 App。

### 传输与缓存模型

- CSS/JS/logo 为静态资源，URL 带内容哈希版本号，响应头 `Cache-Control: immutable`——**样式在设备端只下载一次**，电脑端改模板后哈希变化自动失效重下。
- HTML 只是骨架 + 内联配置（token/视图/间隔），几十字节。
- 运行时只传 `/v1/state` 的 JSON，ETag 条件请求，无变化 304 零字节。

### token

8 位小写字母+数字（不含 0/O、1/l/I 等易混字符），`inkdashd.py token` 重置。App 首次打开填 IP、端口、token 各一次。

## 测试

```bash
python3 -m unittest discover -s tests -v   # 会话状态/归档/ETag/hook 投影（12 项）
```

渲染测试 `tests/test_rendering.js` 随 python 套件在有 node 的环境自动运行；无 node CLI 时可在 Node REPL 里以 `window.INK` stub 拼接 `inkdashd.JS`（`nav();tick();` 之前部分）执行。

## 待办（对应设计文档 M2/M3）

- [ ] 待确认超时 60s 后全屏告警视图
- [ ] 像素宠物视图
- [ ] `inkdash qr` 终端二维码配对、mDNS 自动发现
- [ ] Codex rollout JSONL 文件扫描兜底
