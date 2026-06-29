"""
Video Downloader — FastAPI Backend
Uses yt-dlp Python API (never subprocess) to download videos.
Progress streamed to frontend via SSE with polling fallback.
"""
import asyncio
import json
import os
import tempfile
import threading
import time
import uuid
import urllib.request
import urllib.error
from pathlib import Path
from typing import Optional

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

# ── Paths ────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
STATIC_DIR = BASE_DIR / "static"
DOWNLOADS_DIR.mkdir(exist_ok=True)

# ── Browser-like HTTP headers (bypass anti-bot for Bilibili etc.) ────────
# ── Browser-like HTTP headers (bypass anti-bot for Bilibili etc.) ────────
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _make_headers(url: str) -> dict:
    """Build http_headers with site-specific Referer/Origin."""
    headers = dict(BROWSER_HEADERS)
    try:
        from urllib.parse import urlparse
        domain = urlparse(url).netloc.lower()
        if "bilibili.com" in domain:
            headers["Referer"] = "https://www.bilibili.com"
            headers["Origin"] = "https://www.bilibili.com"
    except Exception:
        pass
    return headers

# ── Helpers ──────────────────────────────────────────────────────────────

def _format_bytes(n: Optional[int]) -> str:
    if n is None:
        return "N/A"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PiB"


def _format_speed(bytes_per_sec: Optional[float]) -> Optional[str]:
    if bytes_per_sec is None:
        return None
    return _format_bytes(int(bytes_per_sec)) + "/s"


# ── Download Manager ─────────────────────────────────────────────────────

class DownloadManager:
    """Thread-safe in-memory registry of all download tasks."""

    def __init__(self) -> None:
        self._downloads: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._max_concurrent = 3

    def count_active(self) -> int:
        with self._lock:
            return sum(
                1 for d in self._downloads.values()
                if d["status"] in ("queued", "downloading", "processing")
            )

    def create(self, download_id: str, url: str) -> dict:
        state = {
            "id": download_id,
            "url": url,
            "status": "queued",
            "progress": 0.0,
            "speed": None,
            "eta": None,
            "downloaded_bytes": 0,
            "total_bytes": None,
            "filename": None,
            "title": None,
            "error": None,
            "created_at": time.time(),
            "events": asyncio.Queue(),
        }
        with self._lock:
            self._downloads[download_id] = state
        return state

    def get(self, download_id: str) -> Optional[dict]:
        with self._lock:
            return self._downloads.get(download_id)

    def update(self, download_id: str, **kwargs) -> None:
        with self._lock:
            dl = self._downloads.get(download_id)
            if dl:
                dl.update(kwargs)

    def snapshot(self, download_id: str) -> Optional[dict]:
        """Return a serialisable snapshot (no Queue or internal refs)."""
        with self._lock:
            dl = self._downloads.get(download_id)
            if not dl:
                return None
            return {k: v for k, v in dl.items() if k != "events"}

    def remove_expired(self, max_age: float = 30 * 60) -> None:
        """Delete downloads older than `max_age` seconds (default 30 min)."""
        now = time.time()
        with self._lock:
            expired = [
                did for did, d in self._downloads.items()
                if now - d["created_at"] > max_age
            ]
            for did in expired:
                dl = self._downloads.pop(did, None)
                if dl and dl.get("filename"):
                    filepath = DOWNLOADS_DIR / dl["filename"]
                    try:
                        filepath.unlink(missing_ok=True)
                    except OSError:
                        pass


download_manager = DownloadManager()


# ── Progress Hook (bridge: yt-dlp thread → asyncio) ──────────────────────

def _make_progress_hook(download_id: str, loop: asyncio.AbstractEventLoop):
    """Return a progress_hook callable that pushes events into the asyncio Queue."""

    def hook(status_dict: dict) -> None:
        s = status_dict.get("status")
        dl = download_manager.get(download_id)
        if not dl:
            return

        if s == "downloading":
            total = status_dict.get("total_bytes") or status_dict.get("total_bytes_estimate")
            downloaded = status_dict.get("downloaded_bytes", 0)
            download_manager.update(
                download_id,
                status="downloading",
                downloaded_bytes=downloaded,
                total_bytes=total,
                progress=round(downloaded / total * 100, 1) if total else 0.0,
                eta=status_dict.get("eta"),
                speed=_format_speed(status_dict.get("speed")),
            )
        elif s == "finished":
            download_manager.update(
                download_id,
                status="processing",
                progress=100.0,
                filename=os.path.basename(status_dict.get("filename", "")),
            )

        # Push serialisable snapshot to asyncio Queue
        snapshot = download_manager.snapshot(download_id)
        if snapshot:
            loop.call_soon_threadsafe(dl["events"].put_nowait, json.dumps(snapshot))

    return hook


# ── FastAPI App ──────────────────────────────────────────────────────────

app = FastAPI(title="Video Downloader", version="1.0.0")


@app.on_event("startup")
async def on_startup():
    """Background cleanup task — runs every 5 minutes."""
    async def _cleanup_loop():
        while True:
            await asyncio.sleep(300)
            download_manager.remove_expired()
    asyncio.create_task(_cleanup_loop())


# ── API Routes ───────────────────────────────────────────────────────────

@app.post("/api/info")
async def get_video_info(request: Request):
    """Extract video metadata without downloading."""
    body = await request.json()
    url = (body.get("url") or "").strip()
    cookies = (body.get("cookies") or "").strip()
    if not url:
        raise HTTPException(400, "URL is required")

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": False,
        "http_headers": _make_headers(url),
    }

    # Use cookies if provided
    cookiefile_path = None
    if cookies:
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8")
        tmp.write(cookies)
        tmp.close()
        cookiefile_path = tmp.name
        opts["cookiefile"] = cookiefile_path

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(400, str(e)) from e
    finally:
        if cookiefile_path:
            try:
                os.unlink(cookiefile_path)
            except OSError:
                pass

    # Build filtered format list (include video-only + audio-only for DASH sites)
    formats: list[dict] = []
    for f in info.get("formats", []):
        fmt = {
            k: v for k, v in {
                "format_id": f.get("format_id"),
                "ext": f.get("ext"),
                "resolution": f.get("resolution"),
                "filesize": f.get("filesize"),
                "filesize_approx": f.get("filesize_approx"),
                "format_note": f.get("format_note"),
                "vcodec": f.get("vcodec"),
                "acodec": f.get("acodec"),
                "fps": f.get("fps"),
                "tbr": f.get("tbr"),
            }.items() if v is not None
        }
        # Keep anything that has an extension or format note (skip storyboards etc.)
        if fmt.get("ext") or fmt.get("format_note"):
            formats.append(fmt)

    # Deduplicate by format_id, take first 40
    seen = set()
    deduped = []
    for f in formats:
        fid = f["format_id"]
        if fid not in seen:
            seen.add(fid)
            deduped.append(f)

    # Detect potential VIP/DRM content
    has_video = any(f.get("vcodec") and f["vcodec"] != "none" for f in deduped)
    has_audio = any(f.get("acodec") and f["acodec"] != "none" for f in deduped)
    warning = None
    if len(deduped) > 0 and not has_video and has_audio:
        warning = "该视频可能为付费/VIP内容，受DRM版权保护，无法下载"
    elif len(deduped) == 0:
        warning = "未检测到可下载的格式，可能需要登录Cookie"

    return {
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "uploader": info.get("uploader"),
        "webpage_url": info.get("webpage_url"),
        "extractor": info.get("extractor"),
        "formats": deduped[:40],
        "warning": warning,
    }


@app.post("/api/download")
async def start_download(request: Request):
    """Start a download in a background thread. Returns download_id."""
    body = await request.json()
    url = (body.get("url") or "").strip()
    format_id = body.get("format_id") or "bestvideo+bestaudio/best"
    cookies = (body.get("cookies") or "").strip()

    if not url:
        raise HTTPException(400, "URL is required")
    if download_manager.count_active() >= 3:
        raise HTTPException(429, "Too many concurrent downloads. Try again later.")

    download_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()

    # Register state
    dl_state = download_manager.create(download_id, url)

    def _run() -> None:
        hook = _make_progress_hook(download_id, loop)
        fmt = format_id

        # Write cookies to temp file if provided (for YouTube anti-bot)
        cookiefile_path = None
        if cookies:
            tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8")
            tmp.write(cookies)
            tmp.close()
            cookiefile_path = tmp.name

        def _try_download(fmt_str: str):
            opts = {
                "quiet": True,
                "no_warnings": True,
                "progress_hooks": [hook],
                "format": fmt_str,
                "outtmpl": str(DOWNLOADS_DIR / "%(title).100s-%(id)s.%(ext)s"),
                "merge_output_format": "mp4",
                "windowsfilenames": True,
                "noplaylist": True,
                "concurrent_fragment_downloads": 8,
                "http_headers": _make_headers(url),
                # YouTube anti-bot: force web client, allow reload on bot check
                "extractor_args": {
                    "youtube": {
                        "player_client": ["web", "default"],
                    },
                },
            }
            if cookiefile_path:
                opts["cookiefile"] = cookiefile_path
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
                return info, str(DOWNLOADS_DIR / os.path.basename(filename))

        try:
            info, actual = _try_download(fmt)
        except Exception as exc:
            # Fall back to "best" if selected format is unavailable
            if fmt != "best":
                try:
                    info, actual = _try_download("best")
                except Exception as exc2:
                    download_manager.update(download_id, status="error", error=str(exc2))
                    dl_state["events"].put_nowait(json.dumps(download_manager.snapshot(download_id) or {}))
                    return
            else:
                download_manager.update(download_id, status="error", error=str(exc))
                dl_state["events"].put_nowait(json.dumps(download_manager.snapshot(download_id) or {}))
                return

        # Clean up temp cookie file
        if cookiefile_path:
            try:
                os.unlink(cookiefile_path)
            except OSError:
                pass

        # Verify the downloaded file is substantial (not an error page / JSON)
        file_size = 0
        try:
            file_size = os.path.getsize(actual)
        except OSError:
            pass

        if file_size < 100 * 1024:  # smaller than 100KB = probably DRM or error
            download_manager.update(
                download_id,
                status="error",
                error=(
                    f"⚠️ 该视频可能为付费/VIP 内容，受 DRM 版权保护，无法下载。"
                ),
            )
            dl_state["events"].put_nowait(json.dumps(download_manager.snapshot(download_id) or {}))
            return

        download_manager.update(
            download_id,
            status="finished",
            progress=100.0,
            filename=os.path.basename(actual),
            title=info.get("title", "Unknown"),
            speed=None,
            eta=None,
        )

        # Push final event
        snapshot = download_manager.snapshot(download_id)
        if snapshot:
            dl_state["events"].put_nowait(json.dumps(snapshot))

    threading.Thread(target=_run, daemon=True).start()
    return {"download_id": download_id}


@app.get("/api/progress/{download_id}")
async def stream_progress(download_id: str, request: Request):
    """SSE endpoint — streams real-time download progress."""
    dl = download_manager.get(download_id)
    if not dl:
        raise HTTPException(404, "Download not found")

    queue: asyncio.Queue = dl["events"]

    async def event_stream():
        # Send initial state immediately
        snap = download_manager.snapshot(download_id)
        if snap:
            yield f"data: {json.dumps(snap)}\n\n"

        while True:
            if await request.is_disconnected():
                break
            try:
                data = await asyncio.wait_for(queue.get(), timeout=30.0)
                yield f"data: {data}\n\n"
                parsed = json.loads(data)
                if parsed.get("status") in ("finished", "error"):
                    break
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/downloads/{download_id}/status")
async def get_download_status(download_id: str):
    """Polling fallback — returns current download state."""
    snap = download_manager.snapshot(download_id)
    if not snap:
        raise HTTPException(404, "Download not found")
    return snap


@app.get("/api/downloads/{download_id}")
async def get_downloaded_file(download_id: str):
    """Serve the finished file for browser download."""
    dl = download_manager.get(download_id)
    if not dl:
        raise HTTPException(404, "Download not found")
    if dl["status"] != "finished":
        raise HTTPException(400, f"Download not ready. Current status: {dl['status']}")

    filename = dl.get("filename")
    filepath = DOWNLOADS_DIR / filename

    if not filepath.exists():
        raise HTTPException(404, "File not found on disk (may have been cleaned up)")

    return FileResponse(
        path=str(filepath),
        filename=filename,
        media_type="application/octet-stream",
    )


# ── Thumbnail Proxy (bypass CDN hotlink protection) ────────────────────

@app.get("/api/thumbnail")
async def proxy_thumbnail(url: str = Query(..., description="Remote image URL")):
    """Fetch a remote image server-side and stream it to the frontend.
    This bypasses CDN referrer/hotlink checks (Bilibili, etc.)."""
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Invalid image URL")

    # Determine content type from extension
    ext_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".png": "image/png", ".webp": "image/webp",
               ".gif": "image/gif", ".avif": "image/avif"}
    ct = "image/jpeg"
    for ext, mime in ext_map.items():
        if ext in url.lower():
            ct = mime
            break

    def _fetch():
        # Build Referer from the image's own domain (needed for Bilibili CDN)
        headers = {
            "User-Agent": BROWSER_HEADERS["User-Agent"],
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
        try:
            from urllib.parse import urlparse
            domain = urlparse(url).netloc
            if "hdslb.com" in domain or "bilibili.com" in domain:
                headers["Referer"] = "https://www.bilibili.com"
            elif "xhscdn.com" in domain or "xhspan.com" in domain:
                headers["Referer"] = "https://www.xiaohongshu.com"
            # YouTube / Vimeo / generic CDNs don't need Referer
        except Exception:
            pass

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            raise HTTPException(e.code, f"Failed to fetch image: {e.reason}")
        except Exception as e:
            raise HTTPException(502, f"Image fetch error: {e}")

    try:
        data = await asyncio.to_thread(_fetch)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, str(e))

    return StreamingResponse(
        iter([data]),
        media_type=ct,
        headers={"Cache-Control": "public, max-age=3600"},
    )


# ── Static Files ─────────────────────────────────────────────────────────

app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


# ── Entry Point ──────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
