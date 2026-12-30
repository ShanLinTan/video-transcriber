# 视频转文字 · Video Transcriber

一款面向 **Windows 10/11** 的本地离线音视频转写与 AI 重点整理桌面工具：支持导入本地视频或解析抖音 / B 站公开视频链接，提取 MP3 音频并离线转写为 UTF-8 `.txt` 或带时间戳 `.md`，随后可按需调用 DeepSeek API 一键生成带原文引文定位、数据核验与固定列宽排版的 Word（`.docx`）笔记。

---

## 核心特性

### 1. 统一综合离线识别（「通用精听」）
- **中英双语 + 自然混说**：基于本地 `Qwen3-ASR 1.7B`（Vulkan GPU 加速，无独显自动降级 CPU）逐段精听，针对中英切换短句与孤立英文尾词结合 `faster-whisper-base` 做双证复核。
- **中文数值与语境交叉核对**：并行引入本地 `Paraformer-zh` 对照，自动核对数值范围方向（以上/以下）、否定词差异、课节数量（`讲/题/章/堂课` 1.1x 慢速复听确认）及强语境专业术语。
- **离线视频画面 OCR 专名核验**：调用 Windows 原生离线 `Windows.Media.Ocr`（`en-US` + `zh-Hans-CN`，无需额外下载 OCR 模型）稀疏抽帧并按时间窗做 4 通道保守匹配，补全未入标题的 PPT/字幕英文与中文专有名词；长视频自动采用并发关键帧快寻抽帧。
- **异常自愈与回听试听**：单段异常自动重启并单段回退、连续 3 段异常自动熔断保护、Windows Job Object 防僵尸进程；内置「回听核对」窗口支持零临时文件内存 WAV **「▶ 试听本段」**。

### 2. 按需 AI 重点整理与 Word 导出（DeepSeek）
- **原稿先行、按需整理**：离线转写与 AI 整理完全解耦，不配置 API 也可 100% 使用离线视频下载与语音转文字。
- **四层金字塔 + 领域自适应**：按文本内容自动探测注入通用 / 升学考试 / 双语技术规则；输出信息卡（含引文定位覆盖率）、内容速览、关键数据与资源表、详细分层要点、避坑提醒、行动清单、讲师观点及疑似识别纠错表。
- **高保真核验与本地护栏**：
  - 忽略标点/空白/时间戳/大小写的精确引文回映，并自动过滤长稿跨段上下文泄漏；
  - 覆盖连续中文数字、口语约数/省略零（如 `三百五`、`一点五万`、`三四个`）、千分位与否定方向反转的本地零费用护栏；
  - 长文采用 **2 步高保真 + 3 路受控并发 + 全局 Reduce 总览**，支持分段断点续传缓存（中断/重试不重复计费，导出后自动清理）与秒级取消。
- **安全存储**：API Key 仅保存在本机 `api_config.local.json`，使用 **Windows DPAPI** 绑定当前 Windows 用户加密存储，仅允许请求 DeepSeek 官方 HTTPS 接口；视频与 MP3 绝不上传。

---

## 环境与硬件要求

- **操作系统**：Windows 10 / 11（64 位）
- **Python**：Python 3.12（推荐）
- **显卡（可选但推荐）**：支持 Vulkan 的独立显卡（约 3–4 GB 显存，RTF 约 0.16–0.20）；无独显时自动降级 CPU 运行或回退轻量模型
- **外部工具**：FFmpeg（`ffmpeg.exe` 与 `ffprobe.exe`）

---

## 快速开始

### 1. 克隆仓库并安装依赖

```powershell
git clone https://github.com/ShanLinTan/video-transcriber.git
cd video-transcriber

python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
# 如需在 Windows Python 3.12 上精确复现锁定版本：
# .\.venv\Scripts\pip.exe install --require-hashes -r requirements.lock.txt
```

如需使用抖音链接下载，还需确保本机已安装 Chrome 或执行 Playwright 浏览器安装：

```powershell
.\.venv\Scripts\playwright.exe install chromium
```

### 2. 准备 FFmpeg 与离线语音模型

由于离线模型（约 2.6 GB）与 FFmpeg 二进制文件超过 GitHub 单文件限制，未随仓库打包，请按下方目录结构放置（FFmpeg 也可直接安装到系统 `PATH`，如 `winget install Gyan.FFmpeg`）：

```text
video-transcriber/
├─ tools/
│  └─ ffmpeg/bin/
│     ├─ ffmpeg.exe
│     └─ ffprobe.exe
└─ models/
   ├─ faster-whisper-base/          # Systran/faster-whisper-base (CTranslate2 格式)
   │  ├─ config.json
   │  ├─ model.bin
   │  └─ tokenizer.json
   ├─ paraformer-zh-small/          # sherpa-onnx-paraformer-zh-small (int8)
   │  ├─ model.int8.onnx
   │  └─ tokens.txt
   └─ qwen3-asr-1.7b/               # Qwen3-ASR 1.7B GGUF + llama.cpp Vulkan
      ├─ Qwen3-ASR-1.7B-Q8_0.gguf
      ├─ mmproj-Qwen3-ASR-1.7B-Q8_0.gguf
      └─ vk/
         └─ llama-cli.exe           # llama.cpp Windows Vulkan x64 构建及配套 DLL
```

> 放置完成后，可运行自检脚本确认依赖是否齐全：
> ```powershell
> .\.venv\Scripts\python.exe scripts\check_setup.py
> ```

### 3. 启动桌面软件

双击 [打开视频转文字.cmd](打开视频转文字.cmd) 或命令行运行：

```powershell
.\.venv\Scripts\pythonw.exe -E -B media_app.py
```

### 4. 运行离线单元测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 目录说明

| 文件 / 目录 | 说明 |
|---|---|
| `media_app.py` | Tkinter 桌面主界面、后台任务队列、API 设置弹窗与内存 WAV 试听 |
| `media_pipeline.py` | 链接解析、本地导入、FFmpeg 提音、统一综合识别与自动回退 |
| `bilingual_asr.py` | Qwen3-ASR 1.7B 离线进程管理、Job Object 守护、切换复核与孤立英文尾词双证 |
| `speech_review.py` | 数值范围方向交叉核对、否定提示与语境术语复核 |
| `screen_ocr.py` | Windows 原生 WinRT 画面关键帧 OCR 专名交叉核验 |
| `transcript_organizer.py` | DeepSeek API 配置加密、分块并发整理、引文定位、本地护栏与断点续传 |
| `docx_exporter.py` | 原生可编辑 Word 文档渲染（固定列宽表格、高亮框、XML 清洗与长路径保护） |
| `douyin_dl.py` / `download.py` | 抖音公开视频链接下载模块 |
| `scripts/check_setup.py` | 本地环境、FFmpeg 与模型完整性自检脚本 |
| `tests/` | 零 API 费用的离线单元测试 |

---

## 免责声明与开源许可

- 本工具的视频链接解析功能仅供个人学习、资料整理与合法授权内容使用，请遵守相关平台服务条款及著作权法律法规，勿用于侵权或批量抓取。
- 本项目采用 [MIT License](LICENSE) 开源；引用的第三方组件与模型许可详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
