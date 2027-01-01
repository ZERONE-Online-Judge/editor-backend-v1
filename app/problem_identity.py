"""Small public project labels for the inbox and authorized admin views."""
import re

from sqlalchemy import select

from .db import ImportSource, Problem


def published_number():
    # Review request IDs and contest UUIDs are not problem numbers.
    return (select(ImportSource.reference).where(ImportSource.problem_id == Problem.id,
            ImportSource.kind.in_(("managed", "published"))).correlate(Problem).scalar_subquery()
            .label("published_number"))


def problem_label(name, slug, number):
    code = slug if re.fullmatch(r"zoj-[a-f0-9]{32}", slug) else ""
    parts = [name.strip() if name else ""]
    if number and number.isdecimal():
        parts.append("#" + number.zfill(5))
    if not code and slug != parts[0]:
        parts.append(slug)
    return " · ".join(filter(None, parts)) or "에디터 문제", code
