import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException

from app.deepseek import ModelAnswer, stream_answer
from app.document_text import Document, document_text, extract_chunks, locate_passage


def model_sse(pieces, done=True):
    lines = [b": keep-alive\n\n"]
    for piece in pieces:
        data = {"choices": [{"delta": {"content": piece}}]}
        lines.append(b"data: " + json.dumps(data).encode() + b"\n\n")
    if done:
        lines.append(b"data: [DONE]\n\n")
    return io.BytesIO(b"".join(lines))


@patch.dict(os.environ, DEEPSEEK_API_KEY="test")
class StreamTest(unittest.TestCase):
    def test_compound_answer_can_reference_fourteen_different_sentences(self):
        raw = json.dumps({"answer": "".join(f"事实[{n}]" for n in range(30, 16, -1))})
        with patch("app.deepseek.urlopen", return_value=model_sse(raw)):
            parts = list(stream_answer("问题", [["句子"] * 30]))
        self.assertEqual(parts[-1].citations, list(range(30, 16, -1)))
        self.assertEqual("".join(parts[:-1]), "".join(f"事实[{n}]" for n in range(1, 15)))

    def test_sentence_markers_split_across_deltas_keep_first_mention_order(self):
        data = model_sse(['{"answer":"甲[', '1', '9', '][5]乙[1', '9]"}'])
        with patch("app.deepseek.urlopen", return_value=data) as send:
            parts = list(stream_answer("问题", [["开头"], ["句子"] * 18]))
        groups = json.loads(json.loads(send.call_args.args[0].data)["messages"][1]["content"])["sources"]
        self.assertEqual([s["id"] for g in groups for s in g["sentences"]], list(range(1, 20)))
        self.assertEqual(parts[:-1], ["甲", "[1][2]乙", "[1]"])
        self.assertEqual(parts[-1], ModelAnswer(answer="甲[1][2]乙[1]", citations=[19, 5]))

    def test_partial_unicode_and_escaped_json(self):
        answer = '示例 "主键"\n换行 \\ [1] 🐱'
        raw = json.dumps({"answer": answer, "citations": [1, 1]})
        with patch("app.deepseek.urlopen", return_value=model_sse(raw)) as send:
            parts = list(stream_answer("问题", [["正文"]]))
        self.assertTrue(json.loads(send.call_args.args[0].data)["stream"])
        self.assertGreater(len(parts), 2)
        self.assertEqual("".join(parts[:-1]), answer)
        self.assertEqual(parts[-1], ModelAnswer(answer=answer, citations=[1]))

    def test_unfinished_or_invalid_response(self):
        for data in (model_sse(['{"answer":"答[1]","citations":[1]}'], done=False),
                     model_sse(['{"answer":"答[2]"}']),
                     model_sse(['{"answer":"答[0]"}']),
                     model_sse(['{"answer":"答[1]","citations":[2]}']),
                     model_sse(['{"answer":"答[2]","citations":[1]}']),
                     model_sse(['{"answer":"答","citations":[0]}']),
                     model_sse(['{"answer":"答']), io.BytesIO(b"data: invalid\n")):
            with patch("app.deepseek.urlopen", return_value=data), self.assertRaises(HTTPException) as error:
                list(stream_answer("问题", [["正文"]]))
            self.assertEqual(error.exception.status_code, 502)
            self.assertTrue(data.closed)


class LocationTest(unittest.TestCase):
    def test_long_unpunctuated_section_is_bounded_and_reconstructible(self):
        text = "甲" * 300 + "，" + "乙" * 800
        doc = Document(*document_text("资料.txt", text.encode()))
        sentences = [doc.text[start:end] for start, end in doc.sentences.items()]
        self.assertEqual("".join(sentences), text)
        self.assertEqual(sentences[0], "甲" * 300 + "，")
        self.assertLessEqual(max(map(len, sentences)), 480)

    def test_same_line_repeated_sentences_and_punctuation(self):
        text = '“数值为 3.14。”  See example.org.\n\n重复！下一句？重复！'
        doc = Document(*document_text("课件.md", text.encode()))
        self.assertEqual([doc.text[a:b] for a, b in doc.sentences.items()],
                         ['“数值为 3.14。”', 'See example.org.', '重复！', '下一句？', '重复！'])
        last = doc.text.rindex("重复！")
        data = doc.passage("课件.md", 0, doc.chunks()[0], last, last + 3)
        self.assertEqual(data["highlight"], "重复！")
        self.assertEqual(data["location"], "第 3 行")
        self.assertTrue(data["before"].endswith("重复！下一句？"))
        self.assertEqual(data["after"], "")
        with self.assertRaises(ValueError):
            doc.passage("课件.md", 0, doc.chunks()[0], last + 1, last + 3)

    def test_cross_chunk_sentence_and_final_overlap(self):
        first = "甲" * 199 + "。"
        last = "最后一句。"
        doc = Document(*document_text("课件.txt", (first + last).encode()))
        chunks = doc.chunks()
        self.assertEqual(len(chunks), 2)
        self.assertEqual(doc.passage("课件.txt", 0, chunks[0], 0, len(first))["highlight"], first)
        self.assertEqual(doc.chunk_at(len(first)), 1)
        self.assertEqual(doc.passage("课件.txt", 1, chunks[1], len(first), len(doc.text))["highlight"], last)
        with self.assertRaises(ValueError):
            doc.passage("课件.txt", 0, chunks[0], len(first), len(doc.text))

    def test_line_numbers_repeated_text_and_whitespace(self):
        data = ("\n  " + "甲" * 95 + "\n\n" + "乙" * 95 + "\n" + "乙" * 95).encode()
        chunks = extract_chunks("a.md", data)
        preview = locate_passage("a.md", data, 1, chunks[1])
        self.assertEqual(preview["location"], "第 4–5 行")
        self.assertEqual(preview["highlight"].replace("\n", " "), chunks[1])
        self.assertEqual(preview["before"], "甲" * 95 + "\n")
        with self.assertRaises(ValueError):
            locate_passage("a.md", data, 1, "旧的资料")

    def test_pdf_keeps_blank_page_numbers(self):
        pages = [SimpleNamespace(extract_text=lambda: ""), SimpleNamespace(extract_text=lambda: "定义及例子")]
        with patch("app.document_text.PdfReader", return_value=SimpleNamespace(is_encrypted=False, pages=pages)):
            self.assertEqual(locate_passage("a.pdf", b"", 0, "定义及例子")["location"], "第 2 页")

    def test_office_locations(self):
        xml = '<root xmlns:w="test"><w:p></w:p><w:p><w:t>BCNF</w:t></w:p></root>'
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("word/document.xml", xml)
            archive.writestr("ppt/slides/slide3.xml", xml)
        for name, label in [("a.docx", "第 2 段"), ("a.pptx", "第 3 张幻灯片")]:
            self.assertEqual(locate_passage(name, data.getvalue(), 0, "BCNF")["location"], label)

    def test_pptx_reordered_slides(self):
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("ppt/presentation.xml", '<root xmlns:r="rel"><sldIdLst><sldId r:id="third"/>'
                             '<sldId r:id="first"/></sldIdLst></root>')
            archive.writestr("ppt/_rels/presentation.xml.rels", '<rels><rel Id="third" Target="slides/slide3.xml"/>'
                             '<rel Id="first" Target="slides/slide1.xml"/></rels>')
            for i in (1, 3):
                archive.writestr(f"ppt/slides/slide{i}.xml", f'<a:p xmlns:a="a"><a:t>文字{i}</a:t></a:p>')
        result = locate_passage("a.pptx", data.getvalue(), 0, "文字1 文字3")
        self.assertEqual(result["location"], "第 2、1 张幻灯片")
