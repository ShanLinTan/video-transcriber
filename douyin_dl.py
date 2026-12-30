"""
抖音网页版视频下载器
====================
用 Playwright 加载抖音视频页、拦截视频 CDN 请求下载。
自动检测含音频的版本，提取 MP3，转写逐字稿（火山引擎(豆包) ASR，verbatim）。

用法:
  python douyin_dl.py "https://www.douyin.com/video/xxxxx"
  python douyin_dl.py "https://www.douyin.com/video/xxxxx" -o D:\videos
  python douyin_dl.py "https://www.douyin.com/video/xxxxx" --no-transcribe
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.parse
from pathlib import Path

from playwright.sync_api import sync_playwright

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# ====== 配置区（可被环境变量 / config.yaml 覆盖） ======
BAIDU_ASR_KEY = os.environ.get("WX_CHANNEL_BAIDU_ASR_KEY", "")
BAIDU_ASR_SECRET = os.environ.get("WX_CHANNEL_BAIDU_ASR_SECRET", "")
# LLM 语义+谐音纠错（纠正火山把品牌词/专名识别错）—— 复用蝴蝶号 config.yaml 的 deepseek
LLM_API_KEY = os.environ.get("WX_CHANNEL_LLM_API_KEY", "")
LLM_API_BASE = os.environ.get("WX_CHANNEL_LLM_BASE", "https://api.deepseek.com/v1")
LLM_API_MODEL = os.environ.get("WX_CHANNEL_LLM_MODEL", "deepseek-chat")
ASR_CHUNK_SECONDS = 55
ASR_DEV_PID = 1537  # 普通话（有标点）
ASR_SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 2
ASR_URL = "https://vop.baidu.com/server_api"
TOKEN_URL = "https://aip.baidubce.com/oauth/2.0/token"
# ffmpeg 路径（支持空格路径）
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
MEDIA_PROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# 火山引擎(豆包) ASR helper（复用 video-use-pro，verbatim）
VOLC_HELPER = os.environ.get("DOUYIN_DL_VOLC_HELPER", "")  # 火山转写 helper 路径，留空=只下载不转写
VOLC_ENV = os.environ.get("DOUYIN_DL_VOLC_ENV", "")
# ===================================================


# ---------- 工具函数 ----------

INVALID_FS_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_filename(name: str, max_len: int = 40) -> str:
    if not name:
        return "douyin_video"
    # 只取第一个 # 前面的文字（去掉标签）
    name = name.split("#")[0].strip()
    s = INVALID_FS_CHARS.sub("_", name).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    return s or "douyin_video"


def is_douyin_video_url(u: str, content_type: str = "") -> bool:
    """匹配抖音视频 CDN 域名"""
    try:
        parts = urllib.parse.urlsplit(u)
        host = parts.hostname or ""
    except ValueError:
        return False
    domains = ("douyinvod.com", "douyin.com", "douyincdn.com", "ixigua.com", "pstatp.com")
    if parts.scheme != "https" or not any(host == domain or host.endswith(f".{domain}") for domain in domains):
        return False
    path = parts.path.lower()
    mime = content_type.split(";", 1)[0].strip().lower()
    if "uuu_265.mp4" in path:
        return False
    if mime in {"video/mp4", "audio/mp4"}:
        return True
    generic = mime in {"", "application/octet-stream", "binary/octet-stream"}
    return generic and (path.endswith(".mp4") or "/video/tos/" in path)


def extract_meta(page) -> tuple:
    """从页面提取标题和作者"""
    title = ""
    author = ""
    try:
        t = page.evaluate("""() => {
            const m = document.querySelector('meta[property="og:title"]');
            return m ? m.content : '';
        }""")
        if t:
            title = t.strip()
    except:
        pass
    if not title:
        try:
            title = page.title().strip()
        except:
            pass
    if not title:
        try:
            t = page.evaluate("""() => {
                const scripts = document.querySelectorAll('script');
                for (const s of scripts) {
                    if (s.id === 'RENDER_DATA' || s.type === 'application/json' || /render_data/i.test(s.id)) {
                        try { const d = JSON.parse(s.textContent); return d?.app?.videoInfoRes?.item_list?.[0]?.desc || ''; } catch(e){}
                    }
                }
                return '';
            }""")
            if t:
                title = t.strip()
        except:
            pass
    try:
        a = page.evaluate("""() => {
            const el = document.querySelector('.screener-nickname, .author-name, [class*="nickname"]');
            return el ? el.textContent.trim() : '';
        }""")
        if a:
            author = a.strip()
    except:
        pass
    if " - " in title and not author:
        parts = title.split(" - ", 1)
        title = parts[0].strip()
        if len(parts) > 1:
            author = parts[1].strip()
    return title or "douyin_video", author


# ---------- 文件大小探测 ----------

def content_range(value):
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", value or "", re.IGNORECASE)
    if match:
        start, end, total = map(int, match.groups())
        if start <= end < total:
            return start, end, total
    return None


def probe_file_size(req_ctx, url: str, log) -> int:
    """对 URL 发 Range 请求探测文件总大小"""
    hdrs = {"Referer": "https://www.douyin.com/", "User-Agent": UA, "Accept-Encoding": "identity"}
    try:
        r = req_ctx.get(url, headers={**hdrs, "Range": "bytes=0-0"}, timeout=15000)
        try:
            if r.status == 206:
                span = content_range(r.headers.get("content-range"))
                return span[2] if span and span[0] == 0 else 0
            if r.status == 200:
                length = r.headers.get("content-length")
                return int(length) if length else len(r.body())
            return 0
        finally:
            r.dispose()
    except Exception:
        return 0


# ---------- 下载核心 ----------

def range_download(req_ctx, url, out_path, referer, log=print):
    """分片 Range 下载"""
    hdrs_base = {
        "Referer": referer,
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    def fetch(start, end):
        headers = {**hdrs_base, "Range": f"bytes={start}-{end}"}
        response = req_ctx.get(url, headers=headers, timeout=60000)
        try:
            if response.status == 200 and start == 0:
                body = response.body()
                size = int(response.headers.get("content-length") or len(body))
                if body and len(body) == size:
                    return size, body
            elif response.status == 206:
                span = content_range(response.headers.get("content-range"))
                if span and span[0] == start and span[1] <= end:
                    body = response.body()
                    if len(body) == span[1] - start + 1:
                        return span[2], body
            raise ValueError(f"HTTP {response.status} 返回的数据没有覆盖预期分片")
        finally:
            response.dispose()

    chunk_size = 1024 * 1024
    show_progress = log is print and sys.stdout is not None
    destination = Path(out_path)
    partial = destination.with_suffix(destination.suffix + ".part")
    pos = 0
    total = None
    try:
        with partial.open("wb") as output:
            while total is None or pos < total:
                end = pos + chunk_size - 1 if total is None else min(pos + chunk_size, total) - 1
                for attempt in range(4):
                    try:
                        size, body = fetch(pos, end)
                        if total is not None and size != total:
                            raise ValueError("下载途中媒体总大小变化")
                        break
                    except Exception as error:
                        if attempt == 3:
                            return False, f"位置 {pos} 下载失败：{error}", pos
                        time.sleep(1)

                total = size
                output.write(body)
                pos += len(body)
                if show_progress:
                    pct = pos * 100 / total
                    sys.stdout.write(f"\r    downloading {pos/1048576:.2f}/{total/1048576:.2f} MB ({pct:.1f}%)")
                    sys.stdout.flush()
        partial.replace(destination)
    except OSError as error:
        return False, str(error), pos
    finally:
        partial.unlink(missing_ok=True)
    if show_progress:
        sys.stdout.write("\n")
    return True, "ok", pos


# ---------- 检查视频是否有音频 ----------

def get_stream_types(video_path: str) -> list:
    """用 ffprobe 返回视频文件的流类型列表，如 ['video', 'audio']"""
    try:
        cmd = [FFPROBE, "-v", "error", "-show_entries", "stream=codec_type",
               "-of", "csv=p=0", video_path]
        out = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30,
                             creationflags=MEDIA_PROCESS_FLAGS)
        return out.stdout.strip().split("\n")
    except Exception:
        return []


# ---------- 百度 ASR 转写 ----------

def get_access_token():
    """获取百度 ASR access_token"""
    params = {
        "grant_type": "client_credentials",
        "client_id": BAIDU_ASR_KEY,
        "client_secret": BAIDU_ASR_SECRET,
    }
    url = f"{TOKEN_URL}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    if "access_token" not in data:
        raise RuntimeError(f"get access_token fail: {data}")
    return data["access_token"]


def transcribe_audio(mp3_path: str, log=print) -> str:
    """用百度 ASR 转写音频为文字"""
    if not BAIDU_ASR_KEY or not BAIDU_ASR_SECRET:
        log("    [skip] no Baidu ASR Key configured")
        return ""

    log("    getting Baidu access_token...")
    try:
        token = get_access_token()
    except Exception as e:
        log(f"    [fail] get token: {e}")
        return ""

    with tempfile.TemporaryDirectory(prefix="asr_") as tmp:
        tmp_dir = Path(tmp)
        full_pcm = tmp_dir / "full.pcm"
        cmd = [FFMPEG, "-y", "-i", mp3_path, "-vn", "-ac", "1", "-ar", str(ASR_SAMPLE_RATE),
               "-f", "s16le", "-acodec", "pcm_s16le", str(full_pcm)]
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except:
            log("    [fail] PCM conversion error")
            return ""

        chunk_bytes = ASR_CHUNK_SECONDS * ASR_SAMPLE_RATE * BYTES_PER_SAMPLE
        chunks = []
        with open(full_pcm, "rb") as f:
            while True:
                data = f.read(chunk_bytes)
                if not data:
                    break
                if len(data) < ASR_SAMPLE_RATE * BYTES_PER_SAMPLE // 2:
                    break
                out = tmp_dir / f"chunk_{len(chunks):04d}.pcm"
                out.write_bytes(data)
                chunks.append(out)

        log(f"    audio split into {len(chunks)} chunks, recognizing...")
        texts = []
        for i, chunk in enumerate(chunks, 1):
            try:
                audio_bytes = chunk.read_bytes()
                headers = {"Content-Type": f"audio/pcm;rate={ASR_SAMPLE_RATE}"}
                url = f"{ASR_URL}?dev_pid={ASR_DEV_PID}&cuid=douyin_dl&token={token}"
                req = urllib.request.Request(url, data=audio_bytes, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8"))
                if data.get("err_no") == 0:
                    result = data.get("result") or []
                    t = result[0] if result else ""
                    if t:
                        texts.append(t)
                        log(f"    [chunk {i}/{len(chunks)}] ok")
                else:
                    log(f"    [chunk {i}/{len(chunks)}] err_no={data.get('err_no')}")
            except Exception as e:
                log(f"    [chunk {i}/{len(chunks)}] error: {e}")
            time.sleep(0.3)

        return "\n".join(texts)


# 火山易错品牌词修正表（顺序：先长短语后单词，避免子串误伤）
# 根治办法是火山控制台热词表（boosting_table_id），这里做兜底后处理。
HOTWORD_FIXES = [
    # 只做确定性品牌词兜底（不用 \b，避免"英文+中文连写"丢词界导致漏换）。
    # 主体纠错交给 LLM(correct_terms)；这里保证 DeepSeek/Harness/Codex 这类铁定词不漏。
    (r"deep\s?[-\s]?sick\w*|deepsic\w*|deepsick\w*|typsic\w*|dipstick\w*|dipseck\w*|dipsy\w*", "DeepSeek"),
    (r"hanness\w*|honess\w*|hone\w*", "Harness"),
    (r"harness", "Harness"),
    (r"cod(e|i)x", "Codex"),
    # WorkBuddy：易被识别成 body（"身体"语义误导，LLM 不敢改），仅在产品列举语境兜底
    (r"codex\s*[和与,，]\s*body", "Codex和WorkBuddy"),
    (r"org\s*body", "WorkBuddy"),
]


def fix_hotwords(text: str) -> str:
    """确定性兜底：修正火山 ASR 对品牌词/专名的常见误识别。"""
    for pat, rep in HOTWORD_FIXES:
        text = re.sub(pat, rep, text, flags=re.I)
    return text


def transcribe_volc(video_path: str, out_dir: str, log=print):
    """用火山引擎(豆包) ASR 转写视频，返回纯文本转写。

    verbatim 保留重复/卡壳。复用 video-use-pro 的 volc_transcribe helper
    （凭据从 VOLC_ENV 读取）。返回空串表示失败/跳过。
    """
    if not os.path.isfile(VOLC_HELPER):
        log(f"    [skip] volc helper not found: {VOLC_HELPER}")
        return ""
    try:
        cmd = [sys.executable, VOLC_HELPER, video_path, "--edit-dir", out_dir, "--env", VOLC_ENV]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=900)
        if r.returncode != 0:
            log(f"    [fail] volc_transcribe: {(r.stderr or '').strip()[:200]}")
            return ""
    except Exception as e:
        log(f"    [fail] volc_transcribe: {e}")
        return ""
    stem = Path(video_path).stem
    tdir = Path(out_dir) / "transcripts"
    txt_f = tdir / f"{stem}_volc.txt"
    text = txt_f.read_text(encoding="utf-8") if txt_f.exists() else ""
    # 中间产物读完即清，只在 md 保留最终转写，不残留 transcripts
    shutil.rmtree(tdir, ignore_errors=True)
    log(f"    transcript ({len(text)} chars) 火山")
    return text


def _chat_completion(messages, log):
    """OpenAI 兼容 chat 补全（deepseek-chat）。"""
    url = f"{LLM_API_BASE.rstrip('/')}/chat/completions"
    body = json.dumps({"model": LLM_API_MODEL, "messages": messages,
                       "temperature": 0, "stream": False}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LLM_API_KEY}",
    })
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip()


def correct_terms(text: str, log=print) -> str:
    """按语义 + 发音相似性，用 LLM 纠正火山 ASR 识别错的专有名词/品牌词。

    LLM 能判断"typsic 发音像 DeepSeek 且语境是 AI 产品"→改对；也能辨识出识别时
    多出来的噪音（如 "org WorkBuddy" 里的 org）。比硬编码错词表更准、无需枚举。
    """
    if not LLM_API_KEY:
        log("    [skip] no LLM key, 保留原始转写")
        return text
    if not text.strip():
        return text
    log("    LLM 语义纠错...")
    sys_prompt = (
        "你是语音转写校对，任务是纠正被 ASR 识别错的专有名词（品牌/AI 术语）。"
        "下面是一段中文口播稿，里面 DeepSeek、Harness、Codex、WorkBuddy、Claude、豆包、火山 "
        "等专名常被识别错（按发音译错）。请按发音相似性 + 上下文语义，把它们全部改对。"
        "参考示例：\n"
        "- typsic harness → DeepSeek Harness\n"
        "- deep sick harness / deepsick honeys → DeepSeek Harness\n"
        "- hanness / honeys → Harness\n"
        "- dipstick → DeepSeek\n"
        "- org WorkBuddy → WorkBuddy（去掉多余字符）\n"
        "只改这类专名错误，其余口语、标点、时间词保持原样。只输出纠正后的全文，不要解释。"
    )
    try:
        resp = _chat_completion([
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": text},
        ], log)
        return resp if resp.strip() else text
    except Exception as e:
        log(f"    [fail] LLM correct: {e}")
        return text


def write_md(md_path: str, mp4_name: str, title: str, author: str, text: str) -> None:
    """生成逐字稿 MD（纯文本转写）"""
    content = (
        f"# {title}\n\n"
        f"- **author**: {author or 'unknown'}\n"
        f"- **source**: douyin\n"
        f"- **video**: `{mp4_name}`\n"
        f"- **crawl_time**: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        f"---\n\n"
        f"## transcript\n\n"
        f"{text}\n"
    )
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(content)


# ---------- 配置读取 ----------

def load_config(config_paths):
    """from yaml or env load config"""
    global BAIDU_ASR_KEY, BAIDU_ASR_SECRET, LLM_API_KEY, LLM_API_BASE, LLM_API_MODEL
    for cp in config_paths:
        if os.path.isfile(cp):
            try:
                import yaml
                with open(cp, "r", encoding="utf-8") as f:
                    cfg = yaml.safe_load(f)
                if cfg:
                    if cfg.get("baidu_asr_key") and not BAIDU_ASR_KEY:
                        BAIDU_ASR_KEY = cfg["baidu_asr_key"]
                    if cfg.get("baidu_asr_secret") and not BAIDU_ASR_SECRET:
                        BAIDU_ASR_SECRET = cfg["baidu_asr_secret"]
                    if cfg.get("llm_api_key") and not LLM_API_KEY:
                        LLM_API_KEY = cfg["llm_api_key"]
                    if cfg.get("llm_api_base") and not LLM_API_BASE:
                        LLM_API_BASE = cfg["llm_api_base"]
                    if cfg.get("llm_model") and not LLM_API_MODEL:
                        LLM_API_MODEL = cfg["llm_model"]
            except:
                pass


# ---------- 主流程 ----------

def run(video_url: str, out_dir: str, no_transcribe: bool = False, verbose=True, *, extract_audio=True):
    log = print if verbose else (lambda *a, **k: None)

    if not no_transcribe:
        script_dir = Path(__file__).resolve().parent
        load_config([
            os.environ.get("DOUYIN_DL_CONFIG", ""),
            script_dir.parent / "config.yaml",
            script_dir / "config.yaml",
        ])

    captured = []
    seen = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=True,
            chromium_sandbox=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 720}, locale="zh-CN")
        page = ctx.new_page()

        def on_response(resp):
            u = resp.url
            ct = resp.headers.get("content-type", "")
            if is_douyin_video_url(u, ct) and u not in seen:
                seen.add(u)
                captured.append({"url": u, "status": resp.status, "content_type": ct})
                log(f"  [capture] {resp.status} {ct} {urllib.parse.urlsplit(u).hostname}")

        page.on("response", on_response)

        log(f"[1] open page: {video_url}")
        page.goto(video_url, timeout=60000, wait_until="domcontentloaded")
        log(f"[2] wait for video loading...")
        page.wait_for_timeout(5000)

        for _ in range(3):
            page.evaluate("window.scrollBy(0, 400)")
            page.wait_for_timeout(500)

        deadline = time.time() + 15
        stable_since = None
        last = 0
        while time.time() < deadline:
            page.wait_for_timeout(800)
            if len(captured) != last:
                last = len(captured)
                stable_since = time.time()
            elif captured and stable_since and time.time() - stable_since > 4:
                break

        title, author = extract_meta(page)
        log(f"    title: {title}")
        if author:
            log(f"    author: {author}")

        if not captured:
            log("!! no video CDN request captured")
            browser.close()
            return {"ok": False, "error": "no_video_found", "title": title, "author": author}

        # ---- probe all URLs size, pick largest (usually has audio) ----
        log(f"[probe] {len(captured)} streams, probing sizes...")
        req_ctx = ctx.request
        sized = []
        for c in captured:
            size = probe_file_size(req_ctx, c["url"], log)
            sized.append({**c, "size": size})
            short = c["url"].split("?")[0]
            log(f"    {size/1048576:.1f} MB  ...{short[-50:]}")

        sized.sort(key=lambda x: x["size"], reverse=True)

        # ---- download + audio check (try largest first) ----
        safe_title = safe_filename(title)
        base_name = f"{safe_title}_quality_1920x1080"

        # use temp file to avoid encoding issues with Chinese filenames
        tmp_video = os.path.join(out_dir, f"_dl_{int(time.time())}.mp4")
        os.makedirs(out_dir, exist_ok=True)
        dl_size = 0
        chosen_url = ""

        video_file = None  # 纯视频文件路径
        audio_file = None  # 纯音频文件路径
        combined = False  # 是否找到合一流

        for idx, c in enumerate(sized):
            if c["size"] <= 0:
                continue
            tmp = os.path.join(out_dir, f"_dl_{int(time.time())}_{idx}.mp4")
            log(f"[3] try [{idx+1}/{len(sized)}] {c['size']/1048576:.1f} MB")
            ok, info, size = range_download(req_ctx, c["url"], tmp, video_url, log)
            if not ok:
                log(f"    download fail: {info}")
                continue

            dl_size = size
            chosen_url = c["url"]
            types = get_stream_types(tmp)

            if "video" in types and "audio" in types:
                # 找到含视频+音频的合一流
                video_file = tmp
                combined = True
                log(f"    streams: audio+video")
                break
            elif "video" in types and "audio" not in types:
                # 纯视频流，保留作为备选
                if video_file:
                    os.remove(video_file)
                video_file = tmp
                log(f"    streams: video only (saved as fallback)")
            elif "audio" in types and "video" not in types:
                # 纯音频流，保留作为备选
                if audio_file:
                    os.remove(audio_file)
                audio_file = tmp
                log(f"    streams: audio only (saved as fallback)")
            else:
                os.remove(tmp)
                log(f"    streams: unknown, skipped")

        # 如果没有合一流，尝试合并纯视频+纯音频
        if not combined and video_file and audio_file:
            log(f"[merge] merging video + audio streams...")
            merged = os.path.join(out_dir, f"_dl_{int(time.time())}_merged.mp4")
            merge_cmd = [FFMPEG, "-y", "-i", video_file, "-i", audio_file,
                         "-c:v", "copy", "-c:a", "aac", "-map", "0:v:0", "-map", "1:a:0",
                         "-shortest", merged]
            try:
                subprocess.run(merge_cmd, check=True, capture_output=True, timeout=120,
                               creationflags=MEDIA_PROCESS_FLAGS)
                os.remove(video_file)
                os.remove(audio_file)
                video_file = merged
                combined = True
                log(f"    merge ok")
            except Exception as e:
                log(f"    merge fail: {e}")

        # 确定最终视频文件
        if combined and video_file and os.path.exists(video_file):
            tmp_video = video_file
            final_has_audio = True
        elif video_file and os.path.exists(video_file):
            tmp_video = video_file
            final_has_audio = False
        else:
            for f in [video_file, audio_file]:
                if f and os.path.exists(f):
                    os.remove(f)
            browser.close()
            return {"ok": False, "error": "all versions download fail", "title": title, "author": author}

        # rename temp -> final（日期_标题建文件夹，里面3个文件）
        today = time.strftime("%Y%m%d")
        video_dir = os.path.join(out_dir, f"{today}_{safe_title}")
        os.makedirs(video_dir, exist_ok=True)

        final_mp4 = os.path.join(video_dir, f"{base_name}.mp4")
        mp3_path = os.path.join(video_dir, f"{base_name}.mp3")
        md_path = os.path.join(video_dir, f"{base_name}.md")

        if os.path.exists(final_mp4):
            os.remove(final_mp4)
        os.rename(tmp_video, final_mp4)
        log(f"    complete: {dl_size/1048576:.2f} MB -> {os.path.basename(video_dir)}/")

        # ---- extract audio ----
        did_extract = False
        if not extract_audio:
            log("    [skip] audio extraction handled by caller")
        elif final_has_audio:
            log(f"[4] extract audio")
            try:
                ec = [FFMPEG, "-y", "-i", final_mp4, "-vn", "-ar", "16000", "-ac", "1", "-b:a", "64k", mp3_path]
                subprocess.run(ec, check=True, capture_output=True, timeout=120,
                               creationflags=MEDIA_PROCESS_FLAGS)
                if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 1000:
                    did_extract = True
                    log(f"    audio -> {os.path.basename(mp3_path)}")
                else:
                    log(f"    audio extract fail: empty file")
            except Exception as e:
                log(f"    audio extract fail: {e}")
        else:
            log(f"    [skip] no audio stream in video")

        # ---- transcribe ----
        transcript = ""
        if did_extract and not no_transcribe:
            log(f"[5] transcribe (火山 豆包)")
            transcript = transcribe_volc(final_mp4, video_dir, log)
            transcript = correct_terms(transcript, log)     # LLM 语义+谐音纠错
            transcript = fix_hotwords(transcript)           # 规则兜底，保证品牌词不漏
            if transcript:
                write_md(md_path, os.path.basename(final_mp4), title, author, transcript)
                log(f"    transcript -> {os.path.basename(md_path)} ({len(transcript)} chars)")
            else:
                log(f"    transcript empty")
        elif not did_extract:
            log(f"    [skip] no audio")
        elif no_transcribe:
            log(f"    [skip] --no-transcribe")

        browser.close()

        result = {
            "ok": True,
            "file": os.path.abspath(final_mp4),
            "size": dl_size,
            "url": chosen_url,
            "has_audio": did_extract,
            "mp3": os.path.abspath(mp3_path) if did_extract and os.path.isfile(mp3_path) else None,
            "md": os.path.abspath(md_path) if transcript else None,
        }
        return {"ok": True, "title": title, "author": author, "count": 1, "results": [result]}


def main():
    ap = argparse.ArgumentParser(description="douyin downloader (with audio extraction + transcript)")
    ap.add_argument("url", help="douyin video URL")
    default_out = os.environ.get("DOUYIN_DL_OUT_DIR", "") or os.path.expanduser("~/Downloads")
    ap.add_argument("-o", "--out-dir", default=default_out,
                    help="output directory (default: ~/Downloads，可用 DOUYIN_DL_OUT_DIR 覆盖)")
    ap.add_argument("--format", choices=["text", "json"], default="text", help="output format")
    ap.add_argument("--no-transcribe", action="store_true", help="skip ASR, download only")
    args = ap.parse_args()

    quiet = args.format == "json"
    result = run(args.url, args.out_dir, no_transcribe=args.no_transcribe, verbose=not quiet)

    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print()
        if result["ok"]:
            print(f"[OK] download complete")
            for r in result["results"]:
                if r["ok"]:
                    print(f"    MP4: {r['file']}  ({r['size']/1048576:.2f} MB)")
                    if r.get("mp3"):
                        print(f"    MP3: {r['mp3']}")
                    if r.get("md"):
                        print(f"    MD:  {r['md']}")
        else:
            print(f"[FAIL] {result.get('error')}")
    sys.exit(0 if result["ok"] else 2)


if __name__ == "__main__":
    main()
