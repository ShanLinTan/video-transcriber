"""Download public videos or import local files, then extract MP3 and transcribe."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from contextlib import contextmanager
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from download import FFMPEG_BIN, ROOT


def disable_blocking_wmi():
    """Prevent Python 3.12 Windows platform._wmi_query deadlocks and cmd.exe flash in pythonw."""
    if os.name != "nt":
        return
    if getattr(platform, "_wmi_guard_installed", False):
        return
    if hasattr(platform, "_wmi_query"):
        def _skip_wmi(*_args, **_kwargs):
            raise OSError("skip blocking WMI query")
        platform._wmi_query = _skip_wmi
    if hasattr(platform, "_syscmd_ver"):
        def _skip_syscmd_ver(system="", release="", version="", *_args, **_kwargs):
            return system, release, version
        platform._syscmd_ver = _skip_syscmd_ver
    platform._wmi_guard_installed = True
    try:
        platform.uname()
    except Exception:
        pass


disable_blocking_wmi()

MODEL_DIR = ROOT / "models" / "faster-whisper-base"
MANDARIN_MODEL_DIR = ROOT / "models" / "paraformer-zh-small"
EXAM_DIR = ROOT / "models" / "qwen3-asr-0.6b"

MATH_NAMES = {
    "吴忠祥": "武忠祥", "伍忠祥": "武忠祥", "唐家凤": "汤家凤",
    "汤家峰": "汤家凤", "唐家峰": "汤家凤", "毛纲元": "毛纲源",
    "毛刚源": "毛纲源", "于秉生": "余丙森", "于丙森": "余丙森",
    "王普": "王谱", "张雨": "张宇",
}


def math_terms(text):
    """Only disambiguate local course vocabulary with corroborating context."""
    if re.search("高数|考研数学|极限|积分|线性代数|收敛|卷积|复习全书|矩阵", text):
        if re.search("老师|讲义|复习全书|强化课", text):
            for alias, name in MATH_NAMES.items():
                text = text.replace(alias, name)
        if re.search("收敛|发散|幂级数", text):
            text = text.replace("集数", "级数")
        if re.search("矩阵|行列式", text):
            text = re.sub(r"(?<=学习)现代(?=应该|可以|需要|的难度|[，。])", "线代", text)
    elif "基础" in text and re.search("跟|强化|考研", text) and "张宇" in text:
        text = re.sub(r"(?<=跟)[唐汤]家[峰凤]", "汤家凤", text)
    return text


LESSON_COUNT = re.compile(r"(?P<context>[\u4e00-\u9fff]{2}?)(?<![零一二三四五六七八九十百千])(?P<count>[零一二三四五六七八九十百千]{2,6})(?P<unit>讲|题|章|堂课)")


def lesson_votes(text, fast):
    """Pair unambiguous count mentions by preceding words and matching unit."""
    for hit in LESSON_COUNT.finditer(text):
        context, count, unit = hit.groups()
        pattern = re.compile(re.escape(context) + r"([零一二三四五六七八九十百千]{2,6})" + unit)
        options = pattern.findall(fast)
        if len(options) == 1 and options[0] != count and len(pattern.findall(text)) == 1:
            yield hit, options[0], pattern


def reconcile_lessons(text, fast, slower):
    votes = list(lesson_votes(text, fast))
    for hit, value, pattern in reversed(votes):
        if pattern.findall(slower) == [value]:
            start, end = hit.span("count")
            text = text[:start] + value + text[end:]
    return text


def slow_decode(engine, audio):
    import numpy as np
    stream = engine.create_stream()
    slowed = np.interp(np.arange(0, len(audio), 1 / 1.1), np.arange(len(audio)), audio)
    stream.accept_waveform(SAMPLE_RATE, slowed.astype("float32"))
    engine.decode_stream(stream)
    return stream.result.text.strip()


def review_numbers(text):
    """Compare readings in order, retaining duplicates and ignoring ordinary classifiers."""
    from transcript_organizer import spoken_numbers
    values = []
    text = text.replace("幺", "一").replace("〇", "零")
    for hit in re.finditer(
        r"\d+(?:\.\d+)?(?:\s*[万亿])?|[零一二两三四五六七八九十百千万亿]+(?:点[零一二三四五六七八九]+)?(?:\s*[万亿])?",
        text,
    ):
        token = hit.group()
        unit = text[hit.end():hit.end() + 1]
        if len(token) == 1 and not token.isdecimal() and token not in "十百千" and unit not in {"分", "元", "年", "天", "层", "讲", "题", "比", "次", "人", "万", "亿", "堂", "倍"}:
            continue
        clean = re.sub(r"两(?=[百千万亿]|$)", "二", token.replace(" ", ""))
        if clean == "两":
            clean = "二"
        parsed = sorted(spoken_numbers(clean), key=lambda x: (len(x), x), reverse=True)
        value = parsed[0] if parsed else clean
        values.append(value + (unit if unit in {"%", "％"} else ""))
    return tuple(values)


def exam_text(text, fast):
    """Restrict homophone corrections to strong local cues. Never infer scores."""
    if "高数" in text and "专题" in text and text.count("现代") >= 2:
        text = re.sub(r"现代(?=不要|专题|太综合|就高数|我|概率)", "线代", text)
    if "矩阵" in text or "特征值" in text:
        text = re.sub(r"第([一二三四五六七八九十]+)张行列是", r"第\1章行列式", text)
    if "课后题" in text or "参考书" in text:
        text = re.sub(r"[正证郑][、，]?军理(?=[、，]?(?:无大证|吴大正))", "郑君里", text)
        text = re.sub(r"(郑君里[、，]?)无大证", r"\1吴大正", text)
    if "录取" in text and ("均分" in text or "平均" in text):
        text = re.sub("你录取(?=最低|最高)", "拟录取", text)
        text = text.replace("出至平均", "初试平均")
    if "专硕" in text or "学硕" in text:
        # Require matching local context from the independent fast decode.
        for match in re.finditer(r"(学硕|专硕)报([\u4e00-\u9fff]{6})", fast):
            label, anchor = match.groups()
            if fast.count("报" + anchor) == 1 and text.count("报" + anchor) == 1:
                text = re.sub(r"[学专]硕报" + anchor, label + "报" + anchor, text)
        if "考政治英语一" in fast:
            text = re.sub(r"考政治一五一(?=[。，；]|$)", "考政治、英语一", text)
    return math_terms(text)


def title_names(title):
    """Only consider names next to explicit cues, never numbers or arbitrary instructions."""
    from pypinyin import lazy_pinyin
    found = {}
    for match in re.finditer(
        r"(?:感谢|恭喜|采访|专访|对话|看清|嘉宾[：:]?|主持人[：:]?|主演[：:]?)"
        r"([\u4e00-\u9fff]{2,3}?)(?=[，。！、：？《》【】\s]|$|从未|曾经|老师|先生|女士|看清|回应|表示|谈到)", str(title)[:160]):
        name = match[1]
        found.setdefault(tuple(lazy_pinyin(name)), set()).add(name)
    return {k: next(iter(v)) for k, v in found.items() if len(v) == 1}


def restore_names(text, fast, names):
    if not names:
        return text
    from pypinyin import lazy_pinyin

    def replace_word(match):
        phrase = match[0]
        sounds = lazy_pinyin(phrase)
        if len(sounds) != len(phrase):
            return phrase
        result = list(phrase)
        for i in range(len(phrase)):
            for size in (3, 2):
                word = phrase[i:i + size]
                if len(word) != size:
                    continue
                name = names.get(tuple(sounds[i:i + size]))
                if not name or word == name or word not in fast:
                    continue
                if not any(a == b for a, b in zip(name, word)):
                    continue
                if re.match("老师|表示|回应|亲口|反复|说过|曾经|本人|告诉|先生|女士", phrase[i + size:]):
                    result[i:i + size] = name
        return "".join(result)

    return re.sub(r"[\u4e00-\u9fff]+", replace_word, text)


def load_exam_model(general=False):
    import sherpa_onnx
    files = ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx",
             "vocab.json", "merges.txt", "tokenizer_config.json")
    if not general:
        files += ("vocab.txt",)
    if not all((EXAM_DIR / name).is_file() for name in files):
        raise RuntimeError("备用精听模型不完整，将自动回退基础识别。")
    return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(EXAM_DIR / files[0]), encoder=str(EXAM_DIR / files[1]),
        decoder=str(EXAM_DIR / files[2]), tokenizer=str(EXAM_DIR),
        num_threads=min(6, os.cpu_count() or 4), max_new_tokens=210,
        hotwords="" if general else (EXAM_DIR / "vocab.txt").read_text("utf-8-sig").strip())


MEDIA_DIR = ROOT / "media"
FORMATS = {"txt", "md"}
SAMPLE_RATE = 16000
WINDOWS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
URLS = re.compile(r'https?://[^\s<>"\'【】（）()，。！？、；\u3000]+', re.IGNORECASE)
VIDEO_TYPES = ("*.mp4 *.mov *.m4v *.mkv *.webm *.avi *.wmv *.flv *.ts *.mpg *.mpeg *.3gp")


class TranscriptionCancelled(Exception):
    """Raised when the user explicitly cancels transcription; must not trigger fallback."""


@dataclass(frozen=True)
class Source:
    kind: str
    value: str


@dataclass(frozen=True)
class MediaFolders:
    root: Path = MEDIA_DIR

    @property
    def videos(self):
        return self.root / "视频"

    @property
    def audio(self):
        return self.root / "音频"

    @property
    def text(self):
        return self.root / "文字"

    @property
    def docs(self):
        return self.root / "重点文档"


@dataclass(frozen=True)
class MediaResult:
    video: Path
    audio: Path
    text: Path
    has_speech: bool
    number_checks: tuple = ()


@dataclass(frozen=True)
class SpeechSegment:
    start: float
    text: str
    alternate: str = ""
    original: str = ""
    note: str = ""
    end: float = 0.0


def render_transcript(segments, output_format):
    body = "\n".join(segment.text for segment in segments) or "未识别到可转写的语音。"
    if output_format == "md":
        timed = "\n\n".join(f"`{timedelta(seconds=int(segment.start))}` {segment.text}"
                            for segment in segments)
        body = f"# 转写正文\n\n{timed or body}"
    return body + "\n"


def parse_link(share_text: str) -> Source:
    for url in URLS.findall(share_text.replace(r"https\://", "https://")):
        try:
            parts = urlsplit(url.rstrip(".,;!?]"))
            host = parts.hostname or ""
            if parts.username or parts.password or parts.port is not None:
                continue
        except ValueError:
            continue

        path = parts.path.rstrip("/")
        if host == "v.douyin.com" and re.fullmatch(r"/[A-Za-z0-9]+", path):
            return Source("douyin", f"https://v.douyin.com{path}/")

        douyin = re.fullmatch(r"/(?:share/)?video/([0-9]+)", path)
        if douyin and host in {"douyin.com", "www.douyin.com", "www.iesdouyin.com", "iesdouyin.com"}:
            return Source("douyin", f"https://www.douyin.com/video/{douyin[1]}")

        if host in {"b23.tv", "bili2233.cn"} and re.fullmatch(r"/[A-Za-z0-9]+", path):
            return Source("bilibili", f"https://{host}{path}")

        bili_video = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[0-9]+)", path, re.IGNORECASE)
        if bili_video and host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
            page = parse_qs(parts.query).get("p", [""])[0]
            query = f"?p={page}" if re.fullmatch(r"[1-9][0-9]*", page) else ""
            return Source("bilibili", f"https://www.bilibili.com/video/{bili_video[1]}{query}")

    raise ValueError("没找到抖音或 B 站的视频链接。可以粘贴整段分享文案。")


def local_file(value: str) -> Source:
    text = value.strip().strip('"')
    path = Path(text)
    if not text or not path.is_file():
        raise ValueError("请粘贴一个视频文件，或点「选择文件」。")
    return Source("local", str(path.resolve()))


def _safe_rmtree(path: Path):
    for attempt in range(3):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt < 2:
                time.sleep(0.15)
    shutil.rmtree(path, ignore_errors=True)


def _cleanup_stale_staging(root: Path, max_age_seconds: int = 86400):
    if not root.is_dir():
        return
    now = time.time()
    try:
        for item in root.glob(".处理中-*"):
            if item.is_dir():
                try:
                    if now - item.stat().st_mtime > max_age_seconds:
                        _safe_rmtree(item)
                except OSError:
                    pass
    except OSError:
        pass


@contextmanager
def staging_folder(root: Path):
    # A regular directory inherits the destination ACL on Windows. Files keep
    # that ACL when renamed into a sibling folder on the same volume.
    scratch = root / f".处理中-{uuid4().hex}"
    scratch.mkdir()
    try:
        yield scratch
    finally:
        _safe_rmtree(scratch)


class MediaProcessor:
    def __init__(self, folders=None, model_dir=MODEL_DIR):
        self.folders = folders if folders is not None else MediaFolders()
        self.model_dir = model_dir
        self.ffmpeg = FFMPEG_BIN / "ffmpeg.exe"
        self.ffprobe = FFMPEG_BIN / "ffprobe.exe"
        self._model = None
        self._mandarin_model = None
        self._exam_cache = {}
        self._cancel_event = threading.Event()
        self._active_engine = None
        self.exam_mode = False
        self.general_mode = True

    def cancel(self):
        """Signal running transcription to stop and tear down active child engine."""
        self._cancel_event.set()
        eng = self._active_engine
        if eng is not None and hasattr(eng, "close"):
            try:
                eng.close()
            except Exception:
                pass

    def process(self, source, output_format, status):
        self._cancel_event.clear()
        if output_format not in FORMATS:
            raise ValueError("请选择 TXT 或 Markdown。")
        if not all((self.model_dir / name).is_file() for name in ("config.json", "model.bin", "tokenizer.json")):
            raise RuntimeError("本地转写模型文件不完整，请恢复安装目录的模型文件。")

        for folder in (self.folders.videos, self.folders.audio, self.folders.text):
            folder.mkdir(parents=True, exist_ok=True)
        _cleanup_stale_staging(self.folders.root)

        with staging_folder(self.folders.root) as scratch:
            if source.kind == "local":
                status("正在复制本地视频", None)
                origin = Path(source.value)
                media = scratch / ("input" + origin.suffix.lower())
                shutil.copy2(origin, media)
                title = origin.stem
            elif source.kind == "douyin":
                status("正在下载抖音视频", None)
                media, title = self.download_douyin(source.value, scratch, status)
            elif source.kind == "bilibili":
                status("正在下载 B 站视频", None)
                media, title = self.download_bilibili(source.value, scratch, status)
            else:
                raise ValueError("请选择链接或本地视频文件。")

            streams = self.probe(media)
            if "video" not in streams:
                raise RuntimeError("这份文件没有可识别的视频轨道。")

            stem = self.job_name(title)
            video = self.folders.videos / (stem + media.suffix.lower())
            audio = self.folders.audio / (stem + ".mp3")
            text = self.folders.text / (stem + "." + output_format)
            media.replace(video)
            if "audio" not in streams:
                raise RuntimeError("视频已保存。这份视频没有音轨，无法提取 MP3 或转写。")

            status("正在提取 MP3 音频", None)
            staged_audio = scratch / "audio.mp3"
            self.run_media_tool([
                self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
                "-protocol_whitelist", "file", "-i", video, "-map", "0:a:0", "-vn",
                # Preserve silence before a delayed audio track so transcript times match the video.
                "-af", "aresample=async=1:first_pts=0", "-c:a", "libmp3lame", "-q:a", "3", staged_audio,
            ], "无法提取音频", timeout=1800)
            staged_audio.replace(audio)

            segments = self.transcribe(audio, status, title, video=video)
            staged_text = scratch / text.name
            staged_text.write_text(render_transcript(segments, output_format), encoding="utf-8")
            staged_text.replace(text)
            return MediaResult(video, audio, text, bool(segments),
                               tuple(s for s in segments if s.alternate or s.note))

    @staticmethod
    def job_name(title):
        clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title)
        clean = re.sub(r"\s+", " ", clean).strip(" .")[:42].rstrip(" .") or "视频"
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return f"{timestamp}-{uuid4().hex[:6]} {clean}"

    @staticmethod
    def run_media_tool(command, error_label, timeout=600):
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", creationflags=WINDOWS_FLAGS, timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"{error_label}。媒体处理超时，请检查文件是否完整。") from exc
        if result.returncode:
            lines = result.stderr.strip().splitlines()
            message = lines[-1] if lines else "请检查文件是否能正常播放。"
            raise RuntimeError(f"{error_label}。{message}")
        return result.stdout

    def probe(self, media):
        report = self.run_media_tool([
            self.ffprobe, "-v", "error", "-protocol_whitelist", "file", "-show_entries",
            "stream=codec_type", "-of", "json", media,
        ], "无法读取视频格式", timeout=30)
        return {stream["codec_type"] for stream in json.loads(report).get("streams", [])}

    def download_douyin(self, url, scratch, status):
        import douyin_dl
        from playwright.sync_api import Error

        douyin_dl.FFMPEG = str(self.ffmpeg)
        douyin_dl.FFPROBE = str(self.ffprobe)
        try:
            result = douyin_dl.run(url, str(scratch), no_transcribe=True, verbose=False,
                                   extract_audio=False)
            if not result["ok"] and result.get("error") in {"no_video_found", "all versions download fail"}:
                status("正在重试获取抖音视频", None)
                result = douyin_dl.run(url, str(scratch), no_transcribe=True, verbose=False,
                                       extract_audio=False)
        except Error as error:
            raise RuntimeError(f"抖音视频打开失败。请确认本机已安装 Chrome，且链接可以正常播放。\n{error}") from error
        if not result["ok"]:
            raise RuntimeError(f"抖音页面未提供可下载的视频流。请确认链接能正常播放。\n{result['error']}")
        return Path(result["results"][0]["file"]), result.get("title") or "抖音视频"

    def download_bilibili(self, url, scratch, status):
        from yt_dlp import YoutubeDL
        from yt_dlp.utils import DownloadError

        def progress(details):
            if details["status"] == "finished":
                status("正在准备 B 站视频文件", None)

        options = {
            "outtmpl": str(scratch / "bilibili.%(ext)s"),
            "ffmpeg_location": str(self.ffmpeg),
            "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "playlist_items": "1",
            "socket_timeout": 30,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "progress_hooks": [progress],
        }
        try:
            with YoutubeDL(options) as downloader:
                info = downloader.extract_info(url)
                if info and info.get("entries") is not None:
                    info = next((item for item in info["entries"] if item), None)
                files = [item for item in scratch.glob("bilibili.*")
                         if item.is_file() and item.name.count(".") == 1]
                if not info or len(files) != 1:
                    raise RuntimeError("B 站没有返回可保存的单个视频文件。")
                return files[0], info.get("title") or "B 站视频"
        except DownloadError as error:
            raise RuntimeError(f"B 站视频下载失败。请确认链接能正常播放。\n{error}") from error

    def transcribe(self, audio, status, title="", video=None):
        disable_blocking_wmi()
        from faster_whisper.audio import decode_audio
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        samples = decode_audio(str(audio), sampling_rate=SAMPLE_RATE)
        speech = get_speech_timestamps(samples, VadOptions(
            min_silence_duration_ms=500,
            max_speech_duration_s=18,
            speech_pad_ms=250,
        ), sampling_rate=SAMPLE_RATE)
        if not speech:
            return []

        if self.general_mode or self.exam_mode:
            try:
                return self.transcribe_bilingual(samples, speech, status, title, video=video)
            except TranscriptionCancelled:
                raise
            except (RuntimeError, OSError, subprocess.SubprocessError):
                if self._cancel_event.is_set():
                    raise TranscriptionCancelled("已取消转写")
                status("双语精听不可用，已自动回退快速识别", None)
                result = self.legacy_transcribe(samples, speech, status, title)
                if result:
                    s = result[0]
                    result[0] = replace(s, note="双语精听失败，全文已自动回退快速识别，请核对语言切换处。" + s.note)
                return result
        return self.legacy_transcribe(samples, speech, status, title)

    def _fallback_single_window(self, clip, status, allow_empty=False):
        """Fallback transcription for a single failed window without discarding other segments."""
        if len(clip) == 0:
            return "" if allow_empty else "〔本段未辨清，请回听〕"
        try:
            self.load_whisper(status)
            lang = ""
            if len(clip) >= int(1.5 * SAMPLE_RATE):
                try:
                    lang, prob, _ = self._model.detect_language(audio=clip)
                    if prob < 0.6:
                        lang = ""
                except Exception:
                    lang = ""
            if lang == "zh":
                try:
                    self.load_mandarin(status)
                    stream = self._mandarin_model.create_stream()
                    stream.accept_waveform(SAMPLE_RATE, clip)
                    self._mandarin_model.decode_stream(stream)
                    fast = stream.result.text.strip()
                    if fast:
                        return fast
                except Exception:
                    pass
            parts, _ = self._model.transcribe(clip, beam_size=5, condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in parts).strip()
            if text:
                return text
        except Exception:
            pass
        return "" if allow_empty else "〔本段未辨清，请回听〕"

    @staticmethod
    def _decode_with_hint(engine, clip, hint):
        if hint:
            try:
                return engine.decode(clip, prompt=hint)
            except TypeError:
                return engine.decode(clip)
        return engine.decode(clip)

    def transcribe_bilingual(self, samples, speech, status, title, video=None):
        import numpy as np
        from bilingual_asr import (
            EngineError, Recognizer, RepetitionError, context_review,
            extract_title_terms, recover_switches, review_isolated_english_tails,
            technical_terms, windows,
        )
        from speech_review import BOUND, NEGATIVE, confirm_bounds, review_subjects

        status("正在加载中英双语精听模型", None)
        names = title_names(title) if title else {}
        # Do not inject raw title terms as model prompt (risks acoustic bias like NUC -> NUG);
        # keep title verification strictly in post-processing (model_names / _restore_title_compounds).
        title_hint = ""
        seen_han = bool(re.search(r"[\u4e00-\u9fff]", title or ""))
        result = []
        max_total_restarts = 6
        max_consecutive_fails = 3
        total_restarts = 0
        consecutive_fails = 0
        engine_ever_ok = False
        circuit_open = False

        with Recognizer() as engine:
            self._active_engine = engine
            try:
                spans = list(windows(speech, len(samples)))
                kept_spans = []
                for idx, (start, end) in enumerate(spans):
                    if self._cancel_event.is_set():
                        raise TranscriptionCancelled("已取消转写")
                    clip = samples[start:end]
                    notes = []
                    alternate = original = ""
                    pct = min(95, int(95 * end / max(1, len(samples))))

                    if circuit_open:
                        text = self._fallback_single_window(clip, status)
                        lang = ""
                        notes.append("双语引擎持续异常，后续片段已自动单段回退，请回听确认")
                    else:
                        text = lang = ""
                        try:
                            text, lang = self._decode_with_hint(engine, clip, title_hint)
                            engine_ever_ok = True
                            consecutive_fails = 0
                        except RepetitionError as error:
                            engine_ever_ok = True
                            consecutive_fails = 0
                            text, lang = "", error.language
                            original = error.text[:400]
                        except EngineError:
                            if self._cancel_event.is_set():
                                raise TranscriptionCancelled("已取消转写")
                            if not engine_ever_ok:
                                # First-window failure (e.g. Vulkan unavailable): try CPU once before global fallback.
                                if hasattr(engine, "restart") and getattr(engine, "device", "Vulkan0") != "none":
                                    try:
                                        status("Vulkan 不可用，尝试 CPU 运行双语精听", None)
                                        engine.restart(device="none")
                                        text, lang = self._decode_with_hint(engine, clip, title_hint)
                                        engine_ever_ok = True
                                        consecutive_fails = 0
                                    except (EngineError, RepetitionError):
                                        raise
                                else:
                                    raise
                            else:
                                recovered = False
                                if hasattr(engine, "restart") and total_restarts < max_total_restarts:
                                    try:
                                        status("双语引擎异常，正在自动重启并重试本段", pct)
                                        engine.restart()
                                        total_restarts += 1
                                        retry_clip = (
                                            np.interp(np.arange(0, len(clip), 0.92), np.arange(len(clip)), clip)
                                            if len(clip) > 0 else clip
                                        )
                                        text, lang = self._decode_with_hint(engine, retry_clip, title_hint)
                                        recovered = bool(text)
                                        if recovered:
                                            consecutive_fails = 0
                                            notes.append("双语引擎已自动重启并重试本段，请回听确认")
                                    except (EngineError, RepetitionError):
                                        recovered = False
                                if not recovered:
                                    consecutive_fails += 1
                                    text = self._fallback_single_window(clip, status)
                                    lang = ""
                                    notes.append("本段双语引擎异常，已单段自动回退，请回听确认")
                                    if consecutive_fails >= max_consecutive_fails:
                                        circuit_open = True
                                    elif hasattr(engine, "restart") and total_restarts < max_total_restarts and not getattr(engine, "is_alive", lambda: True)():
                                        try:
                                            engine.restart()
                                            total_restarts += 1
                                        except EngineError:
                                            circuit_open = True

                        if not text:
                            text = self.retry_window(engine, clip, status, original)
                            if not text:
                                # Three passes (1.7B, 0.9x 1.7B, Whisper) all heard no speech (e.g. pure SFX/music).
                                status("正在本地中英双语精听", pct)
                                continue
                            notes.append("本段空白或异常重复，已单独重试，请回听")
                        elif lang == "English":
                            try:
                                checked = recover_switches(engine, clip, text, bilingual_hint=seen_han)
                                if checked != text:
                                    alternate, text = text, checked
                                    notes.append("已按短片段复核中英切换，请回听确认")
                            except EngineError:
                                if self._cancel_event.is_set():
                                    raise TranscriptionCancelled("已取消转写")
                                if hasattr(engine, "restart") and total_restarts < max_total_restarts:
                                    try:
                                        engine.restart()
                                        total_restarts += 1
                                    except EngineError:
                                        circuit_open = True
                                notes.append("切换复核阶段引擎已重启，保留初版结果，请回听确认")

                    if re.search(r"[\u4e00-\u9fff]", text) and not text.startswith("〔"):
                        seen_han = True
                    if lang and lang not in {"Chinese", "English", "Cantonese"}:
                        notes.append("可能含非中英语音，请回听确认")
                    is_placeholder = text.startswith("〔")
                    mixed = bool(re.search(r"[A-Za-z]{3,}", text))
                    if not is_placeholder and re.search(r"[一-鿿]", text) and (not mixed or BOUND.search(text)):
                        self.load_mandarin(status)
                        stream = self._mandarin_model.create_stream()
                        stream.accept_waveform(SAMPLE_RATE, clip)
                        self._mandarin_model.decode_stream(stream)
                        fast = stream.result.text.strip()
                        if fast:
                            bounded, note = confirm_bounds(engine, clip, text, fast)
                            if note:
                                if bounded != text:
                                    original, text = original or text, bounded
                                notes.append(note)
                            if not mixed and NEGATIVE.findall(text) != NEGATIVE.findall(fast):
                                notes.append("否定措辞不一致，请确认原意")
                        # A Mandarin-only reading cannot replace English words or names.
                        revised = text if mixed else restore_names(text, fast, names)
                        if revised != text:
                            original, text = original or text, revised
                            notes.append("按标题核对了同音人名")
                        if not mixed:
                            exam_revised = exam_text(text, fast)
                            if exam_revised != text:
                                original, text = original or text, exam_revised
                                notes.append("已按专业语境核对术语，请确认")
                        if not mixed and fast and review_numbers(text) != review_numbers(fast):
                            if not circuit_open and len(clip) > 0 and next(lesson_votes(text, fast), None):
                                try:
                                    slowed = np.interp(
                                        np.arange(0, len(clip), 1 / 1.1),
                                        np.arange(len(clip)),
                                        clip,
                                    ).astype("float32")
                                    slower, _ = engine.decode(slowed)
                                    if slower:
                                        lesson_fixed = reconcile_lessons(text, fast, slower)
                                        if lesson_fixed != text:
                                            original, text = original or text, lesson_fixed
                                            notes.append("已慢速复听核对课节数量，请确认")
                                except (EngineError, RepetitionError):
                                    pass
                            if review_numbers(text) != review_numbers(fast):
                                notes.append("数字不一致")
                        if not mixed and len(text) < .7 * len(fast):
                            notes.append("两版长度差异较大")
                        if notes and not alternate:
                            alternate = fast
                    revised = text if is_placeholder else technical_terms(text, title or "")
                    if revised.lower() != text.lower():
                        original = original or text
                        notes.append("已核对专业缩写，请确认原音")
                    first_speech = next(
                        (r["start"] for r in speech if r["end"] > start and r["start"] < end),
                        start,
                    )
                    result.append(SpeechSegment(
                        max(start, first_speech) / SAMPLE_RATE, revised, alternate, original, "；".join(notes),
                        end=end / SAMPLE_RATE,
                    ))
                    kept_spans.append((start, end))
                    status("正在本地中英双语精听", pct)

                if self._cancel_event.is_set():
                    raise TranscriptionCancelled("已取消转写")
                if not circuit_open:
                    status("正在复核中英短句和术语", 96)
                    def _review_progress(done, total):
                        if self._cancel_event.is_set():
                            raise TranscriptionCancelled("已取消转写")
                        status("正在复核中英短句和术语", min(98, 96 + int(2 * done / max(1, total))))
                    try:
                        context_review(engine, samples, kept_spans, result, progress=_review_progress)
                    except EngineError:
                        if self._cancel_event.is_set():
                            raise TranscriptionCancelled("已取消转写")
                    if self._cancel_event.is_set():
                        raise TranscriptionCancelled("已取消转写")
                    try:
                        def _get_whisper():
                            self.load_whisper(status)
                            return self._model
                        review_isolated_english_tails(engine, _get_whisper, samples, kept_spans, result)
                    except EngineError:
                        if self._cancel_event.is_set():
                            raise TranscriptionCancelled("已取消转写")
                if self._cancel_event.is_set():
                    raise TranscriptionCancelled("已取消转写")
                if video is not None and not self._cancel_event.is_set():
                    try:
                        import screen_ocr
                        status("正在结合视频画面核对专名", 98)
                        frames = screen_ocr.extract_screen_frames(video, self.ffmpeg, self.ffprobe)
                        if frames:
                            screen_ocr.review_with_screen(result, frames)
                    except Exception:
                        pass
                review_subjects(result, title or "")
                status("正在复核中英短句和术语", 99)
            finally:
                self._active_engine = None
        return result

    def retry_window(self, engine, clip, status, first):
        """Contain empty/repeating responses to one window, preserving all other timestamps."""
        from bilingual_asr import EngineError, RepetitionError
        import numpy as np
        if len(clip) == 0:
            return "" if not first else "〔本段未辨清，请回听〕"
        engine_failed = False
        try:
            retry, _ = engine.decode(np.interp(np.arange(0, len(clip), .9), np.arange(len(clip)), clip))
            if retry:
                return retry
        except RepetitionError as error:
            # A real speaker can repeat a short word emphatically at the end.
            tail = re.compile(r"([a-z]{1,8}|[一-鿿]{1,3})(?:[\s,，.。!！]+\1){5,11}[\s,，.。!！]*$", re.I)
            a, b = tail.search(first), tail.search(error.text)
            if (a and b and 12 <= a.start() and 12 <= b.start() and
                    a[1].lower() == b[1].lower() and len(first) < 240 and len(error.text) < 240 and
                    not tail.search(first[:a.start()])):
                return first
        except EngineError:
            engine_failed = True
            if hasattr(engine, "restart"):
                try:
                    engine.restart()
                except EngineError:
                    pass
        return self._fallback_single_window(clip, status, allow_empty=(not first and not engine_failed))

    def load_whisper(self, status):
        disable_blocking_wmi()
        from faster_whisper import WhisperModel
        if self._model is None:
            status("正在加载本地语音模型", None)
            self._model = WhisperModel(str(self.model_dir), device="cpu", compute_type="int8",
                                       local_files_only=True, cpu_threads=min(8, os.cpu_count() or 4))

    def legacy_transcribe(self, samples, speech, status, title):
        self.load_whisper(status)
        first_speech = speech[0]["start"]
        language, _, _ = self._model.detect_language(
            audio=samples[first_speech:first_speech + 60 * SAMPLE_RATE],
            language_detection_segments=2,
            language_detection_threshold=0.8,
        )
        if language == "zh":
            return self.transcribe_mandarin(samples, speech, status, title)

        status("正在本地转写语音", 0)
        segments, info = self._model.transcribe(samples, language=language, vad_filter=True, beam_size=5)
        spoken = []
        last_percent = -1
        for segment in segments:
            words = segment.text.strip()
            if words:
                spoken.append(SpeechSegment(segment.start, words, end=segment.end))
            percent = min(99, int(100 * segment.end / max(1, info.duration)))
            if percent > last_percent:
                status("正在本地转写语音", percent)
                last_percent = percent
        return spoken

    def load_mandarin(self, status):
        import sherpa_onnx

        if self._mandarin_model is None:
            weights = MANDARIN_MODEL_DIR / "model.int8.onnx"
            tokens = MANDARIN_MODEL_DIR / "tokens.txt"
            if not weights.is_file() or not tokens.is_file():
                raise RuntimeError("中文转写模型文件不完整，请恢复安装目录的模型文件。")
            status("正在加载中文识别模型", None)
            self._mandarin_model = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=str(weights), tokens=str(tokens), num_threads=min(4, os.cpu_count() or 4),
            )

    def _get_exam_model(self, general, status):
        if general not in self._exam_cache:
            mode = "通用精听" if general else "考研精听"
            status(f"正在加载本地{mode}模型", None)
            self._exam_cache[general] = load_exam_model(general)
        return self._exam_cache[general]

    def transcribe_mandarin(self, samples, speech, status, title=""):
        self.load_mandarin(status)
        general = self.general_mode and not self.exam_mode
        names = title_names(title) if general and title else {}
        mode = "通用精听" if general else "考研精听"
        exam = self._get_exam_model(general, status) if (self.exam_mode or general) else None
        message = f"正在本地{mode}" if exam else "正在本地转写普通话"
        status(message, 0)
        spoken = []
        last_percent = -1
        for region in speech:
            start, end = region["start"], region["end"]
            stream = self._mandarin_model.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples[start:end])
            self._mandarin_model.decode_stream(stream)
            words = stream.result.text.strip()
            alternate = ""
            original = ""
            notes = []
            if exam:
                detail = exam.create_stream()
                detail.accept_waveform(SAMPLE_RATE, samples[start:end])
                exam.decode_stream(detail)
                candidate = detail.result.text.strip()
                if general and candidate:
                    fast = words
                    words = restore_names(candidate, fast, names)
                    if words != candidate:
                        original = candidate
                        notes.append("按标题核对了同音人名")
                    if fast and review_numbers(words) != review_numbers(fast):
                        notes.append("数字不一致")
                    if len(words) < 0.7 * len(fast):
                        notes.append("两版长度差异较大")
                    if self._model is not None and end - start >= 10 * SAMPLE_RATE:
                        left = (start + end) // 2 - 2 * SAMPLE_RATE
                        lang, confidence, _ = self._model.detect_language(
                            audio=samples[left:left + 5 * SAMPLE_RATE])
                        if lang not in {"zh", "yue"} and confidence >= .85:
                            notes.append("可能夹有外语，中文内容请回听确认")
                    if notes:
                        alternate = fast
                elif candidate and (not words or len(candidate) >= 0.7 * len(words)):
                    fast = words
                    words = exam_text(candidate, fast)
                    if fast and review_numbers(words) != review_numbers(fast):
                        alternate = fast
                        if next(lesson_votes(words, fast), None):
                            slower = slow_decode(exam, samples[start:end])
                            corrected = reconcile_lessons(words, fast, slower)
                            if corrected != words:
                                original, words = words, corrected
                elif candidate and review_numbers(candidate) != review_numbers(words):
                    alternate = candidate
            if words:
                spoken.append(SpeechSegment(
                    start / SAMPLE_RATE, words, alternate, original, "；".join(notes),
                    end=end / SAMPLE_RATE,
                ))
            percent = min(99, int(100 * end / len(samples)))
            if percent > last_percent:
                status(message, percent)
                last_percent = percent
        return spoken
