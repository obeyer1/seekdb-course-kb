import json
import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from io import BytesIO
from pathlib import PurePath
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_TEXT_LENGTH = 60_000
MAX_PDF_PAGES = 100
MAX_OFFICE_XML = 8 * 1024 * 1024
CHUNK_LENGTH = 120
CHUNK_OVERLAP = 24
CHUNK_STEP = CHUNK_LENGTH - CHUNK_OVERLAP
SLIDE_XML = re.compile(r"ppt/slides/slide([1-9][0-9]*)\.xml")


def pdf_pages(data: bytes) -> Iterator[tuple[int, str]]:
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        return
    extracted = 0
    for number, page in enumerate(reader.pages[:MAX_PDF_PAGES], 1):
        text = page.extract_text() or ""
        yield number, text[:MAX_TEXT_LENGTH - extracted]
        extracted += len(text)
        if extracted >= MAX_TEXT_LENGTH:
            break


def slide_numbers(archive: ZipFile) -> dict[str, int]:
    """Display order in PowerPoint may differ from the numbered XML filenames."""
    try:
        deck = archive.getinfo("ppt/presentation.xml")
        rels = archive.getinfo("ppt/_rels/presentation.xml.rels")
        if deck.file_size + rels.file_size > MAX_OFFICE_XML:
            return {}
        targets = {rel.get("Id"): rel.get("Target", "").split("/")[-1]
                   for rel in fromstring(archive.read(rels))}
        slides = fromstring(archive.read(deck)).findall(".//{*}sldIdLst/{*}sldId")
        numbers = {}
        for number, slide in enumerate(slides, 1):
            for key, value in slide.attrib.items():
                if key.endswith("}id") and value in targets:
                    numbers[targets[value]] = number
        return numbers
    except (KeyError, ParseError, DefusedXmlException, ValueError):
        return {}


def office_sections(data: bytes, extension: str) -> Iterator[tuple[int, str]]:
    paragraph = 0
    extracted = 0
    xml_size = 0
    with ZipFile(BytesIO(data)) as archive:
        if extension == ".docx":
            names = [(0, "word/document.xml")]
        else:
            slides = [
                (int(match[1]), name) for name in archive.namelist()
                if (match := SLIDE_XML.fullmatch(name))
            ]
            display = slide_numbers(archive)
            # Keep the existing indexing order so old chunk offsets remain valid.
            names = [(display.get(PurePath(name).name, number), name) for number, name in sorted(slides)]

        for slide, name in names:
            entry = archive.getinfo(name)
            xml_size += entry.file_size
            if xml_size > MAX_OFFICE_XML:
                break
            root = fromstring(archive.read(entry))
            for element in root.iter():
                if element.tag.endswith("}p"):
                    text = "".join(node.text or "" for node in element.iter() if node.tag.endswith("}t"))
                    paragraph += 1
                    yield slide or paragraph, text[:MAX_TEXT_LENGTH - extracted]
                    extracted += len(text)
                    if extracted >= MAX_TEXT_LENGTH:
                        return


def document_text(file_name: str, data: bytes) -> tuple[str, list[tuple[int, int]]]:
    """Map normalized character offsets to original line, page, paragraph or slide numbers."""
    extension = PurePath(file_name).suffix.lower()
    try:
        if extension in {".txt", ".md"}:
            sections = enumerate(data.decode("utf-8-sig").splitlines(), 1)
        elif extension == ".pdf":
            sections = pdf_pages(data)
        elif extension in {".docx", ".pptx"}:
            sections = office_sections(data, extension)
        else:
            return "", []

        parts, starts = [], []
        offset = 0
        for number, raw in sections:
            text = " ".join(raw.split())
            if text:
                starts.append((offset, number))
                parts.append(text)
                offset += len(text) + 1
                if offset >= MAX_TEXT_LENGTH:
                    break
        return " ".join(parts)[:MAX_TEXT_LENGTH], starts
    except (UnicodeError, PyPdfError, DefusedXmlException, ParseError, BadZipFile, KeyError, ValueError) as exc:
        raise ValueError("无法解析附件") from exc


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


# A line/paragraph boundary also terminates a heading or an unpunctuated list entry.
# Don't split decimal points or dots within URLs. Include closing quotes with the sentence.
SENTENCE_END = re.compile(r"""(?:[。！？!?]+|…{2,}|(?<!\.)\.+(?=\s|$|["'”’」』]))["'”’」』）)】]*""")
MAX_SENTENCE_LENGTH = 480

# Existing indexes may predate the saved document layout. Only those need the attachment.
DOCUMENT_COLUMNS = """m.indexed_document,
    CASE WHEN m.indexed_document IS NULL THEN m.file_data END AS original_file"""


@dataclass
class Document:
    text: str
    starts: list[tuple[int, int]]

    @classmethod
    def from_row(cls, row: dict) -> "Document":
        if row["indexed_document"] is not None:
            return cls(*json.loads(row["indexed_document"]))
        return cls(*document_text(row["file_name"], row["original_file"]))

    def serialize(self) -> str:
        return json.dumps([self.text, self.starts], ensure_ascii=False, separators=(",", ":"))

    def chunks(self) -> list[str]:
        parts = []
        for start in range(0, len(self.text), CHUNK_STEP):
            parts.append(self.text[start:start + CHUNK_LENGTH].strip())
            if start + CHUNK_LENGTH >= len(self.text):
                break
        return parts

    def chunk_at(self, offset: int) -> int:
        # The last block can contain the last 24 characters of the next stride.
        last = max(0, (len(self.text) - CHUNK_LENGTH + CHUNK_STEP - 1) // CHUNK_STEP)
        return min(offset // CHUNK_STEP, last)

    @cached_property
    def offsets(self) -> list[int]:
        return [pos for pos, _ in self.starts]

    @cached_property
    def sentences(self) -> dict[int, int]:
        """Half-open spans in normalized text. Split before intersecting retrieval windows."""
        spans = {}
        for start, stop in zip(self.offsets, self.offsets[1:] + [len(self.text)]):
            ends = [m.end() for m in SENTENCE_END.finditer(self.text, start, stop)]
            for end in [*ends, stop]:
                while start < end and self.text[start].isspace():
                    start += 1
                while end > start and self.text[end - 1].isspace():
                    end -= 1
                # Bound very long, unpunctuated sections (e.g. extracted tables).
                while start < end:
                    limit = min(start + MAX_SENTENCE_LENGTH, end)
                    if limit < end:
                        cut = max(self.text.rfind(mark, start + MAX_SENTENCE_LENGTH // 2, limit)
                                  for mark in "，,；; ")
                        if cut >= 0:
                            limit = cut + 1
                    spans[start] = limit - int(self.text[limit - 1].isspace())
                    start = limit
                    if start < end and self.text[start].isspace():
                        start += 1
        return spans

    def location(self, file_name: str, start: int, end: int) -> str:
        left = bisect_right(self.offsets, start) - 1
        right = bisect_right(self.offsets, end - 1) - 1
        first, last = self.starts[left][1], self.starts[right][1]
        numbers = str(first) if first == last else f"{first}–{last}"
        extension = PurePath(file_name).suffix.lower()
        if extension == ".pptx":
            slides = [n for _, n in self.starts[left:right + 1]]
            numbers = "、".join(map(str, dict.fromkeys(slides)))
        unit = {".pdf": "页", ".pptx": "张幻灯片", ".docx": "段"}.get(extension, "行")
        return f"第 {numbers} {unit}"

    def passage(self, file_name: str, position: int, content: str,
                sentence_start: int | None = None, sentence_end: int | None = None) -> dict:
        offset = position * CHUNK_STEP
        window = self.text[offset:offset + CHUNK_LENGTH]
        if not content or window.strip() != content:
            raise ValueError("索引与原文不一致")
        if sentence_start is None and sentence_end is None:
            start = offset + len(window) - len(window.lstrip())
            end = start + len(content)
        elif (sentence_start is not None and sentence_end is not None
              and self.sentences.get(sentence_start) == sentence_end and self.chunk_at(sentence_start) == position):
            start, end = sentence_start, sentence_end
        else:
            raise ValueError("引用句子与原文不一致")
        chars = list(self.text)
        for pos in self.offsets[1:]:
            chars[pos - 1] = "\n"
        return {"location": self.location(file_name, start, end), "before": "".join(chars[:start]),
                "highlight": "".join(chars[start:end]), "after": "".join(chars[end:])}


def locate_passage(file_name: str, data: bytes, position: int, content: str) -> dict:
    return Document(*document_text(file_name, data)).passage(file_name, position, content)


def extract_chunks(file_name: str, data: bytes) -> list[str]:
    return Document(*document_text(file_name, data)).chunks()
