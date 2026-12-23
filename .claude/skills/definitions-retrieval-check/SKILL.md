---
name: definitions-retrieval-check
description: >-
  Use when sample type or assay definitions change (a Definitions admin edit batch, a definitions update or
  sync, a release that carries definitions) and you need to know whether Nessie's entity agent still sees
  the right sample types and assays: "check the new definitions against Nessie", "old vs new definitions",
  "did the definitions update break retrieval", "rerun the embedding comparison". Also before a release that changes
  the shortlist code or the embedder ("is the new matching better", "any regressions"). Local, network off, no LLM.
  Not for editing definitions (the Definitions admin page) or copying them from production
  (definitions-from-prod).
---

# Definitions retrieval check

Nessie's entity agent never sees the whole catalog. Each question gets a **shortlist**: a lexical score and a
MiniLM embedding rank fused, then a dynamic cutoff (0.7 / min 10 / max 80) over every sample type and over
the box's served assays (`dmac.internal_assays` titles joined to their definitions by name,
`assay_catalog.min_assays`). The agent picks from that shortlist almost every time, so **an entity that
leaves the shortlist is an entity the user will not get**. This check runs every test and user question
through the real shortlist code twice, once with the old definitions and once with the new, and reports
what left, what joined and which definition rows caused it.

Everything runs in a `--network none` container from the local `nextseek-nextseek:latest` image, with this
checkout's `NessieAI/` mounted read-only. Both embedders are baked into the image. Cost: $0, about 3 minutes
per embedder for about 1,000 questions.

## Inputs

| input | where it comes from |
|---|---|
| new definitions | `GET /nextseek_api/definitions/export/` on the box that holds them (any login), saved as JSON |
| old definitions | production's definitions: a `definitions_from_prod` dump (the `definitions-from-prod` skill reads it), or production's export |
| served assay titles | `tables["dmac.internal_assays"]` in that production dump. Use the same list for old and new, plus any internal assay the change adds |
| questions | `NessieAI/tests/nessie_tests/` (corpus and user-question files), plus any pulled run folders that hold cases files |
| production's recorded turns | pulled production run folders (`turns.json` + `tasks/<id>.json`) from the last week, for the replay and for production's own picks |
| C-numbers (optional) | the change's edit list (JSON entries with `table`, `key`, `action`, `bullets`) |

## Steps

Work in a scratch folder outside the repo (`W` below), with `S=.claude/skills/definitions-retrieval-check/scripts`.

1. **Questions and recorded turns.**
   `python3 $S/collect_questions.py NessieAI/tests/nessie_tests $W/questions.json <run folders...>`
   `python3 $S/extract_recorded.py $W/recorded_all.json <run folders...>`
   The headline set is corpus + user questions. Cases-only questions are reported separately.
2. **Catalogs.**
   `python3 $S/build_catalogs.py <old defs> $W/run/old --served <prod dump> [--ids <an export>]`
   `python3 $S/build_catalogs.py <new defs> $W/run/new --served <prod dump> [--add-served "<new title>"]`
   The mappers are read from `config.py` at run time, so they match the code under test.
   Row order matters: equal scores keep the catalog's order, which is the table's own (oldest row first), while an
   export is sorted by code. Put an export's rows in the order of an earlier dump, with the rows created since after
   them in the order they were created, or the replay in step 3 matches the sets and not the order.
3. **Replay production first (the gate on everything after it).** Put the recent production turns that have
   `shortlist.enabled` into `$W/replay_turns.json` (a JSON list of `recorded_all.json` rows), then run
   `HARNESS_REPO=<checkout of the commit production ran> bash $S/run.sh $W minilm -e HARNESS_MODE=replay`: newer
   shortlist code gives other lists on purpose. Every turn's sample-type and assay shortlist must equal
   production's record, and so must every embedding rank.
   - If they do not match, stop. The old catalog, the code, the model or the cutoff differs from production,
     and every later number would be about a system nobody runs.
   - Replay the other embedder too. The one that matches is production's model.
4. **Compare.** `bash $S/run.sh $W minilm`, then `bash $S/run.sh $W bge`.
5. **Score.** `python3 $S/analyze.py $W $W/results_all-MiniLM-L6-v2.json [<edits dir>]` (and the same for bge),
   then `python3 $S/build_tables.py $W/TABLES.md $W/analysis_*.json`. For each loss,
   `python3 $S/explain_lex.py $W $W/analysis_<model>.json NessieAI/chat_nextseek/src/chat_nextseek/helpers/tools/catalog_match.py`
   prints the question words the row stopped (or started) matching.
6. **What-ifs, when a cause needs proof.** Copy `run/new` to `run/<name>`, change one thing (drop the
   retired rows, index served assays only), run `bash $S/run.sh $W minilm -e HARNESS_VERSIONS=old,<name> -e HARNESS_TAG=_<name>`
   and `NEW_VERSION=<name> python3 $S/analyze.py $W $W/results_all-MiniLM-L6-v2_<name>.json`.

7. **A code change: old code against new code, on the same definitions.** The release gate for a change to
   `catalog_match.py`, `catalog_semantic.py`, `assay_catalog.py` or the embedder. Run both checkouts, then compare:
   `HARNESS_REPO=<old checkout> bash $S/run.sh $W minilm -e HARNESS_VERSIONS=new -e HARNESS_TAG=_before`
   `bash $S/run.sh $W minilm -e HARNESS_VERSIONS=new -e HARNESS_TAG=_after`
   `python3 $S/compare_code.py $W $W/results_all-MiniLM-L6-v2_before.json $W/results_all-MiniLM-L6-v2_after.json --accepted <file>`
   It lists every labelled item gained and lost, every retired row now hidden behind its replacement, and every row that
   vanished from all shortlists, and exits 1 on a vanished row or a loss nobody has explained. A failed `run.sh` exits
   nonzero: do not compare after one, its older results file is still there. A person accepts a loss, by name, in the `--accepted` file; never add one to make it pass.
   Run it on the merged commit, and again on each box's own definitions before that box is rebuilt.

One container at a time: on a laptop, wait for any other test container to finish first (`docker ps`).

## Labels (what "should reach the agent" means)

- **gold**: `entity_sampletype_codes contains X` in a question's pass criteria, unioned across every file
  that holds the question.
- **named assays**: a served assay title or alternative name written in the question.
- **production's picks**: the sample types and assays production's entity agent chose for the same
  question. Some picks come from post-model rules (house types, category types), so compare old against
  new, never against 100%.

## Reading the result

No regression means **no labelled entity leaves the shortlist on production's embedder.** Each loss needs
a cause, named as a definitions row (with its C-number where there is one), and a fix written as a rule
about a kind of row or word, never a patch for one question. Then check whether a post-model rule rescues
the loss (`agents/entity.py` `HOUSE_SAMPLE_TYPES`): if one does, the user is not affected.

| symptom | usual cause |
|---|---|
| a type drops though its tags still match the question | other rows share more of the question's common words; `explain_lex.py` shows the words. A word that says nothing about any sample goes into `FILLER_WORDS` (`catalog_match.py`), after a run with and without it |
| a "Retired: use X" row still enters a shortlist | the question names it, or this box does not serve X, and both are meant (`catalog_match._on_offer`); otherwise its description does not open with "Retired: use" |
| assay shortlists change size | the served titles changed: only rows the box serves are ranked |
| embedding rank falls after a rewrite | MiniLM reads 256 tokens and the description is embedded last; check the truncation counts in the results meta |
| a new column changes nothing | check whether anything under `NessieAI/` reads it (`git grep <column> -- NessieAI`) before measuring |

## Report

Lead with the replay result. Then give:
- the lost and gained counts per label on production's embedder;
- every lost entity, with its question and cause;
- the rows that moved the most questions;
- what was not checked.

Changes to what steers Nessie (catalog filters, scoring, the embedder) go to the operator as a one-page
summary before anyone builds them. The paid follow-up runs the entity agent itself on old, old again (the
noise baseline) and new, with the same model and questions. It needs the operator's go with a model, a
call count and a cost cap.
