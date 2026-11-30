"""Build fresh Office packages exclusively from the verified text projection."""
import re
from io import BytesIO
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

MIMES = {
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
MANIFEST = "{urn:oasis:names:tc:opendocument:xmlns:manifest:1.0}"

OOXML_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
OOXML_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
OOXML_SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def xlsx_file(buffer, lines):
    from openpyxl.utils import get_column_letter

    # Inline string cells preserve literal formulas without a shared-string table or scratch files.
    if len(lines) > 1_048_576 or any(
        len(line.split("\t")) > 16_384 or any(len(value) > 32_767 for value in line.split("\t"))
        for line in lines
    ):
        raise ValueError("Текст превышает лимит книги Excel. Выберите TXT или ODS.")
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", """
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""")
        archive.writestr("_rels/.rels", f"""
<Relationships xmlns="{OOXML_PACKAGE}">
  <Relationship Id="rId1" Type="{OOXML_REL}/officeDocument" Target="xl/workbook.xml"/>
</Relationships>""")
        archive.writestr("xl/workbook.xml", f"""
<workbook xmlns="{OOXML_SHEET}" xmlns:r="{OOXML_REL}">
  <sheets><sheet name="Результат" sheetId="1" r:id="rId1"/></sheets>
</workbook>""")
        archive.writestr("xl/_rels/workbook.xml.rels", f"""
<Relationships xmlns="{OOXML_PACKAGE}">
  <Relationship Id="rId1" Type="{OOXML_REL}/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>""")
        with archive.open("xl/worksheets/sheet1.xml", "w") as sheet:
            sheet.write(f'<worksheet xmlns="{OOXML_SHEET}"><sheetData>'.encode("utf-8"))
            for index, line in enumerate(lines, 1):
                cells = "".join(
                    f'<c r="{get_column_letter(col)}{index}" t="inlineStr">'
                    f'<is><t xml:space="preserve">{escape(value)}</t></is></c>'
                    for col, value in enumerate(line.split("\t"), 1)
                )
                sheet.write(f'<row r="{index}">{cells}</row>'.encode("utf-8"))
            sheet.write(b"</sheetData></worksheet>")


def export(ext, text):
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]", text):
        raise ValueError("Текст содержит управляющие символы. Выберите TXT.")
    buf = BytesIO()
    lines = text.split("\n")
    if ext == "docx":
        from docx import Document
        doc = Document()
        doc.core_properties.author = "IS Manager"
        doc.core_properties.comments = ""
        for line in lines:
            doc.add_paragraph(line)
        doc.save(buf)
    elif ext == "xlsx":
        xlsx_file(buf, lines)
    elif ext in ("odt", "ods"):
        mime = MIMES[ext]
        manifest = ET.Element(MANIFEST+"manifest", {MANIFEST+"version": "1.2"})
        for path, content_type in (("/", mime), ("content.xml", "text/xml")):
            ET.SubElement(manifest, MANIFEST+"file-entry", {MANIFEST+"full-path": path, MANIFEST+"media-type": content_type})
        root = ET.Element(OFFICE+"document-content", {OFFICE+"version": "1.2"})
        body = ET.SubElement(root, OFFICE+"body")
        if ext == "odt":
            doc = ET.SubElement(body, OFFICE+"text")
            for line in lines:
                ET.SubElement(doc, TEXT+"p").text = line
        else:
            sheet = ET.SubElement(ET.SubElement(body, OFFICE+"spreadsheet"), TABLE+"table", {TABLE+"name": "Результат"})
            for line in lines:
                row = ET.SubElement(sheet, TABLE+"table-row")
                for value in line.split("\t"):
                    cell = ET.SubElement(row, TABLE+"table-cell", {OFFICE+"value-type": "string"})
                    ET.SubElement(cell, TEXT+"p").text = value
        with ZipFile(buf, "w") as archive:
            archive.writestr("mimetype", mime)
            archive.writestr("content.xml", ET.tostring(root, encoding="utf-8", xml_declaration=True), ZIP_DEFLATED)
            archive.writestr("META-INF/manifest.xml", ET.tostring(manifest, encoding="utf-8", xml_declaration=True), ZIP_DEFLATED)
    else:
        raise ValueError("Неизвестный формат.")
    return buf.getvalue()
