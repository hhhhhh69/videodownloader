# 视频下载器 - 实现方案

## ✅ 已确认决策

| 决策项 | 结论 |
|--------|------|
| 视觉风格 | **薄荷微风（Mint Breeze）** — 薄荷绿主调，清新治愈 |
| 格式选择 | **用户手动选择分辨率**（1080p / 720p / 480p 等） |
| 下载方式 | **浏览器下载到本地**（服务器暂存，30分钟自动清理） |
| 部署方式 | **Docker 部署** |

---

## 整体架构

```
浏览器（单个 HTML SPA）
    ↕ HTTP + SSE
FastAPI 后端（Python）
    ↕ yt_dlp Python API
各视频网站（通过 yt-dlp 提取器）
```

- **后端**：Python FastAPI — 轻量、异步、原生支持 SSE
- **前端**：单个 `index.html` — CSS/JS 全部内联，无构建工具，无框架
- **进度推送**：SSE（Server-Sent Events），含轮询降级方案
- **yt-dlp**：作为 Python 库使用（`from yt_dlp import YoutubeDL`），**绝不**用 subprocess
- **部署**：Docker Compose（Python + ffmpeg）

## 文件结构

```
videodownloader/
├── main.py              # 完整后端
├── requirements.txt     # fastapi, uvicorn, yt-dlp, aiofiles
├── Dockerfile           # Python 镜像 + ffmpeg
├── docker-compose.yml   # 一键启动
├── static/
│   └── index.html       # 完整 SPA（HTML + CSS + JS 全部内联）
├── downloads/           # 下载暂存（运行时创建，自动清理）
└── .gitignore
```

## 后端设计（`main.py`）

### DownloadManager 类
- 内存 `dict[download_id, state]`，用 `threading.Lock` 保证线程安全
- 下载状态字段：`id, url, status, progress, speed, eta, downloaded_bytes, total_bytes, filename, title, error, created_at, events(asyncio.Queue)`
- 自动清理：后台任务每 5 分钟检查，删除超过 30 分钟的下载记录及文件

### API 端点

| 方法 | 路径 | 用途 |
|------|------|------|
| POST | `/api/info` | 提取视频元信息（标题、缩略图、格式列表、时长） |
| POST | `/api/download` | 提交下载任务，返回 `download_id` |
| GET | `/api/progress/{id}` | SSE 实时进度流 |
| GET | `/api/downloads/{id}` | 浏览器下载文件 |
| GET | `/api/downloads/{id}/status` | 轮询降级：获取下载状态 |

### 并发模型
- 下载在 `threading.Thread`（daemon）中运行
- progress_hook → `loop.call_soon_threadsafe()` → `asyncio.Queue` → SSE
- 最多同时 3 个下载（超出返回 429）

### yt-dlp 关键配置
- `progress_hooks`：实时进度回调
- `format`：用户选择的格式 ID
- `merge_output_format: "mp4"`：统一输出格式
- `windowsfilenames: True`：文件名安全
- `noplaylist: True`：不下载播放列表

---

## 前端设计（`static/index.html`）

### 视觉主题："薄荷微风"（Mint Breeze）

```
主色调    #4ecdc4  薄荷绿（按钮、进度条、链接高亮）
辅助色    #45b7aa  深薄荷（hover 态）
背景      #f0faf9 → #e8f5f3  极淡青白渐变
卡片      #ffffff + box-shadow 柔和阴影
文字      #2c3e50  深蓝灰（标题）、#546e7a  灰蓝（正文）
圆角      20px（卡片）、12px（按钮）、8px（输入框）
字体      系统字体栈（中文 PingFang SC / Microsoft YaHei），数据用等宽字体
```

- 纯白卡片 + 柔和阴影，像 Notion 的干净感
- 纯 CSS 动画（卡片淡入上移、进度条平滑过渡）
- 零 JS 动画库

### 三种界面状态

1. **输入态** — 居中大输入框 + 平台标签（YouTube/TikTok/Twitter/Instagram/Vimeo）+ "获取信息"按钮
2. **预览态** — 顶部紧凑输入栏 + 视频信息卡片（缩略图、标题、UP主、时长）+ 分辨率选择器 + "开始下载"按钮
3. **下载态** — 实时进度条 + 四组数据（速度/剩余时间/已下载/总大小）+ 完成后显示下载按钮

### 格式选择器
- 按分辨率分组展示（2160p/1080p/720p/480p/360p/仅音频）
- 每组显示：分辨率、编码、预估文件大小
- 默认选中"最佳质量（自动）"

---

## Docker 部署

### Dockerfile
```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .
COPY static/ static/
RUN mkdir -p downloads
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

### docker-compose.yml
```yaml
services:
  app:
    build: .
    ports:
      - "8000:8000"
    volumes:
      - ./downloads:/app/downloads
    restart: unless-stopped
```

---

## 实现步骤

1. 创建 `requirements.txt`，安装依赖
2. 创建 `main.py` — DownloadManager + 全部路由 + 清理任务
3. 创建 `static/index.html` — 薄荷微风三态 SPA
4. 创建 `Dockerfile` + `docker-compose.yml`
5. 端到端测试真实视频链接
6. 打磨 CSS 动画和响应式布局

## 验证方案

1. Docker 启动：`docker compose up --build`
2. 浏览器打开 `http://localhost:8000`
3. 测试视频链接：YouTube / TikTok / Instagram
4. 测试格式选择：切换分辨率 → 确认下载正确格式
5. 测试错误处理：无效链接 → 错误提示卡片
6. 测试进度：观察进度条实时更新
7. 测试 SSE 降级：阻断 EventSource → 自动切换轮询
