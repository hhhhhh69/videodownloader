# VideoDL — 视频下载器 技术文档

## 项目概述

VideoDL 是一个基于 Web 的视频下载工具，用户粘贴视频链接后即可选择画质并下载到本地。支持 YouTube、Bilibili、TikTok、Twitter/X、Instagram、Vimeo 等主流视频平台。

**核心设计原则**：轻量、零数据库、单文件 SPA、Python API 调用 yt-dlp（非 subprocess）。

---

## 技术栈

| 层级 | 技术选型 | 说明 |
|------|---------|------|
| 后端框架 | FastAPI (Python) | 异步支持、原生 SSE、轻量 |
| 视频提取 | yt-dlp Python API | `from yt_dlp import YoutubeDL`，作为库调用 |
| 前端 | 单文件 HTML SPA | 内联 CSS + JS，零框架，零构建工具 |
| 进度推送 | SSE + 轮询降级 | 主通道 SSE，3 秒超时后自动切轮询 |
| 音视频合并 | ffmpeg | DASH 流拆分视频/音频后合并为 MP4 |
| 部署 | Docker Compose | Python 3.12-slim + ffmpeg |

---

## 项目文件结构

```
videodownloader/
├── main.py                # 完整后端（~545 行）
├── requirements.txt       # 4 个依赖：fastapi, uvicorn, yt-dlp, aiofiles
├── static/
│   └── index.html         # 完整 SPA（~855 行，HTML+CSS+JS 全部内联）
├── Dockerfile             # Python 3.12-slim + ffmpeg
├── docker-compose.yml     # 一键启动，端口 8000
├── downloads/             # 下载暂存目录（30 分钟自动清理）
├── .gitignore
├── PLAN.md                # 原始实现方案
└── ARCHITECTURE.md        # 本文档
```

---

## 架构总览

```
┌─────────────────────────────────────────────────────────┐
│                    浏览器 (index.html)                    │
│  ┌──────────┐  ┌──────────────┐  ┌──────────────────┐  │
│  │ 输入区域  │  │ 视频信息卡片  │  │ 进度面板 (内联)   │  │
│  │ URL+Cookie│  │ 封面+元数据   │  │ 进度条+速度+ETA  │  │
│  └──────────┘  └──────────────┘  └──────────────────┘  │
└──────────┬────────────────────┬─────────────────────────┘
           │ HTTP POST          │ SSE / Polling
           ▼                    ▼
┌─────────────────────────────────────────────────────────┐
│                   FastAPI 后端 (main.py)                  │
│                                                          │
│  POST /api/info          GET /api/progress/{id} (SSE)   │
│  POST /api/download      GET /api/downloads/{id}/status  │
│  GET  /api/thumbnail     GET /api/downloads/{id} (文件)  │
│                                                          │
│  ┌──────────────────────────────────────────────────┐   │
│  │              DownloadManager                      │   │
│  │  ┌─────────┐  ┌─────────┐  ┌─────────┐          │   │
│  │  │ Download │  │ Download │  │ Download │  (max 3)│   │
│  │  │ Thread 1 │  │ Thread 2 │  │ Thread 3 │          │   │
│  │  │ + Queue  │  │ + Queue  │  │ + Queue  │          │   │
│  │  └────┬─────┘  └────┬─────┘  └────┬─────┘          │   │
│  │       │ loop.call_soon_threadsafe() │              │   │
│  │       ▼              ▼              ▼              │   │
│  │  ┌─────────────────────────────────────────────┐   │   │
│  │  │        asyncio.Queue → SSE 推送             │   │   │
│  │  └─────────────────────────────────────────────┘   │   │
│  └──────────────────────────────────────────────────┘   │
│                                                          │
│  ┌──────────────────────────────────────────────────┐   │
│  │  后台清理任务 (每 5 分钟)                           │   │
│  │  删除超过 30 分钟的下载记录 + 文件                  │   │
│  └──────────────────────────────────────────────────┘   │
└──────────┬──────────────────────────────────────────────┘
           │ yt_dlp Python API
           ▼
┌─────────────────────────────────────────────────────────┐
│                    yt-dlp 提取器                          │
│  YouTube · Bilibili · TikTok · Twitter/X · Instagram    │
│                    · Vimeo · 等                           │
└─────────────────────────────────────────────────────────┘
```

---

## 后端详细设计

### 1. DownloadManager — 线程安全的内存下载管理器

```python
class DownloadManager:
    _downloads: dict[str, dict]   # download_id → state
    _lock: threading.Lock         # 保证线程安全
    _max_concurrent: int = 3      # 最多同时下载数
```

**状态字段**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | str | 12 位 hex UUID |
| `url` | str | 视频原始 URL |
| `status` | str | `queued` → `downloading` → `processing` → `finished` / `error` |
| `progress` | float | 0.0 ~ 100.0 |
| `speed` | str\|None | 格式化后的速度字符串，如 "2.5 MiB/s" |
| `eta` | int\|None | 预计剩余秒数 |
| `downloaded_bytes` | int | 已下载字节数 |
| `total_bytes` | int\|None | 总字节数（可能未知） |
| `filename` | str\|None | 下载完成后的文件名 |
| `title` | str\|None | 视频标题 |
| `error` | str\|None | 错误信息 |
| `created_at` | float | 创建时间戳（用于过期清理） |
| `events` | asyncio.Queue | 事件队列，SSE 从中消费 |

**关键方法**：

- `create(download_id, url)` → 创建下载记录，初始化 events 队列
- `get(download_id)` → 获取原始 state（含 Queue，内部使用）
- `snapshot(download_id)` → 获取可序列化的快照（不含 Queue，供 API 返回）
- `update(download_id, **kwargs)` → 线程安全地更新字段
- `remove_expired(max_age=1800)` → 清理超过 30 分钟的下载，删除磁盘文件
- `count_active()` → 统计当前活跃下载数

### 2. 并发模型：线程 + 异步桥接

```
用户请求 (async)
    │
    ▼
POST /api/download
    │
    ├─ 创建 download_id + asyncio.Queue
    ├─ 启动 daemon 线程执行 yt-dlp
    │
    ▼
yt-dlp 下载线程 (同步)
    │
    ├─ progress_hook 被 yt-dlp 频繁回调
    │    │
    │    └─ loop.call_soon_threadsafe(queue.put_nowait, snapshot)
    │         ▲ 线程安全的桥接点
    │
    ▼
SSE endpoint (async)
    │
    └─ await queue.get() → yield SSE data
```

**设计要点**：
- yt-dlp 的下载操作在**独立线程**中执行，因为它是同步阻塞的
- 进度回调通过 `asyncio.AbstractEventLoop.call_soon_threadsafe()` 将数据推入 `asyncio.Queue`
- SSE 端点异步从 Queue 中消费数据并推送给前端
- 使用 daemon 线程确保进程退出时不会阻塞

### 3. API 端点详解

#### `POST /api/info` — 获取视频信息

**请求体**：
```json
{
  "url": "https://www.youtube.com/watch?v=...",
  "cookies": "Netscape 格式 Cookie 文本（可选）"
}
```

**处理流程**：
1. 调用 `_make_headers(url)` 构建站点特定的 HTTP 头（Bilibili 需要 Referer + Origin）
2. 如果提供了 cookies，写入临时文件，传给 yt-dlp 的 `cookiefile` 参数
3. `ydl.extract_info(url, download=False)` 获取元信息
4. 过滤格式列表：去重、保留前 40 个、包含 video-only 和 audio-only
5. **DRM 检测**：如果所有格式都有音频但无视频轨道 → 判定为 DRM 保护内容
6. 清理临时 cookie 文件（finally 块确保执行）

**DRM 检测逻辑**：
```python
has_video = any(f.get("vcodec") and f["vcodec"] != "none" for f in deduped)
has_audio = any(f.get("acodec") and f["acodec"] != "none" for f in deduped)
if len(deduped) > 0 and not has_video and has_audio:
    warning = "该视频可能为付费/VIP内容，受DRM版权保护，无法下载"
```

**响应字段**：
```json
{
  "title": "视频标题",
  "thumbnail": "https://...",
  "duration": 123.45,
  "uploader": "UP主名称",
  "webpage_url": "原始页面URL",
  "extractor": "youtube / bilibili / ...",
  "formats": [{ "format_id": "...", "ext": "mp4", "resolution": "1920x1080", ... }],
  "warning": null  // 或 DRM 警告字符串
}
```

#### `POST /api/download` — 启动下载

**请求体**：
```json
{
  "url": "视频URL",
  "format_id": "用户选择的格式ID",
  "cookies": "Cookie 文本（可选）"
}
```

**处理流程**：
1. 并发检查：超过 3 个活跃下载返回 429
2. 创建 download_id 并注册到 DownloadManager
3. 启动 daemon 线程执行下载
4. **两层回退**：首选格式失败 → 自动回退到 `"best"` 格式
5. **文件大小校验**：下载完成后检查文件大小，<100KB 判定为 DRM/错误
6. 清理临时 cookie 文件

**yt-dlp 配置要点**：

| 参数 | 值 | 说明 |
|------|-----|------|
| `format` | 用户选择 / `"best"` 回退 | 格式选择 |
| `merge_output_format` | `"mp4"` | 音视频合并为 MP4 |
| `windowsfilenames` | `True` | Windows 安全文件名 |
| `noplaylist` | `True` | 只下载单个视频 |
| `concurrent_fragment_downloads` | `8` | 分段并发下载数 |
| `extractor_args` | `{"youtube": {"player_client": ["web", "default"]}}` | 绕过 YouTube 反爬 |
| `http_headers` | `_make_headers(url)` 返回值 | 站点特定请求头 |
| `cookiefile` | 用户提供的 Cookie（如有） | YouTube 登录态 |

#### `GET /api/progress/{download_id}` — SSE 实时进度

- **Content-Type**: `text/event-stream`
- **心跳**：每 30 秒无数据时发送 `: heartbeat\n\n` 保持连接
- **首次推送**：连接建立后立即发送当前快照
- **终止条件**：状态变为 `finished` 或 `error` 后关闭连接
- **客户端断连检测**：`request.is_disconnected()` 主动检测

#### `GET /api/downloads/{download_id}/status` — 轮询降级

SSE 不可用时（某些代理/防火墙阻断），前端自动切换至此端点，每秒轮询一次。

#### `GET /api/downloads/{download_id}` — 文件下载

返回 `FileResponse`，`media_type: application/octet-stream`，浏览器触发下载。

#### `GET /api/thumbnail?url=...` — 缩略图代理

**目的**：绕过 Bilibili 等网站对封面图片的 CDN 防盗链（referrer 检查）。

**实现**：
- 服务端使用 `urllib.request` 获取远程图片
- 根据图片域名动态设置 Referer（`hdslb.com` / `bilibili.com` → `https://www.bilibili.com`）
- YouTube / Vimeo 等无防盗链的 CDN 不设置 Referer
- 返回流式响应，缓存 1 小时

### 4. 站点特定的请求头策略

```python
BROWSER_HEADERS = {
    "User-Agent": "Chrome/131.0.0.0 ...",
    "Accept": "text/html,...",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

def _make_headers(url: str) -> dict:
    headers = dict(BROWSER_HEADERS)
    if "bilibili.com" in urlparse(url).netloc.lower():
        headers["Referer"] = "https://www.bilibili.com"
        headers["Origin"] = "https://www.bilibili.com"
    return headers
```

**设计理由**：
- Bilibili API 严格检查 `Referer` 和 `Origin` 头，缺失返回 HTTP 412
- YouTube 不能带 `Referer`（会触发 sign-in bot check 或 "page needs to be reloaded"）
- 其他网站使用基础浏览器头即可
- 通过 `_make_headers(url)` 根据目标域名动态组装，避免全局 Referer 污染所有请求

### 5. 自动清理机制

```python
@app.on_event("startup")
async def on_startup():
    async def _cleanup_loop():
        while True:
            await asyncio.sleep(300)  # 每 5 分钟
            download_manager.remove_expired()  # 清理 >30 分钟的下载
    asyncio.create_task(_cleanup_loop())
```

清理时同时删除 DownloadManager 中的内存记录和 `downloads/` 目录下的磁盘文件。

---

## 前端详细设计

### 1. 视觉主题：「薄荷微风」Mint Breeze

| 变量 | 值 | 用途 |
|------|-----|------|
| `--mint` | `#4ecdc4` | 主色调（按钮、进度条、高亮） |
| `--mint-deep` | `#45b7aa` | hover 态 |
| `--mint-light` | `#e0f7f5` | 标签背景、选中态 |
| `--bg-from` | `#f0faf9` | 页面背景渐变起点 |
| `--bg-to` | `#e8f5f3` | 页面背景渐变终点 |
| `--card` | `#ffffff` | 卡片背景 |
| `--text` | `#2c3e50` | 主文字色 |
| `--text-sub` | `#546e7a` | 辅助文字色 |
| `--text-muted` | `#90a4ae` | 弱化文字色 |
| `--border` | `#e0e8e7` | 边框色 |
| `--radius-card` | `20px` | 卡片圆角 |
| `--font` | 系统字体栈 | PingFang SC / Microsoft YaHei |
| `--mono` | 等宽字体栈 | SF Mono / Cascadia Code / Consolas |

### 2. 页面布局：左右双栏

```
┌──────────────────────────────────────────────────┐
│                  🎬 VideoDL                       │
│  ┌────────────────────────────────────────────┐  │
│  │  [URL 输入框___________________] [获取信息] │  │
│  │  YouTube · TikTok · Bilibili · Twitter ... │  │
│  │  ⚙ 需要 YouTube 登录？设置 Cookie           │  │
│  └────────────────────────────────────────────┘  │
│                                                   │
│  ┌─────────────────────┬──────────────────────┐  │
│  │   左侧 (340px)       │   右侧 (flex)         │  │
│  │                     │                      │  │
│  │  ┌───────────────┐  │  选择画质             │  │
│  │  │   视频封面     │  │  ○ 最佳质量 (自动)    │  │
│  │  │               │  │  ○ 1920x1080 · mp4   │  │
│  │  │   ▶ 12:34     │  │  ○ 1280x720 · mp4    │  │
│  │  └───────────────┘  │  ○ 仅音频 · m4a       │  │
│  │                     │                      │  │
│  │  视频标题           │  [═══ 开始下载 ═══]   │  │
│  │  👤 UP主 · YouTube │                      │  │
│  └─────────────────────┴──────────────────────┘  │
└──────────────────────────────────────────────────┘
```

- 左侧 340px 固定宽度，右列自适应剩余空间
- 响应式：≤700px 时上下堆叠

### 3. 三种面板状态

右侧面板根据场景切换显示三块内容之一：

| 面板 ID | 显示场景 | 内容 |
|---------|---------|------|
| `#right-formats` | 正常视频获取信息后 | 画质列表 + 下载按钮 |
| `#right-progress` | 点击下载后 | 进度条 + 速度/ETA/已下载/总大小 |
| `#right-drm` | 检测到 DRM/VIP 视频 | 🔒 受 DRM 保护 / 无法下载 |

切换逻辑在 `fetchInfo()` 中根据 `videoInfo.warning` 字段自动控制。

### 4. DRM 检测的完整 UI 流程

```
用户粘贴 VIP 视频链接 → 点击"获取信息"
    │
    ▼
后端 /api/info 检测到所有格式都只有音频无视频
    │
    ├─ 返回 warning: "该视频可能为付费/VIP内容，受DRM版权保护，无法下载"
    │
    ▼
前端 fetchInfo() 检测到 warning:
    ├─ 隐藏 #right-formats（画质列表 + 下载按钮）
    ├─ 隐藏 #right-progress（进度面板）
    ├─ 隐藏 #thumb-hint（左侧封面下方的 Cookie 提示）
    ├─ 显示 #right-drm（🔒 受 DRM 保护 / 无法下载）
    └─ 显示黄色警告卡片（非红色错误）
```

### 5. 进度推送机制

**主通道 — SSE**：
```javascript
connectSSE() {
    const es = new EventSource('/api/progress/' + this.downloadId);
    es.onmessage = (e) => {
        const data = JSON.parse(e.data);
        this.handleProgress(data);
        if (data.status === 'finished' || data.status === 'error') {
            es.close();
        }
    };
}
```

**降级通道 — 轮询**：
```javascript
// 3 秒内 SSE 未成功建立 → 自动切换为每秒轮询
this._sseTimeout = setTimeout(() => {
    if (this.eventSource) {
        this.eventSource.close();
        this.startPolling();  // 每 1 秒 GET /api/downloads/{id}/status
    }
}, 3000);
```

**进度展示**：百分比大字 + 渐变进度条 + 四宫格统计（速度/剩余时间/已下载/总大小）。

### 6. 格式列表的智能分组

```javascript
// 按类型分组展示：video → video-only → audio-only
for (const kind of ['video', 'video-only', 'audio-only']) {
    for (const f of tagged) {
        if (f._kind !== kind) continue;
        // 去重后添加到选项列表
    }
}
```

- 每种格式标注类型：`(仅视频)` / `(仅音频)` — 应对 DASH 流
- 默认选中"最佳质量（自动）"
- 显示分辨率、扩展名、帧率、预估文件大小

---

## Cookie 支持

**用户操作流程**：
1. 使用 [Get cookies.txt](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc) 浏览器插件导出 Netscape 格式 Cookie
2. 粘贴到页面可展开的 textarea 中
3. 后端将 Cookie 文本写入临时文件（`tempfile.NamedTemporaryFile`）
4. yt-dlp 通过 `cookiefile` 参数加载
5. 操作完成后（成功或失败）立即删除临时文件

**使用场景**：
- YouTube 需要登录态（Google 反爬虫）
- Bilibili 大会员内容（但 DRM 内容仍无法下载）

---

## 已知问题与解决方案汇总

### 已解决

| 问题 | 现象 | 根因 | 解决方案 |
|------|------|------|---------|
| Bilibili 412 错误 | `HTTP Error 412: Precondition Failed` | Bilibili API 校验 `Referer`/`Origin` 请求头 | `_make_headers(url)` 动态设置 |
| YouTube "page needs to be reloaded" | 获取信息时 Google 反爬检测 | 发送了全局 `Referer` 头 | 移除 YouTube 的 Referer，改为仅 Bilibili 设置 |
| 封面图片不显示 | 图片加载失败，显示 alt 文本 | CDN 防盗链（Referer 检查） | `/api/thumbnail` 代理端点 |
| 格式列表为空 (Bilibili) | 无画质可选 | DASH 流中 video-only 格式被过滤 | 保留所有格式类型，前端分组显示 |
| 下载文件为 `.na` 格式 | 很小的非视频文件 | yt-dlp 降级下载了错误格式 | 文件大小校验：<100KB 判定失败 |
| DASH 流无音频 | 下载只有画面没声音 | 选择了 video-only 格式 | 格式标签标注，默认选 `bestvideo+bestaudio/best` |
| 热重载不生效 | 改代码后行为未变 | Python 热重载未检测到函数引用变化 | 重启 uvicorn 服务 |

### 硬件限制（无法解决）

| 问题 | 说明 |
|------|------|
| Widevine DRM | 付费/VIP 内容使用 Widevine 加密，yt-dlp 无法解密。检测到后在前端直接告知用户无法下载，隐藏下载按钮 |
| YouTube 高强度反爬 | Google 持续升级反爬机制，可能需要更新 yt-dlp 版本或提供有效的登录 Cookie |

---

## Docker 部署

### 构建与启动

```bash
docker compose up --build
```

### 服务端口

- 主机 `8000` → 容器 `8000`

### 数据持久化

- `./downloads` 目录挂载到容器内 `/app/downloads`
- 下载的文件在主机可直接访问

### Dockerfile 分层策略

1. `apt-get install ffmpeg` — 音视频合并依赖
2. `pip install -r requirements.txt` — Python 依赖
3. `COPY main.py` + `COPY static/` — 应用代码
4. 利用 Docker 层缓存：依赖层变化少，代码层变化频繁

---

## 本地开发

### 环境准备

```bash
# 1. 安装 ffmpeg（Windows）
winget install Gyan.FFmpeg

# 2. 安装 Python 依赖
pip install -r requirements.txt

# 3. 启动服务
python main.py
# 或
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### 热重载

开发模式默认启用 `reload=True`，修改 `main.py` 自动重启。但部分函数引用变化（如 `_make_headers`）可能不被热重载检测到，此时需手动重启。

---

## 技术决策记录

### 为什么不用 subprocess 调用 yt-dlp？

Python API（`from yt_dlp import YoutubeDL`）优势：
- **进度回调**：`progress_hooks` 可以实时获取下载进度
- **错误处理**：Python 异常可以直接捕获和处理
- **性能**：避免进程创建开销和 stdout 解析
- **部署**：无需在容器中额外安装 yt-dlp 命令行工具（作为 pip 包统一管理）

### 为什么不用数据库？

- 需求明确：文件 30 分钟自动删除，无长期存储需求
- 内存 `dict` + `threading.Lock` 足够简单可靠
- 避免引入数据库依赖和配置复杂度
- 服务重启后清空所有状态是可接受的行为

### 为什么单文件 SPA？

- 零构建工具：无 webpack/vite/npm 依赖
- 极简部署：一个 HTML 文件即全部前端
- 开发效率：所有代码在一个文件中，上下文切换少
- 适合项目规模：约 850 行，在可维护性边界内

### 为什么 SSE 而不用 WebSocket？

- SSE 是单向推送（server → client），完全满足进度推送需求
- 简单：HTTP 原生支持，无需额外协议升级
- 自动重连：浏览器 EventSource API 内置重连机制
- 代理友好：标准 HTTP 协议，防火墙/代理不会阻断
