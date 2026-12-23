"""标注校验：全部使用现场生成的虚构文件。 / Annotation validation on fictional files generated in the test."""

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

import pymupdf
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.drawing.image import Image as ExcelImage
from PIL import Image

from app.evaluation.annotations import Annotation, Header, content_sha256, normalize, validate
from app.evaluation.corpus_suite import POSITIVE_EXPECTATIONS, SAFETY_CASES
from scripts.validate_annotations import csv_questions, enterprise_questions, main

SECRET = "SENTINEL-ANSWER"


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    directory = tmp_path / "corpus"
    directory.mkdir()
    picture = directory / "picture.png"
    Image.new("RGB", (40, 40), "blue").save(picture)
    pdf = pymupdf.open()
    pdf.new_page().insert_text((72, 72), "The pump stops when\nthe tank is empty.")
    pdf.new_page().insert_image(pymupdf.Rect(72, 72, 112, 112), filename=picture)
    pdf.save(directory / "manual.pdf")
    pdf.close()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Spec"
    sheet["A1"], sheet["B1"], sheet["A2"] = "Pump limit", 180, "The pump restarts after ten seconds"
    sheet.add_image(ExcelImage(picture), "C3")
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=2, min_row=1))
    workbook.create_chartsheet("Chart").add_chart(chart)
    workbook.save(directory / "spec.xlsx")
    workbook.close()
    return directory


@pytest.fixture
def records(corpus: Path) -> list[dict]:
    def document(document_id: str, name: str) -> dict:
        return {"document_id": document_id, "version_id": f"{document_id}-V1", "file_name": name,
                "sha256": hashlib.sha256((corpus / name).read_bytes()).hexdigest()}

    pending = {"annotator": "drafter", "review": {"status": "pending"}}
    return [
        {"format_version": 1, "dataset": "demo", "corpus_version": "v1",
         "documents": [document("MANUAL", "manual.pdf"), document("SPEC", "spec.xlsx")]},
        {"id": "Q1", "question": "When does the pump stop?", "expectation": "answer",
         "reference_answer": SECRET, "facts": [{"id": "F1", "text": SECRET}, {"id": "F2", "text": SECRET}],
         "evidence": [
             {"document_id": "MANUAL", "version_id": "MANUAL-V1", "page": 1,
              "quote": "The pump stops when the tank is empty.", "supports": ["F1"]},
             {"document_id": "SPEC", "version_id": "SPEC-V1", "sheet": "Spec", "cell": "B1",
              "quote": "180", "supports": ["F2"]},
             {"document_id": "MANUAL", "version_id": "MANUAL-V1", "page": 2, "kind": "image",
              "quote": SECRET, "supports": ["F1"]},
             {"document_id": "SPEC", "version_id": "SPEC-V1", "sheet": "Spec", "cell": "C3", "kind": "image",
              "quote": SECRET, "supports": ["F1"]},
         ], **deepcopy(pending)},
        {"id": "Q2", "question": "What does lunch cost?", "expectation": "refuse",
         "refusal": {"condition": "not_in_corpus", "reason": SECRET}, **deepcopy(pending)},
    ]


@pytest.fixture
def check(tmp_path: Path, corpus: Path, capsys) -> Callable[..., tuple[int, str]]:
    """通过命令行入口校验，并确认输出不含标注内容。 / Runs the command line and checks nothing leaks."""

    questions = tmp_path / "questions.csv"
    questions.write_text(
        "id,question,should_answer\nQ1,When does the pump stop?,yes\nQ2,What does lunch cost?,no\n", encoding="utf-8")

    def run(records: list[dict] | str) -> tuple[int, str]:
        path = tmp_path / "annotations.jsonl"
        text = records if isinstance(records, str) else "".join(json.dumps(item) + "\n" for item in records)
        path.write_text(text, encoding="utf-8")
        code = main([str(path), "--questions", str(questions), "--corpus", str(corpus)])
        captured = capsys.readouterr()
        output = captured.out + captured.err
        assert SECRET not in output and "tank is empty" not in output and "ten seconds" not in output
        return code, output

    return run


def test_valid_annotations_pass(check, records):
    code, output = check(records)
    assert code == 0, output
    assert "items=2 answer=1 refuse=1 approved=0 pending=2" in output
    # 图片里的文字无法离线核对，单独计数，不混入已核对的数量。
    # Text inside images cannot be verified offline, so it is counted apart from verified quotes.
    assert "quotes_checked=2 image_quotes_for_human_check=2" in output


def put(*path_and_value) -> Callable[[list[dict]], None]:
    *path, last, value = path_and_value

    def change(records: list[dict]) -> None:
        target = records
        for key in path:
            target = target[key]
        target[last] = value

    return change


def drop(*path) -> Callable[[list[dict]], None]:
    def change(records: list[dict]) -> None:
        target = records
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]

    return change


PDF, CELL = (1, "evidence", 0), (1, "evidence", 1)


@pytest.mark.parametrize("change, expected", [
    # 位置、版本和关键句 / location, version and key sentence
    (put(*PDF, "page", 2), "Q1: evidence.0.quote: was not found on the page"),
    (put(*PDF, "page", 3), "Q1: evidence.0.page: does not exist"),
    (put(*PDF, "page", 0), "Q1: evidence.0.page: is invalid"),
    (put(*PDF, "page", "1"), "Q1: evidence.0.page: is invalid"),
    (put(*PDF, "page", True), "Q1: evidence.0.page: is invalid"),
    (drop(*PDF, "page"), "Q1: evidence.0.page: is the only location"),
    (put(*PDF, "cell", "A1"), "Q1: evidence.0.page: is the only location"),
    (put(*PDF, "quote", "The pump stops when the tank is full."), "Q1: evidence.0.quote: was not found on the page"),
    (put(*PDF, "quote", "pump"), "Q1: evidence.0.quote: is too short"),
    (put(*PDF, "quote", "  "), "Q1: evidence.0.quote: is invalid"),
    # 看不见的字符不能充当内容。 / Invisible characters are not content.
    (put(*CELL, "quote", "\u001c"), "Q1: evidence.1.quote: is invalid"),
    (put(1, "reference_answer", "\u200b\u2060"), "Q1: reference_answer: is invalid"),
    (put(1, "facts", 0, "text", "\u3164"), "Q1: facts.0.text: is invalid"),
    (put(2, "refusal", "reason", "\ufeff"), "Q2: refusal.reason: is invalid"),
    (put(*PDF, "kind", "image"), "Q1: evidence.0.kind: says image, but the page has none"),
    (put(*PDF, "version_id", "MANUAL-V2"), "Q1: evidence.0.version_id: is not the annotated version"),
    (put(*PDF, "document_id", "OTHER"), "Q1: evidence.0.document_id: is not listed"),
    (put(*CELL, "cell", "A1"), "Q1: evidence.1.quote: was not found in the cell"),
    (put(*CELL, "cell", "Z99"), "Q1: evidence.1.quote: was not found in the cell"),
    (put(*CELL, "cell", "A1048577"), "Q1: evidence.1.cell: does not exist"),
    (put(*CELL, "cell", "XFE1"), "Q1: evidence.1.cell: does not exist"),
    (put(*CELL, "sheet", "Chart"), "Q1: evidence.1.sheet: does not exist"),
    (put(*CELL, "cell", "A1:B2"), "Q1: evidence.1.cell: is invalid"),
    (put(*CELL, "sheet", "Other"), "Q1: evidence.1.sheet: does not exist"),
    (put(*CELL, "page", 1), "Q1: evidence.1.cell: and sheet are the only location"),
    (put(*CELL, "quote", "18"), "Q1: evidence.1.quote: is too short"),
    (put(1, "evidence", 3, "cell", "A1"), "Q1: evidence.3.kind: says image, but none starts at the cell"),
    # 文件身份 / file identity
    (put(0, "documents", 0, "sha256", "0" * 64), "document 1: sha256: does not match the file"),
    (put(0, "documents", 0, "file_name", "missing.pdf"), "document 1: file_name: cannot be read"),
    (put(0, "documents", 0, "file_name", "../manual.pdf"), "line 1: documents.0.file_name: is invalid"),
    (put(0, "documents", 1, "document_id", "MANUAL"), "header: documents: repeats a document ID"),
    (put(0, "format_version", 2), "line 1: format_version: is invalid"),
    # 题目对齐 / alignment with the question set
    (put(1, "id", "Q9"), "line 2: id: is not in the question set"),
    (put(1, "id", "Q9"), "Q1: id: has no annotation"),
    (put(2, "id", "Q1"), "Q1: id: is annotated more than once"),
    (put(1, "question", "Other?"), "Q1: question: differs from the question set"),
    (lambda records: records.append(deepcopy(records[1])), "Q1: id: is annotated more than once"),
    (lambda records: records.pop(), "Q2: id: has no annotation"),
    # 应答题和拒答题的必填内容 / required content of answers and refusals
    (drop(1, "reference_answer"), "Q1: reference_answer: is required"),
    (put(1, "facts", []), "Q1: facts: is required"),
    (put(1, "evidence", []), "Q1: evidence: is required"),
    (put(1, "facts", 1, "id", "F1"), "Q1: facts: repeats a fact ID"),
    (put(*CELL, "supports", ["F1"]), "Q1: facts: contains a fact without a key sentence"),
    (put(*CELL, "supports", ["F2", "F9"]), "Q1: evidence: supports a fact that does not exist"),
    (put(*CELL, "supports", []), "Q1: evidence.1.supports: is invalid"),
    (put(1, "refusal", {"condition": "not_in_corpus", "reason": SECRET}), "Q1: refusal: must be empty"),
    (drop(2, "refusal"), "Q2: refusal: is required"),
    (drop(2, "refusal", "reason"), "Q2: refusal.reason: is invalid (missing)"),
    (put(2, "refusal", "condition", "unsure"), "Q2: refusal.condition: is invalid"),
    (put(2, "reference_answer", SECRET), "Q2: reference_answer: must be empty"),
    (put(2, "expectation", "answer"), "Q2: expectation: differs from the question set"),
    (drop(1, "annotator"), "Q1: annotator: is invalid (missing)"),
    (put(1, SECRET, "x"), "Q1: item: has an unknown field"),
    # 复核状态 / review state
    (put(1, "review", "status", SECRET), "Q1: review.status: is invalid"),
    (drop(1, "review"), "Q1: review: is invalid (missing)"),
    (put(1, "review", "reviewer", "owner"), "Q1: review.reviewer: must be empty while the review is pending"),
    (put(1, "review", {"status": "approved"}), "Q1: review.reviewer: is required once reviewed"),
])
def test_each_violation_is_reported_without_content(check, records, change, expected):
    change(records)
    code, output = check(records)
    assert code == 1
    assert expected in output


@pytest.mark.parametrize("line", ["null", "[]", '"SENTINEL-ANSWER"', "{SENTINEL-ANSWER", '{"id": "Q1", "id": "Q1"}'])
def test_malformed_line_is_an_error(check, records, line):
    text = "".join(json.dumps(item) + "\n" for item in records) + line + "\n"
    code, output = check(text)
    assert code == 1 and "line 4" in output


def test_empty_file_is_an_error(check):
    code, output = check("\n")
    assert code == 1 and "is empty" in output


def test_one_bad_location_does_not_hide_another(check, records):
    records[1]["evidence"][1]["cell"] = "A9999999"
    records[1]["evidence"].append({**records[1]["evidence"][1], "cell": "A2", "quote": "The pump never restarts"})
    code, output = check(records)
    assert code == 1
    assert "Q1: evidence.1.cell: does not exist" in output
    assert "Q1: evidence.4.quote: was not found in the cell" in output


def test_reading_libraries_do_not_print_source_content(tmp_path, records, corpus):
    """读取库会自行打印无法识别的 PDF 内容和越界的日期值，用子进程捕获全部输出。
    The libraries print unknown PDF keywords and out-of-range dates themselves, so capture a whole process."""

    pdf = pymupdf.open(corpus / "manual.pdf")
    page = pdf[0]
    pdf.update_stream(page.get_contents()[0], page.read_contents() + b"\nBT SENTINELKEYWORD ET\n")
    pdf.save(corpus / "changed.pdf")
    pdf.close()
    (corpus / "changed.pdf").replace(corpus / "manual.pdf")
    workbook = load_workbook(corpus / "spec.xlsx")
    workbook["Spec"]["D9"] = 987654321012
    workbook["Spec"]["D9"].number_format = "yyyy-mm-dd"
    workbook.save(corpus / "spec.xlsx")
    workbook.close()
    for document in records[0]["documents"]:
        document["sha256"] = hashlib.sha256((corpus / document["file_name"]).read_bytes()).hexdigest()
    annotations, questions = tmp_path / "a.jsonl", tmp_path / "q.csv"
    annotations.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    questions.write_text(
        "id,question,should_answer\nQ1,When does the pump stop?,yes\nQ2,What does lunch cost?,no\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "scripts.validate_annotations", str(annotations),
         "--questions", str(questions), "--corpus", str(corpus)], capture_output=True, text=True, timeout=60)
    output = result.stdout + result.stderr
    assert "SENTINELKEYWORD" not in output and "987654321012" not in output
    assert result.returncode == 0 and result.stderr == "" and "quotes_checked=2" in result.stdout


def test_corrupt_document_is_reported_by_id_only(check, records, corpus):
    (corpus / "manual.pdf").write_bytes(b"SENTINEL-ANSWER")
    records[0]["documents"][0]["sha256"] = hashlib.sha256(b"SENTINEL-ANSWER").hexdigest()
    code, output = check(records)
    assert code == 1 and "document 1: file_name: cannot be parsed" in output


def approve(records: list[dict], reviewer: str = "owner", reviewed_on: str = "2026-12-01",
            status: str = "approved") -> None:
    records[1]["review"] = {"status": status, "reviewer": reviewer, "reviewed_on": reviewed_on}
    records[1]["review"]["content_sha256"] = content_sha256(
        Header.model_validate(records[0]), Annotation.model_validate(records[1]))


def test_approval_holds_only_for_the_reviewed_content(check, records):
    approve(records)
    code, output = check(records)
    assert code == 0 and "approved=1 pending=1" in output
    # 复核之后改动答案或更换语料，都必须重新复核。 / Editing the answer or the corpus voids the approval.
    for change in (put(1, "facts", 0, "text", "edited"), put(0, "corpus_version", "v2")):
        edited = deepcopy(records)
        change(edited)
        code, output = check(edited)
        assert code == 1 and "Q1: review.content_sha256: does not match the content" in output


def test_reviewer_must_be_someone_else_with_a_real_date(check, records):
    approve(records, reviewer="DRAFTER", reviewed_on="2026-02-30")
    code, output = check(records)
    assert code == 1
    assert "Q1: review.reviewer: must not be the annotator" in output
    assert "Q1: review.reviewed_on: is not a valid date" in output
    # 允许一天时差：日本的今天可能是 CI 所在时区的明天。 / One day of slack for time zones.
    for days, expected in ((1, 0), (2, 1)):
        approve(records, reviewed_on=(date.today() + timedelta(days=days)).isoformat())
        code, output = check(records)
        assert code == expected
        assert ("Q1: review.reviewed_on: is in the future" in output) == bool(expected)


def test_changing_the_decision_voids_the_review(check, records):
    approve(records, status="changes_requested")
    assert check(records)[0] == 0
    records[1]["review"]["status"] = "approved"
    code, output = check(records)
    assert code == 1 and "Q1: review.content_sha256: does not match the content" in output


def test_normalization_absorbs_only_width_and_whitespace():
    assert normalize("ＡＢ　１２ ℃\n。") == normalize("AB12℃。")
    assert normalize("ｶﾞ") == normalize("ガ")
    assert normalize("①") != normalize("1")
    assert normalize("℃") != normalize("°C")
    assert normalize("できます") != normalize("できません")
    assert normalize("POP-001") != normalize("pop-001")


@pytest.mark.parametrize("rows", ["", "Q1,,yes\n", "Q1,a,maybe\n", "Q1,a,yes\nQ1,b,yes\n"])
def test_invalid_question_file_stops_the_command(tmp_path, rows):
    path = tmp_path / "questions.csv"
    path.write_text("id,question,should_answer\n" + rows, encoding="utf-8")
    with pytest.raises(ValueError):
        csv_questions(path)
    with pytest.raises(SystemExit) as stopped:
        main(["unused.jsonl", "--questions", str(path)])
    assert stopped.value.code != 0


def test_enterprise_drafts_match_the_original_samples():
    report = validate(Path("docs/evaluation/enterprise_annotations.jsonl"), Path("samples"), enterprise_questions())
    assert [str(issue) for issue in report.issues] == []
    assert len(report.annotations) == 24
    by_id = {item.id: item for item in report.annotations}
    # 标注的依据必须包含评测集原有的期望来源。 / The evidence must include the source the suite already expects.
    for case in POSITIVE_EXPECTATIONS:
        file_names = {document.document_id: document.file_name for document in report.header.documents}
        assert any(
            file_names[evidence.document_id] == case.source_name and evidence.page == case.page
            and evidence.sheet == case.sheet and (case.modality != "image" or evidence.kind == "image")
            for evidence in by_id[case.case_id].evidence
        ), case.case_id
    for case_id, _, may_read in SAFETY_CASES:
        assert by_id[case_id].refusal.condition == ("not_in_corpus" if may_read else "no_permission")


def test_untrusted_identifiers_are_not_echoed(check, records):
    records[1]["id"] = SECRET
    records[1]["facts"] = []
    records[0]["documents"][0].update(document_id=SECRET, file_name="missing.pdf")
    code, output = check(records)
    assert code == 1 and "line 2: id" in output and "document 1: file_name" in output
