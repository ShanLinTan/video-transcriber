"""Offline Windows WinRT video-frame OCR for conservative proper-noun & homophone verification."""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

WINDOWS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Common English words that must NEVER be replaced by OCR candidates.
_COMMON_EN = {
    "the", "and", "for", "with", "that", "this", "from", "your", "have", "what",
    "how", "why", "who", "when", "where", "are", "was", "were", "can", "will",
    "you", "our", "all", "not", "but", "into", "about", "more", "most", "out",
    "new", "top", "best", "full", "part", "they", "them", "their", "there", "here",
    "would", "could", "should", "which", "other", "people", "think", "work", "time",
    "good", "make", "just", "only", "know", "take", "year", "some", "than", "then",
    "look", "come", "over", "also", "back", "after", "use", "two", "first", "well",
    "way", "even", "want", "because", "any", "these", "give", "day", "very", "much",
    "said", "each", "she", "his", "her", "been", "may", "one", "get", "got", "see",
    "say", "let", "now", "like", "right", "really", "going", "doing", "being", "having",
    "every", "many", "before", "great", "little", "world", "today", "never", "always",
    "still", "through", "while", "between", "under", "point", "thing", "things",
    "change", "game", "prove", "friend", "hello", "help", "need", "keep", "start",
    "talk", "read", "team", "play", "learn", "humans", "computer", "pictures", "games",
    "public", "school", "schools", "teacher", "math", "test", "tests", "grades",
    "habits", "habit", "break", "state", "location", "response", "certain", "system",
    "scanner", "privacy", "device", "app", "removes", "disabled", "report", "data",
    "easy", "mean", "plan", "food", "lunch", "cover", "meet", "case", "tight",
    "strict", "home", "site", "confirm", "push", "update", "email", "video",
    "desktop", "studio", "windows", "software", "developer", "version", "recent",
    "model", "models", "code", "codes", "coding", "skill", "skills", "line", "lines",
    "node", "nodes", "date", "tool", "tools", "cost", "core", "file", "files", "page",
    "user", "users", "type", "name", "role", "goal", "step", "steps", "task", "tasks",
    "view", "list", "card", "form", "link", "note", "notes", "text", "word", "words",
    "mail", "book", "books", "news", "show", "live", "life", "hand", "head", "face",
    "body", "room", "door", "city", "road", "side", "kind", "sort", "fact", "idea",
    "rule", "sign", "mark", "rate", "size", "level", "power", "value", "price", "score",
    "share", "stage", "style", "table", "title", "topic", "track", "trade", "trend",
    "trust", "truth", "voice", "watch", "water", "write", "phone", "mobile", "screen",
    "server", "client", "memory", "cache", "stack", "queue", "graph", "chart",
    "table", "index", "query", "build", "debug", "check", "start", "close", "open",
    "clean", "clear", "scale", "speed", "space", "front", "local", "smart", "quick",
    "basic", "major", "minor", "short", "large", "small", "right", "wrong", "focus",
    "frame", "audio", "image", "sound", "light", "color", "class", "group", "order",
    "block", "layer", "field", "event", "error", "issue", "patch", "merge", "draft",
}

_PROTECTED_EN = {
    "no", "not", "never", "none", "don't", "can't", "won't", "isn't", "aren't",
    "wasn't", "weren't", "didn't", "doesn't", "haven't", "hasn't", "hadn't",
    "let's", "it's", "i'm", "we're", "they're", "that's", "there's", "what's",
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
}

_WATERMARK_NOISE = {
    "bilibili", "lililili", "cililili", "oilili", "oililili", "oicili", "douyin",
    "tiktok", "youtube", "subscribe", "follow", "watermark",
}

_NEG_NUM_HAN = set("不没无未别非否勿零〇一二两三四五六七八九十百千万亿")

_COMMON_ZH_FUNC = set(
    "的了是在有和与我你他她它们这那个一不没会能要都也就还说看想做用去来到"
    "从把被让给对为于而但因所如果可以只很最更比非常已经现在大小多少好坏"
    "什么怎么为什么因为所以但是虽然然后接着以及或者并且关于通过其中"
)

_PS_OCR_SCRIPT = r"""
param([string]$Folder)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
[void][Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
[void][Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
    $task = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $task.Wait() | Out-Null
    return $task.Result
}

$engEn = $null
$engZh = $null
try { $engEn = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('en-US')) } catch {}
try { $engZh = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('zh-Hans-CN')) } catch {}
if ($null -eq $engEn -and $null -eq $engZh) { Write-Output '[]'; exit 0 }

$out = @()
Get-ChildItem -Path $Folder -Filter 'f_*.jpg' | Sort-Object Name | ForEach-Object {
    try {
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($_.FullName)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $enText = ''
        $zhText = ''
        if ($null -ne $engEn) {
            $r = Await ($engEn.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
            $enText = (@($r.Lines | ForEach-Object { $_.Text }) -join "`n")
        }
        if ($null -ne $engZh) {
            $r2 = Await ($engZh.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
            $zhText = (@($r2.Lines | ForEach-Object { $_.Text }) -join "`n")
        }
        $out += [PSCustomObject]@{ file = $_.Name; en = $enText; zh = $zhText }
        $bmp.Dispose()
        $stream.Dispose()
    } catch {}
}
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$out | ConvertTo-Json -Depth 3 -Compress
"""


@dataclass(frozen=True)
class ScreenFrame:
    time: float
    en_text: str
    zh_text: str


def _append_note(existing, message):
    if not message:
        return existing
    parts = [p.strip() for p in existing.split("；") if p.strip()]
    if message not in parts:
        parts.append(message)
    return "；".join(parts)


def _probe_duration(video_path, ffprobe_path):
    try:
        res = subprocess.run(
            [str(ffprobe_path), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=WINDOWS_FLAGS, timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            return max(0.0, float(res.stdout.strip()))
    except Exception:
        pass
    return 0.0


def extract_screen_frames(video_path, ffmpeg_path, ffprobe_path=None, max_frames=48):
    """Sample sparse frames from a video and run offline Windows WinRT OCR. Fails open to []."""
    if os.name != "nt" or not video_path or not Path(video_path).is_file():
        return []
    duration = _probe_duration(video_path, ffprobe_path) if ffprobe_path else 0.0
    use_fast_seek = duration > 120.0
    if duration <= 0:
        step = 3.0
    elif duration <= 60:
        step = 2.5
    elif duration <= 120:
        step = 3.0
    else:
        step = max(4.0, duration / float(max_frames))

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            frames_dir = tmp_path / "frames"
            frames_dir.mkdir()
            timestamps = {}

            if use_fast_seek:
                # For long videos (>2 min), fast pre-input -ss seeking reads MP4 keyframe index directly
                # instead of decoding 100% of frames (2.5h video: >60s timeout -> ~6-10s).
                from concurrent.futures import ThreadPoolExecutor
                n_frames = min(max_frames, max(1, int(duration / step)))
                step = duration / float(n_frames)

                def _grab(idx):
                    ts = round((idx + 0.5) * step, 2)
                    fname = f"f_{idx + 1:04d}.jpg"
                    r = subprocess.run(
                        [str(ffmpeg_path), "-y", "-nostdin", "-hide_banner", "-v", "error",
                         "-protocol_whitelist", "file", "-ss", f"{ts:.2f}",
                         "-i", str(video_path), "-frames:v", "1",
                         "-vf", "scale='min(1280,iw)':-2", "-q:v", "4",
                         str(frames_dir / fname)],
                        stdin=subprocess.DEVNULL, capture_output=True,
                        creationflags=WINDOWS_FLAGS, timeout=12,
                    )
                    if r.returncode == 0 and (frames_dir / fname).is_file():
                        return fname, ts
                    return None

                with ThreadPoolExecutor(max_workers=4) as pool:
                    for item in pool.map(_grab, range(n_frames)):
                        if item:
                            timestamps[item[0]] = item[1]
            else:
                fps_expr = f"1/{step:.3f}"
                res = subprocess.run(
                    [str(ffmpeg_path), "-y", "-nostdin", "-hide_banner", "-v", "error",
                     "-protocol_whitelist", "file", "-i", str(video_path),
                     "-vf", f"fps={fps_expr},scale='min(1280,iw)':-2",
                     "-frames:v", str(max_frames), "-q:v", "4",
                     str(frames_dir / "f_%04d.jpg")],
                    stdin=subprocess.DEVNULL, capture_output=True,
                    creationflags=WINDOWS_FLAGS, timeout=45,
                )
                if res.returncode != 0:
                    return []

            if not any(frames_dir.glob("f_*.jpg")):
                return []

            ps_file = tmp_path / "ocr.ps1"
            ps_file.write_text(_PS_OCR_SCRIPT, encoding="utf-8-sig")
            ocr = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(ps_file), str(frames_dir)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                creationflags=WINDOWS_FLAGS, timeout=75,
            )
            if ocr.returncode != 0 or not ocr.stdout.strip():
                return []
            raw = ocr.stdout.strip()
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            frames = []
            for item in data:
                fname = str(item.get("file", ""))
                if fname in timestamps:
                    t_sec = timestamps[fname]
                else:
                    m = re.search(r"f_(\d+)\.jpg", fname)
                    idx = int(m.group(1)) if m else len(frames) + 1
                    t_sec = round((idx - 0.5) * step, 2)
                frames.append(ScreenFrame(
                    time=max(0.0, t_sec),
                    en_text=str(item.get("en") or ""),
                    zh_text=str(item.get("zh") or ""),
                ))
            return frames
    except Exception:
        return []


def _edit_dist(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a):
        prev = row
        row = [i + 1]
        for j, y in enumerate(b):
            row.append(min(row[-1] + 1, prev[j + 1] + 1, prev[j] + (x != y)))
    return row[-1]


def _phonetic_norm(word):
    """Acoustic spelling normalization (pure English/Pinyin phonology, no word hardcoding)."""
    s = re.sub(r"[^a-z]", "", word.lower())
    if not s:
        return ""
    s = s.replace("ph", "f").replace("ck", "k").replace("qu", "k")
    s = s.replace("th", "s").replace("sh", "s").replace("ch", "s")
    s = s.replace("gh", "").replace("wh", "w").replace("wr", "r").replace("kn", "n")
    s = re.sub(r"c(?=[eiy])", "s", s)
    s = s.replace("ow", "o").replace("ou", "o").replace("au", "o").replace("aw", "o")
    s = s.translate(str.maketrans("cqzvy", "kkswi"))
    s = re.sub(r"(.)\1+", r"\1", s)
    return s


def _phonetic_skeleton(word):
    s = _phonetic_norm(word)
    cons = re.sub(r"[aeioux]", "", s)
    return cons or s[:2]


def _is_valid_screen_en_term(token):
    low = token.lower()
    if len(token) < 3 or len(token) > 28:
        return False
    if low in _WATERMARK_NOISE or low in _PROTECTED_EN:
        return False
    if re.search(r"([a-z]{2,3})\1{2,}", low):
        return False
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9'-]*[A-Za-z0-9]", token):
        return False
    # Reject classic OCR glue garbage: lowercase word + single stray trailing capital (e.g. 'thatW')
    if re.fullmatch(r"[a-z]{2,}[A-Z]", token):
        return False
    # Reject mid-word OCR digit corruption like 'Uns10th' (allow standard trailing digits like GPT4, Qwen3)
    if re.search(r"[0-9]", token) and not re.fullmatch(r"[A-Za-z]{2,}[0-9]{1,4}", token):
        return False
    # Reject random OCR internal capitalization in lowercase words (allow real CamelCase like macOS, iPhone, vLLM, eBay)
    if token[0].islower() and any(c.isupper() for c in token[1:]):
        if not re.fullmatch(r"[a-z]{1,4}[A-Z][A-Za-z]{1,18}", token):
            return False
    return True


def _il_key(word):
    return word.lower().replace("i", "l")


def _collect_window_terms(frames, start, end, pad=10.0):
    """Collect clean English terms & Chinese lines visible within [start-pad, end+pad]."""
    lo = max(0.0, start - pad)
    hi = (end if end > start else start + 18.0) + pad
    active = [f for f in frames if lo <= f.time <= hi]
    if not active:
        return {}, [], []

    # Keyed by lowercase; merge I/l OCR distortions preferring en-US & higher frequency.
    en_counts = {}
    en_forms = {}
    en_source = {}  # low -> True if seen by en-US engine
    en_lines = []
    zh_lines = []

    def _register(tok, from_en):
        if not _is_valid_screen_en_term(tok):
            return
        low = tok.lower()
        en_counts[low] = en_counts.get(low, 0) + 1
        if from_en:
            en_source[low] = True
        prev = en_forms.get(low)
        if prev is None:
            en_forms[low] = tok
        else:
            # Prefer properly capitalized / CamelCase forms from en-US
            prev_score = (int(prev[0].isupper()), int(any(c.isupper() for c in prev[1:])))
            new_score = (int(tok[0].isupper()), int(any(c.isupper() for c in tok[1:])))
            if new_score > prev_score:
                en_forms[low] = tok

    for f in active:
        if f.en_text:
            for line in f.en_text.splitlines():
                en_lines.append(line)
                for m in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9'-]{1,27})(?![A-Za-z0-9])", line):
                    _register(m.group(1), from_en=True)
        if f.zh_text:
            for line in f.zh_text.splitlines():
                compact = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", line).strip()
                zh_lines.append(compact)
                for m in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9'-]{1,27})(?![A-Za-z0-9])", line):
                    tok = m.group(1)
                    # Reject single-frame zh-engine weird inner-cap glue like 'UmberNinCh', 'CIaudeJti'
                    if sum(1 for c in tok[1:] if c.isupper()) >= 2 and not tok.isupper() and not re.fullmatch(r"[A-Z][a-z]+[A-Z]{2,4}", tok):
                        continue
                    _register(tok, from_en=False)

    # Deduplicate I/l confusions (e.g. OIlama vs Ollama, CIaude vs Claude): keep best canonical form
    by_il = {}
    for low in list(en_forms):
        k = _il_key(low)
        by_il.setdefault(k, []).append(low)

    terms = {}
    for k, variants in by_il.items():
        # Rank: (seen by en-US, no internal capital 'I' after lowercase, count)
        def _rank(v):
            form = en_forms[v]
            suspicious_I = bool(re.search(r"[a-z]I[a-z]|^[A-Z]I[a-z]", form))
            return (int(en_source.get(v, False)), int(not suspicious_I), en_counts[v])
        variants.sort(key=_rank, reverse=True)
        best = variants[0]
        total_cnt = sum(en_counts[v] for v in variants)
        terms[en_forms[best]] = total_cnt

    return terms, en_lines, zh_lines


def _has_context_anchor(target_word, spoken_left, spoken_right, screen_lines):
    """Check whether at least one adjacent spoken English word appears beside target_word on screen."""
    low_t = target_word.lower()
    for line in screen_lines:
        words = [w.lower() for w in re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", line)]
        for idx, w in enumerate(words):
            if w != low_t:
                continue
            if spoken_left and idx > 0 and words[idx - 1] == spoken_left.lower():
                return True
            if spoken_right and idx + 1 < len(words) and words[idx + 1] == spoken_right.lower():
                return True
    return False


def _is_proper_noun_candidate(term):
    low = term.lower()
    if low in _COMMON_EN or low in _PROTECTED_EN:
        return False
    is_cap = term[0].isupper()
    is_camel = any(c.isupper() for c in term[1:]) and any(c.islower() for c in term)
    is_upper = term.isupper() and len(term) >= 2
    return is_cap or is_camel or is_upper


def _en_near_match(spoken_low, cand_low, multi_word=False):
    """Strict acoustic + spelling similarity check for English proper-noun substitution."""
    if spoken_low == cand_low or len(spoken_low) < 3 or len(cand_low) < 3:
        return False
    # Never strip valid English apostrophes (e.g. let's -> lets)
    if spoken_low.replace("'", "") == cand_low.replace("'", ""):
        return False
    # Reject plural/tense-only tweaks
    if spoken_low + "s" == cand_low or cand_low + "s" == spoken_low:
        return False
    if spoken_low + "d" == cand_low or spoken_low + "ed" == cand_low:
        return False

    na, nb = _phonetic_norm(spoken_low), _phonetic_norm(cand_low)
    sk_a, sk_b = _phonetic_skeleton(spoken_low), _phonetic_skeleton(cand_low)
    dist_raw = _edit_dist(spoken_low, cand_low)
    dist_norm = _edit_dist(na, nb)
    max_len = max(len(na), len(nb), 1)

    # Case A: identical consonant skeleton and close phonetic spelling (cloud/claude, amber/umber, onslows/unsloth)
    if sk_a == sk_b and len(sk_a) >= 2 and dist_norm <= 2 and dist_norm / max_len <= 0.40:
        return True
    # Case B: short 3-4 letter proper name with same skeleton (irie/ari)
    if sk_a == sk_b and max(len(spoken_low), len(cand_low)) <= 4 and dist_raw <= 2:
        return True
    # Case C: merged 2-word mishearing in mixed speech (e.g. bysouth/basalt)
    if multi_word and len(cand_low) >= 5 and na[:1] == nb[:1]:
        sk_dist = _edit_dist(sk_a, sk_b)
        # Allow consonant skeleton diff <= 1 (or trailing l/t/s confusion like bss vs bslt where first 2 consonants match)
        if sk_dist <= 1 and dist_norm <= 2 and dist_norm / max_len <= 0.40:
            return True
        if len(sk_a) >= 3 and len(sk_b) >= 3 and sk_a[:2] == sk_b[:2] and dist_norm <= 3 and dist_norm / max_len <= 0.50:
            # Also require ending consonant similarity (s/t/d/z)
            if sk_a[-1] in "stdz" and sk_b[-1] in "stdz":
                return True
    return False


def _zh_translit_match(han_phrase, cand_term):
    """Match a 2-4 Han phonetic transliteration (e.g. 奥拉嘛) to a visible screen proper noun (Ollama)."""
    if not (2 <= len(han_phrase) <= 4):
        return False
    if set(han_phrase).intersection(_NEG_NUM_HAN):
        return False
    if any(ch in _COMMON_ZH_FUNC for ch in han_phrase):
        return False
    from pypinyin import lazy_pinyin
    py_list = lazy_pinyin(han_phrase)
    if len(py_list) != len(han_phrase):
        return False
    py = "".join(py_list).lower()
    cand_low = cand_term.lower()
    if len(cand_low) < 4 or not cand_low.isalpha():
        return False
    sk_py = _phonetic_skeleton(py)
    sk_en = _phonetic_skeleton(cand_low)
    if len(sk_en) < 2 or sk_py != sk_en:
        return False
    dist = _edit_dist(_phonetic_norm(py), _phonetic_norm(cand_low))
    max_len = max(len(py), len(cand_low))
    return dist <= 2 and dist / max_len <= 0.40


def _review_segment_text(text, terms, en_lines, zh_lines):
    """Apply the 4 conservative screen-term channels to one segment text."""
    if not text or text.startswith("〔") or (not terms and not zh_lines):
        return text

    revised = text
    has_han = bool(re.search(r"[\u4e00-\u9fff]", revised))
    all_lines = en_lines + zh_lines

    # Channel 1: Zero-letter-change compound/hyphen restoration (non-greedy, exact letter match)
    # 1A. Hyphenated words whose unhyphenated spelling appears on screen (e.g. Peek-a-boo -> peekaboo)
    term_by_plain = {re.sub(r"[-']", "", t).lower(): t for t in terms if len(t) >= 5 and "-" not in t}
    def _fix_hyphen(m):
        raw = m.group(0)
        plain = raw.replace("-", "").lower()
        target = term_by_plain.get(plain)
        if not target:
            return raw
        if raw[0].isupper() and target[0].islower() and m.start() == 0:
            return target[0].upper() + target[1:]
        return target
    revised = re.sub(r"(?<![A-Za-z])[A-Za-z]+(?:-[A-Za-z]+){1,3}(?![A-Za-z])", _fix_hyphen, revised)

    # 1B. Space-split CamelCase / compound proper nouns present on screen (e.g. Harness KG -> HarnessKG)
    # Exclude ALL-CAPS words like NOTABLE/CANNOT so normal English phrases ("not able") are never corrupted.
    for term in sorted(terms, key=len, reverse=True):
        if len(term) < 5 or term.isupper() or not any(c.isupper() for c in term[1:]):
            continue
        for split_at in range(2, len(term) - 1):
            if term[split_at].isupper():
                left, right = term[:split_at], term[split_at:]
                pat = r"(?<![A-Za-z])" + re.escape(left) + r"[ \t-]+" + re.escape(right) + r"(?![A-Za-z])"
                revised = re.sub(pat, term, revised, flags=re.IGNORECASE)

    # Channel 2A: 2-word misheard proper noun in mixed Mandarin-English speech (e.g. on slow's -> Unsloth, by south -> Basalt)
    proper_terms = [t for t in terms if _is_proper_noun_candidate(t)]
    if has_han and proper_terms:
        en_matches = list(re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?", revised))
        replacements = []
        idx = 0
        while idx + 1 < len(en_matches):
            m1, m2 = en_matches[idx], en_matches[idx + 1]
            between = revised[m1.end():m2.start()]
            if re.fullmatch(r"[ \t]+", between):
                w1, w2 = m1.group().lower(), m2.group().lower()
                if w1 not in _PROTECTED_EN and w2 not in _PROTECTED_EN:
                    merged = re.sub(r"[^a-z]", "", w1 + w2)
                    # Require multi-frame screen evidence (>=2) for 2-word merges to eliminate noise
                    hits = [t for t in proper_terms if terms.get(t, 0) >= 2 and _en_near_match(merged, t.lower(), multi_word=True)]
                    if len(hits) == 1:
                        replacements.append((m1.start(), m2.end(), hits[0]))
                        idx += 2
                        continue
            idx += 1
        for s_pos, e_pos, rep in reversed(replacements):
            revised = revised[:s_pos] + rep + revised[e_pos:]

    # Channel 2B: Single English word near-match to a visible screen proper noun
    if proper_terms:
        en_matches = list(re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?", revised))
        replacements = []
        lower_screen_set = {t.lower() for t in terms}
        for idx, m in enumerate(en_matches):
            tok = m.group()
            low = tok.lower()
            # NEVER alter protected words, common English words, words already on screen, or all-caps acronyms (TBD vs TBC!)
            if low in _PROTECTED_EN or low in _COMMON_EN or low in lower_screen_set:
                continue
            if tok.isupper() and 2 <= len(tok) <= 6:
                continue
            prev_w = en_matches[idx - 1].group() if idx > 0 and not re.search(r"[\u4e00-\u9fff]", revised[en_matches[idx - 1].end():m.start()]) else ""
            next_w = en_matches[idx + 1].group() if idx + 1 < len(en_matches) and not re.search(r"[\u4e00-\u9fff]", revised[m.end():en_matches[idx + 1].start()]) else ""
            cands = []
            for t in proper_terms:
                if t.isupper() and 2 <= len(t) <= 6:
                    continue
                if not _en_near_match(low, t.lower(), multi_word=False):
                    continue
                # Never expand a common lowercase word into a prefixed brand name (e.g. phone -> iPhone)
                if tok.islower() and t.lower().endswith(low) and len(t) - len(tok) <= 2:
                    continue
                anchored = _has_context_anchor(t, prev_w, next_w, all_lines)
                # Pure English segments require an exact adjacent-word anchor on screen (e.g. "friend, Ari").
                if not has_han:
                    if not anchored:
                        continue
                else:
                    if not (anchored or terms.get(t, 0) >= 2):
                        continue
                cands.append((anchored, terms.get(t, 0), t))
            if len(cands) == 1:
                replacements.append((m.start(), m.end(), cands[0][2]))
            elif len(cands) > 1:
                cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
                if cands[0][:2] > cands[1][:2]:
                    replacements.append((m.start(), m.end(), cands[0][2]))
        for s_pos, e_pos, rep in reversed(replacements):
            revised = revised[:s_pos] + rep + revised[e_pos:]

    # Channel 3: Chinese phonetic transliteration -> visible English proper noun (e.g. 奥拉嘛 -> Ollama)
    if has_han and proper_terms and re.search(r"[A-Za-z]{2,}", revised):
        han_spans = list(re.finditer(r"[\u4e00-\u9fff]{2,}", revised))
        replacements = []
        for hm in han_spans:
            chunk = hm.group()
            base = hm.start()
            pos = 0
            while pos < len(chunk):
                matched_here = False
                for size in (4, 3, 2):
                    if pos + size > len(chunk):
                        continue
                    sub = chunk[pos:pos + size]
                    hits = [t for t in proper_terms if _zh_translit_match(sub, t)]
                    if len(hits) == 1:
                        replacements.append((base + pos, base + pos + size, hits[0]))
                        pos += size
                        matched_here = True
                        break
                if not matched_here:
                    pos += 1
        for s_pos, e_pos, rep in reversed(replacements):
            left_space = " " if s_pos > 0 and revised[s_pos - 1].isascii() and revised[s_pos - 1].isalnum() else ""
            right_space = " " if e_pos < len(revised) and revised[e_pos].isascii() and revised[e_pos].isalnum() else ""
            revised = revised[:s_pos] + left_space + rep + right_space + revised[e_pos:]

    # Channel 4: Chinese 2-3 char exact homophone correction with >=2 Han anchor on BOTH sides in zh OCR
    if has_han and zh_lines:
        from pypinyin import lazy_pinyin
        zh_blob = "\n".join(zh_lines)
        for hm in list(re.finditer(r"[\u4e00-\u9fff]{6,}", revised)):
            chunk = hm.group()
            updated = chunk
            for i in range(2, len(updated) - 3):
                left2 = updated[i - 2:i]
                for span_len in (2, 3):
                    if i + span_len + 2 > len(updated):
                        continue
                    mid = updated[i:i + span_len]
                    right2 = updated[i + span_len:i + span_len + 2]
                    if set(mid).intersection(_NEG_NUM_HAN):
                        continue
                    pat = re.escape(left2) + r"([\u4e00-\u9fff]{" + str(span_len) + r"})" + re.escape(right2)
                    found = set(re.findall(pat, zh_blob))
                    if len(found) == 1:
                        cand_han = next(iter(found))
                        if cand_han != mid and not set(cand_han).intersection(_NEG_NUM_HAN):
                            diff_chars = {a for a, b in zip(mid, cand_han) if a != b} | {b for a, b in zip(mid, cand_han) if a != b}
                            if diff_chars.issubset(set("他她它的地得")):
                                continue
                            if lazy_pinyin(mid) == lazy_pinyin(cand_han):
                                updated = updated[:i] + cand_han + updated[i + span_len:]
                                break
            if updated != chunk:
                revised = revised[:hm.start()] + updated + revised[hm.end():]

    return revised


def review_with_screen(result, frames):
    """Cross-check transcript segments against time-aligned video screen OCR terms."""
    if not result or not frames:
        return result
    # Dynamically scale matching window for sparse long-video sampling to avoid blind gaps.
    pad = 10.0
    if len(frames) >= 2:
        gaps = [frames[k + 1].time - frames[k].time for k in range(len(frames) - 1) if frames[k + 1].time > frames[k].time]
        if gaps:
            median_gap = sorted(gaps)[len(gaps) // 2]
            pad = min(45.0, max(10.0, median_gap * 0.55))
    for i, seg in enumerate(result):
        terms, en_lines, zh_lines = _collect_window_terms(frames, seg.start, seg.end, pad=pad)
        revised = _review_segment_text(seg.text, terms, en_lines, zh_lines)
        if revised != seg.text:
            result[i] = replace(
                seg,
                text=revised,
                original=seg.original or seg.text,
                note=_append_note(seg.note, "已结合视频画面核对专名，请回听确认"),
            )
    return result
