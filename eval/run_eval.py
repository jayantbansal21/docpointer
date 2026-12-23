"""Measure the complete pipeline on the synthetic documents, with one paid run.

    .venv/bin/python eval/run_eval.py --set dev

The pipeline returns the value of the OCR words (`value`) and the value of the second read
(`second_value`), so one run measures each of them alone and the two together.
The run stops before the cost goes over --max-usd.
"""

import argparse
import json
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from docpointer.config import Settings, get_settings  # noqa: E402
from docpointer.types import Box, ExtractionError, ExtractionResult, FieldResult, FieldSpec, Word  # noqa: E402

DOCS = ROOT / "eval" / "docs"
RUNS = ROOT / "eval" / "runs"

# ---------------------------------------------------------------- comparison

_CURRENCY = re.compile(
    r"[$€£¥]|(?<![A-Za-z])(?:USD|EUR|GBP|CHF|DKK|NOK|SEK|INR|Rs\.?|kr)(?![A-Za-z])", re.IGNORECASE
)
_MINUS = str.maketrans({"\u2212": "-", "\u2013": "-", "\u2010": "-", "\u2011": "-"})


@dataclass(frozen=True)
class Amount:
    digits: str
    decimals: int
    negative: bool
    rest: str  # characters that do not belong to an amount, for example the letters of a label


def amount(text: str) -> tuple[Amount, str]:
    """Return the amount, and its text without the currency mark, the sign and the spaces."""
    s = _CURRENCY.sub("", unicodedata.normalize("NFKC", text).translate(_MINUS))
    s = re.sub(r"\s", "", s)
    negative = (s.startswith("(") and s.endswith(")")) or s.startswith("-") or s.endswith("-")
    s = s.strip("()") if s.startswith("(") and s.endswith(")") else s.strip("-")
    # One or two digits after the last mark are decimals. Three digits are a group of thousands.
    end = re.search(r"[.,](\d{1,2})$", s)
    digits = re.sub(r"\D", "", s)
    rest = re.sub(r"[\d.,'’]", "", s)
    return Amount(digits, len(end.group(1)) if end else 0, negative, rest), s


def currencies(text: str) -> list[str]:
    return sorted(m.casefold().rstrip(".") for m in _CURRENCY.findall(unicodedata.normalize("NFKC", text)))


def plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).translate(_MINUS).split()).casefold()


def compare(kind: str, truth: str | None, value: str | None) -> str:
    """Return correct, separator, wrong, missed or invented.

    `separator` means that the digits, the decimal position and the sign are right, but a point or
    a comma is not as printed. It is an error with its own column.
    """
    if value is None or not value.strip():
        return "correct" if truth is None else "missed"
    if truth is None:
        return "invented"
    if kind in ("money", "number"):
        (a, text_a), (b, text_b) = amount(truth), amount(value)
        if a != b or currencies(truth) != currencies(value):
            return "wrong"
        return "correct" if text_a == text_b else "separator"
    return "correct" if plain(truth) == plain(value) else "wrong"


def overlaps(a: Box, b: Box) -> bool:
    """Return True if the boxes share half of the smaller width and half of the smaller height.

    An OCR box is higher than the ink of its letters, so a rule on the area rejects correct boxes.
    """
    w = min(a.x1, b.x1) - max(a.x0, b.x0)
    h = min(a.y1, b.y1) - max(a.y0, b.y0)
    return w >= 0.5 * min(a.x1 - a.x0, b.x1 - b.x0) and h >= 0.5 * min(a.y1 - a.y0, b.y1 - b.y0)


def true_words(words: Iterable[Word], page: int, box: Box) -> list[Word]:
    """Return the OCR words at the true position. A word can also hold the label, as in `Total:$45.10`."""
    return [w for w in words if w.page == page and overlaps(w.box, box)]


# Each field is in exactly one of these groups. "Not marked" is the status `ok` or `not_found`.
GROUPS = {
    "right": "correct, not marked",
    "false_alarm": "correct and check (false alarm)",
    "caught": "wrong and check (caught)",
    "dangerous": "**wrong value and ok (dangerous)**",
    "separator": "wrong separator and ok, the number is the same",
    "spaces": "only spaces wrong and ok",
    "silent_miss": "missed and not marked",
}


@dataclass
class Row:
    doc: str
    damage: str
    field: str
    kind: str
    truth: str | None
    value: str | None
    second_value: str | None
    outcome: str
    second_outcome: str
    status: str
    group: str
    cause: str | None  # of an error in `value`: ocr, selection, not_read, not_selected
    box_hit: bool | None


def only_spaces(truth: str | None, value: str | None) -> bool:
    return bool(truth and value) and plain(truth or "").replace(" ", "") == plain(value or "").replace(
        " ", ""
    )


def make_row(doc: str, spec: dict[str, Any], got: FieldResult, words: list[Word]) -> Row:
    truth, place = spec["truth"][got.name], spec["truth_boxes"][got.name]
    outcome = compare(got.kind, truth, got.value)
    if outcome == "correct":
        group = "false_alarm" if got.status == "check" else "right"
    elif got.status == "check":
        group = "caught"
    elif outcome == "missed":
        group = "silent_miss"
    elif outcome == "wrong" and only_spaces(truth, got.value):
        group = "spaces"
    else:
        group = "separator" if outcome == "separator" else "dangerous"

    cause = box_hit = None
    if place:
        page, box = place[0], Box(x0=place[1], y0=place[2], x1=place[3], y1=place[4])
        right = {w.id for w in true_words(words, page, box)}
        if outcome in ("wrong", "separator"):
            cause = "ocr" if right and right == set(got.word_ids) else "selection"
        elif outcome == "missed":
            cause = "not_selected" if right else "not_read"
        if got.box is not None:
            box_hit = got.page == page and overlaps(got.box, box)
    return Row(
        doc=doc,
        damage=spec["damage"],
        field=got.name,
        kind=got.kind,
        truth=truth,
        value=got.value,
        second_value=got.second_value,
        outcome=outcome,
        second_outcome=compare(got.kind, truth, got.second_value),
        status=got.status,
        group=group,
        cause=cause,
        box_hit=box_hit,
    )


# ---------------------------------------------------------------- run

Pipeline = Callable[[bytes, list[FieldSpec], Settings], ExtractionResult]
FIRST_GUESS_USD = 0.006  # above the cost of the two calls at the default prices and the output limit
NO_MORE_CALLS = {"model_not_configured", "model_budget_reached"}


def evaluate(docs: list[Path], settings: Settings, max_usd: float, pipeline: Pipeline) -> dict[str, Any]:
    """Run each document, with the same number of tries as the worker. A failed document has no rows."""
    rows: list[Row] = []
    done: list[dict[str, Any]] = []
    spent, guess, stopped = 0.0, FIRST_GUESS_USD, None
    todo = [(path, 1) for path in docs]
    while todo and stopped is None:
        if spent + guess > max_usd:
            stopped = f"The next document can go over the limit of ${max_usd:.2f}."
            break
        path, attempt = todo.pop(0)
        spec = json.loads(path.with_suffix(".json").read_text())
        fields = [FieldSpec(**f) for f in spec["fields"]]
        start = time.perf_counter()
        try:
            result = pipeline(path.read_bytes(), fields, settings)
        except ExtractionError as error:
            spent += guess  # a failed call can also cost money, and its price is not known
            if error.retryable and attempt < settings.max_attempts:
                time.sleep(settings.retry_base_s * 2 ** (attempt - 1))
                todo.insert(0, (path, attempt + 1))
                continue
            done.append({"doc": path.stem, "error": error.code})
            if error.code in NO_MORE_CALLS:
                stopped = f"{error.code}: {error.message}"
            continue
        seconds = round(time.perf_counter() - start, 2)
        usage = result.usage.model_dump()
        done.append(
            {"doc": path.stem, "error": None, "seconds": seconds, "timings_ms": result.timings_ms, **usage}
        )
        rows += [make_row(path.stem, spec, field, result.words) for field in result.fields]
        spent += result.usage.cost_usd
        guess = max(guess, 2 * result.usage.cost_usd)
    return {
        "model": settings.openai_model,
        "reasoning_effort": settings.openai_reasoning_effort,
        "check_below_score": settings.check_below_score,
        "stopped": stopped,
        "not_run": [path.stem for path, _ in todo],
        "documents": done,
        "rows": [asdict(row) for row in rows],
    }


# ---------------------------------------------------------------- report


def percentile(values: list[float], percent: int) -> float:
    """Nearest rank."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * percent // 100) - 1)] if ordered else 0.0


def _table(head: list[str], lines: list[list[Any]]) -> str:
    rows = [head, ["---"] * len(head), *lines]
    return "\n".join("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)


def _source(name: str, rows: list[dict[str, Any]], outcome: str, value: str) -> list[Any]:
    counts = [
        sum(r[outcome] == o for r in rows) for o in ("correct", "separator", "wrong", "missed", "invented")
    ]
    spaces = sum(r[outcome] == "wrong" and only_spaces(r["truth"], r[value]) for r in rows)
    return [name, *counts, spaces]


def _cell(text: str | None) -> str:
    return "(none)" if text is None else "`" + text.replace("|", "/").replace("`", "'") + "`"


def report(run: dict[str, Any]) -> str:
    rows = run["rows"]
    good = [d for d in run["documents"] if not d["error"]]
    failed = [f"{d['doc']} ({d['error']})" for d in run["documents"] if d["error"]]
    parts = [
        f"## {run.get('set', '')}, {run['model']}, effort {run['reasoning_effort']}",
        f"{len(good)} documents and {len(rows)} fields. {len(failed)} documents failed, "
        f"{len(run['not_run'])} did not run.",
    ]
    if failed:
        parts.append("Failed, and not in the tables: " + ", ".join(failed))
    if run["stopped"]:
        parts.append(f"**The run stopped early.** {run['stopped']}")

    head = [
        "each read alone",
        "correct",
        "wrong separator",
        "wrong value",
        "missed",
        "invented",
        "only spaces wrong*",
    ]
    ocr = _source("(a) OCR words and selection", rows, "outcome", "value")
    second = _source("(b) second read", rows, "second_outcome", "second_value")
    parts += [_table(head, [ocr, second]), "\\* This is a part of `wrong value`."]

    views = {"all": rows}
    for key, names in (
        ("damage", ("clean", "light", "strong")),
        ("kind", ("text", "money", "date", "number")),
    ):
        views |= {name: [r for r in rows if r[key] == name] for name in names}
    lines = [
        [text, *(sum(r["group"] == group for r in view) for view in views.values())]
        for group, text in GROUPS.items()
    ]
    lines.append(["fields", *(len(view) for view in views.values())])
    parts.append(_table(["(c) complete pipeline", *views], lines))

    boxes = [r["box_hit"] for r in rows if r["box_hit"] is not None]
    seconds = [d["seconds"] for d in good]
    cost = sum(d["cost_usd"] for d in good)
    parts.append(
        f"The box is at the true position for {sum(boxes)} of {len(boxes)} values. "
        f"Tokens: {sum(d['input_tokens'] for d in good)} in, {sum(d['output_tokens'] for d in good)} out. "
        f"Cost: ${cost:.4f}, ${cost / max(1, len(good)):.5f} for each document. "
        f"Time: p50 {percentile(seconds, 50):.1f} s, p95 {percentile(seconds, 95):.1f} s."
    )
    listed = [r for r in rows if r["group"] != "right"]
    if listed:
        cells = [
            [
                r["doc"],
                r["field"],
                *map(_cell, (r["truth"], r["value"], r["second_value"])),
                r["status"],
                r["group"],
            ]
            + [r["cause"] or ""]
            for r in sorted(listed, key=lambda r: list(GROUPS).index(r["group"]), reverse=True)
        ]
        head = ["document", "field", "truth", "value", "second value", "status", "group", "cause"]
        parts += ["Every error and every false alarm:", _table(head, cells)]
    return "\n\n".join(parts)


# ---------------------------------------------------------------- command


def documents(name: str) -> list[Path]:
    return sorted(p for p in (DOCS / name).iterdir() if p.suffix in (".png", ".pdf"))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--set", choices=["dev", "test", "final"], required=True)
    parser.add_argument("--model")
    parser.add_argument("--price-in", type=float, help="USD for 1M input tokens, needed with --model")
    parser.add_argument("--price-out", type=float, help="USD for 1M output tokens, needed with --model")
    parser.add_argument("--limit", type=int, help="run only this number of documents")
    parser.add_argument("--max-usd", type=float, default=0.50)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be 1 or more")

    changes = {
        "openai_model": args.model,
        "price_input_per_million": args.price_in,
        "price_output_per_million": args.price_out,
    }
    settings = get_settings()
    if args.model not in (None, settings.openai_model) and None in changes.values():
        parser.error("give --price-in and --price-out for a different model, or the cost limit is wrong")
    settings = settings.model_copy(update={k: v for k, v in changes.items() if v is not None})

    from docpointer.files import load_pages
    from docpointer.ocr import read_words
    from docpointer.pipeline import run as pipeline

    # The first call loads the OCR model. Do this before the clock starts.
    read_words(load_pages(documents("dev")[0].read_bytes(), settings))

    docs = documents(args.set)
    if args.limit and args.limit < len(docs):  # take them from the complete list, to see different layouts
        docs = [docs[i * len(docs) // args.limit] for i in range(args.limit)]
    earlier = len(list(RUNS.glob(f"*-{args.set}-*.json")))
    if args.set != "dev" and earlier:
        print(f"Caution: this set already has {earlier} saved run(s).\n", file=sys.stderr)

    now = datetime.now(UTC)
    out = {"set": args.set, "recorded_at": now.isoformat(timespec="seconds"), "earlier_runs": earlier}
    out |= evaluate(docs, settings, args.max_usd, pipeline)
    RUNS.mkdir(parents=True, exist_ok=True)
    model = re.sub(r"[^\w.-]", "_", settings.openai_model)
    path = RUNS / f"{now:%Y%m%dT%H%M%S}-{args.set}-{model}.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n")
    print(report(out))
    print(f"\nSaved: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
