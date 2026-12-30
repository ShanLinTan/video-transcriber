"""Preflight environment & model checker for Video Transcriber."""
from pathlib import Path
import importlib
import os
import shutil
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from download import FFMPEG_BIN


def check_item(ok: bool, label: str, detail: str = ""):
    mark = "[OK]  " if ok else "[MISS]"
    print(f"{mark} {label}" + (f"  -> {detail}" if detail else ""))
    return ok


def main():
    print(f"Project root: {ROOT}")
    print(f"Python: {sys.version.split()[0]} ({os.name})\n")

    all_required = True

    print("1. Python packages:")
    for mod in ("faster_whisper", "sherpa_onnx", "onnxruntime", "numpy", "docx", "lxml", "pypinyin", "yt_dlp", "playwright"):
        try:
            importlib.import_module(mod)
            check_item(True, mod)
        except Exception as exc:
            all_required &= check_item(False, mod, f"{type(exc).__name__}: {exc}")

    print("\n2. FFmpeg tools:")
    ff = FFMPEG_BIN / "ffmpeg.exe"
    fp = FFMPEG_BIN / "ffprobe.exe"
    all_required &= check_item(ff.is_file() or bool(shutil.which("ffmpeg")), "ffmpeg", str(ff if ff.is_file() else shutil.which("ffmpeg") or "not found"))
    all_required &= check_item(fp.is_file() or bool(shutil.which("ffprobe")), "ffprobe", str(fp if fp.is_file() else shutil.which("ffprobe") or "not found"))

    print("\n3. Offline ASR models:")
    models = ROOT / "models"
    whisper_ok = all((models / "faster-whisper-base" / f).is_file() for f in ("config.json", "model.bin", "tokenizer.json"))
    all_required &= check_item(whisper_ok, "models/faster-whisper-base (required)")

    para_ok = all((models / "paraformer-zh-small" / f).is_file() for f in ("model.int8.onnx", "tokens.txt"))
    all_required &= check_item(para_ok, "models/paraformer-zh-small (required)")

    qwen_dir = models / "qwen3-asr-1.7b"
    qwen_ok = all((qwen_dir / f).is_file() for f in ("Qwen3-ASR-1.7B-Q8_0.gguf", "mmproj-Qwen3-ASR-1.7B-Q8_0.gguf", "vk/llama-cli.exe"))
    check_item(qwen_ok, "models/qwen3-asr-1.7b + vk/llama-cli.exe (recommended for unified bilingual mode)")

    print("\n4. Optional Windows native Screen OCR:")
    if os.name == "nt":
        import subprocess
        try:
            ps = (
                "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
                "$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation.UniversalApiContract,ContentType=WindowsRuntime]; "
                "([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }) -join ','"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=15,
            )
            langs = (res.stdout or "").strip()
            check_item(res.returncode == 0 and bool(langs), "Windows.Media.Ocr", langs or "no languages installed")
        except Exception as exc:
            check_item(False, "Windows.Media.Ocr", str(exc))
    else:
        check_item(False, "Windows.Media.Ocr", "Windows only")

    print("\nResult:", "READY" if all_required else "MISSING REQUIRED COMPONENTS (see README.md)")
    return 0 if all_required else 1


if __name__ == "__main__":
    raise SystemExit(main())
