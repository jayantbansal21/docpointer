"""Tests for the comparison and the report of the evaluation. A fake pipeline replaces OpenAI."""

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

import record_samples  # noqa: E402
import run_eval  # noqa: E402

from docpointer.api import create_app  # noqa: E402
from docpointer.config import Settings  # noqa: E402
from docpointer.types import (  # noqa: E402
    Box,
    ExtractionError,
    ExtractionResult,
    FieldResult,
    FieldSpec,
    Usage,
    Word,
)

SETTINGS = Settings(_env_file=None, openai_api_key="", retry_base_s=0)
SETS = ("dev", "test", "final")
DOCS = sorted(p for s in SETS for p in run_eval.documents(s))


@pytest.mark.parametrize(
    ("kind", "truth", "value", "outcome"),
    [
        ("text", "Larkfield Office", "larkfield  office", "correct"),
        ("text", "Larkfield Office", "LarkfieldOffice", "wrong"),
        ("text", None, None, "correct"),
        ("text", None, "x", "invented"),
        ("text", "x", None, "missed"),
        ("text", "x", " ", "missed"),
        ("date", "14 March 2027", "14 March 2021", "wrong"),
        ("money", "$2,260.50", "2,260.50", "correct"),
        ("money", "2 148,00 EUR", "2148,00", "correct"),
        ("money", "CHF 1,079.40", "1,079.40 CHF", "correct"),
        ("money", "57 650,00 kr", "57 650,00", "correct"),
        ("money", "$2,260.50", "2.260.50", "separator"),
        ("money", "1.234,56", "1,234.56", "separator"),
        ("money", "$1,234.56", "$1234.56", "separator"),
        ("money", "$45.10", "$4510", "wrong"),
        ("money", "$45.10", "$45.70", "wrong"),
        ("money", "$45.10", "Total:$45.10", "wrong"),
        ("money", "(£150.00)", "£150.00", "wrong"),
        ("money", "(£150.00)", "-£150.00", "correct"),
        ("money", "-$79.15", "\u2212$79.15", "correct"),
        ("money", "-$79.15", "~$79.15", "wrong"),
        ("money", "€ -640.00", "-€640.00", "correct"),
        ("money", "Rs. 1,938.75", "1,938.75", "correct"),
        ("money", "DKK 19.355,50", "19.355,50", "correct"),
        ("number", "5,210", "5.210", "separator"),
        ("number", "18.4", "184", "wrong"),
    ],
)
def test_compare(kind: str, truth: str | None, value: str | None, outcome: str) -> None:
    assert run_eval.compare(kind, truth, value) == outcome


def box(x: float, width: float = 0.1) -> Box:
    return Box(x0=x, y0=0.1, x1=x + width, y1=0.12)


# Word 1 is a label. Word 2 is the true value. Word 3 is a different value.
WORDS = [
    Word(id=i, text=t, page=1, box=box(x), score=0.9)
    for i, t, x in ((1, "Total", 0.1), (2, "$5.00", 0.3), (3, "$7.00", 0.6))
]
SPEC = {
    "fields": [{"name": "Total", "description": "", "kind": "money"}],
    "truth": {"Total": "$5.00"},
    "truth_boxes": {"Total": [1, 0.3, 0.1, 0.4, 0.12]},
    "layout": "x",
    "damage": "clean",
}
ABSENT = SPEC | {"truth": {"Total": None}, "truth_boxes": {"Total": None}}


def field(value: str | None, ids: list[int], status: str, second: str | None = "$5.00") -> FieldResult:
    at = next((w.box for w in WORDS if w.id in ids), None)
    return FieldResult(
        name="Total", kind="money", value=value, word_ids=ids, page=1 if ids else None, box=at,
        score=0.9 if ids else None, second_value=second, status=status, reasons=[],
    )  # fmt: skip


def result(got: FieldResult, cost: float = 0.001) -> ExtractionResult:
    usage = Usage(model="fake", input_tokens=100, output_tokens=10, cost_usd=cost)
    return ExtractionResult(pages=[], words=WORDS, fields=[got], timings_ms={"ocr": 1}, usage=usage)


@pytest.mark.parametrize(
    ("spec", "got", "group", "cause", "hit"),
    [
        (SPEC, field("$5.00", [2], "ok"), "right", None, True),
        (SPEC, field("$5.00", [2], "check"), "false_alarm", None, True),
        (SPEC, field("$6.00", [2], "check"), "caught", "ocr", True),
        (SPEC, field("$6.00", [2], "ok"), "dangerous", "ocr", True),
        (SPEC, field("$7.00", [3], "ok"), "dangerous", "selection", False),
        (SPEC, field("Total $5.00", [1, 2], "ok"), "dangerous", "selection", False),
        (SPEC, field("$5,00", [2], "ok"), "separator", "ocr", True),
        (SPEC, field(None, [], "check"), "caught", "not_selected", None),
        (SPEC, field(None, [], "not_found", None), "silent_miss", "not_selected", None),
        (ABSENT, field(None, [], "not_found", None), "right", None, None),
        (ABSENT, field(None, [], "check"), "false_alarm", None, None),
        (ABSENT, field("$7.00", [3], "ok"), "dangerous", None, None),
    ],
)
def test_group_and_cause(
    spec: dict, got: FieldResult, group: str, cause: str | None, hit: bool | None
) -> None:
    row = run_eval.make_row("d", spec, got, WORDS)
    assert (row.group, row.cause, row.box_hit) == (group, cause, hit)


def test_only_spaces_wrong_has_its_own_group() -> None:
    spec = SPEC | {"truth": {"Total": "1 May - 2 May"}}
    got = field("1 May-2 May", [2], "ok").model_copy(update={"kind": "text"})
    assert run_eval.make_row("d", spec, got, WORDS).group == "spaces"


def test_words_that_the_ocr_did_not_find() -> None:
    assert run_eval.make_row("d", SPEC, field(None, [], "not_found"), WORDS[:1]).cause == "not_read"


def test_overlap_accepts_a_high_ocr_box_but_not_the_next_line() -> None:
    ink = Box(x0=0.3, y0=0.100, x1=0.4, y1=0.108)
    assert run_eval.overlaps(Box(x0=0.3, y0=0.096, x1=0.33, y1=0.114), ink)
    assert not run_eval.overlaps(Box(x0=0.3, y0=0.112, x1=0.4, y1=0.130), ink)


@pytest.fixture
def docs(tmp_path: Path) -> list[Path]:
    paths = [tmp_path / f"d{i}.png" for i in range(4)]
    for path in paths:
        path.write_bytes(b"x")
        path.with_suffix(".json").write_text(json.dumps(SPEC))
    return paths


def test_run_and_report(docs: list[Path]) -> None:
    fields = [
        field("$5.00", [2], "check", "$8.00"),
        field("$7.00", [3], "ok", "$7.00"),
        field("$6.00", [2], "check"),
        field(None, [], "not_found", None),
    ]
    answers = iter(fields)
    text = run_eval.report(run_eval.evaluate(docs, SETTINGS, 0.5, lambda *_: result(next(answers))))
    assert "| (a) OCR words and selection | 1 | 0 | 2 | 1 | 0 | 0 |" in text
    assert "| (b) second read | 1 | 0 | 2 | 1 | 0 | 0 |" in text
    assert "| **wrong value and ok (dangerous)** | 1 | 1 | 0 | 0 | 0 | 1 | 0 | 0 |" in text
    assert "| fields | 4 | 4 | 0 | 0 | 0 | 4 | 0 | 0 |" in text
    assert "| d1 | Total | `$5.00` | `$7.00` | `$7.00` | ok | dangerous | selection |" in text
    assert "true position for 2 of 3 values" in text
    assert "Cost: $0.0040, $0.00100 for each document" in text


def test_run_stops_before_the_cost_limit(docs: list[Path]) -> None:
    run = run_eval.evaluate(docs, SETTINGS, 0.05, lambda *_: result(field("$5.00", [2], "ok"), cost=0.02))
    assert len(run["documents"]) == 1  # 0.02 spent, and the next document can cost 0.04
    assert run["not_run"] == ["d1", "d2", "d3"]
    assert "stopped early" in run_eval.report(run)


@pytest.mark.parametrize(
    ("code", "retryable", "calls", "failed"),
    [
        ("model_unavailable", True, 4 * SETTINGS.max_attempts, 4),
        ("model_bad_answer", False, 4, 4),
        ("model_not_configured", False, 1, 1),
    ],
)
def test_failed_documents(docs: list[Path], code: str, retryable: bool, calls: int, failed: int) -> None:
    seen = []

    def fail(*_: object) -> ExtractionResult:
        seen.append(1)
        raise ExtractionError(code, "x", retryable)

    run = run_eval.evaluate(docs, SETTINGS, 0.5, fail)
    assert (len(seen), len(run["documents"]), run["rows"]) == (calls, failed, [])
    assert f"{failed} documents failed" in run_eval.report(run)


def test_percentile() -> None:
    assert run_eval.percentile([4, 1, 3, 2], 50) == 2
    assert run_eval.percentile(list(range(1, 25)), 95) == 23
    assert run_eval.percentile([], 50) == 0


def test_record_sample(tmp_path: Path) -> None:
    meta = {"id": "s", "title": "S", "note": "n", "fields": SPEC["fields"], "truth": SPEC["truth"]}
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    (tmp_path / "document.png").write_bytes(b"x")
    record_samples.record(tmp_path, SETTINGS, lambda *_: result(field("$5.00", [2], "check", "$9.00")))
    saved = json.loads((tmp_path / "saved.json").read_text())
    assert set(saved) == {*meta, "result", "typed", "pointed_correct", "recorded_at"}
    assert saved["pointed_correct"] == {"Total": True}
    assert saved["typed"] == {
        "model": "fake",
        "fields": [{"name": "Total", "value": "$9.00", "correct": False}],
    }


def test_index_is_the_answer_of_the_api(tmp_path: Path) -> None:
    for sample_id in record_samples.SAMPLE_IDS:
        shutil.copytree(ROOT / "samples" / sample_id, tmp_path / sample_id)
    record_samples.write_index(tmp_path)
    route = next(r for r in create_app(SETTINGS, samples_dir=tmp_path).routes if r.path == "/v1/samples")
    assert json.loads((tmp_path / "index.json").read_text()) == route.endpoint()


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.stem)
def test_document_data_is_consistent(path: Path) -> None:
    spec = json.loads(path.with_suffix(".json").read_text())
    names = [FieldSpec(**f).name for f in spec["fields"]]
    assert names == list(spec["truth"]) == list(spec["truth_boxes"])
    for name in names:
        place = spec["truth_boxes"][name]
        assert (place is None) == (spec["truth"][name] is None)
        if place:
            assert 0 <= place[1] < place[3] <= 1 and 0 <= place[2] < place[4] <= 1


def test_sets_do_not_share_a_layout() -> None:
    sizes, used = {}, []
    for name in SETS:
        specs = [json.loads(p.with_suffix(".json").read_text()) for p in run_eval.documents(name)]
        sizes[name] = len(specs)
        used += {spec["layout"] for spec in specs}
    assert sizes == {"dev": 12, "test": 24, "final": 30}
    assert len(used) == len(set(used))
