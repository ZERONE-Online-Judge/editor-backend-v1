"""Small address checks shared by the service and deployment tools."""

from ipaddress import IPv4Network, IPv4Address


def service_network(value: str) -> IPv4Network:
    try:
        scope = IPv4Network(value)
        if (scope.prefixlen >= 24 and scope.is_private and not scope.is_loopback
                and not scope.is_link_local and not scope.is_reserved
                and not scope.is_multicast and int(scope.network_address) >> 24):
            return scope
    except ValueError:
        pass
    raise ValueError("Set a valid service IPv4 CIDR (/24 or narrower)")


def allowed_http_target(url, cidr: str) -> bool:
    try:
        return (url.scheme == "http" and bool(url.hostname)
                and IPv4Address(url.hostname) in service_network(cidr))
    except ValueError:
        return False
