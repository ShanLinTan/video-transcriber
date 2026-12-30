"""Offline bilingual transcription. One private llama-cli process per video."""
from collections import deque
import ctypes
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import tempfile
from threading import Thread
import wave

MODEL = Path(__file__).resolve().parent / "models" / "qwen3-asr-1.7b"
RATE = 16000
_JOB_HANDLE = None

_TITLE_EN_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "your", "have", "what",
    "how", "why", "who", "when", "where", "are", "was", "were", "can", "will",
    "you", "our", "all", "not", "but", "into", "about", "more", "most", "out",
    "new", "top", "best", "full", "part", "daily", "chat", "talk", "show",
    "vlog", "weekly", "english", "office", "live", "video", "official", "studio",
    "interview", "mock", "job", "group", "ace",
}


class EngineError(RuntimeError):
    """Process-level failure in llama-cli (timeout, crash, broken pipe, I/O)."""


class RepetitionError(RuntimeError):
    """Discard an unstable second pass without losing the first transcript."""

    def __init__(self, message, text="", language=""):
        super().__init__(message)
        self.text = text
        self.language = language


def _append_note(existing, message):
    if not message:
        return existing
    parts = [p.strip() for p in existing.split("；") if p.strip()]
    if message not in parts:
        parts.append(message)
    return "；".join(parts)


def _attach_kill_on_close_job(proc):
    """Ensure child llama-cli processes die automatically if the parent process exits."""
    global _JOB_HANDLE
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        if _JOB_HANDLE is None:
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint64) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class BASIC_LIMIT_INFO(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class EXTENDED_LIMIT_INFO(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BASIC_LIMIT_INFO),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = EXTENDED_LIMIT_INFO()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)
            )
            if not ok:
                kernel32.CloseHandle(job)
                return
            _JOB_HANDLE = job
        handle = int(getattr(proc, "_handle", 0) or 0)
        if handle:
            kernel32.AssignProcessToJobObject(_JOB_HANDLE, handle)
    except Exception:
        pass


def windows(regions, size):
    """Keep short language switches in context, without joining long pauses."""
    start = end = None
    for i, region in enumerate(regions):
        a, b = region["start"], region["end"]
        if end is not None and (a - end > 2 * RATE or b - start > 18 * RATE or
                                (b - start > 15 * RATE and max(end - start, b - a) >= 10 * RATE)):
            yield start, end
            start = None
        if start is None:
            # A shout or a quiet word may start before the VAD trigger.
            gap = a - regions[i - 1]["end"] if i else a
            pad = min(gap, RATE // 2) if not i else (min(gap // 2, 2 * RATE) if gap > 2 * RATE else 0)
            start = a - pad
        end = b
    if start is not None:
        yield start, min(size, end + RATE // 2)


def read_answers(pipe, answers):
    try:
        buf = bytearray()
        while chunk := pipe.read(1):
            buf.extend(chunk)
            if chunk == b" " and buf.endswith(b"> ") and b"Chat history cleared." in buf:
                answers.put(buf.decode("utf8", "replace"))
                buf.clear()
            if len(buf) > 256000:
                break
    except OSError:
        pass
    finally:
        answers.put(None)


def _drain_stderr(pipe, lines):
    try:
        for raw in pipe:
            text = raw.decode("utf8", "replace").strip()
            if text:
                lines.append(text[-200:])
    except OSError:
        pass


class Recognizer:
    def __init__(self, device="Vulkan0"):
        self.device = device
        self.temp = None
        self.proc = None
        self.answers = None
        self.reader = None
        self._stderr_reader = None
        self._stderr_lines = deque(maxlen=40)

    def _start(self):
        exe = MODEL / "vk" / "llama-cli.exe"
        weights = MODEL / "Qwen3-ASR-1.7B-Q8_0.gguf"
        projection = MODEL / ("mmproj-" + weights.name)
        if not all(x.is_file() for x in (exe, weights, projection)):
            raise EngineError("缺少双语模型")
        if self.temp is None:
            self.temp = tempfile.TemporaryDirectory()
        self.answers = Queue()
        self._stderr_lines.clear()
        threads = str(min(6, os.cpu_count() or 4))
        cmd = [
            exe, "--offline", "--simple-io", "--no-warmup", "--no-display-prompt",
            "--no-show-timings", "-m", weights, "--mmproj", projection,
            "-c", "1536", "-t", threads, "-n", "320", "--temp", "0",
            "--device", self.device,
        ]
        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=self.temp.name,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise EngineError(f"无法启动双语模型进程：{exc}") from exc
        _attach_kill_on_close_job(self.proc)
        self.reader = Thread(target=read_answers, args=(self.proc.stdout, self.answers), daemon=True)
        self.reader.start()
        self._stderr_reader = Thread(
            target=_drain_stderr, args=(self.proc.stderr, self._stderr_lines), daemon=True
        )
        self._stderr_reader.start()

    def is_alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _close_proc(self):
        proc = self.proc
        self.proc = None
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        for thread in (self.reader, self._stderr_reader):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2)
        self.reader = None
        self._stderr_reader = None

    def restart(self, device=None):
        """Kill any wedged/dead llama-cli process and start a clean one reusing temp dir."""
        self._close_proc()
        if device is not None:
            self.device = device
        self._start()

    def __enter__(self):
        try:
            self._start()
        except Exception:
            self.close()
            raise
        return self

    def close(self):
        self._close_proc()
        if self.temp is not None:
            try:
                self.temp.cleanup()
            except OSError:
                pass
            self.temp = None

    def _tail_diag(self):
        if not self._stderr_lines:
            return ""
        return " | " + " / ".join(list(self._stderr_lines)[-3:])

    def decode(self, samples, prompt="", timeout=100):
        if len(samples) == 0:
            return "", ""
        if not self.is_alive():
            raise EngineError("双语模型进程已退出" + self._tail_diag())
        try:
            with wave.open(str(Path(self.temp.name) / "speech.wav"), "wb") as wav:
                wav.setparams((1, 2, RATE, 0, "NONE", ""))
                wav.writeframes((samples * 32768).clip(-32768, 32767).astype("<i2").tobytes())
        except OSError as exc:
            raise EngineError(f"写入临时音频失败：{exc}") from exc
        hint = re.sub(r"[\r\n]+", " ", prompt or "").strip()[:80] or " "
        try:
            self.proc.stdin.write(f"/audio speech.wav\n{hint}\n/clear\n".encode("utf-8"))
            self.proc.stdin.flush()
        except OSError as exc:
            self._close_proc()
            raise EngineError("双语模型通信中断" + self._tail_diag()) from exc
        try:
            response = self.answers.get(timeout=timeout)
        except Empty as exc:
            # Always kill a timed-out process so a late reply can never desync subsequent segments.
            self._close_proc()
            raise EngineError("双语模型超时" + self._tail_diag()) from exc
        if not response or "Loaded media" not in response:
            self._close_proc()
            raise EngineError("双语模型未正确读取音频" + self._tail_diag())
        if "[End thinking]" not in response:
            return "", ""
        header, text = response.split("[End thinking]", 1)
        lang = re.search(r"language\s+(\w+)", header.split("[Start thinking]")[-1])
        text = text.rsplit("> Chat history cleared.", 1)[0].strip()
        text = re.sub(r"`([A-Za-z0-9_./:+-]+)`", r"\1", text)
        if re.search(r"(.{3,32})\1{6,}", text):
            raise RepetitionError("双语识别出现异常重复", text, lang[1] if lang else "")
        return text, lang[1] if lang else ""

    def __exit__(self, *args):
        self.close()


def extract_title_terms(title):
    """Extract only high-signal English acronyms / CamelCase / product terms from title."""
    if not title:
        return ""
    text = str(title)[:160]
    found = []
    seen = set()
    for match in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9+-]{1,24})(?![A-Za-z0-9])", text):
        token = match.group(1)
        low = token.lower()
        if low in _TITLE_EN_STOP or re.fullmatch(r"p\d+|v\d+|ep\d+|\d+k|\d+p", low):
            continue
        is_acronym = token.isupper() and 2 <= len(token) <= 8
        is_camel = any(c.isupper() for c in token[1:]) and any(c.islower() for c in token)
        is_alnum = any(c.isdigit() for c in token) and any(c.isalpha() for c in token)
        is_cap = token[0].isupper() and len(token) >= 5
        if is_acronym or is_camel or is_alnum or is_cap:
            if low not in seen:
                seen.add(low)
                found.append(token)
        if len(found) >= 6:
            break
    return " ".join(found)[:64]


def check_mixed_pass(engine, clip, original, probes):
    """A long window can translate speech even when the source switches languages."""
    from collections import Counter
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    def han(s):
        return "".join(re.findall("[一-鿿]", s))

    def pairs(s):
        return Counter(zip(s, s[1:]))

    # Repeated prompts may be split into fragments by aggressive segmentation.
    # Keep the original insertion strategy if only one distinct phrase is heard.
    evidence = [pairs(p) for p in set(map(han, probes)) if len(p) >= 4]
    if len(evidence) < 2 or len(clip) < 6 * RATE:
        return None
    regions = get_speech_timestamps(clip, VadOptions(
        min_silence_duration_ms=200, max_speech_duration_s=6, speech_pad_ms=200))
    if len(regions) < 2:
        return None
    parts = []
    for region in regions:
        part, _ = engine.decode(clip[region["start"]:region["end"]])
        if not part:
            return None
        parts.append(part)
    candidate = " ".join(parts)
    chinese = han(candidate)
    if len(chinese) < len(han(original)) + 8:
        return None
    # Require independent short-window support and preserve English anchors.
    supported = pairs(chinese)
    if sum(sum((e & supported).values()) >= 2 for e in evidence) < 2:
        return None

    def english(s):
        return set(re.findall("[a-z]{3,}", s.lower()))

    terms = english(candidate)
    if len(terms & english(original)) < max(2, len(terms) * 0.4):
        return None
    return candidate


def recover_switches(engine, clip, text, bilingual_hint=True):
    """Cross-check English spans for brief Mandarin interruptions."""
    import difflib
    words = list(re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?", text))
    if len(words) < 4 or len(clip) < 4 * RATE:
        return text
    tokens = [m.group().lower() for m in words]
    inserts = {}
    previous = []
    probes = []
    source = text
    appended_tail = ""

    # Keep 2s stride (3s window = 1s overlap) so brief Mandarin interruptions are never skipped.
    step = 2 * RATE
    for offset in range(0, len(clip) - 2 * RATE, step):
        try:
            part, language = engine.decode(clip[offset:offset + 3 * RATE])
        except RepetitionError:
            previous = []
            continue
        probes.append(part)
        match = re.match(r"^[\W]*([一-鿿]{4,16})(?![一-鿿])", part)
        if match and language == "Chinese":
            phrase = match[1]
            if not offset:
                pos = 0
            else:
                anchor = difflib.SequenceMatcher(None, previous, tokens, autojunk=False).find_longest_match()
                if anchor.size < 2:
                    previous = []
                    continue
                pos = anchor.b + anchor.size
            left = words[pos - 1].end() if pos else 0
            right = words[pos].start() if pos < len(words) else len(source)
            if not re.search("[一-鿿]", source[left:right]) and phrase not in source[max(0, left - 5):right + 5]:
                inserts[right] = phrase
                # A language switch can also truncate the last English clause.
                if right == len(source) and len(clip) - offset > 3 * RATE and not appended_tail:
                    try:
                        tail, tag = engine.decode(clip[offset + 2 * RATE:])
                    except RepetitionError:
                        tail, tag = "", ""
                    extra = re.findall("[a-z]+", tail.lower())
                    if (tag == "English" and len(extra) >= 2 and
                            not set(extra).intersection(tokens[-5:]) and
                            not re.search("[一-鿿]", tail)):
                        appended_tail = tail
        previous = re.findall(r"[a-z]+(?:'[a-z]+)?", part.lower())
    try:
        revised = check_mixed_pass(engine, clip, source, probes)
    except RepetitionError:
        return source
    if revised:
        return revised
    out = source
    for at, phrase in sorted(inserts.items(), reverse=True):
        out = out[:at].rstrip() + " " + phrase + "。" + out[at:]
    if appended_tail:
        out = out.rstrip() + " " + appended_tail
    return out.strip()


def model_names(text, title):
    """Correct an ambiguous spoken acronym only beside the same model number."""
    from transcript_organizer import spoken_numbers
    models = {}
    for name, number in re.findall(r"(?<![A-Za-z])([A-Z]{3,6})[ -]?([0-9]{1,4})(?![0-9])", title[:160]):
        models.setdefault(number, set()).add(name)
    if not models:
        return text

    def sounds(name):
        return re.sub("[AEIOU]", "", name.upper().translate(str.maketrans("CGQZ", "KKKS")))

    def fix(match):
        token, _, digits = match.groups()
        number = next(iter(spoken_numbers(digits)), digits)
        choices = models.get(number, set())
        if len(choices) != 1:
            return match[0]
        wanted = next(iter(choices))
        code = sounds(wanted)
        if (len(code) < 2 or len(token) != len(wanted) or token[0].upper() != wanted[0]
                or sounds(token) != code or (token.isupper() and token != wanted)):
            return match[0]
        return wanted + match[2] + digits

    return re.sub(r"(?<![A-Za-z])([A-Za-z]{3,6})([ -]?)([0-9]+|[零一二三四五六七八九十百千]+)", fix, text)


def _join_spaced_acronyms(text):
    """Join spaced single uppercase letters like 'K G' -> 'KG' in Mandarin/tech context."""
    if not re.search("[一-鿿]", text):
        return text

    def merge(match):
        seq = match.group(1)
        letters = seq.split()
        # Avoid merging English pronoun 'I' or article 'A' unless followed by >=2 single caps.
        if len(letters) == 2 and letters[0] in ("I", "A"):
            return seq
        return "".join(letters)

    return re.sub(r"(?<![A-Za-z])([A-Z](?:[ \t]+[A-Z]){1,4})(?![A-Za-z])", merge, text)


def _restore_title_compounds(text, title):
    """Restore spacing/casing of multi-part proper nouns explicitly present in the title."""
    if not title:
        return text
    compounds = re.findall(r"(?<![A-Za-z])([A-Z][a-z]+[A-Z][A-Za-z0-9]*|[A-Z]{2,}[a-z]+[A-Za-z0-9]*)(?![A-Za-z])", title[:160])
    for term in dict.fromkeys(compounds):
        # Match the exact same letters split by a single space/hyphen (e.g. 'GPU Works' -> 'GPUWorks')
        for split_at in range(2, len(term) - 1):
            left, right = term[:split_at], term[split_at:]
            if right[0].isupper():
                pat = r"(?<![A-Za-z])" + re.escape(left) + r"[ \t-]+" + re.escape(right) + r"(?![A-Za-z])"
                text = re.sub(pat, term, text, flags=re.IGNORECASE)
    return text


def technical_terms(text, title):
    """Preserve word boundaries. Do not treat arbitrary title text as a prompt."""
    known = ("TCP UDP HTTP HTTPS HTML JSON SQL GPU CPU API SDK DNS "
             "SSH TLS NLP ASR OCR PPT LLM MCP VPN USB BCC").split()
    for term in known:
        pattern = r"(?<![A-Za-z])(?:(?i:" + term + r")|" + r"[ \t]+".join(term) + r")(?![A-Za-z])"
        text = re.sub(pattern, term, text, flags=re.ASCII)
    text = _join_spaced_acronyms(text)
    if (re.search(r"(?<![a-z])rag(?![a-z])", title, re.I)
            and re.search(r"大模型|检索增强|知识库|向量库|LLM|MCP", title + " " + text, re.I)):
        text = re.sub(r"(?<![A-Za-z])(?:rag|reg|R A G)(?![A-Za-z])", "RAG", text, flags=re.I)
    if re.search(r"marketing|市场营销|投放|广告活动", text, re.I):
        text = re.sub(r"(?<![a-z])(?:compay|campain|campaing)(?![a-z])", "campaign", text, flags=re.I)
    text = _restore_title_compounds(text, title)
    return model_names(text, title)


def review_isolated_english_tails(engine, whisper_loader, samples, spans, result):
    """Cross-check short isolated English tail windows using left context + independent Whisper."""
    from dataclasses import replace
    from difflib import SequenceMatcher

    def en_words(s):
        return list(re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?", s))

    for i in range(1, len(spans)):
        a, b = spans[i]
        prev_a, prev_b = spans[i - 1]
        if b - a > 6 * RATE or a - prev_b > int(1.5 * RATE):
            continue
        seg = result[i]
        prev_seg = result[i - 1]
        if seg.text.startswith("〔"):
            continue
        words = en_words(seg.text)
        if not (2 <= len(words) <= 12) or len(re.findall("[一-鿿]", seg.text)) > 3:
            continue
        if len(en_words(prev_seg.text)) < 3:
            continue
        left_start = max(prev_a, a - 5 * RATE)
        try:
            ctx_text, _ = engine.decode(samples[left_start:b])
        except (RepetitionError, EngineError):
            continue
        ctx_words = en_words(ctx_text)
        old_toks = [m.group().lower() for m in words]
        ctx_toks = [m.group().lower() for m in ctx_words]
        if len(ctx_toks) < len(old_toks):
            continue
        # Compare tail of left-context decode against isolated window
        tail_words = ctx_words[-len(old_toks):]
        tail_toks = [m.group().lower() for m in tail_words]
        if tail_toks == old_toks:
            continue
        ops = [op for op in SequenceMatcher(None, old_toks, tail_toks, autojunk=False).get_opcodes() if op[0] != "equal"]
        if len(ops) != 1 or ops[0][0] != "replace":
            continue
        _, u, v, l, r = ops[0]
        if not (1 <= v - u <= 3 and 1 <= r - l <= 3):
            continue
        if any(re.search(r"\d", t) for t in old_toks[u:v] + tail_toks[l:r]):
            continue
        if set(old_toks[u:v] + tail_toks[l:r]).intersection({"no", "not", "never", "don't", "can't", "won't"}):
            continue
        # Verify independently with faster-whisper-base on the isolated clip
        try:
            wm = whisper_loader()
            w_segs, info = wm.transcribe(
                samples[a:b], beam_size=5, condition_on_previous_text=False, word_timestamps=True
            )
            if info.language not in ("en", "zh"):
                continue
            w_items = []
            for ws in w_segs:
                for w in (ws.words or []):
                    for tok in re.findall(r"[a-z]+(?:'[a-z]+)?", w.word.lower()):
                        w_items.append((tok, float(getattr(w, "probability", 0.0))))
        except Exception:
            continue
        cand_toks = tail_toks[l:r]
        w_toks = [t for t, _ in w_items]
        matched = False
        for k in range(len(w_toks) - len(cand_toks) + 1):
            if w_toks[k:k + len(cand_toks)] == cand_toks:
                if all(w_items[k + j][1] >= 0.75 for j in range(len(cand_toks))):
                    matched = True
                    break
        if not matched:
            continue
        replacement = ctx_text[tail_words[l].start():tail_words[r - 1].end()]
        start_pos, end_pos = words[u].start(), words[v - 1].end()
        if seg.text[start_pos:end_pos] and seg.text[start_pos].isupper() and replacement[0].islower():
            replacement = replacement[0].upper() + replacement[1:]
        revised = seg.text[:start_pos] + replacement + seg.text[end_pos:]
        if revised != seg.text:
            result[i] = replace(
                seg,
                text=revised,
                original=seg.original or seg.text,
                alternate=seg.alternate or (" ".join(w_toks)),
                note=_append_note(seg.note, "已结合前文与独立模型复核短英文片段，请回听确认"),
            )


def context_review(engine, samples, spans, result, progress=None):
    """Check adjacent mixed spans without collapsing their timestamps."""
    from dataclasses import replace
    from difflib import SequenceMatcher
    from functools import lru_cache
    import numpy as np

    def units(text):
        return list(re.finditer(r"[a-zA-Z]+(?:'[a-zA-Z]+)?|[一-鿿]|\d+", text))

    total_pairs = max(1, len(spans) - 1)
    restarts = 0
    for i, ((a, b), (c, d)) in enumerate(zip(spans, spans[1:])):
        if progress is not None:
            progress(i + 1, total_pairs)
        if d - a > 24 * RATE or c - b > RATE:
            continue
        left, right = result[i:i + 2]
        if left.text.startswith("〔") or right.text.startswith("〔"):
            continue
        combined = left.text + " " + right.text
        if len(re.findall("[一-鿿]", combined)) < 8 or len(re.findall("[a-zA-Z]{3,}", combined)) < 3:
            continue
        # A tiny speed change gives an independent check of clipped dialogue.
        clip = samples[a:d]
        if len(clip) == 0:
            continue
        slower = np.interp(np.arange(0, len(clip), .875), np.arange(len(clip)), clip)
        try:
            slow, _ = engine.decode(slower)
            full, _ = engine.decode(clip)
        except RepetitionError:
            continue
        except EngineError:
            if hasattr(engine, "restart") and restarts < 2:
                try:
                    engine.restart()
                    restarts += 1
                except EngineError:
                    return
                continue
            return
        old = units(combined)
        new = units(full)
        x, y, z = ([m.group().lower() for m in seq] for seq in (old, new, units(slow)))
        alignment = SequenceMatcher(None, x, y, autojunk=False)
        if alignment.ratio() < .84:
            continue
        changes = []

        @lru_cache(None)
        def tail(seconds, rate):
            if len(clip) <= (seconds + 1) * RATE:
                return []
            chunk = clip[-seconds * RATE:]
            try:
                part, _ = engine.decode(np.interp(np.arange(0, len(chunk), rate),
                                                  np.arange(len(chunk)), chunk))
            except (RepetitionError, EngineError):
                return []
            return [m.group().lower() for m in units(part)]

        def occurrences(seq, phrase):
            return sum(seq[j:j + len(phrase)] == phrase for j in range(len(seq) - len(phrase) + 1))

        ops = alignment.get_opcodes()
        for prev, op, after in zip(ops, ops[1:], ops[2:]):
            tag, u, v, l, r = op
            if tag not in ("insert", "replace") or prev[0] != "equal" or after[0] != "equal":
                continue
            if tag == "insert":
                if min(prev[2] - prev[1], after[2] - after[1]) < 2:
                    continue
                # Require the same short utterance in the same position twice.
                if not 2 <= r - l <= 8 or not any(z[j:j + r - l + 4] == y[l - 2:r + 2] for j in range(len(z))):
                    continue
                if any(re.search("[0-9零一二三四五六七八九十百千万]", t) for t in y[l:r]):
                    continue
                phrase = full[new[l].start():new[r - 1].end()]
                # Check a repeated call only when it already occurs elsewhere in the
                # conversation. Both shorter windows must preserve the following words.
                part = y[l:r]
                if (re.fullmatch("[一-鿿]{2,6}", phrase) and not set(phrase).intersection("不没无未别非否勿")
                        and occurrences(x, part) and after[2] - after[1] >= 4
                        and old[u].start() >= len(left.text)):
                    anchor = part * 2 + y[r:r + 4]
                    if (all(occurrences(tail(12, rate), anchor) == 1 for rate in (.875, .94))
                            and occurrences(tail(16, .875), part * 2) == 1):
                        phrase += "。" + phrase
                changes.append((old[u].start(), old[u].start(), phrase + "。"))
            elif (r - l == 1 and v - u <= 3 and re.fullmatch("[a-z]{4,}", y[l])
                  and all(re.fullmatch("[一-鿿]", t) for t in x[u:v])
                  and not set(x[u:v]).intersection("不没无未别非否勿零一二三四五六七八九十百千万")):
                # Restore a spoken English word misheard as Chinese characters.
                if min(prev[2] - prev[1], after[2] - after[1]) < 2:
                    continue
                anchor = y[l - 1:r + 3]
                if y[l] in x or (after[2] - after[1] >= 3 and old[u].start() >= len(left.text)
                                 and occurrences(tail(16, .875), anchor) == 1
                                 and occurrences(tail(20, 1.), anchor) == 1):
                    changes.append((old[u].start(), old[v - 1].end(), new[l].group()))
            elif (min(prev[2] - prev[1], after[2] - after[1]) >= 2
                  and v - u == 1 and r - l == 2 and y[l + 1] == "is" and x[u].endswith("'s")
                  and x[u].startswith(y[l]) and len(y[l]) >= 3
                  and all(re.fullmatch("[a-z]+", t) for t in y[l:r + 2])
                  and occurrences(x[:u], y[l:r + 2]) == 1
                  and occurrences(z, y[l:r + 2]) >= 2):
                # A repeated English quotation may be collapsed into a possessive.
                changes.append((old[u].start(), old[v - 1].end(), full[new[l].start():new[r - 1].end()]))
        for index, segment, offset in ((i, left, 0), (i + 1, right, len(left.text) + 1)):
            revised = segment.text
            for start, stop, phrase in reversed(changes):
                if offset <= start <= stop <= offset + len(segment.text):
                    revised = revised[:start - offset] + phrase + revised[stop - offset:]
            if revised != segment.text:
                result[index] = replace(
                    segment,
                    text=revised,
                    original=segment.original or segment.text,
                    note=_append_note(segment.note, "相邻片段复核有改动，请回听确认"),
                )
