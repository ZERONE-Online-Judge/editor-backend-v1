"""Fail closed before changing schemas shared by live blue/green processes."""
import hashlib
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory

from .db import engine


# An online migration requires a reviewed exact file digest. Only additive,
# backward-compatible changes may be listed; destructive changes need a separate
# maintenance deployment. Never downgrade a shared production database.
ONLINE_MIGRATIONS: dict[str, str] = {
    # Empty file cleanup queue only. No changes to active workspaces.
    "3af9c10bf2bd": "d6aff907e64178950d28c99af7be76b15634f26b8f6181ae79799fb09dd5cb58",
    # Add only an empty, indexed inbox table. No backfill or job changes.
    "5ec4c3ca1cda": "c6301c1ac4bb99d7b3e2b979930ce490f623878384b7e87f6f937eba238fd507",
    # New import source table only. No existing row or write path needs a backfill.
    "7a78ae9e58ba": "6ea8d9c71ccfe5e1ea71d8928dfd4a787bf0308b4880201e276f9b550660aa77",
    # New outbox table only. Existing API/worker rows and writes stay valid.
    "6bd843c572e1": "815f07dd06bec2c681ebf5aabf63460a811b1f6e90081e030f59df09447eefb8",
    # Two nullable profile columns. Legacy API and worker writes stay valid.
    "79a2f3335120": "201e2821dbf056c5829733754f5393c68b31388adc3d27580576beabe4ac8405",
    # Nullable projection timestamp. Existing account rows stay valid.
    "5c9242e74511": "85421339628207fb75a0d2453f7df08459087006a009edbd3ce4fccc84dd0285",
}


def schema_plan(scripts, current, approved=ONLINE_MIGRATIONS):
    heads = scripts.get_heads()
    if len(heads) != 1 or len(current) != 1:
        raise RuntimeError("Expected one initialized database and migration head")
    target, previous = heads[0], current[0]
    revisions = list(scripts.iterate_revisions(target, previous))
    for revision in revisions:
        digest = hashlib.sha256(Path(revision.path).read_bytes()).hexdigest()
        if approved.get(revision.revision) != digest:
            raise RuntimeError("Schema change needs an explicit online compatibility review")
    return previous, target, bool(revisions)


def main():
    try:
        scripts = ScriptDirectory.from_config(Config("alembic.ini"))
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_heads()
        previous, target, upgrade = schema_plan(scripts, current)
    except Exception:
        raise SystemExit("Schema preflight failed; keep the current release. Review migration compatibility before deployment.")
    print(f"{previous} {target} {'upgrade' if upgrade else 'current'}")


if __name__ == "__main__":
    main()
