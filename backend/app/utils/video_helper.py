import shutil
from pathlib import Path

from dotenv import load_dotenv
import subprocess
import os
import uuid
load_dotenv()
api_path = os.getenv("API_BASE_URL", "http://localhost")
BACKEND_PORT= os.getenv("BACKEND_PORT", 8483)

BACKEND_BASE_URL = f"{api_path}:{BACKEND_PORT}"

from typing import Optional

import ffmpeg  # ffmpeg-python，用于 probe

from app.models.audio_model import AudioDownloadResult


def _ffmpeg_error_summary(stderr: Optional[str], max_len: int = 500) -> str:
    """
    从 ffmpeg 的 stderr 中提取真正的错误行。

    ffmpeg 会先打印整段元数据（编码器、码率、Stream 列表等），直接截末尾 N 字符
    会把真正的错误行截掉。这里优先挑出含错误关键字的行，找不到再退回到末尾几行。
    """
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    keywords = ("error", "invalid", "matches no streams", "no such file", "permission denied", "could not")
    hits = [line for line in lines if any(k in line.lower() for k in keywords)]
    picked = hits[-5:] if hits else lines[-3:]
    return " | ".join(picked)[-max_len:]


def extract_audio_from_local_video(
    video_path: str,
    output_dir: Optional[str] = None,
    platform: str = "",
    bitrate: str = "64k",
) -> AudioDownloadResult:
    """
    从已下载到本地的视频文件抽取音轨为 mp3，返回 AudioDownloadResult。

    用途：网络音频下载失败（如 B 站 CDN / 代理瞬时 503）时，若视频已因截图/
    视频理解先下载到本地，直接从视频抽音轨兜底，避免整个笔记任务失败。

    注意元信息是降级版本：title 取文件名 stem、cover_url 为 None、raw_info
    为空 dict —— 下游 NoteGenerator 对这些缺失字段均有兜底（tags 取默认 []）。

    :param video_path: 本地视频文件路径
    :param output_dir: 音频输出目录；为 None 时写到视频同目录
    :param platform: 平台标识，仅透传到结果对象
    :param bitrate: 输出 mp3 码率，默认与 yt-dlp 下载路径的 64k 一致
    :raises RuntimeError: FFmpeg 抽取失败（含视频无音轨）时抛出
    """
    video = Path(video_path)
    output_path_dir = Path(output_dir) if output_dir else video.parent
    output_path_dir.mkdir(parents=True, exist_ok=True)
    audio_path = output_path_dir / f"{video.stem}.mp3"

    # 先探测音频流：B 站 download_video 用的是 bv*（纯视频流），很多缓存的 mp4 根本没有音轨，
    # 直接给出明确原因，比让 ffmpeg 报一串 stream map 错误更易排查。
    try:
        streams = ffmpeg.probe(str(video))["streams"]
    except Exception as e:
        raise RuntimeError(f"无法读取本地视频文件 {video.name}: {e}") from e
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise RuntimeError(
            f"本地视频 {video.name} 不含音频流，无法抽音轨"
            "（B 站 download_video 只下载纯视频流，见 bilibili_downloader.py 的 format 设置）"
        )

    command = [
        "ffmpeg",
        "-i", str(video),
        "-vn",              # 丢弃视频流
        "-map", "a:0",      # 显式取第一条音轨
        "-c:a", "libmp3lame",
        "-b:a", bitrate,
        str(audio_path),
        "-y",
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not audio_path.exists():
        raise RuntimeError(f"FFmpeg 从本地视频抽音轨失败: {_ffmpeg_error_summary(result.stderr)}")

    duration = 0.0
    try:
        duration = float(ffmpeg.probe(str(audio_path))["format"]["duration"])
    except Exception as e:
        print(f"probe 本地抽出的音频时长失败: {e}")

    return AudioDownloadResult(
        file_path=str(audio_path),
        title=video.stem,
        duration=duration,
        cover_url=None,
        platform=platform,
        video_id=video.stem,
        raw_info={},
        video_path=str(video),
    )


def generate_screenshot(video_path: str, output_dir: str, timestamp: int, index: int) -> str:
    """
    使用 ffmpeg 生成截图，返回生成图片路径
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    filename = f"screenshot_{index:03}_{uuid.uuid4()}.jpg"
    output_path = output_dir / filename

    command = [
        "ffmpeg",
        "-ss", str(timestamp),
        "-i", str(video_path),
        "-frames:v", "1",
        "-q:v", "2",
        str(output_path),
        "-y"
    ]

    print("Running command:", command)
    result = subprocess.run(command, capture_output=True, text=True)

    if result.returncode != 0:
        print("ffmpeg failed:", result.stderr)

    return str(output_path)



def save_cover_to_static(local_cover_path: str, subfolder: Optional[str] = "cover") -> str:
    """
    将封面图片保存到 static 目录下，并返回前端可访问的路径
    :param local_cover_path: 本地原封面路径（比如提取出来的jpg）
    :param subfolder: 子目录，默认是 cover，可以自定义
    :return: 前端访问路径，例如 /static/cover/xxx.jpg
    """
    # 项目根目录
    project_root = os.getcwd()

    # static目录
    static_dir = os.path.join(project_root, "static")

    # 确定目标子目录
    target_dir = os.path.join(static_dir, subfolder or "cover")
    os.makedirs(target_dir, exist_ok=True)

    # 拷贝文件
    file_name = os.path.basename(local_cover_path)
    target_path = os.path.join(target_dir, file_name)
    shutil.copy2(local_cover_path, target_path)  # 保留原时间戳、权限
    image_relative_path = f"/static/{subfolder}/{file_name}".replace("\\", "/")
    url_path = f"{BACKEND_BASE_URL.rstrip('/')}/{image_relative_path.lstrip('/')}"
    # 返回前端可访问的路径
    return url_path
