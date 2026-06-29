<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12+-3776AB?style=flat&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/FastAPI-0.100+-009688?style=flat&logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/Docker-Ready-2496ED?style=flat&logo=docker&logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/License-MIT-green?style=flat" alt="License">
</p>

<h1 align="center">🎬 VideoDL</h1>

<p align="center">一个清爽的 Web 视频下载器，粘贴链接即可下载</p>

<p align="center">
  <b>YouTube</b> · <b>Bilibili</b> · <b>TikTok</b> · <b>Twitter/X</b> · <b>Instagram</b> · <b>Vimeo</b>
</p>

---

## ✨ 特性

- 🎨 **薄荷微风主题** — 清新治愈的视觉设计，左右双栏布局
- 📋 **格式选择** — 手动选择分辨率，自动识别 DASH 流（仅视频/仅音频）
- 📡 **实时进度** — SSE 推送下载进度，带轮询降级
- 🍪 **Cookie 支持** — 粘贴浏览器导出的 Cookie，登录后下载
- 🔒 **DRM 检测** — 自动识别 VIP/付费内容，直接在信息阶段提示无法下载
- 🧹 **自动清理** — 下载文件 30 分钟后自动删除
- 🐳 **Docker 一键部署** — `docker compose up --build` 即可运行

## 🚀 快速开始

### Docker 部署（推荐）

```bash
git clone https://github.com/your-username/videodownloader.git
cd videodownloader
docker compose up --build
```

浏览器打开 `http://localhost:8000`

### 本地开发

**前置依赖**：Python 3.12+，ffmpeg

```bash
# 安装 ffmpeg
# Windows: winget install Gyan.FFmpeg
# Mac: brew install ffmpeg
# Linux: sudo apt install ffmpeg

# 安装依赖
pip install -r requirements.txt

# 启动
python main.py
```

## 📖 使用方法

1. 粘贴视频链接到输入框
2. 点击「获取信息」
3. 选择想要的画质
4. 点击「开始下载」
5. 下载完成后点击按钮保存到本地

### 设置 Cookie（YouTube 必须）

部分网站（如 YouTube）需要登录态才能下载：

1. 安装 [Get cookies.txt](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc) 浏览器插件
2. 在目标网站导出 Cookie
3. 粘贴到页面中「设置 Cookie」的文本框

> ⚠️ **注意**：VIP 付费 / DRM 加密内容（如 Bilibili 大会员专享、Netflix）使用 Widevine 加密，yt-dlp 无法解密，本项目也无法下载。

## 🏗 架构

```
浏览器 (SPA)  ──HTTP──▶  FastAPI 后端  ──Python API──▶  yt-dlp  ──▶  各视频站
    ▲                         │
    └──── SSE / Polling ──────┘
```

- **后端**：FastAPI + yt-dlp Python API（非 subprocess）
- **前端**：单文件 SPA，零框架，零构建工具
- **进度**：SSE 实时推送，3 秒超时自动切换轮询
- **存储**：纯内存，无数据库，30 分钟自动清理

详细架构说明见 [ARCHITECTURE.md](./ARCHITECTURE.md)。

## 📁 项目结构

```
videodownloader/
├── main.py              # FastAPI 后端（全部路由 + 下载管理）
├── static/
│   └── index.html       # 前端 SPA（HTML + CSS + JS 全部内联）
├── requirements.txt     # Python 依赖
├── Dockerfile           # Docker 镜像
├── docker-compose.yml   # Docker 编排
├── downloads/           # 下载暂存（不提交到 Git）
└── ARCHITECTURE.md      # 技术文档
```

## 🤝 贡献

欢迎提交 Issue 和 Pull Request。

## 📄 许可

[MIT License](./LICENSE) — 仅供学习交流，请勿用于下载受版权保护的内容。
