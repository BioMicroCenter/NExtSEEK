"""The SOP a reingest build writes for the samples an nf-core run made.

Its title goes in every A.ALN and A.GEX ``Protocol`` cell (the ``@protocol_sop`` token),
and ``upload-reingest`` creates the SOP in SEEK, or reuses an identical one, before any
sample job starts, so graph sync links each sample to it by title
(``nextseek_api/graph_sync/labels.py`` ``resolve_protocol``).

The house names a SOP ``P.<LAB>-<yymmdd>-V<n>_<title>.<ext>``. Here that is
``P.<LAB>-<run yymmdd>-V<n>_nf-core-<pipeline>-<release>.docx``: the samples' lab code
(``BMC``, the core, when the parents span several labs or name none), the day the run
started, and the lowest ``n`` whose title SEEK does not hold or holds for this very
document. The upload rebuilds every workbook after creating its assays and requires the
rebuild to match the reviewed one cell for cell, so nothing here may depend on the build
date: the title comes from the manifest and SEEK's SOP table only, and the .docx bytes are
deterministic (fixed zip timestamps, order and modes), so a rebuild after the SOP exists
picks the same ``n``.

Pure: no Django, no network. The SEEK read is injected (``existing``).
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from dataclasses import dataclass
from typing import Callable, Iterable
from xml.sax.saxutils import escape

from NessieAI.ns.reingest.pipelines import common

#: The core's lab code, used when the samples' own lab is not one code.
CORE_LAB = "BMC"
#: How many versions of one title a build will try before refusing.
MAX_VERSIONS = 20
#: Software-version entries that are plumbing, not method: left out of the SOP.
_UTILITIES = frozenset({
    "cat", "gawk", "gzip", "pigz", "perl", "python", "sed", "grep", "tar", "find", "coreutils",
    "getchromsizes", "ucsc", "untar", "gunzip", "multiqc_custom_biotype", "fq",
})
_RELEASE = re.compile(r"v?(\d+\.\d+\.\d+)(?:-g[0-9a-f]{7,40})?")


@dataclass(frozen=True)
class Sop:
    """A generated SOP: its title, its document, and whether SEEK already holds it."""
    title: str
    docx: bytes
    paragraphs: tuple[str, ...]
    reuse_id: int | None

    @property
    def sha1(self) -> str:
        return hashlib.sha1(self.docx).hexdigest()

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.docx).hexdigest()


class SopTitlesExhausted(Exception):
    """Every version of the title is held by a different document."""


def release(version: str) -> str:
    """"3.22.2" from "v3.22.2-g3816d48"; any other version as given, without a leading v."""
    version = str(version or "").strip()
    hit = _RELEASE.fullmatch(version)
    return hit.group(1) if hit else version.lstrip("v")


def lab_code(run_manifest, code_of: Callable[[str], str | None] | None) -> str:
    """The one lab code every parent UID carries, else CORE_LAB."""
    if not callable(code_of):
        return CORE_LAB
    uids = [u for s in run_manifest.samples
            for u in ([s.d_seq_uid] if s.d_seq_uid else []) + list(s.d_seq_uid_multirun or [])]
    codes = {c for c in (code_of(u) for u in uids) if c}
    return codes.pop() if len(codes) == 1 else CORE_LAB


def title(lab: str, run_date: str, pipeline: str, version: str, n: int) -> str:
    """"P.XYZ-250314-V1_nf-core-rnaseq-3.22.2.docx" from ("XYZ", "2025-03-14", ...)."""
    yymmdd = run_date.replace("-", "")[2:]
    short = str(pipeline).split("/")[-1]
    return f"P.{lab}-{yymmdd}-V{n}_nf-core-{short}-{release(version)}.docx"


def _basename(path) -> str:
    return os.path.basename(str(path or "").strip())


def _settings(run_manifest, names: Iterable[str]) -> list[str]:
    """"name=value" for each listed parameter the run set: not empty, and a boolean only when true."""
    params = run_manifest.params or {}
    out = []
    for name in names:
        value = params.get(name)
        if value is None or value == "" or value is False:
            continue
        out.append(f"{name}={'true' if value is True else value}")
    return out


def _software(run_manifest) -> list[str]:
    pipeline = str(run_manifest.pipeline.name or "")
    versions = run_manifest.software_versions or {}
    return [f"{tool} {versions[tool]}" for tool in sorted(versions, key=str.casefold)
            if tool not in _UTILITIES and tool not in (pipeline, "Nextflow") and versions[tool]]


def _generic_paragraph(run_manifest) -> str:
    pipeline = run_manifest.pipeline
    url = common._computed_pipeline_protocol(run_manifest, None, None)
    nextflow = (run_manifest.software_versions or {}).get("Nextflow") or pipeline.nextflow_version
    detail = "; ".join(x for x in (f"Nextflow {nextflow}" if nextflow else "", url or "") if x)
    text = f"Data were processed with {pipeline.name} version {release(pipeline.version)}"
    return text + (f" ({detail})." if detail else ".")


def reference_sentence(run_manifest) -> str | None:
    """The reference the run used, by file name only (site paths identify people)."""
    params = run_manifest.params or {}
    genome = common._computed_genome_name(run_manifest, None, None)
    fasta, gtf = _basename(params.get("fasta")), _basename(params.get("gtf"))
    if not (genome or fasta):
        return None
    ref = f"the {genome} genome" if genome else "the reference genome"
    if fasta:
        ref += f" ({fasta})"
    return f"Reference: {ref}" + (f", with the {gtf} annotation." if gtf else ".")


def paragraphs(run_manifest, pipeline_map) -> tuple[str, ...]:
    """The SOP's text: a heading, the methods prose (the pipeline's own paragraph when its
    module has one, else a generic one), then the run's settings and every tool version."""
    from NessieAI.ns.reingest import pipelines

    pipeline = run_manifest.pipeline
    heading = f"{pipeline.name} {release(pipeline.version)} processing"
    prose = None
    module = pipelines.module_for(pipeline.name)
    if module is not None and callable(getattr(module, "protocol_paragraph", None)):
        prose = module.protocol_paragraph(run_manifest)
    if not prose:
        prose = " ".join(x for x in (_generic_paragraph(run_manifest),
                                     reference_sentence(run_manifest)) if x)
    out = [heading, prose]
    settings = _settings(run_manifest, getattr(pipeline_map, "protocol_params", ()) or ())
    if settings:
        out.append("Run settings: " + "; ".join(settings) + ".")
    software = _software(run_manifest)
    if software:
        out.append("Software versions: " + ", ".join(software) + ".")
    out.append("Generated by NExtSEEK from the run's parameters and software versions.")
    return tuple(out)


# --- the .docx: the three parts Word needs, written the same way every time ---------------

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>')
_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/></Relationships>')
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _paragraph(text: str, *, bold: bool = False) -> str:
    props = "<w:rPr><w:b/><w:sz w:val=\"28\"/></w:rPr>" if bold else ""
    return (f'<w:p><w:r>{props}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>')


def render_docx(paras: Iterable[str]) -> bytes:
    """A minimal Word document: the first paragraph bold, as a heading. Byte-identical for
    the same text: fixed timestamps, member order, compression and modes."""
    paras = list(paras)
    body = "".join(_paragraph(p, bold=(i == 0)) for i, p in enumerate(paras))
    document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in (("[Content_Types].xml", _CONTENT_TYPES), ("_rels/.rels", _RELS),
                           ("word/document.xml", document)):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data.encode("utf-8"))
    return buf.getvalue()


def build(run_manifest, pipeline_map, *, code_of=None,
          existing: Callable[[list[str]], dict[str, list[tuple[int, str | None]]]],
          confirmed: dict[str, int] | None = None) -> Sop | None:
    """The run's SOP, or None when the run is not an nf-core run or its start date is unknown
    (no date, no deterministic title).

    ``existing(titles)`` returns, for each title SEEK holds (matched stripped and case-blind,
    as graph sync matches a Protocol), its ``[(sop_id, blob_sha1)]``. The first version that
    SEEK lacks is taken; a version held by exactly one SOP of identical bytes is reused.
    ``confirmed`` ({title: SOP id}) names SOPs the upload calling this rebuild has just
    created or reused from this very document: SEEK may not have hashed a new file yet,
    so such a holder counts as identical. Raises SopTitlesExhausted when every version is
    held by another document."""
    pipeline = run_manifest.pipeline
    if not str(pipeline.name or "").startswith("nf-core/") or not pipeline.version:
        return None
    run_date = common._computed_run_date(run_manifest, None, None)
    if not run_date:
        return None
    paras = paragraphs(run_manifest, pipeline_map)
    docx = render_docx(paras)
    sha1 = hashlib.sha1(docx).hexdigest()
    lab = lab_code(run_manifest, code_of)
    candidates = [title(lab, run_date, pipeline.name, pipeline.version, n)
                  for n in range(1, MAX_VERSIONS + 1)]
    held = {k.strip().casefold(): v for k, v in (existing(candidates) or {}).items()}
    ours = {k.strip().casefold(): int(v) for k, v in (confirmed or {}).items()}
    for candidate in candidates:
        holders = held.get(candidate.casefold(), [])
        if not holders:
            return Sop(candidate, docx, paras, None)
        if len(holders) == 1 and (holders[0][1] == sha1
                                  or ours.get(candidate.casefold()) == int(holders[0][0])):
            return Sop(candidate, docx, paras, int(holders[0][0]))
    raise SopTitlesExhausted(
        f"every version of {candidates[0]} up to V{MAX_VERSIONS} is held by a different SOP")
