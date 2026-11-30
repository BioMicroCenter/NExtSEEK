"""nf-core/rnaseq: the methods prose of the SOP a reingest build writes
(``NessieAI/ns/reingest/protocol_sop.py``), and ``@file_software``, A.ALN's and A.GEX's Software.

Every clause comes from the run's own params and software versions; a step the run did
not record (a tool with no version, a parameter not set) is left out rather than assumed.
"""
from __future__ import annotations

#: The quantification chain behind each folder nf-core/rnaseq writes quantified files
#: into, as (display name, software_versions key).
_QUANT_CHAINS = {
    "star_salmon": (("STAR", "star"), ("Salmon", "salmon")),
    "star_rsem": (("STAR", "star"), ("RSEM", "rsem")),
    "salmon": (("Salmon", "salmon"),),
    "kallisto": (("kallisto", "kallisto"),),
}
#: The aligner behind each folder an alignment file is written into: a BAM under
#: star_salmon/ is STAR's genome alignment, made before Salmon runs.
_ALIGNMENT_TOOLS = {
    "star_salmon": ("STAR", "star"),
    "star_rsem": ("STAR", "star"),
    "hisat2": ("HISAT2", "hisat2"),
}
_ALIGNMENT_SUFFIXES = (".bam", ".cram", ".sam")
#: A merged matrix under these folders is summarised to genes by tximeta's tximport.
_TXIMPORT_FOLDERS = frozenset({"star_salmon", "salmon", "kallisto"})


def _version(value) -> str:
    text = str(value or "").strip()
    return text if text[:1] in ("v", "V") else f"v{text}"


def _computed_file_software(run_manifest, sample, context) -> str | None:
    """"STAR v2.7.11b; Salmon v1.10.3": the tools that produced the row's own file,
    each with the version the run recorded, joined by "; " as prod's A.GEX Software
    values are ("STAR v2.7.3a; htseq-count").

    The folder of the row's primary file (``context["primary_path"]``, set by the
    mapper, or a per_file row's ``file_path``) names the chain. An alignment file
    (A.ALN's BAM) names its aligner alone: "STAR v2.7.11b" under ``star_salmon/``,
    "HISAT2 v2.2.1" under ``hisat2/``. A quantified file names the chain behind it: a
    per-sample ``quant.sf`` under ``salmon/`` is Salmon alone, one under
    ``star_salmon/`` is STAR then Salmon, and a merged gene matrix from Salmon or
    kallisto adds tximeta, which summarises transcripts to genes. A tool with no
    recorded version is left out, and None when nothing is left or the folder is
    not one these tools write.
    """
    path = str((context or {}).get("primary_path") or (context or {}).get("file_path") or "")
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    versions = run_manifest.software_versions or {}
    if name.lower().endswith(_ALIGNMENT_SUFFIXES):
        folder = next((part for part in parts[:-1] if part in _ALIGNMENT_TOOLS), None)
        if folder is None:
            return None
        tool, key = _ALIGNMENT_TOOLS[folder]
        return f"{tool} {_version(versions[key])}" if versions.get(key) else None
    folder = next((part for part in parts[:-1] if part in _QUANT_CHAINS), None)
    if folder is None:
        return None
    chain = [f"{tool} {_version(versions[key])}" for tool, key in _QUANT_CHAINS[folder]
             if versions.get(key)]
    if (folder in _TXIMPORT_FOLDERS and ".merged." in name
            and versions.get("bioconductor-tximeta")):
        chain.append(f"tximeta {_version(versions['bioconductor-tximeta'])}")
    return "; ".join(chain) or None


COMPUTED: dict = {"file_software": _computed_file_software}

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
