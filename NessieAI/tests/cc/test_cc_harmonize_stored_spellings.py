"""Harmonizing reads the stored spellings, never an earlier listing's values.

Pins the skill's wording, and why it matters: the skill's own snippet over case-folded values reports changes that the stored
spellings do not need. It cannot show what the model does; that is a paid Container-CC turn.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SKILL = (ROOT / "NessieAI/docker/cc-runtime/build_context/plugins/nextseek/skills/nextseek-batch-upload/SKILL.md"
         ).read_text(encoding="utf-8")
CONTEXT = str(ROOT / "NessieAI/chat_nextseek/src/chat_nextseek/context") + "/"


def _snippet() -> dict:
    code = re.search(r"## Harmonizing values.*?```python\n(.*?)```", SKILL, re.S).group(1)
    ns: dict = {}
    exec(code.replace("/app/plugins/nextseek/context/", CONTEXT), ns)
    return ns


def test_step_one_reads_the_stored_spellings_and_never_an_earlier_listing():
    [step] = re.findall(r"^1\. Read the stored spellings.*$", SKILL, re.M)
    assert "whichever attribute" in step and "nextseek-aggregate" in step
    assert "Never take a Before value or a count from an earlier listing" in step
    assert "previous turn's rows when it listed them" not in SKILL


@pytest.mark.parametrize("sample_type, attribute", [("MUS", "Genotype"), ("TIS", "Organ")])
def test_a_case_folded_value_counts_as_a_change_the_stored_spelling_does_not(sample_type, attribute):
    ns = _snippet()
    [entry, *_] = ns["covering"](sample_type, attribute)
    records = json.loads(Path(CONTEXT + entry["file"]).read_text(encoding="utf-8"))
    term = next(r["TERM"] for r in records if r["TERM"] != r["TERM"].lower())
    folded = term.lower()
    # The stored spelling is the house term, so nothing changes; the folded one reads as a change.
    assert ns["match"](entry, term)["TERM"] == term
    assert ns["match"](entry, folded)["TERM"] == term and folded != term
