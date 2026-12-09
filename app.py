"""
本地 Web 控制台 - 基于 Gradio 的单页音视频下载面板。
"""

import os
import threading

import gradio as gr

from downloader import QUALITY_PRESETS, DownloadState, download, parse_urls

# ── 默认保存目录 ────────────────────────────────────────────
DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), "Downloads", "media_downloader")

# ── 全局中断信号 ────────────────────────────────────────────
cancel_event = threading.Event()


def stop_download():
    """触发安全停止信号。"""
    cancel_event.set()


# ── 核心回调 ─────────────────────────────────────────────────
def run_download(
    urls_text: str,
    sub_dir: str,
    quality: str,
    cookie_choice: str,
    root_dir: str,
    write_thumb: bool,
    download_playlist: bool,
):
    """Gradio 按钮回调 —— 使用 generator 实时推送日志 + 进度条。"""
    urls = parse_urls(urls_text)
    if not urls:
        yield {log_box: "⚠️ 请至少输入一个有效链接。", progress_bar: gr.update(visible=False)}
        return

    cancel_event.clear()
    root = root_dir.strip() or DEFAULT_ROOT

    cookie_map = {"无": None, "Edge": "edge", "Chrome": "chrome"}
    cookie_browser = cookie_map.get(cookie_choice)

    state = DownloadState()

    state.log(f"保存目录: {root}")
    state.log(f"画质模式: {quality}")
    state.log(f"素材分类: {sub_dir or '(默认)'}")
    state.log(f"Cookie:   {cookie_choice}")
    state.log(f"保存封面: {'是' if write_thumb else '否'}")
    state.log(f"播放列表: {'是（下载整个合集）' if download_playlist else '否（仅当前视频）'}")
    state.log(f"共 {len(urls)} 条链接\n")

    # 在子线程中执行下载
    done_event = threading.Event()

    def _worker():
        try:
            download(
                urls=urls,
                root_dir=root,
                sub_dir=sub_dir,
                quality=quality,
                cookie_browser=cookie_browser,
                write_thumbnail=write_thumb,
                download_playlist=download_playlist,
                state=state,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            state.log(f"\n‼️ 意外错误: {exc}")
        finally:
            done_event.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    # 主线程用 generator 推送日志，~200ms 刷新一次
    last_ver = -1
    while not done_event.is_set():
        done_event.wait(timeout=0.2)
        cur_ver = state.version
        if cur_ver != last_ver:
            last_ver = cur_ver
            text, pct = state.snapshot()
            yield {
                log_box: text,
                progress_bar: gr.update(value=pct / 100, visible=True,
                                        label=f"下载进度 {pct:.1f}%"),
            }

    # 最终推送
    text, pct = state.snapshot()
    if cancel_event.is_set():
        yield {
            log_box: text,
            progress_bar: gr.update(value=pct / 100, visible=True, label=f"已暂停 ⏸️ ({pct:.1f}%)"),
        }
    else:
        yield {
            log_box: text,
            progress_bar: gr.update(value=1.0, visible=True, label="完成 ✅"),
        }


# ── 界面搭建 ─────────────────────────────────────────────────
# 模块级引用，供 generator 通过 dict 更新
log_box: gr.Textbox = None       # type: ignore
progress_bar: gr.Slider = None   # type: ignore


def build_ui() -> gr.Blocks:
    """构建 Gradio Blocks 界面。"""
    global log_box, progress_bar

    with gr.Blocks(
        title="Media Downloader — 本地音视频批量下载",
    ) as app:
        gr.Markdown(
            "## 🎬 Media Downloader\n"
            "本地多平台音视频批量下载 · 素材归档去重 · 一键启动"
        )

        with gr.Row():
            with gr.Column(scale=3):
                urls_box = gr.Textbox(
                    label="🔗 视频链接（每行一个）",
                    placeholder="https://www.youtube.com/watch?v=...\nhttps://www.bilibili.com/video/...",
                    lines=8,
                    max_lines=30,
                )
                sub_dir_box = gr.Textbox(
                    label="📂 素材分类 / 子目录名称（可选）",
                    placeholder="留空则存入默认目录",
                )

            with gr.Column(scale=2):
                quality_radio = gr.Radio(
                    choices=list(QUALITY_PRESETS.keys()),
                    value="最高画质 (默认)",
                    label="🎞️ 画质模式",
                )
                cookie_dropdown = gr.Dropdown(
                    choices=["无", "Edge", "Chrome"],
                    value="无",
                    label="🍪 浏览器 Cookie",
                )
                root_dir_box = gr.Textbox(
                    label="💾 保存根目录",
                    value=DEFAULT_ROOT,
                )
                thumb_check = gr.Checkbox(
                    label="🖼️ 同时保存封面图",
                    value=False,
                )
                playlist_check = gr.Checkbox(
                    label="📃 下载整个播放列表/合集",
                    value=False,
                )

        with gr.Row():
            start_btn = gr.Button("🚀 开始下载", variant="primary", size="lg", scale=3)
            stop_btn = gr.Button("⏸️ 暂停 / 停止", variant="stop", size="lg", scale=1)

        # ── 进度条 ───────────────────────────────────────────
        progress_bar = gr.Slider(
            minimum=0,
            maximum=1,
            value=0,
            label="下载进度",
            interactive=False,
            visible=False,
        )

        # ── 日志框 ───────────────────────────────────────────
        log_box = gr.Textbox(
            label="📋 运行日志",
            lines=20,
            max_lines=50,
            interactive=False,
        )

        start_btn.click(
            fn=run_download,
            inputs=[urls_box, sub_dir_box, quality_radio, cookie_dropdown, root_dir_box, thumb_check, playlist_check],
            outputs=[log_box, progress_bar],
            show_progress="hidden",
        )

        stop_btn.click(
            fn=stop_download,
            inputs=None,
            outputs=None,
            queue=False,
        )

    return app


# ── 入口 ─────────────────────────────────────────────────────
if __name__ == "__main__":
    app = build_ui()
    app.launch(inbrowser=True, server_name="127.0.0.1", server_port=7861, theme=gr.themes.Soft())
