"""最小 OOXML 生成器（T-131）：只用标准库 zipfile 手写 .docx。

不引 python-docx（理由与 pdfwriter 一致：保持依赖干净、离线可跑）。
刻意**不写 styles.xml**：段落格式全部走直接格式（run 属性），
少一个 part、少一处 Word 版本兼容差异，打开即所见。

一个合法的最小 docx 只需要三件：
  [Content_Types].xml   —— 声明哪个 part 是主文档
  _rels/.rels           —— 包级关系，指向 word/document.xml
  word/document.xml     —— 正文
"""

from __future__ import annotations

import io
import zipfile
from xml.sax.saxutils import escape

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
    'officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)

_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/>'
    "</Relationships>"
)

# 字号单位是半磅（half-point）：32 → 16pt；颜色给足对比度，不依赖主题
_STYLES: dict[str, dict[str, str]] = {
    "title": {"sz": "32", "bold": "1"},
    "h1": {"sz": "26", "bold": "1", "before": "240"},
    "h2": {"sz": "22", "bold": "1", "before": "160"},
    "meta": {"sz": "18", "color": "666666"},
    "p": {"sz": "21"},
}


def _run(text: str, kind: str) -> str:
    st = _STYLES.get(kind, _STYLES["p"])
    props = f'<w:rPr><w:b/><w:sz w:val="{st["sz"]}"/>'
    if "color" in st:
        props += f'<w:color w:val="{st["color"]}"/>'
    props += "</w:rPr>"
    return (
        "<w:r>"
        + (props if st.get("bold") else f'<w:rPr><w:sz w:val="{st["sz"]}"/></w:rPr>')
        + f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'
    )


def _para(text: str, kind: str) -> str:
    st = _STYLES.get(kind, _STYLES["p"])
    ppr = '<w:pPr><w:spacing w:after="60"'
    if "before" in st:
        ppr += f' w:before="{st["before"]}"'
    ppr += "/></w:pPr>"
    return f"<w:p>{ppr}{_run(text, kind)}</w:p>"


def make_docx(blocks: list[tuple[str, str]]) -> bytes:
    """blocks = [(kind, text)]，kind ∈ title | h1 | h2 | meta | p。

    空行（text="")也能过 —— 逐字稿里需要它来分段。
    """

    body = "".join(
        '<w:p><w:pPr><w:spacing w:after="0"/></w:pPr></w:p>' if not text else _para(text, kind)
        for kind, text in blocks
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}"><w:body>{body}'
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/></w:sectPr>'
        "</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/document.xml", document)
    return buf.getvalue()


if __name__ == "__main__":  # 手工自检：python -m src.util.docxwriter > /tmp/t.docx
    import sys

    sys.stdout.buffer.write(
        make_docx([("title", "标题"), ("h1", "议题一"), ("p", "正文，含 <&> 转义"), ("p", "")])
    )
