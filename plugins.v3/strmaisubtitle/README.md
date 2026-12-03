# STRM AI 字幕（MoviePilot V3）

扫描本地目录里的 `.strm` 文件，读取其中的 http/https 直链，**ffmpeg 边读边只抽音轨**（视频本体不落盘），再用 **faster-whisper** 转录成 SRT，写到与 strm 同名的 `.srt`，供 Emby/Jellyfin 自动挂载。

## 工作原理

```
.strm 里的直链 URL
   └─ ffmpeg -i URL -vn -ac 1 -ar 16000 -f wav temp.wav   ← 视频不落盘，只有音频临时 wav
        └─ faster-whisper 转录 → 同名 .srt（与 strm 同目录）
```

插件本体**不安装** faster-whisper / ctranslate2 等重依赖，而是用子进程调用你自己的 Python 环境。好处：
- 不污染 MoviePilot 宿主依赖、不影响其他插件；
- 模型、缓存、临时音频全部可指向 B 盘，绕开 C 盘空间不足。

## 前置准备（一次性）

1. **建独立 venv 并装转录依赖**（放在 B 盘）：

   ```bash
   python -m venv B:/ai/venv-whisper
   B:/ai/venv-whisper/Scripts/pip install faster-whisper
   ```

2. **准备 ffmpeg**：把 `ffmpeg.exe` 放到 `B:/tools/ffmpeg.exe`（或任意路径，配置里填绝对路径）。

3. **准备模型缓存目录**：`B:/ai/models`（首次运行自动下载模型，small 约 500MB）。

## 安装插件

本目录是一个本地插件仓库。两种方式二选一：

**方式 A：本地插件源（推荐，改代码后热重载方便）**

在 MoviePilot 的第三方插件仓库里添加本地路径：

```
PLUGIN_LOCAL_REPO_PATHS=B:/ai/2026-12-03-07-59-52/moviepilot-plugin-src
```

或在 `.env` 中设置该变量后重启 MoviePilot，然后到插件市场安装「STRM AI 字幕」。
调试期可加 `PLUGIN_AUTO_RELOAD=true`，改代码自动重载。

**方式 B：直接拷贝**

把 `plugins.v3/strmaisubtitle/` 整个目录拷到 MoviePilot 插件仓（或运行目录的插件加载路径），
并在 `package.v3.json` 中保留对应条目。

## 配置项

| 配置 | 说明 |
| --- | --- |
| 启用插件 | 开关 |
| STRM 根目录 | 递归扫描含 `.strm` 的目录，如 `B:/媒体库/电影` |
| 带 faster-whisper 的 Python | `B:/ai/venv-whisper/Scripts/python.exe` |
| ffmpeg 可执行文件 | `B:/tools/ffmpeg.exe`，留空从 PATH 找 |
| ffmpeg 输入侧额外参数 | 放在 `-i` 之前，如 `-headers Referer:xxx`；一般留空 |
| 模型 | tiny / base / small / medium / large-v3 / large-v3-turbo |
| 识别语言 | 默认 `zh` |
| 自动检测语言 | 开启后忽略上面的语言设置 |
| 推理设备 | cpu 或 cuda（有 N 卡选 cuda 更快） |
| 临时音频目录 | 强烈建议 `B:/`，避免占满 C 盘；留空用系统临时目录 |
| 模型缓存目录 | `B:/ai/models`，模型下载到这里 |
| 定时扫描 Cron | 5 段，默认 `0 3 * * *`（每天 03:00） |
| 单个视频超时（秒） | 0 不限；长片建议 3600 |
| 覆盖已存在 SRT | 默认关闭，已有字幕跳过 |

## 使用

- **自动**：启用后按 cron 定时扫描。
- **手动**：给 MoviePilot 发命令 `/strm字幕`（或在该命令绑定的机器人会话里发送）。
- 详情页可看最近一次运行结果（成功/失败/跳过数量与失败原因）。

## 验证（命令行手动跑一次 worker，排除环境问题）

```bash
B:/ai/venv-whisper/Scripts/python.exe \
  B:/ai/2026-12-03-07-59-52/moviepilot-plugin-src/plugins.v3/strmaisubtitle/worker.py \
  --source "https://example.com/video.mp4" \
  --output "B:/test.srt" \
  --ffmpeg "B:/tools/ffmpeg.exe" \
  --model small --language zh \
  --temp-dir "B:/" \
  --hf-home "B:/ai/models"
```

正常会在 stdout 打印一行 JSON：`{"ok": true, "skipped": false, "lang": "zh", "segments": 123, "bytes": 4567}`。

## 常见问题

- **加载报缺少模块**：确认宿主是 MoviePilot V3；本插件只面向 V3。
- **转录失败提示缺少 faster-whisper**：配置里的 Python 路径指错环境了，要指向装了 faster-whisper 的 venv。
- **ffmpeg 抽音轨失败（403/404）**：直链可能带鉴权或防盗链，在「ffmpeg 输入侧额外参数」里补 `-headers` 或 `-user_agent`。
- **C 盘又满了**：确认「临时音频目录」和「模型缓存目录」都指向 B 盘。
- **已有字幕不更新**：默认跳过，需要更新就打开「覆盖已存在 SRT」。
