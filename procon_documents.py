"""Extract text from downloaded Procon PDF, DOCX and XLSX documents."""

import io
import re
import zipfile
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

from pypdf import PdfReader

# The HTTP limit applies to the compressed file, not to XML or repeated cells.
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
WORD_PART = re.compile(r"word/(?:document|header\d*|footer\d*|footnotes|endnotes)\.xml")
SHEET_PART = re.compile(r"xl/worksheets/[^/]+\.xml")


def _join(parts, separator="\n"):
    text = io.StringIO()
    for part in parts:
        if not part:
            continue
        if text.tell():
            text.write(separator)
        if text.tell() + len(part) > MAX_TEXT_CHARS:
            raise ValueError("資料から抽出した文字数が上限を超えています")
        text.write(part)
    return text.getvalue()


class _OfficeXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("Office XML の文書型宣言には対応していません")


def _read_xml(archive, name):
    parser = ET.XMLParser(target=_OfficeXML())
    return ET.fromstring(archive.read(name), parser=parser)


def _word_paragraphs(root):
    # A run boundary often represents just a change of font in the middle of a date.
    pieces = []
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "p" and pieces:
            yield "".join(pieces)
            pieces = []
        elif tag == "t":
            pieces.append(node.text or "")
        elif tag in ("tab", "br", "cr"):
            pieces.append(" ")
    yield "".join(pieces)


def _cell_string(item):
    # Exclude phonetic guides (rPh), which can repeat the same text in katakana.
    return "".join(t.text or "" for t in item.findall("{*}t") + item.findall("{*}r/{*}t"))


def _cell_text(cell, strings):
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(_cell_string(item) for item in cell.findall("{*}is"))
    value = cell.findtext("{*}v", "")
    if kind == "s" and value:
        index = int(value)
        if not 0 <= index < len(strings):
            raise ValueError("Excel の共有文字列参照が不正です")
        return strings[index]
    if kind == "d":
        return value.replace("T", " ")
    return value if kind == "str" else ""


def _sheet_rows(archive, sheets):
    strings = []
    if "xl/sharedStrings.xml" in archive.namelist():
        table = _read_xml(archive, "xl/sharedStrings.xml")
        strings = [_cell_string(item) for item in table.iterfind("{*}si")]
    for name in sheets:
        sheet = _read_xml(archive, name)
        for row in sheet.iterfind("{*}sheetData/{*}row"):
            yield _join((_cell_text(cell, strings) for cell in row.iterfind("{*}c")), " ")


def extract_zip_xml_text(content, *, required=False):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        is_word = "word/document.xml" in names
        if is_word:
            parts = [name for name in names if WORD_PART.fullmatch(name)]
        else:
            sheets = [name for name in names if SHEET_PART.fullmatch(name)]
            if not sheets:
                if required or "xl/workbook.xml" in names:
                    raise ValueError("Office 文書の本文が見つかりません")
                return ""  # Ordinary ZIP download
            parts = sheets + (["xl/sharedStrings.xml"] if "xl/sharedStrings.xml" in names else [])

        if sum(archive.getinfo(name).file_size for name in parts) > MAX_XML_BYTES:
            raise ValueError("Office 文書の展開後サイズが上限を超えています")
        if is_word:
            return _join(line for name in parts for line in _word_paragraphs(_read_xml(archive, name)))
        return _join(_sheet_rows(archive, sheets))


def document_text(response, url):
    """Return text, skip unrelated files, and signal unreadable downloads as a partial scan."""
    content = response.content
    headers = {key.lower(): value.lower() for key, value in response.headers.items()}
    mime = headers.get("content-type", "").split(";", 1)[0].strip()
    names = [urlparse(url).path, *headers.get("content-disposition", "").split(";")]
    expected = (
        any(unquote(n).strip(" '\"").lower().endswith((".pdf", ".docx", ".xlsx")) for n in names)
        or mime == "application/pdf" or "wordprocessingml" in mime or "spreadsheetml" in mime
    )
    prefix = content[:512].removeprefix(b"\xef\xbb\xbf").lstrip()

    try:
        if prefix.startswith(b"%PDF"):
            reader = PdfReader(io.BytesIO(content))
            if not reader.pages:
                raise ValueError("PDF にページがありません")
            return _join(page.extract_text() for page in reader.pages)
        if content.startswith(b"PK"):
            return extract_zip_xml_text(content, required=expected)
    except ValueError:
        raise
    except Exception as error:
        # PDF and ZIP parsers may raise different errors for corrupted or encrypted files.
        raise ValueError(f"資料を解析できませんでした ({type(error).__name__})") from error

    if (not prefix or expected or mime in ("text/html", "application/xhtml+xml", "application/json")
            or mime.endswith("+json") or re.search(rb"<(?:!doctype\s+html|html|head|body)\b", prefix, re.IGNORECASE)):
        raise ValueError("資料の応答が空か、形式が正しくありません")
    return ""
