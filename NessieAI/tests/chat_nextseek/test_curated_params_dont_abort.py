"""Curated params must not produce a combination the pipeline rejects or a hidden download.

Every assertion here encodes a gate read out of a pinned workflow's own .nf source on
2026-08-05, after detaxizer was cancelled 4.2 GB into a 64 GB database download that
its template said would not happen.

The lesson these guard: **a param named `skip_x` or set to `false` is not evidence
that x is off.** It has to be read against the workflow's actual gating. Three of the
four pipelines audited on that basis turned out to be wrong.
"""
import json
from pathlib import Path

from NessieAI.paths import CHAT_NEXTSEEK_DIR

import pytest

from chat_nextseek.seqera.pipeline_params import build_run_params
from chat_nextseek.seqera.schema_check import check_params

# Their subject is another check; the parameter-choice gate is tested in test_param_choice.py.
pytestmark = pytest.mark.usefixtures("params_already_chosen")

TEMPLATES = CHAT_NEXTSEEK_DIR / "src/chat_nextseek/reports/templates/nfcore"
FIXTURES = Path(__file__).parent / "fixtures" / "nfcore"


@pytest.fixture(autouse=True)
def _pinned_schemas(monkeypatch):
    """Serve every schema configure_run fetches from the pinned fixtures, never GitHub: a test
    that patches check_params alone still reaches missing_required. A pipeline with no fixture
    is unavailable, which the checks treat as a skip."""
    from chat_nextseek.seqera import schema_check

    def get(pipeline, revision):
        return {"nextflow_schema": json.loads((FIXTURES / f"{pipeline}.nextflow_schema.json").read_text())}
    monkeypatch.setattr(schema_check, "get_schema", get)


def curated(key):
    """The params we would actually send, defaults merged, no agent overrides."""
    merged, errors, _status = build_run_params(key, {}, None)
    assert errors == [], f"{key}: curated params do not validate: {errors}"
    return merged


# --- mag: skip_binqc + any run_<tool> is a hard error --------------------------

def test_mag_does_not_combine_skip_binqc_with_a_bin_qc_tool():
    """subworkflows/local/utils_nfcore_mag_pipeline/main.nf:

        if (params.skip_binqc && (params.run_busco || params.run_checkm || params.run_checkm2))
            error("Both --skip_binqc and --run_<bin_qc_tool_name> are specified!")

    mag 5.5.0 defaults run_busco to TRUE, so shipping skip_binqc without also
    turning run_busco off aborted the run before a single task started.
    """
    p = curated("mag")
    if p.get("skip_binqc"):
        for tool in ("run_busco", "run_checkm", "run_checkm2"):
            assert p.get(tool) is False, (
                f"mag sets skip_binqc but leaves {tool} at the pipeline default (run_busco "
                f"defaults to TRUE) — the run will error() at validation")


def test_mag_keeps_the_gtdb_database_unstaged():
    """workflows/mag.nf: gtdb = params.skip_binqc || params.skip_gtdbtk ? false : params.gtdb_db

    gtdb_db defaults to a remote GTDB R232 tarball, so at least one skip must hold."""
    p = curated("mag")
    assert p.get("skip_binqc") or p.get("skip_gtdbtk"), (
        "neither skip_binqc nor skip_gtdbtk is set — mag will stage the GTDB-Tk database")


# --- bacass: assembly_type is chosen, not left to the pipeline ----------------

def test_bacass_sets_assembly_type():
    """bacass before 2.7.0 had no default for assembly_type and error()ed without one; 2.7.0
    defaults to 'auto', which routes by the filled read columns and suffixes output ids. The
    curated value stays an explicit read type, so a run never depends on either."""
    p = curated("bacass")
    assert p.get("assembly_type") in ("short", "long", "hybrid"), (
        "bacass's assembly_type is left to the pipeline: an abort before 2.7.0, auto-routing "
        "with relabelled ids from 2.7.0")


def test_bacass_skips_both_database_steps():
    """Its validator error()s on !skip_kraken2 && !kraken2db, and the same for kmerfinder."""
    p = curated("bacass")
    assert p.get("skip_kraken2") is True and not p.get("kraken2db")
    assert p.get("skip_kmerfinder") is True and not p.get("kmerfinderdb")


def test_bacass_annotation_tool_needs_no_database():
    p = curated("bacass")
    assert p.get("annotation_tool") == "prokka", (
        "bakta/dfast need a database that is not provisioned; prokka does not")


# --- seqinspector: the default bundle, and what it drags in -------------------

def test_seqinspector_default_bundle_excludes_kraken2():
    """The 'default' bundle is fastqc, fastqscreen, fq_lint,
    picard_collectmultiplemetrics, rundirparser, seqfu_stats, sequali. kraken2 is NOT
    in it, and the pipeline error()s if kraken2 is requested with no kraken2_db — so
    there is no silent download here. Guards the tools list against drift."""
    p = curated("seqinspector")
    assert p.get("tools_bundle") == "default"
    assert not p.get("tools"), "an explicit tools list overrides the bundle — re-check kraken2"
    if "kraken2" in str(p.get("tools") or "") + str(p.get("tools_bundle") or ""):
        assert p.get("kraken2_db"), "kraken2 requested without a database"


def test_seqinspector_skips_fastqscreen_until_references_are_curated():
    """fastqscreen IS in the default bundle, and fastq_screen_references defaults to an
    EXAMPLE csv shipped with the pipeline that points at three S3 iGenomes indices.
    Screening against an example set is not a curated choice."""
    p = curated("seqinspector")
    skipped = str(p.get("skip_tools") or "")
    assert "fastqscreen" in skipped or p.get("fastq_screen_references"), (
        "fastqscreen is enabled with no curated reference CSV — it will pull the example "
        "S3 references")


# --- ampliseq: primers, or an explicit skip --------------------------------------

def test_ampliseq_elicits_primers_rather_than_defaulting_them():
    """utils_nfcore_ampliseq_pipeline/main.nf (3.1.0; FW_primer and RV_primer before 3.0.0):

        if ( ... && (!params.primer_fwd || !params.primer_rev) && !params.skip_cutadapt )
            error("Incompatible parameters: `--primer_fwd` and `--primer_rev` are required for primer trimming. ...")

    Primers are a bench fact, so they are asked for. Leaving them null with no
    elicitation -- which is how the template shipped -- aborts the run."""
    from chat_nextseek.seqera.user_params import missing_user_params
    asked = {s["name"] for s in missing_user_params("ampliseq", {})}
    assert asked == {"primer_fwd", "primer_rev"}
    # skip_cutadapt is the pipeline's own escape hatch and must satisfy the gate.
    assert missing_user_params("ampliseq", {"skip_cutadapt": True}) == []


def test_ampliseq_primer_validation_rejects_junk():
    from chat_nextseek.seqera.user_params import validate_user_params
    assert validate_user_params("ampliseq", {"primer_fwd": "GTGY CAGC"})      # spaces
    assert validate_user_params("ampliseq", {"primer_fwd": "GTGYCAGC-MGCC"})  # punctuation
    assert validate_user_params(
        "ampliseq", {"primer_fwd": "GTGYCAGCMGCCGCGGTAA",
                     "primer_rev": "GGACTACNVGGGTWTCTAAT"}) == []             # IUPAC is fine


# --- the standing rule --------------------------------------------------------

@pytest.mark.parametrize("key", ["detaxizer", "mag", "bacass", "seqinspector", "ampliseq"])
def test_templates_record_why_their_skip_flags_are_load_bearing(key):
    """Each of these has at least one param whose value prevents a download or an abort.
    The template must say so, or the next person will 'tidy' it away."""
    doc = json.loads((TEMPLATES / f"{key}.json").read_text())
    blob = json.dumps(doc).lower()
    assert any(w in blob for w in ("abort", "error()", "download", "not provisioned", "staged")), (
        f"{key}: nothing in the template explains why its curated params matter")


def test_detaxizer_still_avoids_the_kraken2_default():
    """The regression that started this: Kraken2 is detaxizer's FALLBACK classifier, so
    classification_kraken2=false does not disable it — bbduk must be on instead."""
    p = curated("detaxizer")
    assert p.get("classification_bbduk") is True, (
        "with both classifiers off detaxizer runs Kraken2 and stages a 64 GB database")
    assert p.get("fasta_bbduk"), (
        "bbduk with no fasta_bbduk falls back to getGenomeAttribute('fasta') — iGenomes on S3")


# --- sample ids the pipeline will actually accept -----------------------------

def test_ampliseq_sample_ids_are_sanitised_and_traceable(tmp_path):
    """ampliseq demands ^[a-zA-Z][a-zA-Z0-9_]+$ for sample (sampleID before 3.0.0). A NExtSEEK UID
    (D.SEQ-230512FOR-287-PUB) fails on the dot and the hyphens, and the run aborts at
    samplesheet validation — AFTER the reads have been downloaded. Found on a real
    Luria run, 2026-08-05."""
    import csv
    import re as _re
    from chat_nextseek.seqera.emitter import (
        PIPELINE_SAMPLE_ID_RULES, SAMPLE_ID_PROVENANCE_COLUMN, emit_nfcore_artifacts)

    uid = "D.SEQ-230512FOR-287-PUB"
    emit_nfcore_artifacts(
        tmp_path, pipeline="ampliseq", samplesheet_rows=[{"sample": uid}],
        resolutions=[], launch_plan=None, tower_env=None,
        accession_metadata={uid: {"Link_PrimaryData": "/net/x/a_R1.fastq.gz"}})
    row = next(iter(csv.DictReader((tmp_path / "samplesheet.csv").open(newline=""))))
    pattern = PIPELINE_SAMPLE_ID_RULES["ampliseq"]["pattern"]
    assert _re.fullmatch(pattern, row["sample"]), row["sample"]
    # The original must survive, or a result cannot be traced back to its record.
    assert row[SAMPLE_ID_PROVENANCE_COLUMN] == uid


# ampliseq's rule predates the fixtures and was confirmed by hand at 2.10.0; its 3.1.0 fixture now proves it.
_ID_RULES_CONFIRMED_BY_HAND: set[str] = set()
# Rules that use the stricter half of their schema's pattern on purpose (the emitter's comment
# above PIPELINE_SAMPLE_ID_RULES says why): what they write must still pass the schema's own.
_ID_RULES_NARROWER_THAN_SCHEMA = {"rnasplice"}


def test_only_pipelines_that_need_it_get_their_ids_rewritten(tmp_path):
    """Mangling an id that did not need mangling loses traceability for no gain.
    Every other catalogued pipeline declares ^\\S+$, which a UID already satisfies."""
    import csv
    import re as _re
    from chat_nextseek.seqera.emitter import PIPELINE_SAMPLE_ID_RULES, emit_nfcore_artifacts

    uid = "D.SEQ-230512FOR-287-PUB"
    for key, rule in PIPELINE_SAMPLE_ID_RULES.items():
        # A rule must be needed: a NExtSEEK UID breaks the pipeline's own id pattern ...
        assert not _re.fullmatch(rule["pattern"], uid), f"{key}'s id rule would rewrite nothing"
        # ... and that pattern is the pinned schema's, read off its committed fixture
        if key in _ID_RULES_CONFIRMED_BY_HAND:
            continue
        fixture = FIXTURES / f"{key}.schema_input.json"
        assert fixture.exists(), f"{key}: commit its pinned schema_input.json fixture to prove its id rule"
        declared = json.loads(fixture.read_text())["items"]["properties"][rule["column"]]["pattern"]
        if key in _ID_RULES_NARROWER_THAN_SCHEMA:
            from chat_nextseek.seqera.emitter import sanitize_sample_id
            assert _re.fullmatch(declared, sanitize_sample_id(uid, rule["pattern"])), key
            continue
        assert declared == rule["pattern"], (key, declared, rule["pattern"])
    for key in ("rnaseq", "detaxizer", "seqinspector"):
        out = tmp_path / key
        emit_nfcore_artifacts(
            out, pipeline=key, samplesheet_rows=[{"sample": uid}], resolutions=[],
            launch_plan=None, tower_env=None,
            accession_metadata={uid: {"Link_PrimaryData": "/net/x/a_R1.fastq.gz"}})
        row = next(iter(csv.DictReader((out / "samplesheet.csv").open(newline=""))))
        assert row["sample"] == uid, f"{key} rewrote an id it did not need to"


def _rnasplice_sample_schema():
    return json.loads((FIXTURES / "rnasplice.schema_input.json").read_text())["items"]["properties"]["sample"]


@pytest.mark.parametrize("uid", ["D.SEQ-230512FOR-287-PUB", "NA"])
def test_rnasplice_sample_ids_are_r_names_and_traceable(tmp_path, uid):
    """rnasplice 2.0.0's assets/schema_input.json makes `sample` a valid R name: a letter or '.'
    first, then only letters, digits, '.' and '_', and no R reserved word. A NExtSEEK UID fails
    on its hyphens, and nf-schema would abort the run at samplesheet validation. The UID stays
    in nextseek_uid, and cohort.json records the name nf-core sees, which is the name the run's
    files and MultiQC rows carry when reingest matches them to the launch record."""
    import csv
    import re as _re
    from chat_nextseek.seqera.emitter import SAMPLE_ID_PROVENANCE_COLUMN, emit_nfcore_artifacts

    emit_nfcore_artifacts(
        tmp_path, pipeline="rnasplice",
        samplesheet_rows=[{"sample": uid, "accession": "D.SEQ-230512FOR-287-PUB",
                           "strandedness": "reverse", "condition": "EC"}],
        resolutions=[], launch_plan=None, tower_env=None,
        accession_metadata={"D.SEQ-230512FOR-287-PUB": {"Link_PrimaryData": "/net/x/a_R1.fastq.gz"},
                            uid: {"Link_PrimaryData": "/net/x/a_R1.fastq.gz"}})
    row = next(iter(csv.DictReader((tmp_path / "samplesheet.csv").open(newline=""))))
    spec = _rnasplice_sample_schema()
    assert _re.search(spec["pattern"], row["sample"]), row["sample"]
    assert row["sample"] not in spec["not"]["enum"], row["sample"]
    assert row[SAMPLE_ID_PROVENANCE_COLUMN] == uid
    (entry,) = json.loads((tmp_path / "cohort.json").read_text())
    assert entry["nfcore_sample"] == row["sample"]
    assert entry["d_seq_uid"] == "D.SEQ-230512FOR-287-PUB"


def test_rnasplice_defaults_pass_the_pinned_schema():
    """2.0.0 removed max_cpus, max_memory and max_time (process.resourceLimits caps a task;
    Luria writes it in luria.config). The menu names only params 2.0.0 declares, and the
    catalog, template and schema name the same required columns. Which analyses run is set
    from the question; unsteered, IsoformSwitchAnalyzeR follows 2.0.0 (on) and LeafCutter
    stays off."""
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    revision = NFCORE_PIPELINE_CATALOG["rnasplice"]["default_revision"]
    assert revision == "2.0.1"
    schema = json.loads((FIXTURES / "rnasplice.nextflow_schema.json").read_text())
    params = launched("rnasplice")
    errors, skipped = check_params("rnasplice", revision, params, required=True,
                                   schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert skipped is None and errors == []
    template = json.loads((TEMPLATES / "rnasplice.json").read_text())
    errors, _ = check_params("rnasplice", revision, {n: None for n in template["params"]},
                             required=False, schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert errors == []
    assert not {"max_cpus", "max_memory", "max_time"} & set(params)
    assert params["isoformswitchanalyzer"] is True and params["leafcutter"] is False
    items = json.loads((FIXTURES / "rnasplice.schema_input.json").read_text())["items"]
    assert (set(NFCORE_PIPELINE_CATALOG["rnasplice"]["required_columns"]) - {"fastq_2"}
            == set(template["pipeline"]["required_columns"]) - {"fastq_2"}
            == set(items["required"]))


def _state(tmp_path):
    (tmp_path / "s.csv").write_text("sample\nA\n")
    return {"artifacts": {"samplesheet": str(tmp_path / "s.csv"), "base_dir": str(tmp_path)},
            "pipeline_key": "rnaseq", "bundle_key": None,
            # choose_params ran and chose nothing: these tests are about the schema check.
            "param_choice": {"pipeline_key": "rnaseq", "samplesheet": str(tmp_path / "s.csv"), "ok": False}}


def _fake_check(bad_names):
    """Stand in for check_params: error on any param named in `bad_names`."""
    def check(pipeline_key, revision, params, **kwargs):
        return ([f"param {n!r} is not a parameter of nf-core/{pipeline_key}@{revision}"
                 for n in params if n in bad_names], None)
    return check


def test_a_param_the_agent_supplied_is_rejected(monkeypatch, tmp_path):
    """An agent-supplied param the schema rejects is something the agent can fix."""
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params", _fake_check({"aligner"}))
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])
    monkeypatch.setattr(agent_tools, "build_run_params",
                        lambda k, ap, bk: ({"aligner": "bowtie2", "gencode": True}, [], "no_bundle"))

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path),
        {"pipeline_key": "rnaseq", "params": {"aligner": "bowtie2"}}, str(tmp_path)))
    assert out["ok"] is False
    assert any("aligner" in e for e in out["errors"])


def test_a_drifted_curated_default_warns_but_still_builds(monkeypatch, tmp_path):
    """A bad curated DEFAULT is our bug, not the agent's, and the agent cannot
    remove it — build_run_params merges defaults first and params can only
    override. Hard-failing here would spin the agent to MAX_ITER re-sending a
    param it has no way to drop."""
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params", _fake_check({"ghost_default"}))
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])
    monkeypatch.setattr(agent_tools, "build_run_params",
                        lambda k, ap, bk: ({"ghost_default": True, "aligner": "star_salmon"},
                                           [], "no_bundle"))

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path),
        {"pipeline_key": "rnaseq", "params": {"aligner": "star_salmon"}}, str(tmp_path)))
    assert out["ok"] is True
    assert any("ghost_default" in w for w in out["schema_check"]["curated_warnings"])


def test_a_clean_run_carries_no_warnings(monkeypatch, tmp_path):
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params", _fake_check(set()))
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path), {"pipeline_key": "rnaseq", "params": {}}, str(tmp_path)))
    assert out["ok"] is True
    assert out["schema_check"] == {"status": "ok"}


def test_an_unreachable_schema_reports_a_skip_and_still_builds(monkeypatch, tmp_path):
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params",
                        lambda k, r, p, **kw: ([], "rnaseq@3.18.0 schema unavailable (read timeout)"))
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path), {"pipeline_key": "rnaseq", "params": {}}, str(tmp_path)))
    assert out["ok"] is True
    assert out["schema_check"]["status"] == "skipped"
    assert "read timeout" in out["schema_check"]["reason"]


def test_the_revision_checked_is_the_revision_that_will_run(monkeypatch, tmp_path):
    from chat_nextseek.pipeline import agent_tools

    seen = {}

    def spy(pipeline_key, revision, params, **kwargs):
        seen["revision"] = revision
        return [], None

    monkeypatch.setattr(agent_tools, "check_params", spy)
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])
    state = _state(tmp_path)

    agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "rnaseq", "params": {}, "revision": "3.14.0"},
        str(tmp_path))
    assert seen["revision"] == "3.14.0"          # an explicit revision wins

    agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "rnaseq", "params": {}}, str(tmp_path))
    assert seen["revision"] == \
        agent_tools.NFCORE_PIPELINE_CATALOG["rnaseq"]["default_revision"]


def test_reference_flag_warnings_ride_along_without_blocking(monkeypatch, tmp_path):
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params", lambda k, r, p, **kw: ([], None))
    monkeypatch.setattr(agent_tools, "check_reference_flags",
                        lambda k, r, **kw: ["the catalog declares reference flag(s) gff"])

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path), {"pipeline_key": "rnaseq", "params": {}}, str(tmp_path)))
    assert out["ok"] is True
    assert "gff" in out["schema_check"]["reference_warnings"][0]


# --- Task 12 review round: the split must survive :675's setdefault and
# --- :697/700's genome pop, not just partition the untouched merged dict. ---

def test_a_resolved_genome_override_the_schema_rejects_warns_not_errors(monkeypatch, tmp_path):
    """A genome override that resolves to a known bundle is popped out of
    agent_params at :697/700; the `genome` that lands in `merged` comes from the
    curated reference-bundle file, not from anything the agent typed. A schema
    complaint about it is a curation error, so it must warn, not hard-fail —
    this is the trap the naive 'partition on tool_input alone' fix falls into.
    """
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params", _fake_check({"genome"}))
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])
    monkeypatch.setattr(agent_tools, "load_reference_bundles", lambda: {"bundles": {}})
    monkeypatch.setattr(agent_tools, "resolve_bundle_for_species", lambda species: "mm10_bundle")
    monkeypatch.setattr(agent_tools, "build_run_params",
                        lambda k, ap, bk: ({"genome": "GRCm39", "aligner": "star_salmon"},
                                           [], "igenomes_fallback"))

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path), {"pipeline_key": "rnaseq", "params": {"genome": "mouse"}},
        str(tmp_path)))
    assert out["ok"] is True
    assert any("genome" in w for w in out["schema_check"]["curated_warnings"])


def test_an_unresolvable_genome_override_the_schema_rejects_still_hard_fails(monkeypatch, tmp_path):
    """A genome override that does NOT resolve to a known bundle or species stays
    in agent_params (the agent's literal iGenomes key, passed through verbatim).
    The agent chose that value and CAN change it, so a schema complaint about it
    must still be a hard error — this is the case a naive 'always warn on
    genome' fix would wrongly silence.
    """
    import json

    from chat_nextseek.pipeline import agent_tools

    monkeypatch.setattr(agent_tools, "check_params", _fake_check({"genome"}))
    monkeypatch.setattr(agent_tools, "check_reference_flags", lambda k, r, **kw: [])
    monkeypatch.setattr(agent_tools, "load_reference_bundles", lambda: {"bundles": {}})
    monkeypatch.setattr(agent_tools, "resolve_bundle_for_species", lambda species: None)
    monkeypatch.setattr(agent_tools, "build_run_params",
                        lambda k, ap, bk: ({"genome": "GRCh38", "aligner": "star_salmon"},
                                           [], "igenomes_fallback"))

    out = json.loads(agent_tools.tool_configure_run(
        object(), _state(tmp_path), {"pipeline_key": "rnaseq", "params": {"genome": "GRCh38"}},
        str(tmp_path)))
    assert out["ok"] is False
    assert any("genome" in e for e in out["errors"])


def test_sarek_defaults_never_reach_for_an_unstaged_cache():
    """vep/snpeff/bcfann/snpsift and merge need annotation caches no Luria run has."""
    p = curated("sarek")
    tools = {t.strip() for t in str(p.get("tools") or "").split(",") if t.strip()}
    assert not tools & {"vep", "snpeff", "merge", "bcfann", "snpsift"}, tools
    assert not p.get("download_cache")


def test_sarek_defaults_pass_the_pinned_schema():
    schema = json.loads((FIXTURES / "sarek.nextflow_schema.json").read_text())
    errors, skipped = check_params("sarek", "3.12.0", curated("sarek"),
                                   schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert skipped is None and errors == []


def _sarek_template():
    return json.loads((TEMPLATES / "sarek.json").read_text())


@pytest.mark.parametrize("tool", ["ascat", "controlfreec"])
def test_sarek_offers_no_tool_whose_reference_files_are_not_staged(tool):
    """ascat's allele/loci/GC files and controlfreec's mappability files are not on Luria."""
    template = _sarek_template()
    offered, unavailable = template["params"]["tools"]["help"].split("Not available:")
    assert tool not in offered and tool in unavailable
    pair_rule = next(r for r in template["validation_rules"] if r.startswith("Tumour-pair tools"))
    assert tool not in pair_rule
    assert any(r.startswith("Do not request") and tool in r for r in template["validation_rules"])


def test_sarek_bam_output_is_not_steerable():
    """reingest registers sarek's alignments as CRAMs only until the map has a BAM rule."""
    spec = _sarek_template()["params"]["save_output_as_bam"]
    assert spec["steerable"] is False and spec["default"] is False
    assert "CRAM" in spec["help"]


PINS = {"atacseq": "2.1.2", "chipseq": "2.1.0", "methylseq": "4.2.0",  # Task 3 Step 2, owner-approved
        "cutandrun": "3.2.2",  # owner-approved 2026-11-12
        # latest releases on nf-co.re, 2026-11-18
        "fastquorum": "2.0.0", "variantbenchmarking": "1.6.1", "oncoanalyser": "3.0.1",
        "createpanelrefs": "1.1.0", "rnadnavar": "1.0.0",
        "mag": "5.5.0",   # made choosable 2026-12-02 at its catalog pin
        "ampliseq": "3.1.0",  # made choosable 2026-12-02 at 2.10.0; latest release on nf-co.re, 2026-12-07
        "hic": "3.0.0"}  # latest release on nf-co.re, 2026-12-07
# proteinfold 2.0.0 and pangenome 1.1.3 (no genome, so launched()'s GRCh38 bundle does not apply;
# pangenome's required n_haplotypes comes from choose_params) are checked the same way in
# test_proteinfold_pangenome.py.


@pytest.mark.parametrize("key", sorted(PINS))
def test_new_choosable_pipelines_pin_the_approved_release(key):
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    assert NFCORE_PIPELINE_CATALOG[key]["default_revision"] == PINS[key]


def launched(key, bundle_key="GRCh38"):
    """The params a launch for a human cohort would send: curated defaults, the bundle's
    genome, and the example of each value only the user can give (its first word: an
    example may carry a gloss, as smrnaseq's "hsa   (human; ...)" does). A pipeline that
    declares no reference flag (mag, ampliseq) gets no genome: the Luria submitter strips it
    from params.yml (_PARAMS_STRIP) and passes --genome only for a declared flag."""
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    from chat_nextseek.seqera.user_params import required_user_params
    if not NFCORE_PIPELINE_CATALOG[key].get("reference_cli_flags"):
        bundle_key = None
    user = {spec["name"]: (spec.get("example") or "x").split()[0] for spec in required_user_params(key)}
    merged, errors, _status = build_run_params(key, user, bundle_key)
    assert errors == [], f"{key}: launch params do not validate: {errors}"
    return merged


@pytest.mark.parametrize("key", sorted(PINS))
def test_new_choosable_pipelines_defaults_pass_the_pinned_schema(key):
    schema = json.loads((FIXTURES / f"{key}.nextflow_schema.json").read_text())
    errors, skipped = check_params(key, PINS[key], launched(key), required=True,
                                   schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    expected = [n for n in UNSET_REQUIRED.get(key, [])]
    assert skipped is None and [e for e in errors if not any(f"'{n}' is required" in e for n in expected)] == []


PINNED_SCHEMAS = sorted(p.name.split(".")[0] for p in FIXTURES.glob("*.nextflow_schema.json"))
#: Required params NExtSEEK has no way to set today. pangenome's n_haplotypes is chosen by
#: choose_params (from the assembly's GenomeCount, or asked at configure_run), which launched()
#: does not run. (rnafusion's genomes_base left this list at 4.2.0, which defaults it to an S3
#: copy; its menu's must_choose asks for the Luria copy, tested in test_param_choice.py.)
UNSET_REQUIRED = {"pangenome": ["n_haplotypes"],
                  # raredisease 3.1.2's interval lists of the genome and of chrY: not staged.
                  "raredisease": ["intervals_wgs", "intervals_y"],
                  # variantbenchmarking 1.6.1 requires analysis and variant_type, with no default:
                  # choose_params reads them from the A.VCF Software or the user is asked, so a
                  # launch with no leaves (this test) has neither. fai is passed by the Luria
                  # launcher (run_script.LURIA_PIPELINE_LAUNCH resource_params), not the menu.
                  "variantbenchmarking": ["analysis", "variant_type", "fai"]}


@pytest.mark.parametrize("key", PINNED_SCHEMAS)
def test_a_human_launch_leaves_no_required_param_unset_on_any_pinned_schema(key):
    """The required check must not fail a launch that works: the bundle's genome fills the
    reference, the launcher writes input/outdir, and nextflow.config sets every schema default."""
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    from chat_nextseek.seqera.schema_check import missing_required
    if key not in NFCORE_PIPELINE_CATALOG:
        pytest.skip(f"{key} is pinned for selection only (atlas launchable: false)")
    schema = json.loads((FIXTURES / f"{key}.nextflow_schema.json").read_text())
    names, skipped = missing_required(key, NFCORE_PIPELINE_CATALOG[key]["default_revision"],
                                      launched(key),
                                      schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert skipped is None and names == UNSET_REQUIRED.get(key, [])


def _asks_for_a_genome(out):
    assert out["ok"] is False and out["needs_user_input"] == ["genome"], out
    assert "STOP" in out["message"] and "fasta" in out["ask_the_user"]
    # Only bundles with a single genome are offered: hg38_mm39 has none.
    offered = out["ask_the_user"].split("Which genome")[1]
    assert "GRCh38" in offered and "hg38_mm39" not in offered


def test_configure_run_asks_for_chipseqs_genome_when_none_resolved(tmp_path):
    """chipseq 2.1.0 requires fasta, which only a genome fills here. With no species-resolved
    genome the user is asked which one, rather than the run defaulting to GRCh38 on Luria."""
    from chat_nextseek.pipeline import agent_tools

    state = _state(tmp_path)
    _asks_for_a_genome(json.loads(agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "chipseq", "params": {}}, str(tmp_path))))

    out = json.loads(agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "chipseq", "params": {"genome": "GRCh38"}}, str(tmp_path)))
    assert out["ok"] is True, out
    assert out["schema_check"] == {"status": "ok"}


def test_a_pdx_chipseq_cohort_stops_for_the_user_instead_of_looping(tmp_path):
    """hg38_mm39 has no single genome (no igenomes_key, no store_root): resending it reselects
    the same bundle, so telling the agent to send a genome would loop. It stops every time."""
    from chat_nextseek.pipeline import agent_tools

    state = _state(tmp_path)
    state["bundle_key"] = "hg38_mm39"
    for params in ({}, {"genome": "hg38_mm39"}, {"genome": "human+mouse"}):
        _asks_for_a_genome(json.loads(agent_tools.tool_configure_run(
            object(), state, {"pipeline_key": "chipseq", "params": params}, str(tmp_path))))
    out = json.loads(agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "chipseq", "params": {"genome": "GRCh38"}}, str(tmp_path)))
    assert out["ok"] is True, out


def _required_without_default(monkeypatch, pipeline, name):
    """Serve `pipeline`'s pinned schema with `name`'s default removed: a required param nothing
    fills, as rnafusion's genomes_base was before 4.2.0 defaulted it to an S3 copy."""
    from chat_nextseek.seqera import schema_check

    def get(p, revision):
        schema = json.loads((FIXTURES / f"{p}.nextflow_schema.json").read_text())
        if p == pipeline:
            for group in (schema.get("$defs") or schema.get("definitions") or {}).values():
                (group.get("properties") or {}).get(name, {}).pop("default", None)
        return {"nextflow_schema": schema}
    monkeypatch.setattr(schema_check, "get_schema", get)


def test_a_required_param_the_agent_cannot_send_warns_not_errors(monkeypatch, tmp_path):
    """A required param on no menu: the agent can neither send nor drop it, so hard-failing
    would spin it to MAX_ITER, as a drifted curated default would."""
    from chat_nextseek.pipeline import agent_tools

    _required_without_default(monkeypatch, "rnafusion", "genomes_base")

    monkeypatch.setattr(agent_tools, "menu_params", lambda key: {})
    monkeypatch.setattr(agent_tools, "agent_param_names", lambda key: {"genome"})
    state = _state(tmp_path)
    state["bundle_key"] = "GRCh38"
    out = json.loads(agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "rnafusion", "params": {}}, str(tmp_path)))
    assert out["ok"] is True, out
    assert any("genomes_base" in w for w in out["schema_check"]["required_warnings"])


def test_a_required_path_only_the_user_can_give_is_asked(monkeypatch, tmp_path):
    """A required ask_only menu path with no default (rnafusion's genomes_base before 4.2.0):
    Nessie neither builds nor stages it, and a run built without it fails on the cluster, so
    the user is asked."""
    from chat_nextseek.pipeline import agent_tools

    _required_without_default(monkeypatch, "rnafusion", "genomes_base")

    state = _state(tmp_path)
    state["bundle_key"] = "GRCh38"
    out = json.loads(agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "rnafusion", "params": {}}, str(tmp_path)))
    assert out["ok"] is False and out["needs_user_input"] == ["genomes_base"], out


@pytest.mark.parametrize("key", sorted(PINS))
def test_new_choosable_pipelines_templates_name_every_required_input_column(key):
    """The catalog, the template and the pinned input schema name the same required columns."""
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    path = FIXTURES / f"{key}.schema_input.json"
    if not path.exists():
        pytest.skip(f"{key} {PINS[key]} ships no assets/schema_input.json")
    items = json.loads(path.read_text())["items"]
    schema = set(items.get("required") or [])
    template = set(json.loads((TEMPLATES / f"{key}.json").read_text())["pipeline"]["required_columns"])
    catalog = set(NFCORE_PIPELINE_CATALOG[key]["required_columns"])
    assert catalog == template == schema, {"catalog": catalog, "template": template, "schema": schema}


@pytest.mark.parametrize("key", sorted(PINS))
def test_new_choosable_pipelines_offer_only_params_of_the_pinned_schema(key):
    """Every param on the menu, not only those with a default, is one the pinned release declares."""
    schema = json.loads((FIXTURES / f"{key}.nextflow_schema.json").read_text())
    menu = json.loads((TEMPLATES / f"{key}.json").read_text())["params"]
    errors, skipped = check_params(key, PINS[key], {name: None for name in menu}, required=False,
                                   schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert skipped is None and errors == []


@pytest.mark.parametrize("key", sorted(PINS))
def test_new_choosable_pipelines_template_rows_use_only_input_schema_columns(key):
    items = json.loads((FIXTURES / f"{key}.schema_input.json").read_text())["items"]
    template = json.loads((TEMPLATES / f"{key}.json").read_text())
    for row in template["samplesheet_template"]:
        assert set(row) <= set(items["properties"]), set(row) - set(items["properties"])


def test_mag_rows_carry_the_short_read_platform_its_input_schema_demands():
    """mag 5.5.0 assets/schema_input.json: dependentRequired short_reads_1 -> short_reads_platform,
    so a row with reads and no platform fails samplesheet validation before anything runs."""
    items = json.loads((FIXTURES / "mag.schema_input.json").read_text())["items"]
    assert items["dependentRequired"]["short_reads_1"] == ["short_reads_platform"]
    template = json.loads((TEMPLATES / "mag.json").read_text())
    assert "short_reads_platform" in template["samplesheet_template"][0]
    assert "short_reads_platform" in template["pipeline"]["optional_columns"]
    assert template["examples"]["individual_assembly"]["short_reads_platform"] == "ILLUMINA"
    assert any("short_reads_platform" in rule and "ILLUMINA" in rule for rule in template["validation_rules"])


def test_atacseq_offers_input_controls_off_by_default():
    """atacseq 2.1.2 calls peaks against controls only with --with_control and the control columns."""
    template = json.loads((TEMPLATES / "atacseq.json").read_text())
    spec = template["params"]["with_control"]
    assert spec["type"] == "bool" and spec["default"] is False and spec["steerable"] is True
    assert curated("atacseq")["with_control"] is False
    assert {"control", "control_replicate"} <= set(template["samplesheet_template"][0])


ATAC_HEADER = ["sample", "fastq_1", "fastq_2", "replicate"]
ATAC_CONTROLS = ["control", "control_replicate"]
CHIP_HEADER = ATAC_HEADER + ["antibody", "control", "control_replicate"]


def _sheet_lines(tmp_path, pipeline, rows):
    """Emit a samplesheet and return its raw lines: DictReader would hide the column order."""
    from chat_nextseek.seqera.emitter import emit_nfcore_artifacts
    emit_nfcore_artifacts(
        tmp_path, pipeline=pipeline, samplesheet_rows=rows, resolutions=[],
        launch_plan=None, tower_env=None,
        accession_metadata={r["sample"]: {"Link_PrimaryData": f"/net/x/{r['sample']}_R1.fastq.gz"}
                            for r in rows})
    return (tmp_path / "samplesheet.csv").read_text().splitlines()


@pytest.mark.parametrize("rows", [
    [{"sample": "A", "replicate": 1}],
    [{"replicate": 1, "fastq_2": "", "sample": "A"}],
    [{"sample": "A", "replicate": 1, "control": "", "control_replicate": ""}],
])
def test_atacseq_header_opens_with_its_four_columns_in_order(tmp_path, rows):
    """bin/check_samplesheet.py (2.1.2) exits 1 unless header[:4] is exactly these, fastq_2
    included for single-end runs; unused control columns are left out (see below)."""
    assert _sheet_lines(tmp_path, "atacseq", rows)[0].split(",") == ATAC_HEADER


def test_atacseq_header_puts_the_control_columns_next_when_a_row_names_a_control(tmp_path):
    rows = [{"sample": "IN", "replicate": 1, "cohort": "c"},
            {"cohort": "c", "control_replicate": 1, "control": "IN", "sample": "ATAC", "replicate": 1}]
    lines = _sheet_lines(tmp_path, "atacseq", rows)
    assert lines[0].split(",")[:6] == ATAC_HEADER + ATAC_CONTROLS
    assert lines[1].split(",")[4:6] == ["", ""] and lines[2].split(",")[4:6] == ["IN", "1"]


def test_chipseq_header_always_carries_its_seven_columns_in_order(tmp_path):
    """chipseq 2.1.0's checker reads all seven by position, controls or not."""
    lines = _sheet_lines(tmp_path, "chipseq", [{"replicate": 1, "sample": "A"}])
    assert lines[0].split(",")[:7] == CHIP_HEADER


CUTANDRUN_HEADER = ["group", "replicate", "fastq_1", "fastq_2", "control"]


def test_cutandrun_header_is_exactly_its_five_columns(tmp_path):
    """cutandrun 3.2.2's checker reads the five by position and refuses a row with more fields."""
    rows = [{"sample": "h3k27me3", "replicate": 1, "control": "igg", "cohort": "c", "accession": ""},
            {"sample": "igg", "replicate": 1, "control": ""}]
    lines = _sheet_lines(tmp_path, "cutandrun", rows)
    assert lines[0].split(",") == CUTANDRUN_HEADER
    assert all(len(line.split(",")) == 5 for line in lines)
    assert lines[1].split(",")[0] == "h3k27me3" and lines[1].split(",")[4] == "igg"


def _cut_row(group, control="", fastq_2="/net/x/r2.fastq.gz"):
    return {"group": group, "replicate": "1", "fastq_1": "/net/x/r1.fastq.gz",
            "fastq_2": fastq_2, "control": control}


@pytest.mark.parametrize("use_control, rows, expect", [
    (True, [_cut_row("k27", "igg"), _cut_row("igg")], []),
    (None, [_cut_row("k27", "igg"), _cut_row("igg")], []),
    (False, [_cut_row("k27"), _cut_row("k4")], []),
    (True, [_cut_row("k27"), _cut_row("k4")], ["no row names a control"]),
    ("true", [_cut_row("k27", "igg")], ["is no group"]),
    (True, [_cut_row("k27", "k27")], ["its own control"]),
    (True, [_cut_row("k27", "igg"), _cut_row("igg", "k27")], ["must be empty", "must be empty"]),
    (False, [_cut_row("k27", fastq_2="")], ["paired-end reads only"]),
    (False, [{**_cut_row("k27", fastq_2=""), "fastq_1": ""}], []),
])
def test_cutandrun_sheet_errors_match_its_samplesheet_check(use_control, rows, expect):
    from chat_nextseek.pipeline.agent_tools import _cutandrun_sheet_errors
    errors = _cutandrun_sheet_errors(use_control, rows)
    assert len(errors) == len(expect) and all(e in got for e, got in zip(expect, errors)), errors


IN_ROW = {"sample": "D.SEQ-IN-1", "replicate": 1}
ATAC_ROW = {"sample": "D.SEQ-ATAC-1", "replicate": 1, "control": "D.SEQ-IN-1", "control_replicate": 1}


def _configure_atac(tmp_path, rows, params):
    """write_samplesheet over `rows`, then configure_run with `params`: (result, state)."""
    from chat_nextseek.pipeline import agent_tools
    state = {"resolved": {"uids": [r["sample"] for r in rows], "accessions": []},
             "accession_file_paths": {
                 r["sample"]: {"Link_PrimaryData": f"/net/x/{r['sample']}_R1.fastq.gz"} for r in rows},
             "bundle_key": "GRCh38"}
    built = json.loads(agent_tools.tool_write_samplesheet(
        object(), state, {"pipeline_key": "atacseq", "cohorts": [{"label": "c", "rows": rows}]},
        str(tmp_path)))
    assert built["ok"] is True, built
    return json.loads(agent_tools.tool_configure_run(
        object(), state, {"pipeline_key": "atacseq", "params": params}, str(tmp_path))), state


def test_configure_run_launches_atacseq_with_its_input_controls(tmp_path):
    import yaml

    out, state = _configure_atac(tmp_path, [IN_ROW, ATAC_ROW], {"with_control": True})
    assert out["ok"] is True, out
    assert out["schema_check"]["status"] == "ok"
    assert yaml.safe_load(open(out["params_yml"]))["with_control"] is True
    header = open(state["artifacts"]["samplesheet"]).readline().strip().split(",")
    assert header[:6] == ATAC_HEADER + ATAC_CONTROLS


def test_atacseq_rows_naming_a_control_need_with_control(tmp_path):
    """Without --with_control atacseq still carries the control column through, and the value
    reaches meta.control (workflows/atacseq.nf merges replicates on it), so refuse."""
    out, _ = _configure_atac(tmp_path, [IN_ROW, ATAC_ROW], {})
    assert out["ok"] is False and any("with_control" in e for e in out["errors"]), out


def test_atacseq_with_control_needs_a_row_that_names_a_control(tmp_path):
    out, _ = _configure_atac(tmp_path, [IN_ROW, {**ATAC_ROW, "control": "", "control_replicate": ""}],
                             {"with_control": True})
    assert out["ok"] is False and any("with_control" in e for e in out["errors"]), out


@pytest.mark.parametrize("bad", [{"control": "D.SEQ-ELSEWHERE"}, {"control_replicate": 2},
                                 {"control_replicate": ""}])
def test_atacseq_control_must_name_a_sample_and_replicate_in_the_sheet(tmp_path, bad):
    """The checker exits 1 on a control/control_replicate pair that is not a row of the sheet."""
    out, _ = _configure_atac(tmp_path, [IN_ROW, {**ATAC_ROW, **bad}], {"with_control": True})
    assert out["ok"] is False and any("control" in e for e in out["errors"]), out


# --- the pipelines made choosable with their pinned schemas send only real params ---

@pytest.mark.parametrize("key", ["rnavar", "riboseq", "denovotranscript"])
def test_the_curated_menu_validates_against_the_pinned_schema(key):
    """denovotranscript's menu offered transcript_length and skip_assembly_qc, which 1.2.1's
    nextflow_schema.json does not declare, so check_params refused every curated build."""
    curated(key)


def test_scrnaseq_defaults_pass_the_pinned_schema():
    """4.0.0 renamed the alevin aligner to simpleaf, and 4.2.0 marks skip_emptydrops
    deprecated (cellbender replaced emptydrops in 3.0.0): nf-schema refuses both, so a
    curated default naming either aborts the run before a task starts."""
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    from chat_nextseek.seqera.schema_check import schema_properties
    revision = NFCORE_PIPELINE_CATALOG["scrnaseq"]["default_revision"]
    assert revision == "4.2.0"
    schema = json.loads((FIXTURES / "scrnaseq.nextflow_schema.json").read_text())
    params = launched("scrnaseq")
    errors, skipped = check_params("scrnaseq", revision, params, required=True,
                                   schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert skipped is None and errors == []
    props = schema_properties(schema)
    assert [k for k in params if props.get(k, {}).get("deprecated")] == []
