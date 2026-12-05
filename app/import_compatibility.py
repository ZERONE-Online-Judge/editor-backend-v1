"""Offer explicit language-setting changes without rewriting imported code."""
from fastapi import HTTPException


def language_plan(doc):
    from .judge_bridge import compatible
    try:
        compatible(doc, {"solutions": []}, "verify")
        return {"changes": [], "issues": []}
    except HTTPException as error:
        if not isinstance(error.detail, dict) or error.detail.get("code") != "judge_incompatible":
            raise
        details = error.detail
    labels = {row["language"]: row["label"] for row in details["supported_languages"]}
    from .judge_catalog import MIGRATION_MAP, ACTIVE_LANGUAGES
    replacements = MIGRATION_MAP
    changes = []
    for kind, rows in [("solution", details["unsupported_solutions"]),
                       ("checker", [details["unsupported_checker"]] if details.get("unsupported_checker") else [])]:
        for row in rows:
            target = replacements.get(row["language"])
            if kind == "checker" and target not in ACTIVE_LANGUAGES:
                target = None
            changes.append({"kind": kind, "name": row["name"], "from_language": row["language"],
                            "from_label": row["label"], "to_language": target,
                            "to_label": labels.get(target)})
    checker = details.get("unsupported_checker")
    issues = [issue for issue in details["issues"]
              if not checker or not issue.startswith(f"Checker {checker['name']}의 현재 언어는 ")]
    return {"changes": changes, "issues": issues}
