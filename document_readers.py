"""Text readers shared by the document index and organizer."""

from io import BytesIO
from itertools import islice
from pathlib import Path
import time
from zipfile import BadZipFile, ZipFile

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation
from pypdf import PdfReader

from document_ocr import read_scanned_pdf


PLAIN_EXTENSIONS = {".txt", ".md", ".csv", ".tsv", ".log"}
MAX_SAMPLE_CHARS = 14000
MAX_EXTRACT_BYTES = 64 * 1024 * 1024


def join_parts(parts, separator, limit):
    if limit is None:
        return separator.join(parts)
    pieces = []
    remaining = limit
    for part in parts:
        if pieces:
            part = separator + part
        pieces.append(part[:remaining])
        remaining -= len(pieces[-1])
        if remaining <= 0:
            break
    return "".join(pieces)


def read_pdf(path, limit=None):
    reader = PdfReader(path)
    available_pages = reader.pages if limit is None else islice(reader.pages, 20)
    pages = (value + "\n" for page in available_pages if (value := page.extract_text()))
    return join_parts(pages, "", limit)


def read_text(path):
    with Path(path).open(encoding="utf-8", errors="ignore") as file:
        return file.read()


def read_office(reader, label, path, limit, attempts):
    for attempt in range(attempts):
        try:
            return join_parts(reader(path, limit), "\n", limit)
        except BadZipFile:
            if attempts == 1:
                raise
            print(f"{label} not ready (attempt {attempt + 1})")
            time.sleep(2)
    print(f"Failed to read {label}: {path}")
    return None


def docx_parts(path, _limit):
    for paragraph in Document(path).paragraphs:
        if paragraph.text.strip():
            yield paragraph.text


def pptx_parts(path, _limit):
    for slide in Presentation(path).slides:
        for shape in slide.shapes:
            if hasattr(shape, "text") and (value := shape.text.strip()):
                yield value


def xlsx_parts(path, limit):
    workbook = load_workbook(path, data_only=True, read_only=limit is not None)
    try:
        for worksheet in workbook.worksheets:
            yield f"Worksheet: {worksheet.title}"
            bounds = {"max_col": 100, "max_row": 300} if limit is not None else {}
            for row in worksheet.iter_rows(values_only=True, **bounds):
                if values := [str(cell) for cell in row if cell is not None]:
                    yield " | ".join(values)
    finally:
        workbook.close()


def read_docx(path, limit=None, attempts=5):
    return read_office(docx_parts, "DOCX", path, limit, attempts)


def read_pptx(path, limit=None, attempts=5):
    return read_office(pptx_parts, "PPTX", path, limit, attempts)


def read_xlsx(path, limit=None, attempts=5):
    return read_office(xlsx_parts, "XLSX", path, limit, attempts)


OFFICE_READERS = {
    ".docx": read_docx, ".pptx": read_pptx, ".pptm": read_pptx,
    ".xlsx": read_xlsx, ".xlsm": read_xlsx,
}
NAME_ONLY_EXTENSIONS = {".doc", ".docm", ".xls", ".ppt", ".rtf", ".odt", ".ods", ".odp"}
ORGANIZER_EXTENSIONS = PLAIN_EXTENSIONS | set(OFFICE_READERS) | NAME_ONLY_EXTENSIONS | {".pdf"}


def document_sample(path, size, *, ocr=False):
    suffix = path.suffix.lower()
    if suffix in PLAIN_EXTENSIONS:
        with path.open("rb") as stream:
            data = stream.read(MAX_SAMPLE_CHARS * 4)
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        return data.decode(encoding, errors="replace")[:MAX_SAMPLE_CHARS]
    if suffix in NAME_ONLY_EXTENSIONS or size > MAX_EXTRACT_BYTES:
        return ""
    if suffix == ".pdf":
        sample = read_pdf(path, MAX_SAMPLE_CHARS)
        if ocr and not sample.strip():
            return read_scanned_pdf(path, MAX_SAMPLE_CHARS)
        return sample
    with path.open("rb") as stream:
        data = stream.read(MAX_EXTRACT_BYTES + 1)
    if len(data) > MAX_EXTRACT_BYTES:
        return ""
    source = BytesIO(data)
    with ZipFile(source) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > MAX_EXTRACT_BYTES:
            return ""
    source.seek(0)
    return OFFICE_READERS[suffix](source, MAX_SAMPLE_CHARS, attempts=1)
