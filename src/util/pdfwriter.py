"""纯标准库 PDF 写出器（逐字稿导出 PDF 用）。

为什么不引 reportlab/fpdf：依赖门禁（tests/test_no_heavy_deps.py）把第三方 import
锁在白名单内，而逐字稿导出只需要「文本 + 分页」，一个最小 PDF 子集就够。

中文方案（spike 已在本机验证渲染与 pdftotext 提取）：
  * 非嵌入 CID 字体 STSong-Light + UniGB-UCS2-H（Adobe CJK 标准字体，
    macOS / Windows / Linux 的阅读器都有替代字体，文件体积几乎不涨）；
  * 文本串用 UTF-16BE 码点作字码（<hex> Tj）；
  * **ASCII / cp1252 字符不走 CID 字体**，单独用 Helvetica 标准 14 字体
    （/Encoding /WinAnsiEncoding）。原因很实际：macOS 预览 / Quick Look
    不认 CIDFont 的 /W 宽度表，单字体方案下时间戳会被排成全宽、
    「review」断成「revi ew」；Helvetica 的度量是 PDF 规范内置的，
    任何阅读器都排得对；
  * ToUnicode CMap 必写：没有它 pdftotext / 复制粘贴都提不出中文。

换行按真实字宽估算：Latin 字符查 Helvetica AFM 宽度表（千分比），
CJK 记 1 字宽（CIDFont /DW 1000）。
"""

from __future__ import annotations

# A4 点数（1pt = 1/72in）
_PAGE_W = 595
_PAGE_H = 842
_MARGIN_X = 50
_MARGIN_TOP = 56
_MARGIN_BOTTOM = 52
_TITLE_SIZE = 15
_BODY_SIZE = 10.5
_LINE_H = 16.5
_FOOT_SIZE = 9

# Helvetica（Adobe AFM）ASCII 宽度，千分比 em。索引即码位；控制位用不到记 0。
_HELV_ASCII = [
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584, 0,
]

# cp1252 里非 ASCII 的标点（“ ” ‘ ’ … — – · • € ™）AFM 宽度；其余少见字符给 556 兜底。
_CP1252_EXTRA = {
    0x80: 556, 0x85: 1000, 0x91: 222, 0x92: 222, 0x93: 333, 0x94: 333,
    0x95: 350, 0x96: 556, 0x97: 1000, 0x99: 1000, 0xB7: 278,
}


def _is_latin(ch: str) -> bool:
    """能进 Helvetica(WinAnsi) 的字符：ASCII 可打印 + cp1252 标点/字母。"""

    if ch != " " and not ch.isprintable():
        return False
    try:
        ch.encode("cp1252")
    except UnicodeEncodeError:
        return False
    return True


def _units(ch: str) -> float:
    """显示宽度（em 倍数）：Latin 查 Helvetica 宽度表，CJK 全宽（/DW 1000）。"""

    if not _is_latin(ch):
        return 1.0
    b = ch.encode("cp1252")[0]
    w = _HELV_ASCII[b] if b < 128 else _CP1252_EXTRA.get(b, 556)
    return w / 1000.0


def _runs(text: str) -> list[tuple[bool, str]]:
    """把一行切成 (是否 Latin, 连续串) 列表 —— 两种字体交替排。"""

    out: list[tuple[bool, str]] = []
    for ch in text:
        latin = _is_latin(ch)
        if out and out[-1][0] == latin:
            out[-1] = (latin, out[-1][1] + ch)
        else:
            out.append((latin, ch))
    return out


def _show_bytes(run: str, latin: bool) -> bytes:
    """Latin 走字面串（cp1252 字节 + 转义），CJK 走 UTF-16BE 十六进制串。"""

    if latin:
        raw = run.encode("cp1252")
        esc = raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        return b"(" + esc + b") Tj"
    return b"<" + _hex_text(run).encode("ascii") + b"> Tj"


def _wrap(line: str, max_units: float) -> list[str]:
    """贪心按显示宽度折行；单行超宽就硬切（逐字稿不会出现超长不可断串）。"""

    out: list[str] = []
    cur: list[str] = []
    width = 0.0
    for ch in line:
        w = _units(ch)
        if width + w > max_units and cur:
            out.append("".join(cur))
            cur, width = [], 0.0
        cur.append(ch)
        width += w
    out.append("".join(cur))
    return out


def _hex_text(s: str) -> str:
    return s.encode("utf-16-be").hex().upper()


def _tounicode_stream(chars: set[str]) -> bytes:
    """identity bfchar 映射（码点→码点），每段 ≤100 条（PDF 规范上限）。"""

    ordered = sorted(chars)
    parts = [
        "begincmap",
        "1 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def",
        "/CMapType 2 def",
        "1 begincodespacerange",
        "<0000> <FFFF>",
        "endcodespacerange",
    ]
    for i in range(0, len(ordered), 100):
        chunk = ordered[i : i + 100]
        parts.append(f"{len(chunk)} beginbfchar")
        parts.extend(f"<{ord(c):04X}> <{ord(c):04X}>" for c in chunk)
        parts.append("endbfchar")
    parts += [
        "endcmap",
        "CMapName currentdict /CMap defineresource pop",
        "end",
        "end",
    ]
    return "\n".join(parts).encode("latin-1")


def make_pdf(title: str, lines: list[str]) -> bytes:
    """把 title + lines 排成 A4 多页 PDF，返回完整文件字节。"""

    usable = _PAGE_W - 2 * _MARGIN_X
    body_max = usable / _BODY_SIZE
    title_max = usable / _TITLE_SIZE

    # ---- 排版：先折行分页，再回填页码 ----
    pages: list[list[tuple[float, str, float]]] = []  # 每页 [(size, text, y)]
    page: list[tuple[float, str, float]] = []
    y: float = _PAGE_H - _MARGIN_TOP

    def new_page() -> None:
        nonlocal page, y
        pages.append(page)
        page = []
        y = float(_PAGE_H - _MARGIN_TOP)

    def put(size: float, text: str) -> None:
        nonlocal y
        y -= _LINE_H if size <= _BODY_SIZE else _LINE_H + 6
        if y < _MARGIN_BOTTOM:
            new_page()
            y -= _LINE_H if size <= _BODY_SIZE else _LINE_H + 6
        page.append((size, text, y))

    for chunk in _wrap(title, title_max):
        put(_TITLE_SIZE, chunk)
    for line in lines:
        for chunk in _wrap(line, body_max):
            put(_BODY_SIZE, chunk)
    if page or not pages:
        pages.append(page)

    chars = {c for p in pages for _, t, _ in p for c in t}
    # ToUnicode 只服务 CJK 字体；Latin 字符由 Helvetica 自带编码，无需映射
    chars = {c for c in chars if not _is_latin(c)}

    # ---- 逐页 content stream ----
    contents: list[bytes] = []
    for idx, pg in enumerate(pages):
        ops: list[bytes] = []
        for size, text, py in pg:
            ops.append(b"BT")
            ops.append(f"1 0 0 1 {_MARGIN_X} {py:.2f} Tm".encode("ascii"))
            cur: bool | None = None
            for latin, run in _runs(text):
                if cur != latin:
                    ops.append(f"/F{2 if latin else 1} {size:g} Tf".encode("ascii"))
                    cur = latin
                ops.append(_show_bytes(run, latin))
            ops.append(b"ET")
        # 页脚页码：纯 ASCII，走 Helvetica
        ops.append(b"BT")
        ops.append(f"/F2 {_FOOT_SIZE:g} Tf".encode("ascii"))
        ops.append(f"1 0 0 1 {_PAGE_W / 2 - 20} {_MARGIN_BOTTOM - 22:.2f} Tm".encode("ascii"))
        ops.append(_show_bytes(f"{idx + 1} / {len(pages)}", True))
        ops.append(b"ET")
        contents.append(b"\n".join(ops))

    # ---- 对象表：1 Catalog / 2 Pages / 3 Type0 / 4 CIDFont / 5 Desc / 6 ToUnicode
    #              7 Helvetica（标准 14 字体，度量内置，任何阅读器都排得对）----
    objs: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: (b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light "
            b"/Encoding /UniGB-UCS2-H /DescendantFonts [4 0 R] /ToUnicode 6 0 R >>"),
        4: (b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 5 >> "
            b"/FontDescriptor 5 0 R /DW 1000 >>"),
        5: (b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 4 "
            b"/FontBBox [-25 -254 1000 880] /ItalicAngle 0 /Ascent 880 "
            b"/Descent -120 /CapHeight 880 /StemV 93 >>"),
        7: (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding >>"),
    }
    objs[6] = _stream_obj(_tounicode_stream(chars))

    kids: list[str] = []
    nxt = 8
    for body in contents:
        page_no, content_no = nxt, nxt + 1
        kids.append(f"{page_no} 0 R")
        objs[page_no] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PAGE_W} {_PAGE_H}] "
            f"/Resources << /Font << /F1 3 0 R /F2 7 0 R >> >> "
            f"/Contents {content_no} 0 R >>"
        ).encode("latin-1")
        objs[content_no] = _stream_obj(body)
        nxt += 2
    objs[2] = ("<< /Type /Pages /Kids [" + " ".join(kids) +
               f"] /Count {len(kids)} >>").encode("latin-1")

    # ---- 序列化：xref 偏移必须逐字节精确 ----
    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for n in sorted(objs):
        offsets[n] = len(out)
        out += f"{n} 0 obj\n".encode("latin-1") + objs[n] + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for n in sorted(objs):
        out += f"{offsets[n]:010d} 00000 n \n".encode("latin-1")
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode("latin-1")
    return bytes(out)


def _stream_obj(payload: bytes) -> bytes:
    return b"<< /Length " + str(len(payload)).encode() + b" >>\nstream\n" + payload + b"\nendstream"
