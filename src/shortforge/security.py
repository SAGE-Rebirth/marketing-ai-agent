"""API keys, signed links and SSRF-safe fetching."""
import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

from .config import settings

# Cloud metadata and everything non-public is refused, on every redirect hop.
MAX_REDIRECTS = 4
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class UnsafeURL(ValueError):
    pass


def new_api_key() -> str:
    return "sf_" + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    # Keys carry 256 bits of entropy, so a fast hash is fine; slow KDFs are for human passwords.
    return hashlib.sha256(key.encode()).hexdigest()


def _sig(job_id: str, exp: int) -> str:
    key = settings().signing_key.get_secret_value().encode()
    return hmac.new(key, f"review|{job_id}|{exp}".encode(), hashlib.sha256).hexdigest()


def review_query(job_id: str) -> str:
    exp = int(time.time()) + settings().review_link_days * 86400
    return f"exp={exp}&sig={_sig(job_id, exp)}"


def review_valid(job_id: str, exp: int, sig: str) -> bool:
    return exp > time.time() and hmac.compare_digest(_sig(job_id, exp).encode(), sig.encode())


def _public_ip(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise UnsafeURL(f"cannot resolve {host}") from e
    ips = {str(i[4][0]) for i in infos}
    for ip in ips:
        addr = ipaddress.ip_address(ip.split("%")[0])
        mapped = getattr(addr, "ipv4_mapped", None)
        if addr in _NAT64:  # carries an IPv4 address in its last 32 bits
            mapped = ipaddress.ip_address(int(addr) & 0xFFFFFFFF)
        if not (mapped or addr).is_global or (mapped or addr).is_multicast:
            raise UnsafeURL(f"{host} resolves to a non-public address")
    return min(ips, key=lambda i: ":" in i)


def _pin(url: str) -> tuple[str, str, dict]:
    """Resolve once, then connect to that exact IP: closes the DNS-rebinding gap."""
    try:
        u = urlsplit(url)
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError as e:
        raise UnsafeURL("that is not a valid URL") from e
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise UnsafeURL("only plain http(s) URLs are allowed")
    if port not in (80, 443):
        raise UnsafeURL("only ports 80 and 443 are allowed")
    ip = _public_ip(u.hostname, port)
    netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    return u._replace(netloc=netloc, fragment="").geturl(), u.hostname, {"Host": u.netloc}


def safe_fetch(url: str, dest, max_bytes: int, client: httpx.Client | None = None, *,
               max_seconds: float = 600) -> str:
    """Streams a public URL to `dest` (binary file object). Returns the content type."""
    own, deadline = client is None, time.monotonic() + max_seconds
    client = client or httpx.Client(timeout=httpx.Timeout(30, connect=10), trust_env=False)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            pinned, host, headers = _pin(url)
            with client.stream("GET", pinned, headers={**headers, "User-Agent": "ShortForge/0.1"},
                               extensions={"sni_hostname": host}, follow_redirects=False) as r:
                if r.is_redirect:
                    try:
                        url = urljoin(url, r.headers["location"])
                    except ValueError as e:
                        raise UnsafeURL("that site sent us to an invalid address") from e
                    continue
                r.raise_for_status()
                size = 0
                for chunk in r.iter_bytes(65536):
                    size += len(chunk)
                    if time.monotonic() > deadline:  # a slow drip never trips the read timeout
                        raise UnsafeURL("that site took too long to answer")
                    if size > max_bytes:
                        raise UnsafeURL(f"response is larger than {max_bytes // 1_000_000} MB")
                    dest.write(chunk)
                return r.headers.get("content-type", "").split(";")[0].strip().lower()
        raise UnsafeURL("too many redirects")
    finally:
        if own:
            client.close()
