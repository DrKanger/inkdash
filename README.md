# InkDash

电纸书上的 coding agent 进度看板：电脑端 daemon 采集 Claude Code / Codex / 通用 harness 的会话状态，电纸书 App 通过局域网低频轮询展示。设计文档见 Obsidian 库 `01-事/小事情/电纸书Agent进度看板-InkDash设计.md`。

## 目录

- `daemon/inkdashd.py` — 电脑端单文件 daemon（Python 3.9+，纯标准库）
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

Codex CLI 在 `~/.codex/config.toml` 里加：

```toml
notify = ["python3", "/Users/<username>/dev/inkdash/daemon/inkdashd.py", "hook-codex"]
```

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

状态机：`running → waiting_input ⇄ running → done`；90 秒无事件的 running 自动显示为 `stale`（失联）；done/stale 会话 6 小时后清理。

## 电纸书端

```bash
cd app && ./build.sh 1.3     # 产出 inkdash-v1.3.apk（约 25KB）
adb install -r inkdash-v1.3.apk
```

注意：构建固定使用 JDK 17（`~/Library/Java/JavaVirtualMachines/ms-17.0.16`）。JDK 24 的 javac 会生成空 synthetic `$1` 类，触发 build-tools 34 d8 的 NPE。

v1.3 起 App 是 **WebView 壳**：看板页面由 daemon 服务端渲染（`GET /?t=<token>`），页面内 JS 每 15s 条件刷新；改 UI 只需改 daemon 里的 HTML 模板，不用重装 APK。灭屏时 `onPause` 暂停 JS 定时器，无后台轮询服务。

### 展示形式（电脑端配置）

五种视图，页面底部导航栏可直接点切换，或设为默认：

```bash
python3 daemon/inkdashd.py view cards     # 卡片列表（默认）：边框卡片，待确认整卡反白
python3 daemon/inkdashd.py view compact   # 紧凑：单行列表，信息密度最高
python3 daemon/inkdashd.py view grid      # 磁贴：双列网格，适合大屏横放
python3 daemon/inkdashd.py view big       # 大字：只突出待确认/运行总数，远看告警
python3 daemon/inkdashd.py view paper     # 报刊：衬线报纸风，harness 作 kicker
```

刷新间隔用 URL 参数 `every`（毫秒，5000~600000）调整，如 `/?t=xxx&view=big&every=30000`。

### harness logo

会话行会按 harness 名显示对应单色 logo（黑白、反白块内自动反色）：Claude、Codex/OpenAI、Antigravity、Qoder、Cursor、Gemini，未匹配的 harness 不显示图标。

- 图标文件在 `daemon/logos/`（svg/png），随 daemon 一起部署，走与 CSS/JS 相同的 immutable 缓存——设备端同样只下载一次。
- 新增图标：把文件放进 `daemon/logos/`，再在 `inkdashd.py` 的 JS `LOGO` 表里加「harness 名子串 → 文件名」映射即可，无需重装 App。

### 传输与缓存模型

- CSS/JS/logo 为静态资源，URL 带内容哈希版本号，响应头 `Cache-Control: immutable`——**样式在设备端只下载一次**，电脑端改模板后哈希变化自动失效重下。
- HTML 只是骨架 + 内联配置（token/视图/间隔），几十字节。
- 运行时只传 `/v1/state` 的 JSON，ETag 条件请求，无变化 304 零字节。

### token

8 位小写字母+数字（不含 0/O、1/l/I 等易混字符），`inkdashd.py token` 重置。App 首次打开填 IP、端口、token 各一次。

## 待办（对应设计文档 M2/M3）

- [ ] 待确认超时 60s 后全屏告警视图
- [ ] 像素宠物视图
- [ ] `inkdash qr` 终端二维码配对、mDNS 自动发现
- [ ] Codex rollout JSONL 文件扫描兜底
