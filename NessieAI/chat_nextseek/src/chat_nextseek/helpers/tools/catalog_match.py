"""Fuzzy catalog matching for entity / parser shortlisting. Moved from helpers.py during the Phase 2 src/ restructure."""
from __future__ import annotations

import re
import sys


def _norm_text(text: str) -> str:
    """
    Normalize free text for matching by lowercasing, stripping non-alphanumerics, and collapsing spaces.
    Keeps comparisons stable across user input and catalog fields regardless of punctuation or capitalization.
    """
    text = (text or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


#: Words that say how something is asked or joined, never what it is about. A definition that happens to hold "that"
#: and "with" must not outrank the right one, so the word match drops them on both sides. Besides common English, the
#: last two lines hold the words nearly every question here uses for anything at all, and the definitions with them.
#: A word that could name a sample, a method or a field does not belong here ("t" of T cell, "d" of D.SEQ).
FILLER_WORDS = frozenset("""
    a an the this that these those it its they them their there here
    i me my we us our you your
    is are was were be been being am do does did done have has had having
    can could will would shall should may might must
    of in on at to from by for with without within into onto as about between among through during than then
    out up off over under because while
    and or but if so not no nor also just only both either each every any all some such other more one ones
    who whom whose which what when where why how many much
    find show list give tell get see look looking want need please let know now instead again
    s re ve ll
    sample samples data dataset datasets
    type types record records use uses used using called
""".split())


def _content(text: str) -> str:
    """``text`` normalized, without its filler words; kept whole when it holds nothing else."""
    words = _norm_text(text).split()
    return " ".join([w for w in words if w not in FILLER_WORDS] or words)


def _tokenize(text: str) -> set[str]:
    """
    Tokenize normalized text into a set with simple plural/ies reductions, filler words left out.
    Expands tokens to catch small inflection variants while keeping output deterministic.
    """
    tokens = set(_content(text).split())
    expanded: set[str] = set()
    for t in tokens:
        expanded.add(t.rstrip("s"))
        if t.endswith("ies"):
            expanded.add(t[:-3] + "y")
    return {t for t in tokens | expanded if t}


def _doc_from_sampletype(st: dict) -> tuple[str, set[str]]:
    """
    Build a descriptive string and token set from a sampletype entry for fuzzy matching.
    Combines code, name, description, tags, and a cleaned code variant to improve overlap detection.
    """
    parts = [
        st.get("SampleType") or st.get("code") or "",
        st.get("Name") or st.get("name") or "",
        st.get("Description") or st.get("description") or "",
        st.get("Tags") or st.get("tags") or "",
    ]
    code_raw = st.get("SampleType") or st.get("code") or ""
    code_clean = re.sub(r"[^a-zA-Z0-9]+", "", str(code_raw))
    if code_clean and code_clean != code_raw:
        parts.append(code_clean)
    doc = " ".join(str(p) for p in parts if p)
    return doc, _tokenize(doc)


def _doc_from_assay(assay: dict) -> tuple[str, set[str]]:
    """
    Build a descriptive string and token set from an assay entry for matching.
    Uses name, description, and synonym-like fields so scoring can align user phrasing with catalog values.
    """
    parts = [
        assay.get("Name") or assay.get("name") or "",
        assay.get("Description") or assay.get("description") or "",
        assay.get("Tags") or assay.get("tags") or "",
        assay.get("Alternative Assay Names") or assay.get("alternative_assay_names") or "",
    ]
    doc = " ".join(str(p) for p in parts if p)
    return doc, _tokenize(doc)


#: How a curator retires a definition: its description opens "Retired: use <the row that replaced it>."
_RETIRED = re.compile(r"\s*retired\s*:\s*use\s+(.+)", re.IGNORECASE | re.DOTALL)
#: What may follow the replacement's title in that text. Anything else means the text gives a longer title.
_TITLE_ENDS = re.compile(r"\s*$|[.,;:](?:\s|$)|\s+or\s")


def is_retired(row: dict) -> bool:
    """True when the row's description opens with "Retired: use ..."."""
    return bool(_RETIRED.match(str(row.get("Description") or "")))


def _names_type(text: str, row: dict) -> bool:
    """The question holds the sample type's code as a word of its own, alone or opening a sample's UID."""
    code = str(row.get("SampleType") or "")
    return bool(code) and bool(re.search(rf"(?<![\w.]){re.escape(code)}(?!\w)", text, re.IGNORECASE))


def _names_assay(text: str, row: dict) -> bool:
    """The question holds the assay's title, with or without the title's bracketed part."""
    name, q = str(row.get("Name") or ""), f" {_norm_text(text)} "
    titles = {_norm_text(name), _norm_text(re.sub(r"\([^)]*\)", " ", name))} - {""}
    return any(f" {t} " in q for t in titles)


def _on_offer(text: str, rows: list[dict] | None, id_field: str, named) -> list[dict]:
    """The rows this question may choose from. A retired row gives way to the row that replaced it, unless the
    question names it (samples filed under it are still there) or the replacement is not on this box's list: then
    the old row is the only one the box has for that kind of thing, whatever its text says."""
    rows = rows or []
    live = {str(r.get(id_field) or "").casefold() for r in rows if not is_retired(r)} - {""}

    def replaced(row: dict) -> bool:
        m = _RETIRED.match(str(row.get("Description") or ""))
        use = m[1].casefold() if m else ""
        return any(use.startswith(i) and _TITLE_ENDS.match(use, len(i)) for i in live)

    return [r for r in rows if not replaced(r) or named(text or "", r)]


def _score_pair(query_norm: str, doc_norm: str, overlap_pct: float, code_bonus: float) -> float:
    """
    Compute a blended similarity score using fuzzy matching, token overlap, and an optional code bonus.
    Falls back to difflib when rapidfuzz is unavailable to keep scoring stable across environments.
    """
    if not query_norm or not doc_norm:
        return overlap_pct + code_bonus
    try:
        from rapidfuzz import fuzz

        base = float(fuzz.token_set_ratio(query_norm, doc_norm))
    except Exception:
        # Fallback: basic ratio if rapidfuzz unavailable
        from difflib import SequenceMatcher

        base = SequenceMatcher(None, query_norm, doc_norm).ratio() * 100.0

    # Blend fuzzy similarity and token overlap; add small bonus for explicit code matches
    return base * 0.6 + overlap_pct * 0.4 + code_bonus


def shortlist_catalog(
    user_text: str,
    sampletypes: list[dict],
    assays: list[dict],
    k_st: int | None = 50,
    k_a: int | None = 75,
    *,
    sampletype_index=None,  # SemanticIndex | None
    assay_index=None,       # SemanticIndex | None
    ratio: float = 0.7,
    min_k: int = 10,
    max_k: int = 80,
) -> tuple[list[dict], list[dict], dict]:
    """Return shortlisted (sampletypes, assays, diagnostics) for an entity prompt.

    Three paths:
      1. No semantic indexes provided / unready → legacy rapidfuzz-only top-K
         (k_st=50, k_a=75 by default). `diagnostics.enabled = False`.
      2. Semantic indexes ready → hybrid: lexical (rapidfuzz) + semantic
         (cosine) + code-hit, fused with RRF, dynamic-cutoff by
         (ratio, min_k, max_k). Code-hit items always included.
      3. Any unexpected failure inside the hybrid path → fall through to
         legacy lexical path; `diagnostics.fallback_reason` records why.

    On every path a retired definition gives way to the one that replaced it
    (`_on_offer`).
    """
    diagnostics: dict = {
        "sampletype_codes": [],
        "sampletype_ranks": {},
        "assay_codes": [],
        "assay_ranks": {},
        "enabled": False,
        "fallback_reason": None,
    }

    sampletypes = _on_offer(user_text, sampletypes, "SampleType", _names_type)
    assays = _on_offer(user_text, assays, "Name", _names_assay)

    # Path 1/3: no/unready indexes → legacy
    st_ready = sampletype_index is not None and getattr(sampletype_index, "ready", False)
    a_ready  = assay_index is not None and getattr(assay_index, "ready", False)
    if not (st_ready or a_ready):
        if sampletype_index is not None and not st_ready:
            diagnostics["fallback_reason"] = getattr(sampletype_index, "fail_reason", "sampletype index not ready")
        elif assay_index is not None and not a_ready:
            diagnostics["fallback_reason"] = getattr(assay_index, "fail_reason", "assay index not ready")
        st_short, a_short = _legacy_shortlist(user_text, sampletypes, assays, k_st, k_a)
        diagnostics["sampletype_codes"] = [x.get("SampleType") for x in st_short if x.get("SampleType")]
        diagnostics["assay_codes"] = [x.get("Name") for x in a_short if x.get("Name")]
        return st_short, a_short, diagnostics

    try:
        if st_ready:
            st_short, st_ranks = _hybrid_shortlist(
                user_text, sampletypes, sampletype_index,
                id_field="SampleType", lex_doc_fn=_doc_from_sampletype, code_key="SampleType",
                ratio=ratio, min_k=min_k, max_k=max_k,
            )
        else:
            st_short = _legacy_shortlist_one(user_text, sampletypes, k_st, _doc_from_sampletype, code_key="SampleType")
            st_ranks = {}
        if a_ready:
            a_short, a_ranks = _hybrid_shortlist(
                user_text, assays, assay_index,
                id_field="Name", lex_doc_fn=_doc_from_assay, code_key=None,
                ratio=ratio, min_k=min_k, max_k=max_k,
            )
        else:
            a_short = _legacy_shortlist_one(user_text, assays, k_a, _doc_from_assay, code_key=None)
            a_ranks = {}
        diagnostics["sampletype_codes"] = [x.get("SampleType") for x in st_short if x.get("SampleType")]
        diagnostics["sampletype_ranks"] = st_ranks
        diagnostics["assay_codes"] = [x.get("Name") for x in a_short if x.get("Name")]
        diagnostics["assay_ranks"] = a_ranks
        diagnostics["enabled"] = True
        return st_short, a_short, diagnostics
    except Exception as exc:  # noqa: BLE001
        diagnostics["fallback_reason"] = f"hybrid path failure: {type(exc).__name__}: {exc}"
        st_short, a_short = _legacy_shortlist(user_text, sampletypes, assays, k_st, k_a)
        diagnostics["sampletype_codes"] = [x.get("SampleType") for x in st_short if x.get("SampleType")]
        diagnostics["assay_codes"] = [x.get("Name") for x in a_short if x.get("Name")]
        return st_short, a_short, diagnostics


def _legacy_shortlist(
    user_text: str, sampletypes: list[dict], assays: list[dict], k_st: int | None, k_a: int | None,
) -> tuple[list[dict], list[dict]]:
    """Original two-catalog rapidfuzz-only shortlister, preserved for fallback."""
    q_norm = _norm_text(user_text)
    if not q_norm:
        return (sampletypes[:k_st], assays[:k_a])
    return (
        _legacy_shortlist_one(user_text, sampletypes or [], k_st, _doc_from_sampletype, code_key="SampleType"),
        _legacy_shortlist_one(user_text, assays or [], k_a, _doc_from_assay, code_key=None),
    )


#: The rows closest in meaning to the question that always stay on the shortlist, whatever the word match says.
KEEP_CLOSEST = 3


def lexical_scores(
    user_text: str, items: list[dict], doc_fn, code_key: str | None,
) -> list[tuple[bool, float, dict]]:
    """(the question holds the item's code, blended word score, item) for every item, in the catalog's own order.

    Codes are looked for in the whole question; the word score compares both sides without their filler words."""
    q_norm = _norm_text(user_text)
    q_content = _content(user_text)
    q_tokens = _tokenize(user_text)
    q_norm_nospace = q_norm.replace(" ", "")
    scored = []
    for item in items:
        doc, doc_tokens = doc_fn(item)
        overlap = 0.0
        if q_tokens and doc_tokens:
            overlap = (len(q_tokens & doc_tokens) / max(len(q_tokens), 1)) * 100.0
        code_bonus = 0.0
        code_hit = False
        code = (item.get(code_key) or "").lower() if code_key else ""
        if code:
            code_plain = code.replace(".", "")
            if code in q_norm or code_plain in q_norm_nospace:
                code_bonus += 35.0; code_hit = True
            if code in q_tokens or code_plain in q_tokens:
                code_bonus += 15.0; code_hit = True
        scored.append((code_hit, _score_pair(q_content, _content(doc), overlap, code_bonus), item))
    return scored


def _legacy_shortlist_one(
    user_text: str, items: list[dict], k: int | None, doc_fn, code_key: str | None,
) -> list[dict]:
    """Top ``k`` items by blended score, or every item ranked when ``k`` is None (no cut)."""
    if not _norm_text(user_text):
        return items[:k]
    scored = lexical_scores(user_text, items, doc_fn, code_key)
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _, _, item in scored[:k]]


def _hybrid_shortlist(
    user_text: str,
    catalog: list[dict],
    sem_index,            # SemanticIndex
    *,
    id_field: str,
    lex_doc_fn,
    code_key: str | None,
    ratio: float, min_k: int, max_k: int,
) -> tuple[list[dict], dict]:
    """Run lexical + semantic + code-hit, fuse with RRF, dynamic-cutoff.

    Returns (shortlisted_items, ranks_dict) where ranks_dict is keyed by
    the item's id_field value. Every item returned is ``catalog``'s own row.
    """
    from chat_nextseek.helpers.tools.catalog_semantic import fuse_rrf, dynamic_cutoff  # noqa: PLC0415

    # Lexical ranking: the whole catalog, sorted desc by score, take top max_k
    lex_scored = lexical_scores(user_text, catalog, lex_doc_fn, code_key)
    lex_ranked: list[tuple[dict, float, int]] = [
        (item, score, rank + 1)
        for rank, (_, score, item) in enumerate(sorted(lex_scored, key=lambda x: -x[1])[:max_k])
    ]

    # Semantic ranking, over the rows of ``catalog`` only. The index is built from a richer catalog (full rows, also
    # of assays this box does not serve), so it ranks everything and the rows not on offer are dropped before ranks
    # are given: left in, they take places in the cutoff and the shortlist comes out short. Ids match ignoring case,
    # as assay_catalog joins a box's titles to their definitions.
    by_id: dict[str, dict] = {str(item.get(id_field) or "").casefold(): item for item in catalog}
    on_offer = [
        (by_id[key], score)
        for item, score, _ in sem_index.query(user_text, top_n=sys.maxsize)
        if (key := str(item.get(id_field) or "").casefold()) in by_id
    ]
    sem_ranked: list[tuple[dict, float, int]] = [
        (item, score, rank + 1) for rank, (item, score) in enumerate(on_offer[:max_k])
    ]

    # A word ranking in which no row shares a word with the question orders the catalog by chance: no vote.
    q_tokens = _tokenize(user_text)
    if sem_ranked and not any(q_tokens & lex_doc_fn(item)[1] for item in catalog):
        lex_ranked = []

    # Code-hit set (unconditional inclusion)
    code_hits: list[dict] = [item for hit, _, item in lex_scored if hit]
    code_hit_ids: set[str] = {item.get(id_field, "") for item in code_hits}

    # RRF fuse lex + sem
    fused = fuse_rrf(lex_ranked, sem_ranked, id_fn=lambda x: x.get(id_field, ""), k=60)
    fused_kept = dynamic_cutoff(fused, ratio=ratio, min_k=min_k, max_k=max_k)

    # Union: code-hits first (preserve catalog order), then fused, then the rows closest in meaning, which a row
    # low in the word ranking can otherwise push under the cutoff; minus duplicates.
    seen: set[str] = set()
    result: list[dict] = []
    for item in code_hits + fused_kept + [item for item, _, rank in sem_ranked if rank <= KEEP_CLOSEST]:
        key = item.get(id_field, "")
        if key in seen:
            continue
        result.append(item); seen.add(key)

    # Build ranks dict for diagnostics
    lex_ranks = {item.get(id_field, ""): rank for item, _, rank in lex_ranked}
    sem_ranks = {item.get(id_field, ""): rank for item, _, rank in sem_ranked}
    fused_ranks = {item.get(id_field, ""): rank + 1 for rank, (item, _) in enumerate(fused)}
    ranks: dict = {}
    for item in result:
        key = item.get(id_field, "")
        ranks[key] = {
            "lex":     lex_ranks.get(key),
            "sem":     sem_ranks.get(key),
            "fused":   fused_ranks.get(key),
            "code_hit": key in code_hit_ids,
        }
    return result, ranks
