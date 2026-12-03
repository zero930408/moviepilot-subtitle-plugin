#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STRM AI 字幕 —— 转录 worker（独立进程，运行在用户自己的 venv 中）

为什么要独立进程：
    faster-whisper 依赖 ctranslate2 / av / tokenizers 等一堆重库，装进 MoviePilot
    宿主环境既污染依赖图又占 C 盘。这里让插件主程序用 subprocess 调用"用户指定的
    Python 解释器"（例如 B:/ai/venv-whisper/Scripts/python.exe）来跑本脚本。
    因此本脚本只能用 Python 标准库 + faster-whisper（都在用户自己的环境里）。

做了什么：
    1) ffmpeg 把直链 URL（http/https）或本地视频当输入，边读边只抽音轨成
       16kHz 单声道 wav，视频本体不落盘；
    2) faster-whisper 转录为 SRT；
    3) 通过 stdout 打印一行 JSON 结果给父进程（插件）解析。

用法（一般由插件拼装，不必手动执行）：
    python worker.py --source <url|本地路径> --output <xx.srt> \
        --ffmpeg <ffmpeg.exe> --model small --language zh --device cpu \
        [--auto-detect] [--overwrite] [--temp-dir B:/] [--hf-home B:/ai/models]
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

VIDEO_EXT = {".mp4", ".mkv", ".ts", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".mpg", ".mpeg"}


def srt_time(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int((t - int(t)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def find_ffmpeg(explicit: str) -> str:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        raise RuntimeError(f"ffmpeg 不存在: {explicit}")
    from shutil import which

    found = which("ffmpeg")
    if not found:
        raise RuntimeError("找不到 ffmpeg，请在插件配置里填写 ffmpeg 绝对路径")
    return found


def extract_audio(ffmpeg: str, source: str, wav_path: Path, ffmpeg_args: str = "") -> None:
    """从本地文件或 URL 抽取 16kHz 单声道 wav（视频本体不落盘）。"""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin"]
    # 自定义输入参数（如 -headers / -user_agent / -ss）必须放在 -i 之前
    if ffmpeg_args.strip():
        cmd += ffmpeg_args.strip().split()
    cmd += ["-i", source, "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav_path)]
    result = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        msg = (result.stderr or "").strip()[-800:]
        raise RuntimeError(f"ffmpeg 抽音轨失败: {msg}")


def transcribe(model, wav_path: Path, language: str, auto_detect: bool):
    kwargs = {"beam_size": 5, "vad_filter": True}
    if auto_detect:
        kwargs["language"] = None
    else:
        kwargs["language"] = language or None
    segments, info = model.transcribe(str(wav_path), **kwargs)
    lines = []
    count = 0
    for i, seg in enumerate(segments, 1):
        text = seg.text.strip().replace("\n", " ")
        if not text:
            continue
        lines.append(str(i))
        lines.append(f"{srt_time(seg.start)} --> {srt_time(seg.end)}")
        lines.append(text)
        lines.append("")
        count += 1
    return "\n".join(lines), getattr(info, "language", "?"), count


def emit(payload: dict) -> None:
    """向 stdout 打印单行 JSON 结果。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="STRM AI 字幕 worker")
    ap.add_argument("--source", required=True, help="直链 URL 或本地视频路径")
    ap.add_argument("--output", required=True, help="输出 SRT 路径")
    ap.add_argument("--ffmpeg", default="", help="ffmpeg 可执行文件路径")
    ap.add_argument("--ffmpeg-args", default="", help="ffmpeg 输入侧的额外参数（放在 -i 之前）")
    ap.add_argument("--model", default="small", help="Whisper 模型")
    ap.add_argument("--language", default="zh", help="识别语言")
    ap.add_argument("--auto-detect", action="store_true", help="自动检测语言")
    ap.add_argument("--device", default="cpu", help="cpu 或 cuda")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已有 srt")
    ap.add_argument("--temp-dir", default="", help="临时 wav 目录（务必指向非系统盘）")
    ap.add_argument("--hf-home", default="", help="HuggingFace 缓存目录（模型下载位置）")
    args = ap.parse_args()

    out = Path(args.output)
    if out.exists() and not args.overwrite:
        emit({"ok": True, "skipped": True, "reason": "srt_exists", "lang": "", "segments": 0, "bytes": 0})
        return 0

    # 让模型缓存落到指定目录（C 盘满时关键）
    if args.hf_home:
        os.environ["HF_HOME"] = args.hf_home
        os.environ["HUGGINGFACE_HUB_CACHE"] = str(Path(args.hf_home) / "hub")

    try:
        ffmpeg = find_ffmpeg(args.ffmpeg)
        # 延迟导入：只有真正开始转录才加载重依赖
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise RuntimeError("当前 Python 环境缺少 faster-whisper，请确认使用了正确的 venv") from e

        compute = "int8_float32" if args.device == "cpu" else "float16"
        model = WhisperModel(args.model, device=args.device, compute_type=compute)

        temp_root = args.temp_dir or None
        if temp_root and not Path(temp_root).is_dir():
            try:
                Path(temp_root).mkdir(parents=True, exist_ok=True)
            except OSError:
                temp_root = None
        with tempfile.TemporaryDirectory(prefix="strm-sub-", dir=temp_root) as tmp:
            wav = Path(tmp) / "audio.wav"
            extract_audio(ffmpeg, args.source, wav, args.ffmpeg_args)
            if not wav.exists() or wav.stat().st_size == 0:
                raise RuntimeError("抽出的音频为空")
            content, lang, count = transcribe(model, wav, args.language, args.auto_detect)
        if not content.strip():
            raise RuntimeError("转录结果为空")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")
        emit({"ok": True, "skipped": False, "lang": lang, "segments": count, "bytes": len(content)})
        return 0
    except Exception as e:  # noqa: BLE001 - 子进程边界，任何异常都要回报父进程
        emit({"ok": False, "skipped": False, "error": str(e)[:800]})
        return 1


if __name__ == "__main__":
    sys.exit(main())
