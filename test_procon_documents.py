import io
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import procon_documents as documents


def archive_bytes(parts):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, xml in parts.items():
            archive.writestr(path, xml)
    return output.getvalue()


def read_download(data, name="opaque", mime="application/octet-stream", disposition=""):
    response = SimpleNamespace(content=data, headers={"content-type": mime, "content-disposition": disposition})
    return documents.document_text(response, f"https://example.test/uploads/download/{name}")


class OfficeTests(unittest.TestCase):
    def test_word_joins_formatting_runs_in_each_paragraph_and_skips_comments(self):
        data = archive_bytes({
            "word/document.xml": """
                <w:document xmlns:w="urn:word"><w:body>
                  <w:p><w:r><w:t>提出締</w:t></w:r><w:r><w:t>切</w:t><w:tab/>
                    <w:t>202</w:t></w:r><w:r><w:t>7年5月2日</w:t></w:r></w:p>
                  <w:p><w:r><w:t>PDF &amp; Excel</w:t></w:r></w:p>
                </w:body></w:document>""",
            "word/comments.xml": "<comments><p><t>旧締切 4月1日</t></p></comments>",
            "word/footer1.xml": "<ftr><p><r><t>問合せ先</t></r></p></ftr>",
        })
        self.assertEqual(read_download(data).splitlines(), ["提出締切 2027年5月2日", "PDF & Excel", "問合せ先"])

    def test_excel_resolves_strings_in_cell_order_and_ignores_unused_entries_and_phonetics(self):
        data = archive_bytes({
            "xl/worksheets/sheet1.xml": """
                <worksheet xmlns="urn:sheet"><sheetData>
                  <row><c t="s"><v>2</v></c><c t="s"><v>0</v></c></row>
                  <row><c t="inlineStr"><is><r><t>提出</t></r><r><t>期限</t></r></is></c>
                       <c t="str"><v>2027年1月15日</v></c></row>
                  <row><c t="s"/><c t="s"><v>2</v></c><c t="d"><v>2027-01-19T17:00</v></c></row>
                </sheetData></worksheet>""",
            "xl/sharedStrings.xml": """
                <sst xmlns="urn:sheet">
                  <si><t>1月7日</t></si><si><t>旧締切 1月3日</t></si>
                  <si><r><t>締</t></r><r><t>切</t></r><rPh><t>シメキリ</t></rPh></si>
                </sst>""",
        })
        self.assertEqual(read_download(data).splitlines(),
                         ["締切 1月7日", "提出期限 2027年1月15日", "締切 2027-01-19 17:00"])

    def test_broken_office_files_are_scan_failures(self):
        for data in (
            b"PK\x03\x04",
            archive_bytes({"word/document.xml": "<document>"}),
            archive_bytes({"word/document.xml": '<!DOCTYPE p [<!ENTITY x "value">]><p>&x;</p>'}),
            archive_bytes({"xl/worksheets/sheet1.xml": """
                <worksheet><sheetData><row><c t="s"><v>9</v></c></row></sheetData></worksheet>"""}),
        ):
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                read_download(data)

    def test_caps_total_size_of_office_xml_before_reading(self):
        data = archive_bytes({
            "word/document.xml": "<document><p><t>" + "a" * 70 + "</t></p></document>",
            "word/header1.xml": "<hdr><p><t>" + "b" * 70 + "</t></p></hdr>",
        })
        with patch.object(documents, "MAX_XML_BYTES", 150), self.assertRaises(ValueError):
            read_download(data)

    def test_caps_reused_excel_text(self):
        data = archive_bytes({
            "xl/sharedStrings.xml": "<sst><si><t>12345</t></si></sst>",
            "xl/worksheets/sheet1.xml": """
                <worksheet><sheetData><row><c t="s"><v>0</v></c><c t="s"><v>0</v></c></row></sheetData></worksheet>""",
        })
        with patch.object(documents, "MAX_TEXT_CHARS", 11):
            self.assertEqual(read_download(data), "12345 12345")
        with patch.object(documents, "MAX_TEXT_CHARS", 10), self.assertRaises(ValueError):
            read_download(data)


class DownloadTests(unittest.TestCase):
    def test_pdf_without_extension_extracts_all_pages(self):
        writer = PdfWriter()
        for text in (b"2027/05/02", b"17:00"):
            page = writer.add_blank_page(200, 200)
            stream = DecodedStreamObject()
            stream.set_data(b"BT /F1 12 Tf 25 100 Td (" + text + b") Tj ET")
            page[NameObject("/Contents")] = stream
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
            })
        data = io.BytesIO()
        writer.write(data)
        self.assertEqual(read_download(data.getvalue()).splitlines(), ["2027/05/02", "17:00"])

    def test_skip_unrelated_archives_and_media(self):
        data = archive_bytes({"sample.zip": b"sample", "thumbnail.xml": "<p>締切 8月5日</p>"})
        self.assertEqual(read_download(data, disposition='attachment; filename="guide.pdf.zip"'), "")
        self.assertEqual(read_download(b"\x00\x00\x00\x18ftypmp42", mime="video/mp4"), "")

    def test_pdf_without_pages_is_a_scan_failure(self):
        data = io.BytesIO()
        PdfWriter().write(data)
        with self.assertRaises(ValueError):
            read_download(data.getvalue())

    def test_failed_download_does_not_count_as_a_successful_empty_scan(self):
        for args in (
            (b"",), (b"\xef\xbb\xbf  <!DOCTYPE html><title>Missing</title>",),
            (b"<html>error</html>",), (b"error", "opaque", "text/html; charset=utf-8"),
            (b'<!-- Maintenance --><HTML lang="ja">',),
            (b"{}", "opaque", "application/json"), (b"bad", "doc.PDF?x=1"), (b"%PDF-1.7\n",),
            (b"bad", "opaque", "application/pdf"),
            (b"bad", "opaque", "application/octet-stream", 'attachment; filename="guide.docx"'),
            (b"bad", "opaque", "application/octet-stream", "attachment; filename*=UTF-8''guide%2EPDF"),
            (archive_bytes({"sample.txt": "example"}), "guide.xlsx"),
        ):
            with self.subTest(args=args[:2]), self.assertRaises(ValueError):
                read_download(*args)


if __name__ == "__main__":
    unittest.main()
