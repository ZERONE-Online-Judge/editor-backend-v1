"""Read only the requested deployment settings without evaluating shell syntax."""

from pathlib import Path
import re
import shlex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.service_network import service_network


def scopes(content):
    result = {}
    for line in content.splitlines():
        match = re.match(r"^\s*(?:export\s+)?(EDITOR_(?:PROBLEMS_HTTP|INGRESS)_CIDR)\s*=(.*)$", line)
        if not match:
            continue
        parsed = shlex.split(match[2], comments=True)
        if len(parsed) > 1 or match[1] in result:
            raise ValueError("Invalid or duplicate network setting")
        result[match[1]] = parsed[0] if parsed else ""
    ingress = result.get("EDITOR_INGRESS_CIDR", "")
    return ingress, result.get("EDITOR_PROBLEMS_HTTP_CIDR") or ingress


if __name__ == "__main__":
    ingress, _ = scopes(Path(sys.argv[1]).read_text())
    # An absent production scope must never open access.
    if not ingress or ingress == "127.0.0.1/32":
        scope = "127.0.0.1/32"
    else:
        scope = str(service_network(ingress))
    template = Path(__file__).with_name("internal-tls.conf").read_text()
    print(template.replace("${EDITOR_INGRESS_CIDR}", scope), end="")
