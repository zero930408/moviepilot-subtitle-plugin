#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STRM AI 字幕（MoviePilot V3 插件）

扫描本地目录里的 .strm 文件，读取其中的直链（http/https），用 ffmpeg 边读边只抽
音轨（视频本体不落盘），再交给外部 Python 环境里的 faster-whisper 转录为 SRT，
写到与 strm 同名的 .srt，供 Emby/Jellyfin 自动挂载。

设计要点
--------
* 插件本体不导入 faster-whisper / ctranslate2，避免污染 MoviePilot 宿主依赖、避免占用 C 盘。
  重依赖全部在用户自己的 venv（如 B:/ai/venv-whisper）里，通过 subprocess 调用 worker.py。
* ffmpeg 抽音轨、临时 wav、模型缓存的目录都可配置到非系统盘，绕开 C 盘空间不足。
* 转录是重 CPU/GPU 任务，放在独立后台线程里串行执行，避免阻塞 MoviePilot 事件循环。
* 触发方式：定时服务（CronTrigger）+ 远程命令 /strm字幕。
"""

import json
import subprocess
import threading
from pathlib import Path
from typing import Any, Optional

from app.plugins import _PluginBase
from app.schemas.types import EventType

# V3 稳定 SDK 入口；用兼容导入保证在部分早期 V3 宿主上也能加载
try:
    from app.sdk.events import Event, eventmanager
    from app.sdk.logging import logger
except ImportError:  # pragma: no cover - 宿主兼容层
    from app.core.event import Event, eventmanager  # type: ignore
    from app.log import logger  # type: ignore

try:
    from apscheduler.triggers.cron import CronTrigger
except ImportError:  # pragma: no cover
    CronTrigger = None  # type: ignore

STRM_SUFFIX = ".strm"
MODELS = ["tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"]


class StrmAiSubtitle(_PluginBase):
    """扫描 strm 直链并生成 AI 字幕的 MoviePilot V3 插件。"""

    plugin_name = "STRM AI 字幕"
    plugin_desc = "扫描 strm 直链，ffmpeg 边读边抽音轨 + faster-whisper 转录生成 SRT，视频本体不落盘"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.0"
    plugin_author = "zero"
    author_url = ""
    plugin_config_prefix = "strmaisubtitle_"
    plugin_order = 50
    auth_level = 1

    # ---- 运行时状态（不落库，重载即重建）----
    _enabled = False
    _strm_dir: str = ""
    _python_path: str = ""
    _ffmpeg_path: str = ""
    _ffmpeg_args: str = ""
    _model: str = "small"
    _language: str = "zh"
    _auto_detect: bool = False
    _device: str = "cpu"
    _overwrite: bool = False
    _temp_dir: str = ""
    _hf_home: str = ""
    _cron: str = "0 3 * * *"
    _timeout: int = 0

    def __init__(self) -> None:
        super().__init__()
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._worker_thread: Optional[threading.Thread] = None
        self._running = False
        self._last_summary: str = "尚未运行"
        self._last_proc: Optional[subprocess.Popen] = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def init_plugin(self, config: dict | None = None) -> None:
        """读取配置并建立本次运行状态；宿主允许重复调用。"""
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._strm_dir = str(config.get("strm_dir") or "").strip()
        self._python_path = str(config.get("python_path") or "").strip()
        self._ffmpeg_path = str(config.get("ffmpeg_path") or "").strip()
        self._ffmpeg_args = str(config.get("ffmpeg_args") or "").strip()
        self._model = str(config.get("model") or "small").strip()
        self._language = str(config.get("language") or "zh").strip()
        self._auto_detect = bool(config.get("auto_detect"))
        self._device = str(config.get("device") or "cpu").strip()
        self._overwrite = bool(config.get("overwrite"))
        self._temp_dir = str(config.get("temp_dir") or "").strip()
        self._hf_home = str(config.get("hf_home") or "").strip()
        self._cron = str(config.get("cron") or "0 3 * * *").strip()
        try:
            self._timeout = int(config.get("timeout") or 0)
        except (TypeError, ValueError):
            self._timeout = 0

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_api() -> list[dict[str, Any]]:
        """本插件不注册后端 API。"""
        return []

    def stop_service(self) -> None:
        """插件停用/重载时，请求停止后台任务并终止正在运行的子进程。"""
        self._stop_event.set()
        proc = self._last_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # 配置页 / 详情页
    # ------------------------------------------------------------------
    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VSwitch",
                        "props": {"model": "enabled", "label": "启用插件"},
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "strm_dir",
                            "label": "STRM 根目录（递归扫描）",
                            "hint": "例如 B:/媒体库/电影，插件会递归查找其中的 .strm",
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "python_path",
                            "label": "带 faster-whisper 的 Python 解释器",
                            "hint": "例如 B:/ai/venv-whisper/Scripts/python.exe；到 B:/ai/venv-whisper/Scripts/pip install faster-whisper",
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "ffmpeg_path",
                            "label": "ffmpeg 可执行文件",
                            "hint": "例如 B:/tools/ffmpeg.exe；留空则从 PATH 查找",
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "ffmpeg_args",
                            "label": "ffmpeg 输入侧额外参数（可选）",
                            "hint": "放在 -i 之前，例如 -headers Referer:xxx；一般留空",
                        },
                    },
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "model",
                            "label": "Whisper 模型",
                            "items": MODELS,
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "language",
                            "label": "识别语言",
                            "hint": "默认 zh；配合开启自动检测时可忽略",
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {"model": "auto_detect", "label": "自动检测语言"},
                    },
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "device",
                            "label": "推理设备",
                            "items": ["cpu", "cuda"],
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "temp_dir",
                            "label": "临时音频目录",
                            "hint": "强烈建议指向 B:/ 等非系统盘，避免占满 C 盘；留空用系统临时目录",
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "hf_home",
                            "label": "模型缓存目录",
                            "hint": "例如 B:/ai/models；首次运行会下载模型（small 约 500MB）",
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "cron",
                            "label": "定时扫描 Cron",
                            "hint": "5 段 cron，默认 0 3 * * * 即每天 03:00",
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "timeout",
                            "label": "单个视频超时（秒）",
                            "hint": "0 表示不限制；长片建议 3600",
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {"model": "overwrite", "label": "覆盖已存在的 SRT"},
                    },
                ],
            }
        ], {
            "enabled": False,
            "strm_dir": "",
            "python_path": "",
            "ffmpeg_path": "",
            "ffmpeg_args": "",
            "model": "small",
            "language": "zh",
            "auto_detect": False,
            "device": "cpu",
            "temp_dir": "",
            "hf_home": "",
            "cron": "0 3 * * *",
            "timeout": 0,
            "overwrite": False,
        }

    def get_page(self) -> list[dict]:
        return [
            {
                "component": "VCard",
                "props": {"variant": "tonal"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {},
                        "content": [{"component": "VChip", "props": {"text": "运行状态"}}],
                    },
                    {
                        "component": "VCardText",
                        "props": {},
                        "content": [
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": "info",
                                    "variant": "tonal",
                                    "text": self._last_summary,
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "variant": "tonal",
                    "text": "提示：手动执行发送命令 /strm字幕。字幕写到与 strm 同名的 .srt；已有字幕默认跳过。",
                },
            },
        ]

    # ------------------------------------------------------------------
    # 命令 / 定时服务
    # ------------------------------------------------------------------
    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return [
            {
                "cmd": "/strm字幕",
                "event": EventType.PluginAction,
                "desc": "扫描 strm 目录生成 AI 字幕",
                "category": "插件命令",
                "data": {"action": "strm_ai_subtitle_run"},
            }
        ]

    @eventmanager.register(EventType.PluginAction)
    def run_command(self, event: Event) -> None:
        data = event.event_data or {}
        if data.get("action") != "strm_ai_subtitle_run":
            return
        if not self.get_state():
            self._post("STRM AI 字幕", "插件未启用，请先在配置页启用")
            return
        self.start_scan()

    def get_service(self) -> list[dict[str, Any]]:
        if not self.get_state() or CronTrigger is None:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except Exception:  # noqa: BLE001
            logger.warning(f"STRM AI 字幕：cron 表达式无效 {self._cron!r}，使用默认")
            trigger = CronTrigger.from_crontab("0 3 * * *")
        return [
            {
                "id": "StrmAiSubtitle.Scan",
                "name": "STRM AI 字幕定时扫描",
                "trigger": trigger,
                "func": self.scan_task,
                "kwargs": {},
            }
        ]

    # ------------------------------------------------------------------
    # 扫描与转录
    # ------------------------------------------------------------------
    def scan_task(self) -> None:
        """定时服务入口。"""
        if self.get_state():
            self.start_scan()

    def start_scan(self) -> None:
        """在后台线程发起一次扫描，避免阻塞 MoviePilot 事件循环。"""
        with self._lock_guard():
            if self._running:
                logger.info("STRM AI 字幕：上一轮仍在执行，跳过本次触发")
                return
            self._running = True
            self._stop_event.clear()
        thread = threading.Thread(target=self._scan_worker, daemon=True, name="strm-ai-subtitle")
        self._worker_thread = thread
        thread.start()

    def _lock_guard(self):
        # 保护 _running 标志，避免定时与命令并发触发
        return self._state_lock

    def _scan_worker(self) -> None:
        """后台线程：扫描 + 逐个转录。"""
        ok = fail = skip = 0
        errors: list[str] = []
        try:
            jobs = self._collect_jobs()
            if not jobs:
                self._last_summary = "未发现可处理的 strm 文件"
                logger.info(f"STRM AI 字幕：{self._last_summary}")
                return

            worker_py = Path(__file__).resolve().with_name("worker.py")
            if not worker_py.is_file():
                raise RuntimeError(f"缺少 worker.py：{worker_py}")
            if not self._python_path or not Path(self._python_path).is_file():
                raise RuntimeError("未配置有效的 Python 解释器路径（带 faster-whisper 的 venv）")

            self._last_summary = f"开始处理 {len(jobs)} 个 strm ..."
            logger.info(f"STRM AI 字幕：{self._last_summary}")

            for index, (strm_file, url) in enumerate(jobs, 1):
                if self._stop_event.is_set():
                    self._last_summary = f"已请求停止，完成 {ok} 成功 / {fail} 失败 / {skip} 跳过"
                    break
                out = strm_file.with_suffix(".srt")
                if out.exists() and not self._overwrite:
                    skip += 1
                    continue
                try:
                    result = self._run_worker(worker_py, url, out)
                    if result.get("ok"):
                        if result.get("skipped"):
                            skip += 1
                        else:
                            ok += 1
                            logger.info(
                                f"STRM AI 字幕：[{index}/{len(jobs)}] {strm_file.name} "
                                f"完成（语言={result.get('lang')}, {result.get('segments')} 段）"
                            )
                    else:
                        fail += 1
                        errors.append(f"{strm_file.name}: {result.get('error', '未知错误')}")
                except Exception as e:  # noqa: BLE001
                    fail += 1
                    errors.append(f"{strm_file.name}: {e}")
                    logger.warning(f"STRM AI 字幕：处理 {strm_file.name} 失败：{e}")

            detail = f"；失败示例：{errors[0]}" if errors else ""
            self._last_summary = f"完成：成功 {ok}，失败 {fail}，跳过 {skip}{detail}"
            logger.info(f"STRM AI 字幕：{self._last_summary}")
            self._post("STRM AI 字幕", self._last_summary)
        finally:
            with self._lock_guard():
                self._running = False
            self._last_proc = None

    def _collect_jobs(self) -> list[tuple[Path, str]]:
        if not self._strm_dir:
            raise RuntimeError("未配置 STRM 根目录")
        root = Path(self._strm_dir)
        if not root.is_dir():
            raise RuntimeError(f"STRM 根目录不存在：{root}")
        jobs: list[tuple[Path, str]] = []
        for f in sorted(root.rglob(f"*{STRM_SUFFIX}")):
            try:
                first = f.read_text(encoding="utf-8-sig", errors="replace").strip().splitlines()[0].strip()
            except Exception:  # noqa: BLE001
                continue
            if first.lower().startswith(("http://", "https://")):
                jobs.append((f, first))
            else:
                logger.debug(f"STRM AI 字幕：跳过非直链 strm {f.name}")
        return jobs

    def _run_worker(self, worker_py: Path, url: str, out: Path) -> dict:
        cmd = [
            self._python_path,
            str(worker_py),
            "--source", url,
            "--output", str(out),
            "--ffmpeg", self._ffmpeg_path,
            "--model", self._model,
            "--language", self._language,
            "--device", self._device,
        ]
        if self._auto_detect:
            cmd.append("--auto-detect")
        if self._overwrite:
            cmd.append("--overwrite")
        if self._ffmpeg_args:
            cmd += ["--ffmpeg-args", self._ffmpeg_args]
        if self._temp_dir:
            cmd += ["--temp-dir", self._temp_dir]
        if self._hf_home:
            cmd += ["--hf-home", self._hf_home]

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._last_proc = proc
        try:
            stdout, stderr = proc.communicate(timeout=self._timeout or None)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            return {"ok": False, "error": f"超时（{self._timeout}s）"}
        finally:
            self._last_proc = None

        # worker 的最后一行 stdout 是 JSON 结果
        payload: dict = {}
        for line in (stdout or "").splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    pass
        if payload:
            return payload
        tail = (stderr or "").strip()[-500:]
        if proc.returncode != 0:
            return {"ok": False, "error": tail or f"worker 退出码 {proc.returncode}"}
        return {"ok": False, "error": tail or "worker 未返回结果"}

    def _post(self, title: str, text: str) -> None:
        try:
            self.post_message(title=title, text=text)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"STRM AI 字幕：发送通知失败：{e}")
