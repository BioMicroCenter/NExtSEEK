import json

import pytest

from NessieAI import paths

NFCORE_DIR = paths.CHAT_NEXTSEEK_DIR / "src" / "chat_nextseek" / "reports" / "templates" / "nfcore"


def _load(name):
    return json.loads((NFCORE_DIR / f"{name}.json").read_text())


def test_rnaseq_has_curated_params_and_reference_resources():
    doc = _load("rnaseq")
    params = doc["params"]
    assert params["aligner"]["allowed"] == ["star_salmon", "star_rsem", "hisat2", "bowtie2_salmon"]
    assert params["aligner"]["default"] == "star_salmon"
    assert params["pseudo_aligner"]["default"] == "salmon"
    assert params["gencode"]["type"] == "bool"
    for key, spec in params.items():
        assert "type" in spec and "default" in spec and "steerable" in spec, key
    assert doc["reference_resources"] == ["fasta", "gtf", "star_index", "rsem_index", "salmon_index", "bed12"]


def test_scrnaseq_has_curated_params_and_reference_resources():
    doc = _load("scrnaseq")
    params = doc["params"]
    # 4.0.0 renamed the alevin backend to simpleaf; 4.2.0 refuses "alevin".
    assert params["aligner"]["default"] == "simpleaf"
    assert "alevin" not in params["aligner"]["allowed"]
    assert params["protocol"]["default"] == "auto"
    assert "expected_cells" not in params
    # 3.0.0 replaced emptydrops with cellbender; 4.2.0 deprecates skip_emptydrops.
    assert "skip_emptydrops" not in params and "skip_cellbender" in params
    # salmon_index is not a 4.2.0 param (simpleaf_index replaced it, and a salmon index is not one).
    assert doc["reference_resources"] == ["fasta", "gtf", "star_index", "txp2gene"]
    # Every preset names an aligner the menu offers.
    presets = {k: v for k, v in doc["protocol_presets"].items() if isinstance(v, dict)}
    assert presets and all(p["aligner"] in params["aligner"]["allowed"] for p in presets.values())


ALL_PIPELINES = ["rnaseq", "scrnaseq", "atacseq", "chipseq", "cutandrun", "sarek", "methylseq", "ampliseq", "fetchngs"]


@pytest.mark.parametrize("key", ALL_PIPELINES)
def test_every_pipeline_json_has_params_and_reference_resources_keys(key):
    doc = _load(key)
    assert isinstance(doc.get("params"), dict)
    assert isinstance(doc.get("reference_resources"), list)


def test_reference_bundles_structure():
    doc = json.loads((NFCORE_DIR / "reference_bundles.json").read_text())
    assert doc["store_root"] is None  # v1: unconfigured
    s2b = doc["species_to_bundle"]
    assert s2b["mouse"] == "GRCm39"
    assert s2b["human"] == "GRCh38"
    assert s2b["human+mouse"] == "hg38_mm39"
    assert doc["bundles"]["GRCh38"]["igenomes_key"] == "GRCh38"
    assert doc["bundles"]["hg38_mm39"]["igenomes_key"] is None  # PDX combo: no iGenomes fallback
    assert "{store_root}" in doc["bundles"]["GRCh38"]["resources"]["fasta"]


from chat_nextseek.seqera import pipeline_params as pp


def test_load_pipeline_context_returns_params_menu():
    ctx = pp.load_pipeline_context("rnaseq")
    assert "aligner" in ctx["params"]
    assert ctx["reference_resources"][0] == "fasta"


def test_resolve_bundle_for_species_is_case_insensitive():
    assert pp.resolve_bundle_for_species("Mus musculus") == "GRCm39"
    assert pp.resolve_bundle_for_species("HUMAN") == "GRCh38"
    assert pp.resolve_bundle_for_species("doesnotexist") is None
    assert pp.resolve_bundle_for_species(None) is None


def test_build_reference_params_local_luria_for_registered_genome():
    params, status = pp.build_reference_params("rnaseq", "GRCm39")
    assert params == {"genome": "GRCm39"}
    assert status == "local_luria"   # GRCm39 has a local Luria ref -> not an iGenomes fallback


def test_build_reference_params_igenomes_fallback_for_unregistered(monkeypatch):
    bundles = {"store_root": None, "species_to_bundle": {"zeb": "GRCz11"},
               "bundles": {"GRCz11": {"igenomes_key": "GRCz11"}}}   # not in LURIA_GENOMES
    monkeypatch.setattr(pp, "load_reference_bundles", lambda: bundles)
    params, status = pp.build_reference_params("rnaseq", "GRCz11")
    assert params == {"genome": "GRCz11"} and status == "igenomes_fallback"


def test_build_reference_params_pdx_no_fallback():
    params, status = pp.build_reference_params("rnaseq", "hg38_mm39")
    assert params == {}
    assert status == "unconfigured_no_fallback"


def test_build_reference_params_emits_paths_when_store_configured(monkeypatch):
    # GRCz11 (zebrafish) is NOT in LURIA_GENOMES, so the top-priority local_luria status
    # does not preempt the configured store_root path this test exercises.
    bundles = {
        "store_root": "/refs",
        "species_to_bundle": {"zebrafish": "GRCz11"},
        "bundles": {"GRCz11": {"igenomes_key": "GRCz11", "gencode": True,
                               "resources": {"fasta": "{store_root}/GRCz11/genome.fa",
                                             "gtf": "{store_root}/GRCz11/genes.gtf",
                                             "star_index": "{store_root}/GRCz11/index/star/"}}}}
    monkeypatch.setattr(pp, "load_reference_bundles", lambda: bundles)
    params, status = pp.build_reference_params("rnaseq", "GRCz11")
    assert status == "configured"
    assert params["fasta"] == "/refs/GRCz11/genome.fa"
    assert params["gtf"] == "/refs/GRCz11/genes.gtf"
    assert params["star_index"] == "/refs/GRCz11/index/star/"
    assert "rsem_index" not in params
    assert params["gencode"] is True


def test_build_reference_params_configured_skips_gencode_for_pipeline_without_it(monkeypatch):
    # A bundle's gencode flag must NOT be stamped onto a pipeline that has no gencode param.
    # GRCz11 (not in LURIA_GENOMES) so the configured store_root path is exercised rather
    # than the top-priority local_luria status.
    bundles = {
        "store_root": "/refs",
        "species_to_bundle": {"zebrafish": "GRCz11"},
        "bundles": {"GRCz11": {"igenomes_key": "GRCz11", "gencode": True,
                               "resources": {"fasta": "{store_root}/GRCz11/genome.fa",
                                             "bwa_index": "{store_root}/GRCz11/bwa/"}}}}
    monkeypatch.setattr(pp, "load_reference_bundles", lambda: bundles)
    params, status = pp.build_reference_params("atacseq", "GRCz11")  # atacseq has no gencode param
    assert status == "configured"
    assert "gencode" not in params
    assert params["fasta"] == "/refs/GRCz11/genome.fa"
    assert params["bwa_index"] == "/refs/GRCz11/bwa/"


def test_build_run_params_merges_defaults_bundle_and_overrides():
    merged, errors, status = pp.build_run_params(
        "rnaseq", agent_params={"aligner": "star_rsem"}, bundle_key="GRCm39")
    assert errors == []
    assert merged["aligner"] == "star_rsem"
    assert merged["pseudo_aligner"] == "salmon"
    assert merged["genome"] == "GRCm39"
    assert status == "local_luria"   # was igenomes_fallback before the local-ref bias


def test_build_run_params_rejects_unknown_key():
    merged, errors, status = pp.build_run_params(
        "rnaseq", agent_params={"not_a_real_param": 1}, bundle_key="GRCm39")
    assert any("not_a_real_param" in e for e in errors)
    # guardrail invariant: on any error, no params leak through and status is 'invalid'
    assert merged == {} and status == "invalid"


def test_build_run_params_rejects_bad_enum_value():
    merged, errors, status = pp.build_run_params(
        "rnaseq", agent_params={"aligner": "bowtie"}, bundle_key="GRCm39")
    assert any("aligner" in e and "bowtie" in e for e in errors)


def test_build_run_params_allows_genome_and_reference_keys():
    merged, errors, status = pp.build_run_params(
        "rnaseq", agent_params={"genome": "GRCh38", "fasta": "/x/g.fa"}, bundle_key=None)
    assert errors == []
    assert merged["genome"] == "GRCh38"
    assert merged["fasta"] == "/x/g.fa"


def test_build_run_params_strips_input_and_outdir():
    merged, errors, status = pp.build_run_params(
        "rnaseq", agent_params={"input": "/x.csv", "outdir": "/out"}, bundle_key="GRCm39")
    assert "input" not in merged and "outdir" not in merged
    assert errors == []


# --- seqinspector: QC-only, reference-free -------------------------------------

def test_seqinspector_template_is_reference_free_and_well_formed():
    doc = _load("seqinspector")
    assert doc["report_type"] == "NFCORE_SEQINSPECTOR_SAMPLESHEET"
    # The whole point of this pipeline as a first Tier-1 add: it needs no reference.
    # The Luria refs tree carries only fasta+gtf (no bwamem2 index), so requesting
    # the alignment-dependent tools would force a per-run index build.
    assert doc["reference_resources"] == []
    assert doc["pipeline"]["required_columns"] == ["sample", "fastq_1", "fastq_2"]
    assert doc["pipeline"]["optional_columns"] == ["rundir", "tags"]
    for key, spec in doc["params"].items():
        assert "type" in spec and "default" in spec and "steerable" in spec, key
    # Pinned-schema facts that would silently rot if the revision moved.
    assert doc["params"]["sample_size"]["default"] == 0
    assert doc["params"]["continue_with_lint_fail"]["default"] is True
    assert doc["params"]["tools_bundle"]["default"] == "default"


def test_seqinspector_is_registered_everywhere_a_pipeline_key_must_be():
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG, get_pipeline_entry
    from chat_nextseek.reports.templates_meta import (
        get_report_template_basename, nfcore_pipeline_from_report_type, normalize_report_type,
    )
    entry = get_pipeline_entry("seqinspector")
    assert entry["default_revision"] == "1.1.2"
    assert entry["accepted_leaf_sample_types"] == ["D.SEQ"]
    assert entry["samplesheet_input_kind"] == "fastq"
    assert entry["default_genome"] is None
    assert "seqinspector" in NFCORE_PIPELINE_CATALOG
    # Report-type aliases resolve to the pipeline key and its template basename.
    for alias in ("NFCORE_SEQINSPECTOR", "nf-core seqinspector", "NFCORE_SEQINSPECTOR_SAMPLESHEET"):
        assert normalize_report_type(alias) == "NFCORE_SEQINSPECTOR"
        assert nfcore_pipeline_from_report_type(alias) == "seqinspector"
        assert get_report_template_basename(alias) == "nfcore/seqinspector"


def test_every_catalog_pipeline_has_a_loadable_template():
    # A catalog entry whose template is missing fails at launch, not at import —
    # so assert the pairing here instead of discovering it on Luria.
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    for key in NFCORE_PIPELINE_CATALOG:
        doc = _load(key)
        assert doc.get("params") is not None, f"{key} template has no params block"
        assert doc.get("reference_resources") is not None, f"{key} template has no reference_resources"


# --- Tier-1 batch: 5 reference-light pipelines added 2026-08-04 -----------------

_TIER1_BATCH = {
    # key: (revision, reference_cli_flags, required samplesheet columns)
    "smrnaseq":  ("2.4.1", ["genome", "fasta"], ["sample", "fastq_1"]),
    "riboseq":   ("2.0.0", ["genome", "fasta", "gtf"], ["sample", "fastq_1", "strandedness", "type"]),
    "hlatyping": ("2.2.0", ["genome"], ["sample", "seq_type"]),
    "hic":       ("3.0.0", ["genome", "fasta"], ["sample", "fastq_1", "fastq_2"]),
    "rnavar":    ("1.3.0", ["genome", "fasta", "gtf"], ["sample", "fastq_1"]),
    "rnafusion":  ("4.2.0", ["genome", "fasta", "gtf"], ["sample", "fastq_1", "fastq_2", "strandedness"]),
    "rnasplice":  ("2.0.1", ["genome", "fasta", "gtf"], ["sample", "fastq_1", "fastq_2", "strandedness", "condition"]),
    "sarek": ("3.12.0", ["genome", "fasta"], ["patient", "sample", "lane", "fastq_1"]),
}


def test_tier1_batch_catalog_entries_match_their_pinned_schemas():
    """reference_cli_flags and required columns were read off each pinned revision's
    nextflow_schema.json / assets/schema_input.json on 2026-08-04. If a revision is
    bumped, re-derive them — a stale gtf flag here aborts the run at nf-schema."""
    from chat_nextseek.seqera.catalog import get_pipeline_entry
    for key, (rev, flags, req_cols) in _TIER1_BATCH.items():
        entry = get_pipeline_entry(key)
        assert entry["default_revision"] == rev, key
        assert entry["reference_cli_flags"] == flags, key
        assert entry["required_columns"] == req_cols, key
        assert entry["accepted_leaf_sample_types"] == ["D.SEQ"], key
        assert entry["samplesheet_input_kind"] == "fastq", key


def test_tier1_batch_templates_agree_with_the_catalog():
    from chat_nextseek.seqera.catalog import get_pipeline_entry
    for key, (_rev, _flags, req_cols) in _TIER1_BATCH.items():
        doc = _load(key)
        assert doc["pipeline"]["required_columns"] == req_cols, key
        assert doc["pipeline"]["required_columns"] == get_pipeline_entry(key)["required_columns"], key
        for name, spec in doc["params"].items():
            assert "type" in spec and "default" in spec and "steerable" in spec, f"{key}:{name}"


def test_tier1_batch_report_type_aliases_resolve():
    from chat_nextseek.reports.templates_meta import (
        get_report_template_basename, nfcore_pipeline_from_report_type,
    )
    for key in _TIER1_BATCH:
        for alias in (f"NFCORE_{key.upper()}", f"NF_CORE_{key.upper()}",
                      f"NFCORE_{key.upper()}_SAMPLESHEET"):
            assert nfcore_pipeline_from_report_type(alias) == key, alias
            assert get_report_template_basename(alias) == f"nfcore/{key}", alias


def test_enum_constrained_columns_are_documented_with_their_allowed_values():
    """riboseq `type` and hlatyping `seq_type` are enum-constrained and cannot be
    guessed from a FASTQ path — they come from assay metadata. If the field
    dictionary stops naming the allowed values, the agent will invent one."""
    ribo = _load("riboseq")["schema"]["sections"]["samplesheet_columns"]["fields"]
    assert "riboseq" in ribo["type"]["allowed_values"] and "rnaseq" in ribo["type"]["allowed_values"]
    assert "forward" in ribo["strandedness"]["allowed_values"]
    hla = _load("hlatyping")["schema"]["sections"]["samplesheet_columns"]["fields"]
    assert hla["seq_type"]["allowed_values"] == "dna | rna"


def test_riboseq_menu_offers_ribotricer_now_that_2_0_0_makes_it_opt_in():
    """riboseq 2.0.0 (#163) replaced --skip_ribotricer (default false) with --run_ribotricer
    (default false), so a 1.x run's Ribotricer ORF calls now need asking for: the menu offers
    the switch at the pinned default. It also names the optional with_umi and trim_length
    columns the pinned assets/schema_input.json added."""
    from pathlib import Path
    fixtures = Path(__file__).parent / "fixtures" / "nfcore"
    schema = json.loads((fixtures / "riboseq.nextflow_schema.json").read_text())
    props = {k: v for g in schema["$defs"].values() for k, v in g["properties"].items()}
    columns = json.loads((fixtures / "riboseq.schema_input.json").read_text())["items"]["properties"]
    doc = _load("riboseq")
    ribotricer = doc["params"]["run_ribotricer"]
    assert ribotricer["type"] == "bool" and ribotricer["default"] is False
    assert ribotricer["steerable"] is True
    assert "run_ribotricer" in props and "skip_ribotricer" not in props
    for column in ("with_umi", "trim_length", "pair"):
        assert column in columns and column in doc["pipeline"]["optional_columns"], column
    assert "2.0.0" in doc["description"]
    assert all("@ 2.0.0" in s["label"] for s in doc["sources"] if "@" in s["label"])


def test_rnavar_defaults_to_skipping_bqsr():
    """BQSR needs dbsnp + known_indels; neither is provisioned in the Luria refs tree,
    so the curated default must be to skip it rather than fail deep into a run."""
    assert _load("rnavar")["params"]["skip_baserecalibration"]["default"] is True


def test_crisprseq_entry_and_template_agree_with_the_pinned_schema():
    """Only sample+fastq_1 are required by assets/schema_input.json — the sequence
    columns are optional, and the run-level --protospacer / --reference_fasta
    override them. That is what makes a shared-guide cohort answerable in a few
    questions rather than needing per-row curation."""
    from chat_nextseek.seqera.catalog import get_pipeline_entry
    from chat_nextseek.reports.templates_meta import (
        get_report_template_basename, nfcore_pipeline_from_report_type,
    )
    entry = get_pipeline_entry("crisprseq")
    assert entry["default_revision"] == "2.3.0"
    assert entry["required_columns"] == ["sample", "fastq_1"]
    assert entry["reference_cli_flags"] == []          # works off the amplicon, not a genome
    assert entry["default_genome"] is None
    doc = _load("crisprseq")
    assert doc["pipeline"]["required_columns"] == entry["required_columns"]
    assert "protospacer" in doc["pipeline"]["optional_columns"]
    for alias in ("NFCORE_CRISPRSEQ", "NF_CORE_CRISPRSEQ", "NFCORE_CRISPRSEQ_SAMPLESHEET"):
        assert nfcore_pipeline_from_report_type(alias) == "crisprseq"
        assert get_report_template_basename(alias) == "nfcore/crisprseq"


def test_declared_user_param_specs_are_well_formed():
    """Every required_user_param must carry a definition and an example — the whole
    point is that the user sees what is being asked for, not a bare param name."""
    import re
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    from chat_nextseek.seqera.user_params import required_user_params
    seen = 0
    for key in NFCORE_PIPELINE_CATALOG:
        for spec in required_user_params(key):
            seen += 1
            assert spec.get("definition"), f"{key}:{spec['name']} has no definition"
            assert spec.get("example"), f"{key}:{spec['name']} has no example"
            assert spec.get("scope") in ("run", "sample"), f"{key}:{spec['name']} scope"
            if spec.get("pattern"):
                re.compile(spec["pattern"])          # a bad regex would silently no-op
            # A declared param must be one the pipeline actually accepts.
            assert spec["name"] in _load(key)["params"], f"{key}:{spec['name']} not in params"
    assert seen >= 6, "expected crisprseq (4) + smrnaseq (1) + hic (1)"


def test_nanoseq_and_mag_match_the_input_their_pinned_release_reads():
    """nanoseq 3.1.0's assets/schema_input.json (sample/fastq_1) is a stub nothing reads: its
    bin/check_samplesheet.py reads group,replicate,barcode,input_file,fasta,gtf by position, as
    docs/usage.md says (test_nanoseq_launch.py runs that checker on an emitted sheet)."""
    from chat_nextseek.seqera.catalog import get_pipeline_entry
    nano = get_pipeline_entry("nanoseq")
    assert nano["required_columns"] == ["group", "replicate", "barcode", "input_file", "fasta", "gtf"]
    assert nano["reference_cli_flags"] == []          # declares no genome/fasta/gtf param
    # mag 5.5.0: NO required params. Its databases are optional and skipped by default.
    magd = _load("mag")
    assert get_pipeline_entry("mag")["required_columns"] == ["sample", "group"]
    assert magd["params"]["skip_binqc"]["default"] is True
    assert magd["params"]["skip_gtdbtk"]["default"] is True


def test_nanoseq_aligns_because_its_reference_goes_in_each_row():
    """3.1.0 takes the reference per samplesheet row (fasta, gtf), and with skip_demultiplexing its
    reads reach QC only through alignment (workflows/nanoseq.nf), so alignment stays on."""
    assert _load("nanoseq")["params"]["skip_alignment"]["default"] is False
    assert _load("nanoseq")["params"]["skip_demultiplexing"]["default"] is True


def test_mag_read_columns_are_renamed_by_the_existing_alias_hook():
    """mag wants short_reads_1/2, not fastq_1/2 — the same mechanism ampliseq uses,
    so this needed no emitter change beyond a dict entry."""
    from chat_nextseek.seqera.emitter import PIPELINE_COLUMN_ALIASES
    assert PIPELINE_COLUMN_ALIASES["mag"] == {"fastq_1": "short_reads_1",
                                              "fastq_2": "short_reads_2"}


def test_nanoseq_protocol_is_elicited_from_the_user():
    from chat_nextseek.seqera.user_params import missing_user_params, render_elicitation
    assert [s["name"] for s in missing_user_params("nanoseq", {})] == ["protocol"]
    text = render_elicitation(missing_user_params("nanoseq", {}))
    for value in ("DNA", "cDNA", "directRNA"):
        assert value in text
    assert missing_user_params("nanoseq", {"protocol": "cDNA"}) == []


def test_rnafusion_catalog_and_menu():
    from chat_nextseek.seqera.catalog import get_pipeline_entry
    from chat_nextseek.seqera.pipeline_params import build_run_params, load_pipeline_context
    e = get_pipeline_entry("rnafusion")
    assert e["default_revision"] == "4.2.0"
    assert e["accepted_leaf_sample_types"] == ["D.SEQ"]
    assert e["required_columns"] == ["sample", "fastq_1", "fastq_2", "strandedness"]
    menu = load_pipeline_context("rnafusion")["params"]
    assert set(menu) >= {"tools", "tools_cutoff", "read_length", "skip_qc"}
    merged, errors, _ = build_run_params("rnafusion", {}, None)
    assert errors == []
    assert merged["tools_cutoff"] == 1
    assert merged["read_length"] == 100
    assert merged["tools"] == "arriba,starfusion,fusioncatcher"
    # unknown param rejected
    _, bad, _ = build_run_params("rnafusion", {"not_a_param": 1}, None)
    assert bad


def test_rnasplice_catalog_menu_and_contrasts_ask():
    from chat_nextseek.seqera.catalog import get_pipeline_entry
    from chat_nextseek.seqera.pipeline_params import build_run_params, load_pipeline_context
    from chat_nextseek.seqera.user_params import required_user_params, missing_user_params
    e = get_pipeline_entry("rnasplice")
    assert e["default_revision"] == "2.0.1"
    assert e["required_columns"] == ["sample", "fastq_1", "fastq_2", "strandedness", "condition"]
    menu = load_pipeline_context("rnasplice")["params"]
    assert set(menu) >= {"aligner", "suppa", "rmats", "contrasts"}
    merged, errors, _ = build_run_params("rnasplice", {}, None)
    assert errors == []
    # The analyses are chosen from the researcher's question and data, never pinned to keep an
    # older release's behaviour: with nothing steered, each falls back to the 2.0.0 default.
    from pathlib import Path
    schema = json.loads((Path(__file__).parent / "fixtures" / "nfcore"
                         / "rnasplice.nextflow_schema.json").read_text())
    declared = {k: v for g in schema["$defs"].values() for k, v in g.get("properties", {}).items()}
    analyses = ("aligner", "suppa", "rmats", "dexseq_exon", "edger_exon", "dexseq_dtu",
                "sashimi_plot", "isoformswitchanalyzer", "leafcutter")
    for name in analyses:
        # leafcutter declares no schema default; nextflow.config sets it false.
        assert merged[name] == declared[name].get("default", False), name
        assert menu[name].get("steerable") is True, name
        assert "set it from the question" in menu[name]["help"].lower() \
            or "set from the question" in menu[name]["help"].lower(), name
    # contrasts is a required-always must-ask (name must also be a menu key)
    assert [s["name"] for s in required_user_params("rnasplice")] == ["contrasts"]
    assert [s["name"] for s in missing_user_params("rnasplice", {})] == ["contrasts"]
    assert missing_user_params("rnasplice", {"contrasts": "/path/contrasts.csv"}) == []


SIX_RNA = ["scrnaseq", "rnaseq", "rnafusion", "hlatyping", "smrnaseq", "rnasplice"]


def test_smrnaseq_menu_has_three_prime_adapter_illumina_default():
    from chat_nextseek.seqera.pipeline_params import build_run_params, load_pipeline_context
    menu = load_pipeline_context("smrnaseq")["params"]
    assert "three_prime_adapter" in menu
    merged, errors, _ = build_run_params("smrnaseq", {}, None)
    assert errors == []
    assert merged["three_prime_adapter"] == "AGATCGGAAGAGCACACGTCTGAACTCCAGTCA"


def test_all_six_rna_menus_emit_a_clean_param_set():
    """Every one of the six emits an error-free params.yml with no missing defaults."""
    from chat_nextseek.seqera.pipeline_params import build_run_params, load_pipeline_context
    for key in SIX_RNA:
        menu = load_pipeline_context(key)["params"]
        assert menu, f"{key} has an empty menu"
        merged, errors, _ = build_run_params(key, {}, None)
        assert errors == [], f"{key}: {errors}"
        # every non-null menu default is present in the emitted set
        for name, spec in menu.items():
            if spec.get("default") is not None:
                assert name in merged, f"{key}: {name} not emitted"


# Agent-steered string params reach nf-core modules that splice some of them (multiqc_title, *_args) into bash
# script blocks, so build_run_params takes plain values only.
@pytest.mark.parametrize("value", [
    "$(id)", "`id`", "run; id", "a | b", "a && b", "x > /tmp/f", "a\nb", "it's", 'say "hi"', "a\\b", "${HOME}",
])
def test_build_run_params_refuses_shell_syntax_in_a_string_param(value):
    params, errors, status = pp.build_run_params("rnaseq", {"multiqc_title": value}, None)
    assert status == "invalid" and params == {}
    assert any("multiqc_title" in e for e in errors)


@pytest.mark.parametrize("value", [["a"], {"a": 1}])
def test_build_run_params_refuses_a_non_plain_value(value):
    _, errors, status = pp.build_run_params("rnaseq", {"multiqc_title": value}, None)
    assert status == "invalid" and any("plain value" in e for e in errors)


@pytest.mark.parametrize("value", ["--out /etc/x", "--ref=../x", "*.fq", "~/x", "--libType=/tmp/a"])
def test_build_run_params_refuses_paths_and_globs_in_args(value):
    _, errors, status = pp.build_run_params("rnaseq", {"extra_salmon_quant_args": value}, None)
    assert status == "invalid" and any("extra_salmon_quant_args" in e for e in errors)


@pytest.mark.parametrize("key,value", [
    ("multiqc_title", "Lab X RNA-seq run 3, batch 2"),
    ("extra_salmon_quant_args", "--noLengthCorrection --libType=A"),
])
def test_build_run_params_keeps_plain_values(key, value):
    params, errors, status = pp.build_run_params("rnaseq", {key: value}, None)
    assert errors == [] and params[key] == value


def test_every_curated_string_default_passes_when_the_agent_repeats_it():
    for f in sorted(NFCORE_DIR.glob("*.json")):
        doc = json.loads(f.read_text())
        menu = doc.get("params") or {}
        given = {k: v["default"] for k, v in menu.items()
                 if isinstance(v, dict) and v.get("type") == "string" and isinstance(v.get("default"), str)}
        if not given:
            continue
        _, errors, _ = pp.build_run_params(f.stem, given, None)
        assert not [e for e in errors if "shell" in e or "plain" in e], (f.stem, errors)


def test_with_umi_without_barcode_pattern_is_refused():
    # the 29 Oct combination: with_umi on, pattern left at its empty default
    merged, errors, status = pp.build_run_params(
        "rnaseq", agent_params={"with_umi": True}, bundle_key=None)
    assert merged == {} and status == "invalid"
    assert len(errors) == 1 and "umitools_bc_pattern" in errors[0]


def test_with_umi_and_pattern_passes():
    merged, errors, _ = pp.build_run_params(
        "rnaseq", agent_params={"with_umi": True, "umitools_bc_pattern": "NNNNNNNN"}, bundle_key=None)
    assert errors == [] and merged["umitools_bc_pattern"] == "NNNNNNNN"


def test_paired_end_umi_params_are_not_sendable():
    """Lab rule: UMIs are handled for single-end libraries only, so the read-2 pattern and the
    discard of a UMI-only read 1 (paired-end only) are not offered."""
    for name in ("umi_discard_read", "umitools_bc_pattern2"):
        assert name not in pp.agent_param_names("rnaseq")
        _, errors, status = pp.build_run_params("rnaseq", {"with_umi": True, "umitools_bc_pattern": "NNNNNN", name: 1}, None)
        assert status == "invalid" and any(name in e for e in errors)


def test_umi_rule_skips_and_other_runs():
    f = lambda p: pp._cross_param_errors(p, "rnaseq")
    assert f({"with_umi": True, "skip_umi_extract": True, "umitools_bc_pattern": ""}) == []
    assert f({"with_umi": True, "umitools_bc_pattern2": "NNNN"}) == []
    assert f({"with_umi": False, "umitools_bc_pattern": ""}) == []
    assert f({"aligner": "hisat2"}) == []


def test_umi_rule_reads_strings_whitespace_none_and_other_pipelines():
    f = lambda p, k="rnaseq": pp._cross_param_errors(p, k)
    assert f({"with_umi": "true", "umitools_bc_pattern": None})            # None pattern is empty
    assert f({"with_umi": "true", "umitools_bc_pattern": "   "})           # whitespace is empty
    assert f({"with_umi": True, "skip_umi_extract": "false", "umitools_bc_pattern": ""})
    assert f({"with_umi": "false", "umitools_bc_pattern": ""}) == []       # "false" is not truthy
    assert f({"with_umi": True, "skip_umi_extract": "true", "umitools_bc_pattern": ""}) == []
    assert f({"with_umi": True, "umitools_bc_pattern": ""}, "smrnaseq") == []   # rnaseq only


def test_umi_refusal_names_only_params_the_agent_can_send(monkeypatch):
    msg = pp._cross_param_errors({"with_umi": True}, "rnaseq")[0]
    assert "umitools_bc_pattern" in msg and "skip_umi_extract" in msg
    # The read-2 pattern is not sendable for rnaseq (single-end UMIs only), so the refusal never names it.
    assert "umitools_bc_pattern2" not in pp.agent_param_names("rnaseq") and "umitools_bc_pattern2" not in msg
    # Nor is skip_umi_extract named when it is not sendable.
    monkeypatch.setattr(pp, "agent_param_names", lambda key: {"with_umi", "umitools_bc_pattern"})
    msg = pp._cross_param_errors({"with_umi": True}, "rnaseq")[0]
    assert "umitools_bc_pattern2" not in msg and "skip_umi_extract" not in msg


def test_hisat2_runs_without_a_pseudo_aligner():
    f = lambda p: pp._cross_param_errors(p, "rnaseq")
    errs = f({"aligner": "hisat2", "pseudo_aligner": "salmon"})
    assert len(errs) == 1 and "pseudo_aligner" in errs[0]
    assert f({"aligner": "hisat2", "pseudo_aligner": None}) == []
    assert f({"aligner": "star_salmon", "pseudo_aligner": "salmon"}) == []
    merged, errors, _ = pp.build_run_params("rnaseq", {"aligner": "hisat2"}, None)   # drops the salmon default
    assert errors == [] and merged["pseudo_aligner"] is None
    _, errors, _ = pp.build_run_params("rnaseq", {"aligner": "hisat2", "pseudo_aligner": "salmon"}, None)
    assert any("pseudo_aligner" in e for e in errors)
    merged, errors, _ = pp.build_run_params("rnaseq", {"aligner": "hisat2", "pseudo_aligner": None}, None)
    assert errors == [] and merged["pseudo_aligner"] is None


def test_a_3prime_tag_library_always_skips_stringtie():
    f = lambda p: pp._cross_param_errors(p, "rnaseq")
    errs = f({"extra_salmon_quant_args": "--noLengthCorrection", "skip_stringtie": False})
    assert len(errs) == 1 and "skip_stringtie" in errs[0]
    assert f({"extra_salmon_quant_args": "--noLengthCorrection", "skip_stringtie": True}) == []
    assert f({"extra_salmon_quant_args": "", "skip_stringtie": "false"}) == []
    merged, errors, _ = pp.build_run_params("rnaseq", {"extra_salmon_quant_args": "--noLengthCorrection"}, None)
    assert errors == [] and merged["skip_stringtie"] is True      # the curated default skips it


def test_lab_rule_defaults():
    merged, errors, _ = pp.build_run_params("rnaseq", {}, None)
    assert errors == [] and merged["trimmer"] == "fastp" and merged["skip_stringtie"] is True


def test_umi_with_star_rsem_is_allowed_since_3_23():
    f = lambda p: pp._cross_param_errors({"umitools_bc_pattern": "NNNN", **p}, "rnaseq")
    assert f({"with_umi": True, "aligner": "star_rsem"}) == []
    assert f({"with_umi": True, "aligner": "star_salmon"}) == []


def test_rustqc_without_duplicate_marking_is_refused():
    f = lambda p: pp._cross_param_errors(p, "rnaseq")
    errs = f({"use_rustqc": "true", "skip_markduplicates": True})
    assert len(errs) == 1 and "use_rustqc" in errs[0] and "skip_markduplicates" in errs[0]
    assert f({"use_rustqc": True, "skip_markduplicates": False}) == []
    assert f({"use_rustqc": False, "skip_markduplicates": True}) == []


def test_read_set_rules_apply_only_when_screening_runs():
    f = lambda p: pp._cross_param_errors(p, "rnaseq")
    assert f({"contaminant_screening": None, "contaminant_screening_input": "trim_only", "skip_trimming": True}) == []
    assert f({"contaminant_screening": "sylph", "skip_alignment": False}) == []


def test_contaminant_screening_input_must_exist_in_the_run():
    f = lambda p: pp._cross_param_errors({"contaminant_screening": "kraken2", **p}, "rnaseq")
    errs = f({"skip_alignment": True})                       # unmapped is the default read set
    assert len(errs) == 1 and "skip_alignment" in errs[0]
    assert f({"skip_alignment": True, "contaminant_screening_input": "trimmed"}) == []
    errs = f({"aligner": "bowtie2_salmon"})
    assert len(errs) == 1 and "bowtie2_salmon" in errs[0]
    assert f({"aligner": "hisat2", "contaminant_screening_input": "unmapped"}) == []
    errs = f({"contaminant_screening_input": "trim_only", "skip_trimming": "true"})
    assert len(errs) == 1 and "skip_trimming" in errs[0]
    assert f({"contaminant_screening_input": "raw", "skip_trimming": True}) == []


def test_umicollapse_with_unsupported_grouping_is_refused():
    f = lambda p: pp._cross_param_errors({"with_umi": True, "umitools_bc_pattern": "NNNN", **p}, "rnaseq")
    for g in ("unique", "percentile"):
        errs = f({"umi_dedup_tool": "umicollapse", "umitools_grouping_method": g})
        assert len(errs) == 1 and "umicollapse" in errs[0] and g in errs[0]
    for g in ("directional", "adjacency", "cluster"):
        assert f({"umi_dedup_tool": "umicollapse", "umitools_grouping_method": g}) == []
    assert f({"umi_dedup_tool": "umitools", "umitools_grouping_method": "unique"}) == []
