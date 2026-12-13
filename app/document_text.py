import re
from io import BytesIO
from pathlib import PurePath
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_TEXT_LENGTH = 60_000
MAX_PDF_PAGES = 100
MAX_OFFICE_XML = 8 * 1024 * 1024
CHUNK_LENGTH = 120
CHUNK_OVERLAP = 24
SLIDE_XML = re.compile(r"ppt/slides/slide([1-9][0-9]*)\.xml")


def pdf_text(data: bytes) -> str:
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        return ""
    pages = []
    extracted = 0
    for page in reader.pages[:MAX_PDF_PAGES]:
        text = page.extract_text() or ""
        pages.append(text[:MAX_TEXT_LENGTH - extracted])
        extracted += len(pages[-1])
        if extracted >= MAX_TEXT_LENGTH:
            break
    return "\n".join(pages)


def office_text(data: bytes, extension: str) -> str:
    paragraphs = []
    extracted = 0
    xml_size = 0
    with ZipFile(BytesIO(data)) as archive:
        if extension == ".docx":
            names = ["word/document.xml"]
        else:
            slides = [
                (int(match[1]), name) for name in archive.namelist()
                if (match := SLIDE_XML.fullmatch(name))
            ]
            names = [name for _, name in sorted(slides)]

        for name in names:
            entry = archive.getinfo(name)
            xml_size += entry.file_size
            if xml_size > MAX_OFFICE_XML:
                break
            root = fromstring(archive.read(entry))
            for element in root.iter():
                if element.tag.endswith("}p"):
                    text = "".join(node.text or "" for node in element.iter() if node.tag.endswith("}t"))
                    paragraphs.append(text[:MAX_TEXT_LENGTH - extracted])
                    extracted += len(paragraphs[-1])
                    if extracted >= MAX_TEXT_LENGTH:
                        return "\n".join(paragraphs)
    return "\n".join(paragraphs)


def extract_chunks(file_name: str, data: bytes) -> list[str]:
    extension = PurePath(file_name).suffix.lower()
    try:
        if extension in {".txt", ".md"}:
            text = data.decode("utf-8-sig")
        elif extension == ".pdf":
            text = pdf_text(data)
        elif extension in {".docx", ".pptx"}:
            text = office_text(data, extension)
        else:
            return []
    except (UnicodeError, PyPdfError, DefusedXmlException, ParseError, BadZipFile, KeyError, ValueError) as exc:
        raise ValueError("无法解析附件") from exc

    text = " ".join(text.split())[:MAX_TEXT_LENGTH]
    chunks = []
    for start in range(0, len(text), CHUNK_LENGTH - CHUNK_OVERLAP):
        chunks.append(text[start:start + CHUNK_LENGTH].strip())
        if start + CHUNK_LENGTH >= len(text):
            break
    return chunks


def join_adjacent_chunks(chunks: list[str]) -> str:
    combined = chunks[0]
    for chunk in chunks[1:]:
        overlap = next(
            (
                length for length in range(min(CHUNK_OVERLAP, len(combined), len(chunk)), 4, -1)
                if combined.endswith(chunk[:length])
            ),
            0,
        )
        if overlap:
            combined += chunk[overlap:]
        else:
            combined += " " + chunk
    return combined
