"""nf-core/rnaseq: the methods prose of the SOP a reingest build writes
(``NessieAI/ns/reingest/protocol_sop.py``). No tokens of its own.

Every clause comes from the run's own params and software versions; a step the run did
not record (a tool with no version, a parameter not set) is left out rather than assumed.
"""
from __future__ import annotations

COMPUTED: dict = {}

_TRIMMERS = {"trimgalore": "Trim Galore", "fastp": "fastp"}
_ALIGNERS = {"star_salmon": ("STAR", "star"), "star_rsem": ("STAR", "star"),
             "hisat2": ("HISAT2", "hisat2")}
_PSEUDO = {"salmon": ("Salmon", "salmon"), "kallisto": ("kallisto", "kallisto")}
_QC_TOOLS = (("RSeQC", "rseqc"), ("Qualimap", "qualimap"), ("dupRadar", "bioconductor-dupradar"),
             ("SAMtools", "samtools"), ("featureCounts (Subread {})", "subread"))


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def protocol_paragraph(run_manifest) -> str | None:
    from NessieAI.ns.reingest import protocol_sop

    params = run_manifest.params or {}
    v = run_manifest.software_versions or {}
    pipeline = run_manifest.pipeline
    nextflow = v.get("Nextflow") or pipeline.nextflow_version
    url = protocol_sop.common._computed_pipeline_protocol(run_manifest, None, None)
    detail = "; ".join(x for x in (f"Nextflow {nextflow}" if nextflow else "", url or "") if x)
    out = [f"Reads were processed with nf-core/rnaseq version {protocol_sop.release(pipeline.version)}"
           + (f" ({detail})." if detail else ".")]

    if v.get("fastqc"):
        out.append(f"Read quality was checked with FastQC {v['fastqc']}.")

    trimmer = str(params.get("trimmer") or "")
    if not params.get("skip_trimming") and trimmer in _TRIMMERS and v.get(trimmer):
        clause = f"Adapters and low-quality bases were trimmed with {_TRIMMERS[trimmer]} {v[trimmer]}"
        if trimmer == "trimgalore" and v.get("cutadapt"):
            clause += f" (Cutadapt {v['cutadapt']})"
        minimum = params.get("min_trimmed_reads")
        if isinstance(minimum, int) and minimum > 0:
            clause += f", and samples with fewer than {minimum:,} reads after trimming were excluded"
        out.append(clause + ".")

    if params.get("remove_ribo_rna") and v.get("sortmerna"):
        out.append(f"Ribosomal RNA reads were removed with SortMeRNA {v['sortmerna']}.")

    reference = protocol_sop.reference_sentence(run_manifest)
    aligner = str(params.get("aligner") or "")
    if not params.get("skip_alignment") and aligner in _ALIGNERS and v.get(_ALIGNERS[aligner][1]):
        name, key = _ALIGNERS[aligner]
        clause = f"Reads were aligned with {name} {v[key]}"
        if aligner == "star_salmon" and v.get("salmon"):
            clause += f", and transcripts were quantified from the alignments with Salmon {v['salmon']}"
        elif aligner == "star_rsem" and v.get("rsem"):
            clause += f", and transcripts were quantified with RSEM {v['rsem']}"
        out.append(clause + ".")
    pseudo = str(params.get("pseudo_aligner") or "")
    if not params.get("skip_pseudo_alignment") and pseudo in _PSEUDO and v.get(_PSEUDO[pseudo][1]):
        name, key = _PSEUDO[pseudo]
        out.append(f"Transcripts were also quantified by pseudo-alignment with {name} {v[key]}.")
    for flag, tool in (("extra_salmon_quant_args", "Salmon"), ("extra_star_align_args", "STAR"),
                       ("extra_kallisto_quant_args", "kallisto")):
        if params.get(flag):
            out.append(f"{tool} was run with {params[flag]}.")
    if reference:
        out.append(reference)

    if v.get("picard"):
        out.append(f"Duplicates were marked with Picard {v['picard']}.")
    qc = [label.format(v[key]) if "{}" in label else f"{label} {v[key]}"
          for label, key in _QC_TOOLS if v.get(key)]
    if qc:
        out.append(f"Alignment QC used {_join(qc)}.")
    if v.get("bioconductor-tximeta"):
        clause = f"Gene-level counts were summarised with tximeta {v['bioconductor-tximeta']}"
        if v.get("bioconductor-deseq2"):
            clause += f", and sample-level QC used DESeq2 {v['bioconductor-deseq2']}"
            if v.get("r-base"):
                clause += f" (R {v['r-base']})"
        out.append(clause + ".")
    return " ".join(out)
