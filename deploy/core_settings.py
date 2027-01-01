"""Stage Editor's Core credentials and render an optional SSO host override."""

import argparse
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
from urllib.parse import urlsplit


SSO_HOST = "sso.zoj.kr"
KEY = re.compile(r"^\s*(?:export\s+)?([A-Z_][A-Z_0-9]*)\s*=")
SLOT_SERVICES = ("api", "api-blue", "api-green", "worker", "worker-blue", "worker-green")
JUDGE_CA_FILE = "/certs/core-judge-ca.crt"
JUDGE_KEYS = ("EDITOR_CORE_JUDGE_API_URL", "EDITOR_CORE_JUDGE_TOKEN", "EDITOR_CORE_JUDGE_CA_FILE")


def setting(lines, name):
    values = []
    for line in lines:
        match = KEY.match(line)
        if match and match[1] == name:
            values.append(shlex.split(line[match.end():], comments=True))
    if len(values) > 1 or (values and len(values[0]) > 1):
        raise ValueError("Ambiguous Editor deployment setting")
    return values[0][0] if values and values[0] else ""


def hosts_override(lines):
    address = setting(lines, "EDITOR_SSO_HOST_IP")
    if not address:
        return None
    address = str(IPv4Address(address))
    return {"services": {name: {"extra_hosts": {SSO_HOST: address}} for name in SLOT_SERVICES}}


def safe_secret(name):
    value = os.environ.get(name, "")
    if len(value) < 32 or any(not 33 <= ord(character) <= 126 for character in value):
        raise ValueError("Set valid Editor Core credentials of at least 32 characters")
    return value


def write_private(path, prefix, content):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=prefix, delete=False) as target:
        target.write(content)
        target.flush()
        os.fsync(target.fileno())
        return Path(target.name)


def replace_settings(path, original, updates, backup_prefix):
    retained = [line for line in original.splitlines() if not ((match := KEY.match(line)) and match[1] in updates)]
    for name, value in updates.items():
        escaped = value.replace("'", "\\'")
        retained.append(f"{name}='{escaped}'")
    present = "\n".join(retained) + "\n"
    if present == original:
        return None
    backup = write_private(path, backup_prefix, original)
    staged = write_private(path, "editor.env.pending.", present)
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
    return backup.name


def stage(path, original):
    lines = original.splitlines()
    if setting(lines, "EDITOR_AUTH_MODE") not in {"", "zoj"}:
        raise ValueError("Staging requires the legacy Editor authentication mode")
    sso_secret = safe_secret("EDITOR_SSO_CLIENT_SECRET")
    admin_secret = safe_secret("EDITOR_CORE_ADMIN_TOKEN")
    if sso_secret == admin_secret:
        raise ValueError("Use different Editor SSO and Admin credentials")
    pin = os.environ.get("EDITOR_SSO_HOST_IP", "").strip()
    updates = {
        "EDITOR_AUTH_MODE": "zoj",
        "EDITOR_SSO_API_URL": f"https://{SSO_HOST}/api",
        "EDITOR_SSO_PUBLIC_ORIGIN": f"https://{SSO_HOST}",
        "EDITOR_SSO_CLIENT_SECRET": sso_secret,
        "EDITOR_CORE_ADMIN_TOKEN": admin_secret,
        "EDITOR_SSO_HOST_IP": str(IPv4Address(pin)) if pin else "",
    }
    return replace_settings(path, original, updates, "editor.env.before-core.")


def prepare_mode(path, original, mode):
    lines = original.splitlines()
    if mode == "sso" and setting(lines, "EDITOR_SSO_API_URL") != f"https://{SSO_HOST}/api":
        raise ValueError("Stage the Editor Core settings before preparing SSO")
    if setting(lines, "EDITOR_AUTH_MODE") not in {"", "zoj", "sso"}:
        raise ValueError("Unsupported current Editor authentication mode")
    return replace_settings(path, original, {"EDITOR_AUTH_MODE": mode}, "editor.env.before-auth.")


def judge_updates(lines):
    url_key, token_key, ca_key = JUDGE_KEYS
    origin = os.environ.get(url_key, "")
    target = urlsplit(origin)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.password is not None or target.query or target.fragment or target.path != "/api"):
        raise ValueError("Editor Core Judge requires a fixed HTTPS endpoint ending in /api")
    token = safe_secret(token_key)
    if token in (setting(lines, key) for key in (
        "EDITOR_CORE_ADMIN_TOKEN", "EDITOR_SSO_CLIENT_SECRET", "EDITOR_ZOJ_BRIDGE_SECRET",
    )):
        raise ValueError("Use a distinct Editor Core Judge credential")
    return {url_key: origin, token_key: token, ca_key: JUDGE_CA_FILE}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("hosts", "stage", "prepare-sso", "prepare-legacy",
                                           "check-judge", "stage-judge", "prepare-legacy-judge", "prepare-judge-cache"))
    parser.add_argument("environment", type=Path)
    args = parser.parse_args()
    try:
        original = args.environment.read_text(encoding="utf-8")
        if args.action == "hosts":
            override = hosts_override(original.splitlines())
            if override:
                print(json.dumps(override))
        elif args.action == "stage":
            backup = stage(args.environment, original)
            print(f"Editor Core settings staged (legacy login active). Private backup: {backup}" if backup
                  else "Editor Core settings were already staged (legacy login active).")
        elif args.action == "prepare-judge-cache":
            key = "EDITOR_JUDGE_CACHE_ENABLED"
            value = os.environ.get(key)
            lines = original.splitlines()
            if value not in {"true", "false"} or (value == "true" and not all(setting(lines, k) for k in JUDGE_KEYS[:2])):
                raise ValueError("Expected a boolean and configured Core Judge when enabling the cache")
            if setting(lines, key) != value:
                replace_settings(args.environment, original, {key: value}, "editor.env.before-judge-cache.")
            print("Editor judge cache setting prepared for the next backend deployment.")
        elif args.action in {"check-judge", "stage-judge", "prepare-legacy-judge"}:
            lines = original.splitlines()
            if args.action == "check-judge":
                judge_updates(lines)
                return
            if args.action == "stage-judge":
                updates = judge_updates(lines)
            else:
                if not setting(lines, "EDITOR_ZOJ_API_URL") or not setting(lines, "EDITOR_ZOJ_BRIDGE_SECRET"):
                    raise ValueError("Legacy Editor Judge must be configured before preparing it")
                updates = dict.fromkeys(JUDGE_KEYS, "")
                if setting(lines, "EDITOR_JUDGE_CACHE_ENABLED"):
                    updates["EDITOR_JUDGE_CACHE_ENABLED"] = "false"
            backup = replace_settings(args.environment, original, updates, "editor.env.before-judge.")
            print("Editor judging settings are prepared for the next backend deployment.")
            if backup:
                print(f"Private backup: {backup}")
        else:
            mode = "sso" if args.action == "prepare-sso" else "zoj"
            backup = prepare_mode(args.environment, original, mode)
            print(f"Editor configuration uses {mode} on the next deployment.")
            if backup:
                print(f"Private backup: {backup}")
    except (OSError, UnicodeError, ValueError):
        raise SystemExit("Editor Core configuration could not be prepared; private values were not logged.") from None


if __name__ == "__main__":
    main()
