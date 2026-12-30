"""Render native editable Word notes, publishing only complete files."""
from datetime import datetime
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

NAVY = "142842"
BLUE = "2059BC"
MAX_SAFE_PATH = 240
XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def clean_xml_text(s):
    """Strip XML 1.0 illegal control characters so python-docx/lxml never raises ValueError."""
    if s is None:
        return ""
    if not isinstance(s, str):
        s = str(s)
    return XML_ILLEGAL.sub("", s)


def _heading_text(s):
    """Collapse line breaks inside headings so Word's Navigation Pane stays single-line."""
    return re.sub(r"[\r\n]+", " ", clean_xml_text(s)).strip()


def _build_dest_name(folder: Path, raw_stem: str, index: int, max_path: int = MAX_SAFE_PATH) -> str:
    """Build a .docx filename whose full path (including .tmp headroom) stays within max_path."""
    dir_len = len(str(folder.resolve())) + 1
    collision = "" if index == 1 else f" ({index})"
    ext = ".docx"
    tmp_headroom = 4  # reserve room for ".tmp"
    budget = max_path - dir_len - len(collision) - len(ext) - tmp_headroom
    clean_stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", clean_xml_text(raw_stem)).strip(" .") or "文档"
    for suffix in ("_重点整理_复审版", "_整理", ""):
        stem_len = budget - len(suffix)
        if stem_len >= 1:
            part = clean_stem[:stem_len].rstrip(" .") or "文"
            return part + suffix + collision + ext
    return "d" + collision + ext


def _create_temp_file(folder: Path, max_path: int = MAX_SAFE_PATH) -> Path:
    """Create a temporary file in folder while respecting Windows path length limits."""
    dir_len = len(str(folder.resolve())) + 1
    if dir_len + 13 <= max_path:
        with NamedTemporaryFile(dir=folder, prefix="t", suffix=".tmp", delete=False) as f:
            return Path(f.name)
    for _ in range(100):
        candidate = folder / f"t{uuid4().hex[:4]}.tmp"
        try:
            with open(candidate, "xb"):
                pass
            return candidate
        except FileExistsError:
            continue
    raise OSError("无法在目标目录创建临时文件。")


def tag(name, **attrs):
    el = OxmlElement("w:" + name)
    for key, val in attrs.items():
        el.set(qn("w:" + key), val)
    return el


def setup(doc, title, now):
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2.2)
    section.top_margin = section.bottom_margin = Cm(2.3)
    for name, size, color in (("Normal", 11, "20354D"), ("Title", 21, NAVY),
                              ("Heading 1", 16, NAVY), ("Heading 2", 14, BLUE),
                              ("Heading 3", 12, NAVY), ("Header", 9, "576981"),
                              ("Footer", 9, "576981")):
        style = doc.styles[name]
        style.font.name = "Calibri"
        fonts = style.element.rPr.rFonts
        for key in list(fonts.attrib):
            if "theme" in key.lower():
                del fonts.attrib[key]
        fonts.set(qn("w:eastAsia"), "微软雅黑")
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        fmt = style.paragraph_format
        fmt.space_after = Pt(5)
        fmt.line_spacing = 1.16 if name == "Normal" else 1.35
        if name.startswith("Heading"):
            fmt.space_before = Pt(6) if name == "Heading 3" else Pt(10)
            fmt.keep_with_next = True
            style.font.bold = True
    for border in doc.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom"):
        border.set(qn("w:val"), "nil")
    clean_title = clean_xml_text(title)
    clean_now = clean_xml_text(now)
    section.header.paragraphs[0].text = clean_title[:40]
    foot = section.footer.paragraphs[0]
    foot.alignment = 2
    foot.add_run(clean_now + "      第 ")
    foot._p.append(tag("fldSimple", instr="PAGE"))
    foot.add_run(" 页")
    doc.core_properties.title = clean_title
    doc.core_properties.author = "视频转文字"


def grid(doc, headers, rows, widths):
    table = doc.add_table(rows=0, cols=len(widths))
    table.autofit = False
    tbl_pr = table._tbl.tblPr
    for child in list(tbl_pr):
        if child.tag in (qn("w:tblW"), qn("w:tblLayout")):
            tbl_pr.remove(child)
    tbl_pr.append(tag("tblW", w=str(int(round(sum(widths) * 567))), type="dxa"))
    tbl_pr.append(tag("tblLayout", type="fixed"))
    for col, width in zip(table.columns, widths):
        col.width = Cm(width)
    for i, values in enumerate([headers, *rows]):
        row = table.add_row()
        props = row._tr.get_or_add_trPr()
        props.append(tag("cantSplit"))
        if not i:
            props.append(tag("tblHeader"))
        for cell, value, width in zip(row.cells, values, widths):
            cell.width = Cm(width)
            shade = NAVY if not i else ("EDF3FA" if i % 2 else "F8FAFD")
            cell._tc.get_or_add_tcPr().append(tag("shd", fill=shade))
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.keep_with_next = not i
            r = p.add_run(clean_xml_text(value))
            r.font.size = Pt(10)
            if not i:
                r.bold = True
                r.font.color.rgb = RGBColor.from_string("FFFFFF")


def highlight(doc, text, color=BLUE, fill="ECF3FF"):
    p = doc.add_paragraph(clean_xml_text(text))
    props = p._p.get_or_add_pPr()
    edges = tag("pBdr")
    edges.append(tag("left", val="single", sz="18", space="5", color=color))
    props.append(edges)
    props.append(tag("shd", fill=fill))
    p.paragraph_format.left_indent = Cm(.35)
    p.paragraph_format.space_before = Pt(4)


def export(folder, path, length, info, groups, sections, cleaned, check):
    folder = Path(folder)
    path = Path(path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    doc = Document()
    title = _heading_text(info["title"])
    setup(doc, title, now)
    doc.add_heading(title, 0)
    quote_stats = info.get("quote_stats")
    stat_str = ""
    if isinstance(quote_stats, (list, tuple)) and len(quote_stats) == 2 and quote_stats[1]:
        pct_q = round(100 * quote_stats[0] / quote_stats[1])
        stat_str = f"    引文定位 {quote_stats[0]}/{quote_stats[1]} 条（{pct_q}%）"
    highlight(doc, f'{clean_xml_text(info["kind"])}    原稿 {length:,} 字符{stat_str}    整理于 {now}\n来源文件  {clean_xml_text(path.name)}')
    doc.add_paragraph("AI 已对照文字稿复审。下文记录讲师的说法与个案，未核验外部事实。行号从去除标题和首尾空白后的正文起算。")
    if info.get("scope"):
        highlight(doc, info["scope"])
    if info.get("empty_parts"):
        highlight(doc, "以下分段未提取专题，建议回看原文：" + "、".join(clean_xml_text(p) for p in info["empty_parts"]), "AE5916", "FFF4E5")
    doc.add_heading("内容速览", 1)
    doc.add_paragraph().add_run(clean_xml_text(info["summary"])).bold = True
    for point in info["key"]:
        doc.add_paragraph(clean_xml_text(point), style="List Bullet")
    if sections["facts"]:
        doc.add_heading("关键数据与资源", 2)
        doc.add_paragraph("数据来自语音识别稿。请对照原句和录音核实数字、单位及专有名词。")
        grid(doc, ["项目", "数据或资源", "原稿摘录"], [
            (f["item"], f["value"], f["evidence"]) for f in sections["facts"]], [3.6, 5, 8])
    for name, topics in groups:
        check()
        doc.add_heading(_heading_text(name), 1)
        for t in topics:
            doc.add_heading(_heading_text(t["name"]), 2)
            for point in t["points"]:
                heading = doc.add_heading(_heading_text(point["claim"]), 3)
                suffix = _heading_text(point["time"] or ("第 %s 段" % t["part"]))
                label = heading.add_run("    " + suffix)
                label.font.size, label.bold = Pt(9), False
                label.font.color.rgb = RGBColor.from_string("506886")
                detail_text = clean_xml_text(point["detail"])
                detail = doc.add_paragraph()
                detail.paragraph_format.keep_with_next = True
                if "【本地护栏提醒：" in detail_text:
                    main_part, _, guard_part = detail_text.partition("【本地护栏提醒：")
                    if main_part.strip():
                        detail.add_run(main_part.strip() + "  ")
                    g_run = detail.add_run("【本地护栏提醒：" + guard_part)
                    g_run.font.bold = True
                    g_run.font.color.rgb = RGBColor.from_string("AE5916")
                else:
                    detail.add_run(detail_text)
                quote = clean_xml_text(point["quote"])
                ref = doc.add_paragraph()
                ref.paragraph_format.space_after = Pt(4)
                r = ref.add_run("原稿摘录  " + quote if quote else "引文未匹配，结论待核，请查原稿。")
                r.font.size = Pt(9)
                r.font.color.rgb = RGBColor.from_string("52677E" if quote else "994311")
    for key, heading, color, fill in (("warnings", "避坑提醒", "AE5916", "FFF4E5"),
                                      ("actions", "行动清单", "197255", "E9F7F2"),
                                      ("views", "讲师观点", BLUE, "EDF3FF")):
        if sections[key]:
            doc.add_heading(heading, 1)
            for i, line in enumerate(sections[key], 1):
                highlight(doc, (f"{i}.  " if key == "actions" else "") + clean_xml_text(line), color, fill)
    if sections["fixes"]:
        doc.add_heading("疑似识别错误，需回听核对", 1)
        grid(doc, ["原稿", "建议写法", "判断依据"], [
            (f["before"], f["after"], f["reason"]) for f in sections["fixes"]], [4, 4, 8.6])
    if cleaned:
        doc.add_heading("附录  AI 清洗稿", 1).paragraph_format.page_break_before = True
        for chunk in cleaned:
            for line in clean_xml_text(chunk).splitlines():
                if line.strip():
                    doc.add_paragraph(line.strip())
    folder.mkdir(parents=True, exist_ok=True)
    temp = _create_temp_file(folder)
    try:
        doc.save(temp)
        for i in range(1, 10000):
            check()
            dest = folder / _build_dest_name(folder, path.stem, i)
            try:
                # Windows rename is atomic and refuses an existing target.
                if os.name == "nt":
                    temp.rename(dest)
                else:
                    os.link(temp, dest)
                return dest
            except FileExistsError:
                continue
        raise OSError("同名文档过多。")
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass

