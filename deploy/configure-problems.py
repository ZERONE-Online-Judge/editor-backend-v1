"""Consume an explicitly staged Problems bridge without importing shell code."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
from service_settings import scopes
from app.service_network import allowed_http_target
import json
import os
import pwd
from pathlib import Path
import re
import shlex
import sys
import tempfile
from urllib.parse import urlsplit

DEFAULT_STAGE = Path("/tmp/zoj-editor-problems-provision/editor-problems.env")
DEFAULT_ENVIRONMENT = Path("/srv/zoj-editor/config/editor.env")
PREFIX = "EDITOR_PROBLEMS_"
FIELDS = {PREFIX + suffix for suffix in ("API_URL", "BRIDGE_SECRET", "PUBLIC_ORIGIN", "ALLOW_PRIVATE_HTTP", "CA_FILE")}
REQUIRED = FIELDS - {PREFIX + "CA_FILE"}
KEY = re.compile(r"^\s*(?:export\s+)?([A-Z_][A-Z_0-9]*)\s*=")
SECRETS = ("EDITOR_SESSION_SECRET", "EDITOR_AUTH_BRIDGE_SECRET", "EDITOR_ZOJ_BRIDGE_SECRET",
           "EDITOR_SSO_CLIENT_SECRET", "EDITOR_MAIL_RELAY_SECRET", "EDITOR_CORE_JUDGE_TOKEN", "EDITOR_CORE_ADMIN_TOKEN")


def sha(content):
    return hashlib.sha256(content.encode()).hexdigest()


def values(content):
    result = {}
    for line in content.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = KEY.match(line)
        if match is None or match[1] in result:
            raise ValueError("The settings must contain unique KEY=value entries")
        parsed = shlex.split(line[match.end():], comments=True)
        if len(parsed) > 1:
            raise ValueError("The settings contain an invalid value")
        result[match[1]] = parsed[0] if parsed else ""
    return result


def existing_secrets(content):
    """Inspect only credentials; unrelated deployment settings remain opaque."""
    result = {}
    for line in content.splitlines():
        match = KEY.match(line)
        if match is None or match[1] not in SECRETS:
            continue
        key = match[1]
        if key in result:
            raise ValueError("Existing Editor credentials contain duplicate keys")
        raw = line[match.end():].strip()
        if raw.startswith(("'", '"')):
            parsed = shlex.split(raw, comments=True)
            if len(parsed) > 1:
                raise ValueError("An existing Editor credential has an invalid value")
            result[key] = parsed[0] if parsed else ""
        else:
            # Compose dotenv values may contain unquoted spaces. No shell expansion
            # is performed, and a comment starts only after whitespace.
            result[key] = re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()
    return result


def validate(updates, original):
    if not REQUIRED <= updates.keys() or updates.keys() - FIELDS:
        raise ValueError("Only the dedicated Problems bridge fields can be staged")
    updates = {**updates, PREFIX + "CA_FILE": updates.get(PREFIX + "CA_FILE", "")}
    target = urlsplit(updates[PREFIX + "API_URL"])
    try:
        _, cidr = scopes(original)
        private = allowed_http_target(target, cidr)
        port = target.port
    except ValueError:
        private, port = False, None
    if (target.scheme != "http" or not private or port != 8073 or target.path != "/api"
            or target.username is not None or target.password is not None or target.query or target.fragment
            or updates[PREFIX + "ALLOW_PRIVATE_HTTP"] != "true" or updates[PREFIX + "CA_FILE"]):
        raise ValueError("The staged bridge must use the explicitly enabled Problems API")
    if updates[PREFIX + "PUBLIC_ORIGIN"] != "https://problems.zoj.kr":
        raise ValueError("The Problems public origin must be https://problems.zoj.kr")
    secret = updates[PREFIX + "BRIDGE_SECRET"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret):
        raise ValueError("Use an independent Problems bridge key of at least 32 characters")
    existing = existing_secrets(original)
    if secret in (existing.get(key) for key in SECRETS):
        raise ValueError("The Problems bridge must not reuse another service key")
    return updates


def private_file(path, *, current_owner=False, maximum=1024 * 1024):
    if path.is_symlink() or not path.is_file():
        raise ValueError("A regular private configuration file is required")
    metadata = path.stat()
    if metadata.st_mode & 0o007 or metadata.st_size > maximum:
        raise ValueError("The configuration file must not be publicly accessible")
    if current_owner and metadata.st_uid != os.getuid():
        raise ValueError("The configuration file must belong to the deployment runner")
    return path.read_text(encoding="utf-8")


def atomic_write(target, content, prefix):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                     prefix=prefix, delete=False) as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
        pending = Path(file.name)
    try:
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)


@contextmanager
def lock(environment):
    with (environment.parent / "deploy.lock").open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def stage(source, environment, receipt):
    if not source.exists():
        print("No staged Problems bridge; existing settings retained.")
        return
    if receipt.exists():
        raise ValueError("A Problems provisioning receipt already exists")
    if source.parent.is_symlink():
        raise ValueError("The staging directory must not be a symbolic link")
    supplied = private_file(source, maximum=16 * 1024)
    if source.stat().st_uid != source.parent.stat().st_uid:
        raise ValueError("The staging file must belong to its dedicated directory owner")
    trusted_owners = {0, os.getuid()}
    try:
        trusted_owners.add(pwd.getpwnam("zoj-editor").pw_uid)
    except KeyError:
        pass
    if source.stat().st_uid not in trusted_owners:
        raise ValueError("The staged bridge must belong to the Editor host operator")
    with lock(environment):
        original = private_file(environment, current_owner=True)
        updates = validate(values(supplied), original)
        lines = [line for line in original.splitlines() if not ((match := KEY.match(line)) and match[1] in FIELDS)]
        lines.extend(key + "=" + updates[key] for key in sorted(FIELDS))
        content = "\n".join(lines) + "\n"
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=environment.parent,
                                         prefix="editor.env.before-problems.", delete=False) as file:
            file.write(original)
            file.flush()
            os.fsync(file.fileno())
            backup = Path(file.name)
        data = {"environment": str(environment), "backup": str(backup), "before_sha": sha(original), "staged_sha": sha(content)}
        # Store recovery information before changing the running deployment's input.
        atomic_write(receipt, json.dumps(data) + "\n", "problems-receipt.")
        atomic_write(environment, content, "editor.env.pending-problems.")
        if private_file(source, maximum=16 * 1024) != supplied:
            raise ValueError("The staged bridge changed while it was being consumed")
        source.unlink()
    print("Problems bridge staged; private values were not logged.")


def receipt_data(receipt, environment):
    value = json.loads(private_file(receipt, current_owner=True, maximum=16 * 1024))
    backup = Path(value["backup"])
    if (Path(value["environment"]) != environment or backup.parent != environment.parent
            or not backup.name.startswith("editor.env.before-problems.")
            or any(not re.fullmatch(r"[a-f0-9]{64}", value[key]) for key in ("before_sha", "staged_sha"))):
        raise ValueError("The Problems provisioning receipt is invalid")
    return value, backup


def finish(receipt, environment, *, rollback=False):
    if not receipt.exists():
        return
    with lock(environment):
        record, backup = receipt_data(receipt, environment)
        current = private_file(environment, current_owner=True)
        if sha(current) != record["staged_sha"]:
            # A failed stage may have written the receipt before modifying the file.
            if rollback and sha(current) == record["before_sha"]:
                receipt.unlink()
                return
            raise ValueError("Editor settings changed after staging; retaining the protected backup for review")
        if rollback:
            original = private_file(backup, current_owner=True)
            if sha(original) != record["before_sha"]:
                raise ValueError("The protected Editor settings backup changed")
            atomic_write(environment, original, "editor.env.rollback-problems.")
        receipt.unlink()
    print("Problems bridge settings restored." if rollback else "Problems bridge configuration completed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "finish", "rollback"))
    parser.add_argument("--staging", type=Path, default=DEFAULT_STAGE)
    parser.add_argument("--environment", type=Path, default=DEFAULT_ENVIRONMENT)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "stage":
            stage(args.staging, args.environment, args.receipt)
        else:
            finish(args.receipt, args.environment, rollback=args.action == "rollback")
    except (OSError, ValueError, KeyError, TypeError) as error:
        print("Problems bridge configuration requires review: " + str(error), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
