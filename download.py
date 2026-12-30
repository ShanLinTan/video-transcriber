"""Download public Douyin videos and extract MP3s with the local tools."""

from pathlib import Path
import re
import shutil
import sys


ROOT = Path(__file__).resolve().parent


def _find_ffmpeg_bin():
    candidates = [
        ROOT / "tools" / "ffmpeg-9.0.2-essentials_build" / "bin",
        ROOT / "tools" / "ffmpeg" / "bin",
        ROOT / "tools" / "bin",
    ]
    tools_dir = ROOT / "tools"
    if tools_dir.is_dir():
        for entry in sorted(tools_dir.glob("ffmpeg*")):
            candidates.append(entry / "bin")
    for folder in candidates:
        if (folder / "ffmpeg.exe").is_file() and (folder / "ffprobe.exe").is_file():
            return folder
    which_ffmpeg = shutil.which("ffmpeg")
    if which_ffmpeg:
        return Path(which_ffmpeg).resolve().parent
    return ROOT / "tools" / "ffmpeg" / "bin"


FFMPEG_BIN = _find_ffmpeg_bin()
VIDEO_LINK = re.compile(
    r"https://(?:v\.douyin\.com/(?P<short>[A-Za-z0-9]+)/?"
    r"|www\.douyin\.com/video/(?P<video>[0-9]+)/?)(?![A-Za-z0-9_/%.-])"
)


def main():
    import douyin_dl
    from playwright.sync_api import Error as BrowserError

    douyin_dl.FFMPEG = str(FFMPEG_BIN / "ffmpeg.exe")
    douyin_dl.FFPROBE = str(FFMPEG_BIN / "ffprobe.exe")
    links = sys.argv[1:]
    if not links:
        try:
            links = [input("粘贴抖音视频链接后按回车：")]
        except (EOFError, KeyboardInterrupt):
            return 1

    status = 0
    for text in links:
        match = VIDEO_LINK.search(text)
        if not match:
            print("请输入抖音视频短链或视频页链接。", file=sys.stderr)
            status = 1
            continue

        video_key = match["short"] or match["video"]
        output = ROOT / "downloads" / video_key
        try:
            result = douyin_dl.run(match[0], str(output), no_transcribe=True)
        except (BrowserError, OSError) as error:
            print(f"下载失败：{error}", file=sys.stderr)
            status = 1
            continue

        if not result["ok"]:
            print(f"下载失败：{result['error']}", file=sys.stderr)
            status = 1
            continue

        media = result["results"][0]
        print(f"MP4: {media['file']}")
        if media["mp3"]:
            print(f"MP3: {media['mp3']}")
        else:
            print("视频已保存，未能提取 MP3。", file=sys.stderr)
            status = 1

    return status


if __name__ == "__main__":
    sys.exit(main())
