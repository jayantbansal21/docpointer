"""Run the pipeline one time on each sample and write `samples/<id>/saved.json` and `samples/index.json`.

    .venv/bin/python eval/record_samples.py [--only receipt]

This makes two paid calls to OpenAI for each sample. A failure keeps the old `saved.json`.
`index.json` has the same content as `GET /v1/samples`, for a static web page.
"""

import argparse
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from run_eval import ROOT, compare

from docpointer.api import SAMPLE_IDS
from docpointer.config import Settings, get_settings
from docpointer.types import ExtractionResult, FieldSpec

SAMPLES = ROOT / "samples"


def write_index(samples: Path = SAMPLES) -> None:
    metas = [json.loads((samples / sample_id / "meta.json").read_text()) for sample_id in SAMPLE_IDS]
    index = [{name: meta[name] for name in ("id", "title", "note", "fields")} for meta in metas]
    (samples / "index.json").write_text(json.dumps(index, ensure_ascii=False) + "\n")


def record(
    folder: Path,
    settings: Settings,
    pipeline: Callable[[bytes, list[FieldSpec], Settings], ExtractionResult],
) -> dict[str, Any]:
    meta = json.loads((folder / "meta.json").read_text())
    data = next(folder.glob("document.*")).read_bytes()
    result = pipeline(data, [FieldSpec(**f) for f in meta["fields"]], settings)

    def correct(name: str, kind: str, value: str | None) -> bool:
        return compare(kind, meta["truth"][name], value) == "correct"

    typed = [
        {"name": f.name, "value": f.second_value, "correct": correct(f.name, f.kind, f.second_value)}
        for f in result.fields
    ]
    saved = {
        **meta,
        "result": result.model_dump(),
        "typed": {"model": result.usage.model, "fields": typed},
        "pointed_correct": {f.name: correct(f.name, f.kind, f.value) for f in result.fields},
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    (folder / "saved.json").write_text(json.dumps(saved, ensure_ascii=False) + "\n")
    return saved


def main() -> None:
    from docpointer.pipeline import run

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--only", choices=SAMPLE_IDS)
    args = parser.parse_args()
    write_index()
    for sample_id in [args.only] if args.only else SAMPLE_IDS:
        saved = record(SAMPLES / sample_id, get_settings(), run)
        print(f"\n{sample_id}: ${saved['result']['usage']['cost_usd']:.5f}")
        for field in saved["result"]["fields"]:
            name = field["name"]
            print(
                f"  {name}: truth={saved['truth'][name]!r} value={field['value']!r}"
                f" second={field['second_value']!r} status={field['status']}"
            )


if __name__ == "__main__":
    main()
