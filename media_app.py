"""Windows desktop interface for the video transcription pipeline."""

import ctypes
from ctypes import wintypes
import io
import os
import queue
from pathlib import Path
import subprocess
import threading
import tkinter as tk
from datetime import timedelta
from tkinter.scrolledtext import ScrolledText
import wave
import transcript_organizer as ai
from tkinter import filedialog, messagebox, ttk

import media_pipeline as mp
from media_pipeline import MediaProcessor, VIDEO_TYPES, local_file, parse_link


BACKGROUND = "#f2f5fa"
CARD = "#ffffff"
NAVY = "#142842"
TEXT = "#18263a"
MUTED = "#4b5e75"
ACCENT = "#2059bc"
ACCENT_HOVER = "#164baf"
LINE = "#d6e0ed"
FONT = "Microsoft YaHei UI"


_WINMM = None
_SND_ASYNC = 0x0001
_SND_NODEFAULT = 0x0002
_SND_MEMORY = 0x0004


def _get_winmm():
    global _WINMM
    if _WINMM is None:
        dll = ctypes.WinDLL("winmm")
        dll.PlaySoundW.argtypes = [wintypes.LPCVOID, wintypes.HMODULE, wintypes.DWORD]
        dll.PlaySoundW.restype = wintypes.BOOL
        _WINMM = dll
    return _WINMM


def _build_wav_bytes(pcm_bytes, sample_rate=16000):
    """Wrap raw 16-bit mono PCM bytes into a valid RIFF WAV with exact chunk sizes."""
    if not pcm_bytes:
        return b""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm_bytes)
    return buf.getvalue()


def _winmm_play_wav(wav_bytes):
    """Play a valid RIFF WAV buffer asynchronously from memory via WinMM (no temp file)."""
    cbuf = ctypes.create_string_buffer(wav_bytes)
    ok = _get_winmm().PlaySoundW(
        ctypes.byref(cbuf), None, _SND_MEMORY | _SND_ASYNC | _SND_NODEFAULT
    )
    if not ok:
        raise RuntimeError("PlaySoundW failed")
    return cbuf


def _winmm_stop_wav():
    if os.name == "nt":
        _get_winmm().PlaySoundW(None, None, 0)


def copied_files(window_handle):
    if os.name != "nt":
        return []

    user = ctypes.WinDLL("user32", use_last_error=True)
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    user.OpenClipboard.argtypes = [wintypes.HWND]
    user.OpenClipboard.restype = wintypes.BOOL
    user.CloseClipboard.restype = wintypes.BOOL
    user.GetClipboardData.argtypes = [wintypes.UINT]
    user.GetClipboardData.restype = wintypes.HANDLE
    shell.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell.DragQueryFileW.restype = wintypes.UINT
    if not user.OpenClipboard(window_handle):
        return []

    try:
        handle = user.GetClipboardData(15)  # CF_HDROP from File Explorer's Copy command
        if not handle:
            return []
        count = shell.DragQueryFileW(handle, 0xFFFFFFFF, None, 0)
        files = []
        for index in range(count):
            length = shell.DragQueryFileW(handle, index, None, 0)
            buffer = ctypes.create_unicode_buffer(length + 1)
            shell.DragQueryFileW(handle, index, buffer, length + 1)
            files.append(buffer.value)
        return files
    finally:
        user.CloseClipboard()


class VideoTranscriber:
    def __init__(self, root, processor=None):
        self.root = root
        self.processor = processor if processor is not None else MediaProcessor()
        self.events = queue.SimpleQueue()
        self.running = False
        self.result = None
        self.path = tk.StringVar(master=root)
        self.output_format = tk.StringVar(master=root, value="txt")
        self.status = tk.StringVar(master=root, value="等待开始")
        root.title("视频转文字")
        self.selected = self.document = None
        self.stop = None
        self._checks_win = None
        self._preview_lock = threading.Lock()
        self._preview_token = 0
        self._preview_proc = None
        self._preview_wav = None
        self._preview_thread = None
        self.note_status = tk.StringVar(root)
        root.minsize(800, 655)
        root.configure(bg=BACKGROUND)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.style_widgets()
        self.build()
        self.root.after(90, self.check_events)

    def style_widgets(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TButton", font=(FONT, 10), padding=(10, 6),
                        background="#edf3fb", foreground=NAVY, bordercolor=LINE)
        style.map("TButton", background=[("active", "#e1edfd")])
        style.configure("Run.TButton", font=(FONT, 11, "bold"), padding=(17, 8),
                        background=ACCENT, foreground="white", bordercolor=ACCENT)
        style.map("Run.TButton", background=[("disabled", "#d9e4f5"), ("active", ACCENT_HOVER)],
                  foreground=[("disabled", MUTED), ("!disabled", "white")])
        style.configure("TNotebook", background=CARD, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", font=(FONT, 10), padding=(15, 7),
                        background="#eaf0f8", foreground=MUTED, bordercolor=LINE)
        style.map("TNotebook.Tab", background=[("selected", "#dbe9ff")],
                  foreground=[("selected", NAVY)])
        style.configure("TRadiobutton", background=CARD, foreground=TEXT, font=(FONT, 10),
                        padding=(3, 3))
        style.map("TRadiobutton", background=[("active", "#f5f8fc")])
        style.configure("TEntry", font=(FONT, 10), padding=5, bordercolor=LINE)
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor="#dfe8f4",
                        borderwidth=0)

    @staticmethod
    def label(parent, text, *, size=10, fg=TEXT, bg=CARD, bold=False):
        return tk.Label(parent, text=text, fg=fg, bg=bg, anchor="w",
                        font=(FONT, size, "bold" if bold else "normal"))

    def panel(self, parent):
        return tk.Frame(parent, background=CARD, highlightbackground=LINE, highlightthickness=1)

    def build(self):
        header = tk.Frame(self.root, bg=NAVY)
        header.pack(fill="x")
        self.settings_button = ttk.Button(header, text="API 设置", command=self.settings)
        self.settings_button.pack(side="right", padx=24)
        self.label(header, "视频转文字", size=18, fg=CARD, bg=NAVY, bold=True).pack(
            fill="x", padx=25, pady=(15, 1))
        self.label(header, "抖音、B 站与本地视频", fg="#c8d8ed", bg=NAVY).pack(
            fill="x", padx=26, pady=(0, 14))

        body = tk.Frame(self.root, bg=BACKGROUND)
        body.pack(fill="both", expand=True, padx=24, pady=15)
        folders = self.panel(body)
        folders.pack(side="right", fill="y", padx=(14, 0))
        work = tk.Frame(body, bg=BACKGROUND)
        work.pack(side="left", fill="both", expand=True)
        inputs = self.panel(work)
        inputs.pack(fill="x", pady=(0, 11))

        title_row = tk.Frame(inputs, bg=CARD)
        title_row.pack(fill="x", padx=15, pady=(8, 0))
        self.label(title_row, "视频转文字", size=12, bold=True).pack(side="left")
        self.mode = tk.StringVar(self.root, "通用精听")
        self.mode_badge = self.label(title_row, "通用精听 · 中英双语与画面核验", fg=ACCENT, size=9, bold=True)
        self.mode_badge.pack(side="right")
        self.tabs = ttk.Notebook(inputs)
        self.tabs.pack(fill="x", padx=14, pady=(12, 0))
        self.link_tab = tk.Frame(self.tabs, bg=CARD, padx=2, pady=6)
        self.file_tab = tk.Frame(self.tabs, bg=CARD, padx=2, pady=6)
        self.tabs.add(self.link_tab, text="视频链接")
        self.tabs.add(self.file_tab, text="本地视频")
        self.label(self.link_tab, "粘贴视频链接或整段分享文案", fg=MUTED).pack(
            fill="x", pady=(0, 5))
        self.link_input = tk.Text(self.link_tab, width=48, height=3, wrap="word", font=(FONT, 10),
                                  fg=TEXT, bg="#fbfdff", relief="flat", padx=8, pady=5,
                                  highlightbackground=LINE, highlightthickness=1,
                                  highlightcolor=ACCENT, undo=True)
        self.link_input.pack(fill="x")

        self.label(self.file_tab, "在资源管理器复制一个视频，回到这里按 Ctrl+V", fg=MUTED).pack(
            fill="x", pady=(0, 7))
        file_row = tk.Frame(self.file_tab, bg=CARD)
        file_row.pack(fill="x", pady=(0, 9))
        self.file_input = ttk.Entry(file_row, textvariable=self.path, font=(FONT, 10))
        self.file_input.pack(side="left", fill="x", expand=True, padx=(0, 7))
        self.file_input.bind("<Control-v>", self.paste_file)
        ttk.Button(file_row, text="粘贴文件", command=self.paste_file).pack(side="left", padx=(0, 6))
        ttk.Button(file_row, text="选择文件…", command=self.browse_file).pack(side="left")

        actions = tk.Frame(inputs, bg=CARD)
        actions.pack(fill="x", padx=15, pady=(4, 11))
        self.label(actions, "文字格式", bold=True).pack(side="left", padx=(0, 7))
        ttk.Radiobutton(actions, text="TXT", variable=self.output_format, value="txt").pack(side="left")
        ttk.Radiobutton(actions, text="Markdown（带时间点）", variable=self.output_format, value="md").pack(side="left")
        self.start_button = ttk.Button(actions, text="开始处理", style="Run.TButton", command=self.begin)
        self.start_button.pack(side="right")

        self.label(folders, "文件保存位置", size=12, bold=True).pack(fill="x", padx=15, pady=(12, 5))
        paths = self.processor.folders
        self.folder_buttons = {}
        for target, description in (
            (paths.videos, "原视频或副本"),
            (paths.audio, "MP3"),
            (paths.text, "TXT / MD"),
            (paths.docs, "Word"),
        ):
            row = tk.Frame(folders, bg=CARD)
            row.pack(fill="x", padx=15, pady=5, expand=True)
            button = ttk.Button(row, text=f"打开{target.name}文件夹",
                                command=lambda path=target: self.open_folder(path))
            button.pack(fill="x")
            self.folder_buttons[target.name] = button
            self.label(row, f"{paths.root.name} / {target.name}  ·  {description}",
                       size=9, fg=MUTED).pack(fill="x", pady=(3, 0))
        root_label = self.label(work, str(paths.root), size=9, fg=MUTED)
        root_label.configure(wraplength=440, justify="left", bg=BACKGROUND)
        root_label.pack(side="bottom", fill="x", pady=(8, 0))

        footer = self.panel(work)
        footer.pack(fill="x")
        status_row = tk.Frame(footer, bg=CARD)
        status_row.pack(fill="x", padx=15, pady=(8, 5))
        self.open_result = ttk.Button(status_row, text="查看本次文字稿", command=self.open_transcript, state="disabled")
        self.open_result.pack(side="right")
        self.check_numbers = ttk.Button(status_row, command=self.show_number_checks)
        tk.Label(status_row, textvariable=self.status, fg=TEXT, bg=CARD, font=(FONT, 10),
                 anchor="w").pack(side="left", fill="x", expand=True)
        self.progress = ttk.Progressbar(footer, maximum=100)
        self.progress.pack(fill="x", padx=15, pady=(0, 10))

        panel = self.panel(work)
        panel.pack(fill="x", pady=(10, 0))
        heading = tk.Frame(panel, bg=CARD)
        heading.pack(fill="x", padx=15, pady=(8, 4))
        self.label(heading, "AI 智能整理", bold=True, size=12).pack(side="left")
        self.label(heading, "DeepSeek", fg=ACCENT, bold=True).pack(side="right")
        files = tk.Frame(panel, bg=CARD)
        files.pack(fill="x", padx=15, pady=4)
        self.pick = ttk.Button(files, text="选择已有文字稿…", command=self.pick_text)
        self.pick.pack(side="right")
        self.filename = self.label(files, "未选择文字稿（TXT / MD）", fg=MUTED)
        self.filename.configure(width=1)
        self.filename.pack(side="left", fill="x", expand=True)
        self.filename.bind("<Configure>", self.fit_filename)
        bar = tk.Frame(panel, bg=CARD)
        bar.pack(fill="x", padx=15, pady=4)
        self.organize = ttk.Button(bar, text="一键整理重点", style="Run.TButton",
                                   command=self.begin_notes, state="disabled")
        self.organize.pack(side="left")
        self.view_word = ttk.Button(bar, text="查看 Word 文档", command=self.open_word, state="disabled")
        self.view_word.pack(side="left", padx=8)
        self.cancel = ttk.Button(bar, text="取消整理", command=self.cancel_notes)
        self.note_progress = ttk.Progressbar(panel, maximum=100)
        self.note_label = self.label(panel, "", fg=MUTED, size=9)
        self.note_label.configure(textvariable=self.note_status, justify="left", wraplength=440)
        self.note_label.pack(fill="x", padx=15, pady=(3, 8))
        self.hint()
        self.tabs.bind("<<NotebookTabChanged>>", self.focus_input)
        self.root.bind("<Control-v>", self.paste_when_file_tab)
        self.root.bind("<Control-Return>", lambda _: self.begin())
        self.link_input.focus_set()

    def hint(self):
        self.note_status.set("点击整理后，DeepSeek 将提炼并复审文字稿，多次调用按用量计费。")

    def fit_filename(self, event=None):
        if not self.selected:
            self.filename.configure(text="未选择文字稿（TXT / MD）")
            return
        name = self.selected.name
        width = self.filename.winfo_width() - 10
        measure = lambda text: self.root.tk.call("font", "measure", self.filename.cget("font"), text)
        if width > 10 and measure(name) > width:
            n = len(name) // 2
            while n > 1 and measure(name[:n] + "…" + name[-n:]) > width:
                n -= 1
            name = name[:n] + "…" + name[-n:]
        self.filename.configure(text=name)

    def choose(self, path):
        self.selected = path
        self.document = None
        self.fit_filename()
        self.view_word.state(["disabled"])
        self.organize.state(["!disabled" if path else "disabled"])
        self.hint()

    def pick_text(self):
        directory = self.processor.folders.text
        file = filedialog.askopenfilename(parent=self.root, title="选择已有文字稿",
                    initialdir=str(directory), filetypes=[("文字稿", "*.txt *.md")])
        if file:
            path = Path(file)
            try:
                ai.load_text(path)
            except (OSError, ValueError) as error:
                messagebox.showinfo("检查文字稿", str(error), parent=self.root)
                return
            self.choose(path)

    def settings(self):
        try:
            old = ai.load_settings()
        except ValueError as error:
            messagebox.showinfo("API 设置", str(error), parent=self.root)
            old = ai.Settings()
        win = tk.Toplevel(self.root, bg=CARD)
        win.title("DeepSeek API 设置")
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()
        fields = []
        for title, value, mask in (("API Key（仅当前 Windows 用户可解密）", old.key, True),
                                   ("API 地址（仅限 DeepSeek 官方）", old.base, False),
                                   ("模型", old.model, False)):
            self.label(win, title, bold=True).pack(fill="x", padx=20, pady=(12, 4))
            if title == "模型":
                entry = ttk.Combobox(win, values=["deepseek-flash", "deepseek-v4-pro"], width=43)
            else:
                entry = ttk.Entry(win, width=46, show="*" if mask else "")
            entry.insert(0, value)
            entry.pack(fill="x", padx=20)
            fields.append(entry)
        appendix = tk.BooleanVar(win, old.appendix)
        tk.Checkbutton(win, text="在 Word 文末附上 AI 清洗稿（用量增加）", bg=CARD,
                       variable=appendix, font=(FONT, 10)).pack(anchor="w", padx=16, pady=12)
        def save():
            try:
                ai.save_settings(ai.Settings(*(e.get().strip() for e in fields), appendix.get()))
            except ValueError as error:
                messagebox.showinfo("检查设置", str(error), parent=win)
                return
            except Exception:
                messagebox.showerror("保存失败", "请检查配置文件权限和 Windows 用户环境。", parent=win)
                return
            win.destroy()
            self.hint()
        buttons = tk.Frame(win, bg=CARD)
        buttons.pack(fill="x", padx=20, pady=(0, 16))
        ttk.Button(buttons, text="保存设置", command=save).pack(side="right")
        ttk.Button(buttons, text="取消", command=win.destroy).pack(side="right", padx=10)
        win.bind("<Escape>", lambda e: win.destroy())
        fields[0].focus_set()
        self.root.wait_window(win)

    def begin_notes(self):
        if self.running or not self.selected:
            return
        try:
            config = ai.load_settings()
            config.validate()
        except ValueError as error:
            messagebox.showinfo("需要 API 设置", str(error), parent=self.root)
            self.settings()
            return
        self.running = True
        self.stop = threading.Event()
        self.document = None
        for button in (self.organize, self.pick, self.start_button, self.settings_button, self.view_word):
            button.state(["disabled"])
        self.cancel.state(["!disabled"])
        self.cancel.pack(side="right")
        self.note_progress.configure(value=0)
        self.note_progress.pack(before=self.note_label, fill="x", padx=15)
        self.note_status.set("正在读取文字稿…")
        threading.Thread(target=self.run_notes, args=(self.selected, config, self.stop), daemon=True).start()

    def run_notes(self, path, config, stop):
        def progress(text, pct):
            self.events.put(("notes_progress", (text, pct)))
        try:
            result = ai.organize(path, self.processor.folders.docs, config, stop, progress)
            self.events.put(("notes_done", result))
        except ai.Cancelled:
            self.events.put(("notes_cancel", None))
        except (ValueError, RuntimeError) as error:
            self.events.put(("notes_failed", str(error)))
        except Exception:
            self.events.put(("notes_failed", "请检查文字稿、Word 组件和重点文档目录的写入权限。"))

    def cancel_notes(self):
        if self.stop:
            self.stop.set()
            getattr(ai, "abort_active_requests", lambda: None)()
            self.cancel.state(["disabled"])
            self.note_status.set("正在取消，等待当前请求结束…")

    def handle_notes(self, kind, data):
        if kind == "notes_progress":
            if self.stop and not self.stop.is_set():
                msg, pct = data
                self.note_status.set(f"{msg}  {pct}%")
                self.note_progress.configure(value=pct)
            return
        self.running = False
        self.stop = None
        self.cancel.pack_forget()
        self.note_progress.pack_forget()
        for button in (self.organize, self.pick, self.start_button, self.settings_button):
            button.state(["!disabled"])
        if kind == "notes_done":
            self.document = data
            self.view_word.state(["!disabled"])
            self.note_status.set("AI 复审完成，已保存至重点文档文件夹。")
        elif kind == "notes_cancel":
            self.note_status.set("已取消，原稿保留。已提交的请求可能计费。")
        else:
            self.hint()
            messagebox.showerror("整理失败", data, parent=self.root)

    def open_word(self):
        if self.document:
            try:
                os.startfile(str(self.document))
            except OSError:
                messagebox.showerror("打开失败", "请检查文档是否存在及 Word 或 WPS 文件关联。", parent=self.root)

    def focus_input(self, _event):
        if self.tabs.index(self.tabs.select()) == 0:
            self.link_input.focus_set()
        else:
            self.file_input.focus_set()

    def browse_file(self):
        file = filedialog.askopenfilename(parent=self.root, title="选择一个视频文件",
                                          filetypes=[("视频文件", VIDEO_TYPES), ("所有文件", "*.*")])
        if file:
            self.path.set(file)

    def paste_file(self, _event=None):
        paths = copied_files(self.root.winfo_id())
        if len(paths) > 1:
            messagebox.showinfo("请选择一个视频", "请每次复制一个视频文件。", parent=self.root)
            return "break"
        try:
            value = paths[0] if paths else self.root.clipboard_get()
            self.path.set(local_file(value).value)
        except (tk.TclError, ValueError, OSError):
            messagebox.showinfo("还没有视频文件", "在资源管理器复制一个视频，或点「选择文件」。",
                                parent=self.root)
        return "break"

    def paste_when_file_tab(self, event):
        if self.tabs.index(self.tabs.select()) == 1:
            return self.paste_file(event)
        return None

    def begin(self):
        if self.running:
            return
        try:
            if self.tabs.index(self.tabs.select()) == 0:
                source = parse_link(self.link_input.get("1.0", "end"))
            else:
                source = local_file(self.path.get())
        except (ValueError, OSError) as error:
            messagebox.showinfo("检查输入", str(error), parent=self.root)
            return

        self.running = True
        self.result = None
        self.stop_preview()
        if self._checks_win is not None:
            try:
                if self._checks_win.winfo_exists():
                    self._checks_win.destroy()
            except tk.TclError:
                pass
            self._checks_win = None
        self.pick.state(["disabled"])
        self.organize.state(["disabled"])
        self.view_word.state(["disabled"])
        self.start_button.state(["disabled"])
        self.open_result.state(["disabled"])
        self.settings_button.state(["disabled"])
        self.check_numbers.pack_forget()
        self.show_status("正在准备", None)
        self.processor.exam_mode = False
        self.processor.general_mode = True
        threading.Thread(target=self.run_job, args=(source, self.output_format.get()), daemon=True).start()

    def run_job(self, source, output_format):
        try:
            result = self.processor.process(source, output_format,
                                            lambda text, percent: self.events.put(("status", (text, percent))))
            self.events.put(("completed", result))
        except Exception as error:
            self.events.put(("failed", str(error)))

    def check_events(self):
        try:
            while True:
                try:
                    kind, data = self.events.get_nowait()
                except queue.Empty:
                    break
                if kind.startswith("notes_"):
                    self.handle_notes(kind, data)
                    continue
                if kind == "status":
                    self.show_status(*data)
                    continue
                if kind == "preview_status":
                    var, msg = data
                    try:
                        if var is not None:
                            var.set(msg)
                    except tk.TclError:
                        pass
                    continue
                if kind == "preview_error":
                    parent = self._checks_win if (self._checks_win and self._checks_win.winfo_exists()) else self.root
                    messagebox.showinfo("无法试听", data, parent=parent)
                    continue

                self.running = False
                self.start_button.state(["!disabled"])
                self.pick.state(["!disabled"])
                self.settings_button.state(["!disabled"])
                if self.selected:
                    self.organize.state(["!disabled"])
                if kind == "completed":
                    self.choose(data.text if data.has_speech else None)
                    self.result = data
                    self.open_result.state(["!disabled"])
                    if data.number_checks:
                        self.check_numbers.configure(text=f"回听核对（{len(data.number_checks)}段）")
                        self.check_numbers.pack(side="right", before=self.open_result, padx=5)
                    self.show_status("处理完成，已保存视频、音频和文字" if data.has_speech
                                     else "处理完成，未识别到语音", 100)
                else:
                    if self.document:
                        self.view_word.state(["!disabled"])
                    self.show_status("处理失败，请查看提示", 0)
                    messagebox.showerror("处理失败", data[:1600], parent=self.root)
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(90, self.check_events)
            except tk.TclError:
                pass

    def show_status(self, text, percent):
        text = text.replace("正在本地转写", "正在本地识别")
        self.status.set(f"{text}  {percent}%" if percent is not None and 0 < percent < 100 else text)
        if percent is None:
            if str(self.progress["mode"]) != "indeterminate":
                self.progress.configure(mode="indeterminate", value=0)
                self.progress.start(13)
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=percent)

    def open_folder(self, folder: Path):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except OSError as error:
            messagebox.showerror("无法打开文件夹", str(error), parent=self.root)

    def stop_preview(self):
        with self._preview_lock:
            self._preview_token += 1
            proc = self._preview_proc
            self._preview_proc = None
            if os.name == "nt":
                try:
                    _winmm_stop_wav()
                except Exception:
                    pass
            self._preview_wav = None
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

    def play_clip(self, audio_path, start_sec, status_var=None, end=None):
        self.stop_preview()
        parent = self._checks_win if (self._checks_win and self._checks_win.winfo_exists()) else self.root
        if os.name != "nt":
            messagebox.showinfo("暂不支持试听", "内置片段试听仅支持 Windows 环境。", parent=parent)
            return
        source = Path(audio_path) if audio_path else None
        if not source or not source.is_file():
            messagebox.showinfo("无法试听", "未找到本次音频文件，可能已被移动或删除。", parent=parent)
            return
        ffmpeg = getattr(self.processor, "ffmpeg", None)
        if not ffmpeg or not Path(ffmpeg).is_file():
            messagebox.showinfo("无法试听", "未找到内置 ffmpeg 组件，请点击「打开本次音频」播放。", parent=parent)
            return
        with self._preview_lock:
            token = self._preview_token
        clip_start = max(0.0, float(start_sec) - 1.0)
        if end is not None and float(end) > float(start_sec):
            duration = max(5.0, min(25.0, float(end) + 1.0 - clip_start))
        else:
            duration = max(5.0, min(25.0, float(start_sec) + 14.0 - clip_start))
        stamp = str(timedelta(seconds=int(start_sec)))
        if status_var is not None:
            try:
                status_var.set(f"正在加载 {stamp} 附近片段…")
            except tk.TclError:
                pass

        def _worker():
            cmd = [
                str(ffmpeg), "-nostdin", "-hide_banner", "-v", "error",
                "-ss", f"{clip_start:.3f}", "-i", str(source),
                "-t", f"{duration:.3f}", "-vn", "-ac", "1", "-ar", "16000",
                "-f", "s16le", "pipe:1",
            ]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = None
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        creationflags=flags)
                with self._preview_lock:
                    if self._preview_token != token:
                        proc.kill()
                        return
                    self._preview_proc = proc
                pcm_bytes, _ = proc.communicate(timeout=20)
            except Exception:
                if proc is not None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                with self._preview_lock:
                    if self._preview_token != token:
                        return
                self.events.put(("preview_status", (status_var, "")))
                self.events.put(("preview_error", "截取试听片段失败，请尝试点击「打开本次音频」。"))
                return
            finally:
                with self._preview_lock:
                    if self._preview_proc is proc:
                        self._preview_proc = None

            with self._preview_lock:
                if self._preview_token != token:
                    return
                if proc.returncode != 0 or not pcm_bytes:
                    self.events.put(("preview_status", (status_var, "")))
                    self.events.put(("preview_error", "无法解码该时间段的音频，请点击「打开本次音频」回听。"))
                    return
                wav_bytes = pcm_bytes if pcm_bytes.startswith(b"RIFF") else _build_wav_bytes(pcm_bytes)
                try:
                    self._preview_wav = _winmm_play_wav(wav_bytes)
                except Exception:
                    self._preview_wav = None
                    self.events.put(("preview_status", (status_var, "")))
                    self.events.put(("preview_error", "无法调用系统音频播放，请点击「打开本次音频」。"))
                    return
            self.events.put(("preview_status", (status_var, f"正在试听 {stamp} 附近片段（点击「停止试听」可静音）")))

        thread = threading.Thread(target=_worker, daemon=True)
        self._preview_thread = thread
        thread.start()

    def show_number_checks(self):
        if not self.result or not self.result.number_checks:
            return
        label = "回听核对"
        win = self._checks_win
        if win is not None and win.winfo_exists():
            self.stop_preview()
            for child in win.winfo_children():
                child.destroy()
            win.lift()
            win.focus_set()
        else:
            win = tk.Toplevel(self.root)
            self._checks_win = win

            def _on_close():
                self.stop_preview()
                if self._checks_win is win:
                    self._checks_win = None
                try:
                    win.destroy()
                except tk.TclError:
                    pass

            def _on_destroy(event):
                if event.widget is win:
                    self.stop_preview()
                    if self._checks_win is win:
                        self._checks_win = None

            win.protocol("WM_DELETE_WINDOW", _on_close)
            win.bind("<Destroy>", _on_destroy)

        win.title(label + " · " + self.result.text.name)
        tk.Label(win, text="请按时间回听以下片段，核对语言切换、人名和数字。",
                 font=(FONT, 10), pady=10).pack(anchor="w", padx=14)
        preview_status = tk.StringVar(master=win, value="")
        source = self.result.audio
        view = ScrolledText(win, wrap="word", font=(FONT, 11), width=68, height=19,
                            padx=14, pady=8, spacing2=3)
        view.pack(fill="both", expand=True)
        view.tag_configure("stamp", foreground=ACCENT, font=(FONT, 11, "bold"))
        for s in self.result.number_checks:
            view.insert("end", str(timedelta(seconds=int(s.start))) + "  ", "stamp")
            play_btn = ttk.Button(
                view, text="▶ 试听本段",
                command=lambda sec=s.start, end=getattr(s, "end", None): self.play_clip(source, sec, preview_status, end),
            )
            view.window_create("end", window=play_btn)
            view.insert("end", "\n")
            view.insert("end", (s.note or "数字不一致") + "\n")
            view.insert("end", f"文字稿　{s.text}\n对照稿　{s.alternate or '无独立对照，请回听原音'}\n")
            if s.original:
                view.insert("end", f"调整前　{s.original}\n")
            view.insert("end", "\n")
        view.configure(state="disabled")
        tk.Label(win, textvariable=preview_status, fg=MUTED, font=(FONT, 9)).pack(anchor="w", padx=14, pady=(6, 0))

        def open_audio():
            try:
                if not source or not Path(source).is_file():
                    raise FileNotFoundError("音频文件不存在")
                os.startfile(str(source))
            except OSError:
                messagebox.showerror("无法打开音频", "请检查本次音频文件是否存在及系统默认播放器设置。", parent=win)

        def stop_audio():
            self.stop_preview()
            preview_status.set("已停止试听")

        bar = tk.Frame(win)
        bar.pack(pady=10)
        ttk.Button(bar, text="停止试听", command=stop_audio).pack(side="left", padx=(0, 10))
        ttk.Button(bar, text="打开本次音频", command=open_audio).pack(side="left")

    def open_transcript(self):
        if self.result:
            try:
                subprocess.Popen(["notepad.exe", str(self.result.text)])
            except OSError as error:
                messagebox.showerror("无法打开文字稿", str(error), parent=self.root)

    def close(self):
        if self.running and not messagebox.askyesno("正在处理", "关闭窗口会中断当前处理。要关闭吗？",
                                                   parent=self.root):
            return
        if self.stop:
            self.stop.set()
        try:
            getattr(self.processor, "cancel", lambda: None)()
        except Exception:
            pass
        self.stop_preview()
        self.root.destroy()


def main():
    getattr(mp, "disable_blocking_wmi", lambda: None)()
    root = tk.Tk()
    VideoTranscriber(root)
    root.update_idletasks()
    width = max(880, root.winfo_reqwidth())
    height = max(690, root.winfo_reqheight() + 18)
    root.minsize(max(800, root.winfo_reqwidth()), height)
    left = max(0, (root.winfo_screenwidth() - width) // 2)
    top = max(0, (root.winfo_screenheight() - height) // 2)
    root.geometry(f"{width}x{height}+{left}+{top}")
    root.mainloop()


if __name__ == "__main__":
    main()

