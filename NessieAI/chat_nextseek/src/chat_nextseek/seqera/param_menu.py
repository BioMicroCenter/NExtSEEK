"""Per-pipeline parameter menus: every scientific parameter, its default, and why to change it.

A menu (``param_menus/<pipeline>.json``) is what the parameter-choice call reads
(``pipeline/param_choice.py``): for each parameter, the default a Nessie launch runs
with, its type, and the known reasons, with the evidence that shows them, for not
keeping that default. Parameters left out of a menu are listed under ``excluded`` with
the reason, so the menu plus its exclusions account for the pinned nf-core schema
(guard: ``NessieAI/tests/chat_nextseek/test_param_menu.py``).

A pipeline with a menu gets its parameters decided by a model from the cohort's
metadata and protocols; one without keeps the curated template menu and the rules in
``nfcore_param_atlas.json``.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

MENU_DIR = Path(__file__).resolve().parent / "param_menus"

_TYPES = {"boolean", "integer", "number", "string", "enum", "path"}
_RISKS = {"silent", "fails", "output"}
_TRUE = {"true", "yes", "1", "on"}
_FALSE = {"false", "no", "0", "off"}


class ParamMenuError(ValueError):
    """A menu file is malformed."""


def _check(pipeline_key: str, menu: dict[str, Any]) -> None:
    params = menu.get("params")
    if not isinstance(params, dict) or not params:
        raise ParamMenuError(f"{pipeline_key}: menu has no params")
    for name, spec in params.items():
        where = f"{pipeline_key}.{name}"
        if spec.get("type") not in _TYPES:
            raise ParamMenuError(f"{where}: type {spec.get('type')!r} is not one of {sorted(_TYPES)}")
        if spec.get("risk") not in _RISKS:
            raise ParamMenuError(f"{where}: risk {spec.get('risk')!r} is not one of {sorted(_RISKS)}")
        if spec["type"] == "enum" and not isinstance(spec.get("allowed"), list):
            raise ParamMenuError(f"{where}: an enum needs an allowed list")
        if spec["type"] == "path" and not spec.get("ask_only"):
            raise ParamMenuError(f"{where}: a path is never derived, so it must be ask_only")
        if not str(spec.get("does") or "").strip():
            raise ParamMenuError(f"{where}: says nothing about what it does")
        for reason in spec.get("change_when") or []:
            if not (isinstance(reason, dict) and "value" in reason and str(reason.get("when") or "").strip()):
                raise ParamMenuError(f"{where}: each change_when entry needs a value and a when")
        must = spec.get("must_choose")
        if must is not None:
            if not (isinstance(must, dict) and str(must.get("why") or "").strip()):
                raise ParamMenuError(f"{where}: must_choose needs a why")
            if not isinstance(must.get("blank_is_a_choice", False), bool):
                raise ParamMenuError(f"{where}: must_choose.blank_is_a_choice must be true or false")
            unknown = [p for p in must.get("unless_set") or [] if p not in params]
            if unknown:
                raise ParamMenuError(f"{where}: must_choose.unless_set names params not in the menu: {unknown}")
    excluded = {p for names in (menu.get("excluded") or {}).values() for p in names}
    both = sorted(excluded & set(params))
    if both:
        raise ParamMenuError(f"{pipeline_key}: both in the menu and excluded: {', '.join(both)}")


def unchosen(pipeline_key: str, params: dict[str, Any]) -> list[tuple[str, str]]:
    """The menu's must_choose parameters ``params`` leaves unset, with why each matters: a value
    nobody chose (the default) would stop the run or silently change its result. A parameter
    whose must_choose sets ``blank_is_a_choice`` counts as chosen once it is sent at all, an
    empty value included (rnaseq's extra_salmon_quant_args: empty is the full-length answer)."""
    out = []
    for name, spec in menu_params(pipeline_key).items():
        must = spec.get("must_choose")
        if must is None:
            continue
        if (name in params) if must.get("blank_is_a_choice") else params.get(name) not in (None, ""):
            continue
        if any(params.get(other) not in (None, "") for other in must.get("unless_set") or []):
            continue
        out.append((name, must["why"]))
    return out


@lru_cache(maxsize=None)
def load_menu(pipeline_key: str) -> dict[str, Any] | None:
    """The pipeline's menu, validated, or None when it has none yet."""
    path = MENU_DIR / f"{(pipeline_key or '').strip().lower()}.json"
    if not path.exists():
        return None
    menu = json.loads(path.read_text())
    _check(pipeline_key, menu)
    return menu


def has_menu(pipeline_key: str) -> bool:
    return load_menu(pipeline_key) is not None


def menu_pipelines() -> list[str]:
    return sorted(p.stem for p in MENU_DIR.glob("*.json"))


def menu_params(pipeline_key: str) -> dict[str, dict[str, Any]]:
    menu = load_menu(pipeline_key)
    return dict((menu or {}).get("params") or {})


def coerce_value(spec: dict[str, Any], value: Any) -> tuple[Any, str | None]:
    """``value`` as the spec's type, or (None, why not). Strings like "true" or "150", which a
    model may send, become the boolean or number nf-schema expects."""
    kind = spec.get("type")
    if kind == "path":
        return None, "is a file path only the user can give"
    if kind == "enum":
        allowed = spec.get("allowed") or []
        if value in allowed:
            return value, None
        for option in allowed:
            if option is not None and str(option) == str(value).strip():
                return option, None
        if value in ("", "null", "none", "None") and None in allowed:
            return None, None
        return None, f"must be one of {allowed}"
    if value is None:
        return None, None
    if kind == "boolean":
        if isinstance(value, bool):
            return value, None
        text = str(value).strip().lower()
        if text in _TRUE:
            return True, None
        if text in _FALSE:
            return False, None
        return None, "must be true or false"
    if kind == "integer":
        if isinstance(value, bool):
            return None, "must be a whole number"
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None, "must be a whole number"
        if number != int(number):
            return None, "must be a whole number"
        return int(number), None
    if kind == "number":
        if isinstance(value, bool):
            return None, "must be a number"
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None, "must be a number"
        return (int(number) if number == int(number) else number), None
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None, "must be text"
    return str(value), None


def render_menu(pipeline_key: str) -> str:
    """The menu as prompt text: guidance first, then each parameter as one compact JSON line."""
    menu = load_menu(pipeline_key)
    if menu is None:
        return ""
    lines = [f"## PARAMETER MENU: nf-core/{pipeline_key} {menu.get('revision', '')}".rstrip(), ""]
    lines += [f"- {g}" for g in menu.get("guidance") or []]
    lines.append("")
    for name, spec in menu["params"].items():
        lines.append(f"{name}: " + json.dumps(spec, separators=(",", ":"), ensure_ascii=False))
    return "\n".join(lines)
