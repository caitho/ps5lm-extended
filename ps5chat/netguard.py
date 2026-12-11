"""Local-only guard. Conversation content may only go to a loopback / private-LAN IP
literal unless the user set allow_external=true in config.json (never set by code)."""
import ipaddress
import urllib.parse


class ExternalDestination(Exception):
    pass


def check_url(url: str, allow_external: bool = False) -> str:
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ExternalDestination(f"unsupported URL: {url!r}")
    try:
        ip = ipaddress.ip_address(u.hostname)
        private = ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        # hostnames are not resolved here (no DNS leak, no rebinding games): only
        # 'localhost' is accepted by name.
        private = u.hostname.lower() == "localhost"
    if not private and not allow_external:
        raise ExternalDestination(
            f"{u.hostname} is not a private/loopback IP. ps5chat only talks to your LAN. "
            "To override, set \"allow_external\": true in config.json yourself.")
    return url.rstrip("/")
