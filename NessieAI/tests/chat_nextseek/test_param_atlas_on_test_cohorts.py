"""The shipped param-atlas rules on the pipeline-scenario test cohorts, as their stories expect.

The cohorts are the definitions `scripts/pipeline_scenarios/make_test_cohorts.py` uploads
(`scripts/pipeline_scenarios/cohorts/<name>.json`). Each D.SEQ row is flattened with its
ancestors, root first and the leaf winning, as `_flatten_lineage` does for resolve_samples. A
rule that asks on one of these cohorts would stop a ruled story that expects a built launch.
"""
import json
import warnings
from pathlib import Path

import pytest

from chat_nextseek.seqera.param_atlas import (
    check_row_column_params,
    evaluate_leaf,
    load_param_atlas,
)

COHORTS = Path(__file__).resolve().parents[3] / "scripts" / "pipeline_scenarios" / "cohorts"


@pytest.fixture(scope="module")
def atlas():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return load_param_atlas()


def _leaves(name: str) -> dict[str, dict]:
    """{leaf Name: flattened metadata} for every D.SEQ row of a test cohort."""
    levels = json.loads((COHORTS / f"{name}.json").read_text())["levels"]
    by_name = {row["Name"]: row for level in levels for row in level["rows"]}
    out = {}
    for row in next(level for level in levels if level["sample_type"] == "D.SEQ")["rows"]:
        chain, cur = [], row
        while cur is not None:
            chain.append(cur)
            cur = by_name.get(cur.get("Parent"))
        merged: dict = {}
        for md in reversed(chain):
            merged.update({k: v for k, v in md.items() if v not in (None, "")})
        out[row["Name"]] = merged
    return out


def _evidence(pipeline, cohort, atlas):
    return {uid: evaluate_leaf(pipeline, md, atlas) for uid, md in _leaves(cohort).items()}


def test_the_riboseq_cohort_types_both_libraries_riboseq(atlas):
    """NTC-RIBO-2 is deposited as LibraryStrategy RNA-Seq; its SequencingType, LibraryType and
    Protocol say ribosome profiling, so it is not corrected to rnaseq."""
    evidence = _evidence("riboseq", "riboseq", atlas)
    assert {uid: v["type"]["value"] for uid, v in evidence.items()} == {
        "NTC-RIBO-1": "riboseq", "NTC-RIBO-2": "riboseq"}
    rows = [{"sample": uid, "type": "riboseq", "strandedness": "auto"} for uid in evidence]
    out = check_row_column_params("riboseq", rows, evidence, atlas)
    assert out["ask_uids"] == [] and out["corrections"] == []
