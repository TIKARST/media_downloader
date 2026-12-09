"""
核心下载模块 - 直接调用 yt_dlp Python API 实现多平台音视频批量下载。
"""

import os
import re
import logging
import threading
from typing import Optional, Callable

import yt_dlp

logger = logging.getLogger(__name__)

# ── ANSI 转义码正则 ─────────────────────────────────────────
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    """移除字符串中的 ANSI 终端颜色转义序列。"""
    return _ANSI_RE.sub("", text)


# ── 画质预设 ────────────────────────────────────────────────
QUALITY_PRESETS = {
    "最高画质 (默认)": {
        "format": "bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
        "postprocessors": [
            {
                "key": "FFmpegVideoRemuxer",
                "preferedformat": "mp4",
            }
        ],
    },
    "限制 1080P": {
        "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
        "merge_output_format": "mp4",
        "postprocessors": [
            {
                "key": "FFmpegVideoRemuxer",
                "preferedformat": "mp4",
            }
        ],
    },
    "仅提取音频 (MP3)": {
        "format": "bestaudio/best",
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }
        ],
    },
}


# ── 下载状态容器 ─────────────────────────────────────────────
class DownloadState:
    """
    线程安全的日志 + 实时进度容器。

    - log_lines:        持久日志行列表（已完成的事件）
    - current_progress: 实时进度行（同一行原地刷新）
    - percent:          当前文件下载百分比 0-100（驱动前端进度条）
    """

    def __init__(self):
        import threading
        self._lock = threading.Lock()
        self.log_lines: list[str] = []
        self.current_progress: str = ""
        self.percent: float = 0.0
        self._version: int = 0          # 任何变动 +1，供前端判断是否有新内容

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def log(self, msg: str):
        """追加一条持久日志。"""
        with self._lock:
            self.log_lines.append(strip_ansi(msg))
            self._version += 1

    def set_progress(self, line: str, percent: float = -1):
        """更新实时进度行（原地覆盖，不新增行）。"""
        with self._lock:
            self.current_progress = strip_ansi(line)
            if percent >= 0:
                self.percent = percent
            self._version += 1

    def clear_progress(self):
        """下载完成后清空实时进度行。"""
        with self._lock:
            self.current_progress = ""
            self._version += 1

    def snapshot(self) -> tuple[str, float]:
        """返回 (完整文本, 百分比)，用于前端渲染。"""
        with self._lock:
            text = "\n".join(self.log_lines)
            if self.current_progress:
                text += "\n" + self.current_progress
            return text, self.percent


def _build_output_template(
    root_dir: str,
    sub_dir: str = "",
) -> str:
    """构建输出路径模板: <root>/<sub_dir>/<extractor_key>/<title> [%(id)s].%(ext)s"""
    parts = [root_dir]
    if sub_dir.strip():
        parts.append(sub_dir.strip())
    parts.append("%(extractor_key)s")
    parts.append("%(title)s [%(id)s].%(ext)s")
    return os.path.join(*parts)


def _build_ydl_opts(
    root_dir: str,
    sub_dir: str = "",
    quality: str = "最高画质 (默认)",
    cookie_browser: Optional[str] = None,
    write_thumbnail: bool = False,
    download_playlist: bool = False,
    state: Optional[DownloadState] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """根据用户选项组装 yt-dlp 参数字典。"""

    outtmpl = _build_output_template(root_dir, sub_dir)

    # 下载归档文件路径（与输出目录同级）
    archive_base = os.path.join(root_dir, sub_dir.strip()) if sub_dir.strip() else root_dir
    archive_path = os.path.join(archive_base, "archive.txt")

    preset = QUALITY_PRESETS.get(quality, QUALITY_PRESETS["最高画质 (默认)"])

    opts: dict = {
        "outtmpl": outtmpl,
        "download_archive": archive_path,
        "sleep_interval": 2,
        "max_sleep_interval": 5,
        "ignoreerrors": False,          # 我们在外层自己 try/except
        "quiet": False,
        "no_warnings": False,
        "no_color": True,               # ← 禁用 ANSI 颜色输出
        "noplaylist": not download_playlist,  # 默认仅下载单个视频，不抓取整个播放列表
        "continuedl": True,             # ← 显式开启 .part 断点续传
        "writethumbnail": write_thumbnail,
        # Windows 兼容：替换非法字符
        "restrictfilenames": False,
        "windowsfilenames": True,
    }

    # 画质 & 后处理
    opts.update(preset)

    # 浏览器 Cookie
    if cookie_browser and cookie_browser.lower() in ("edge", "chrome"):
        opts["cookiesfrombrowser"] = (cookie_browser.lower(),)

    # 日志钩子
    if state:
        opts["logger"] = _YDLLogger(state)
        opts["progress_hooks"] = [_make_progress_hook(state, cancel_event)]

    return opts


# ── 自定义日志 & 进度 ──────────────────────────────────────

# 需要过滤的 [download] 进度行模式：XX.X% of ... at ... ETA ...
_DOWNLOAD_PROGRESS_RE = re.compile(
    r"^\[download\]\s+\d+(\.\d+)?%\s+(of|at|in)\b"
)

# 需要保留的 [download] 关键状态行关键词
_DOWNLOAD_KEEP_KEYWORDS = (
    "Destination:",
    "has already been recorded",
    "has already been downloaded",
    "Resuming download",
    "100%",
)


class _YDLLogger:
    """将 yt-dlp 内部日志转发到 DownloadState，过滤重复进度行。"""

    def __init__(self, state: DownloadState):
        self._state = state

    def debug(self, msg: str):
        if msg.startswith("[debug]"):
            return
        # debug 级别也会收到 [download] 进度行，统一在此过滤
        if self._should_skip(msg):
            return
        self._state.log(msg)

    def info(self, msg: str):
        if self._should_skip(msg):
            return
        self._state.log(msg)

    def warning(self, msg: str):
        self._state.log(f"[警告] {msg}")

    def error(self, msg: str):
        self._state.log(f"[错误] {msg}")

    @staticmethod
    def _should_skip(msg: str) -> bool:
        """过滤 [download] 百分比进度行（由 progress_hook 接管显示）。"""
        clean = strip_ansi(msg).strip()
        if not clean.startswith("[download]"):
            return False
        # 保留关键状态行
        for kw in _DOWNLOAD_KEEP_KEYWORDS:
            if kw in clean:
                return False
        # 过滤纯进度行
        if _DOWNLOAD_PROGRESS_RE.match(clean):
            return True
        return False


def _make_progress_hook(
    state: DownloadState,
    cancel_event: Optional[threading.Event] = None,
):
    """返回一个 yt-dlp progress_hook，更新实时进度行（原地覆盖），并支持安全中断。"""

    def hook(d: dict):
        if cancel_event and cancel_event.is_set():
            raise yt_dlp.utils.DownloadCancelled("用户手动暂停下载")

        if d["status"] == "downloading":
            # 解析百分比数值
            pct_str = strip_ansi(d.get("_percent_str", "?%")).strip()
            speed = strip_ansi(d.get("_speed_str", "")).strip()
            eta = strip_ansi(d.get("_eta_str", "")).strip()

            try:
                pct_val = float(pct_str.replace("%", ""))
            except (ValueError, TypeError):
                pct_val = 0.0

            # 构建可视化进度条文本  ████░░░░░░  45.2%
            bar_len = 25
            filled = int(bar_len * pct_val / 100)
            bar = "█" * filled + "░" * (bar_len - filled)

            line = f"  {bar}  {pct_str}  {speed}  ETA {eta}"
            state.set_progress(line, pct_val)

        elif d["status"] == "finished":
            state.clear_progress()
            filesize = d.get("_total_bytes_str") or d.get("total_bytes_estimate") or ""
            if filesize:
                filesize = strip_ansi(str(filesize)).strip()
                state.log(f"  ✔ 下载完成 ({filesize})，正在后处理…")
            else:
                state.log(f"  ✔ 下载完成，正在后处理…")
            state.set_progress("", 100)

    return hook


# ── 对外接口 ────────────────────────────────────────────────
def parse_urls(text: str) -> list[str]:
    """从多行文本中提取有效 URL，自动去空行和首尾空格。"""
    urls = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def download(
    urls: list[str],
    root_dir: str,
    sub_dir: str = "",
    quality: str = "最高画质 (默认)",
    cookie_browser: Optional[str] = None,
    write_thumbnail: bool = False,
    download_playlist: bool = False,
    state: Optional[DownloadState] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """
    批量下载入口，逐条处理 URL，单条失败不中断整批，支持安全中断。

    返回 {"success": int, "failed": int, "errors": list[str], "cancelled": bool}
    """
    if state is None:
        state = DownloadState()

    # 确保保存根目录存在
    os.makedirs(root_dir, exist_ok=True)

    opts = _build_ydl_opts(
        root_dir=root_dir,
        sub_dir=sub_dir,
        quality=quality,
        cookie_browser=cookie_browser,
        write_thumbnail=write_thumbnail,
        download_playlist=download_playlist,
        state=state,
        cancel_event=cancel_event,
    )

    result = {"success": 0, "failed": 0, "errors": [], "cancelled": False}

    for idx, url in enumerate(urls, start=1):
        if cancel_event and cancel_event.is_set():
            break

        state.log(f"\n{'='*50}")
        state.log(f"[{idx}/{len(urls)}] {url}")
        state.log(f"{'='*50}")

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            if cancel_event and cancel_event.is_set():
                break
            result["success"] += 1
        except yt_dlp.utils.DownloadCancelled:
            state.clear_progress()
            break
        except Exception as exc:
            if cancel_event and cancel_event.is_set():
                state.clear_progress()
                break
            err_msg = f"下载失败: {url}  原因: {exc}"
            logger.error(err_msg)
            state.log(f"[失败] {err_msg}")
            state.clear_progress()
            result["failed"] += 1
            result["errors"].append(err_msg)

    # 汇总
    if cancel_event and cancel_event.is_set():
        state.clear_progress()
        state.log("\n⏸️ 任务已暂停（保留断点进度，再次点击开始即可续传）")
        result["cancelled"] = True
    else:
        state.log(f"\n{'='*50}")
        state.log(f"全部完成 ✅  成功 {result['success']} / 失败 {result['failed']} / 共 {len(urls)}")
        state.log(f"{'='*50}")
    return result
