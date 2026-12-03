"""Sdílená síťová bezpečnost (SSRF guard, redirect re-validace, size limity) a HTTP session.

Jediné místo pravdy pro stahování nedůvěryhodných URL (RSS feedy, zdrojové
články, uživatelské obrázky) a validaci obrázkových magic bytes.
"""

import ipaddress
import socket
import threading
from typing import Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter

DEFAULT_MAX_REDIRECTS = 3
DEFAULT_CHUNK_SIZE = 64 * 1024

_session_lock = threading.Lock()
_shared_session: Optional[requests.Session] = None


def get_http_session() -> requests.Session:
    """Vrátí sdílený `requests.Session` s HTTP keep-alive connection poolem."""
    global _shared_session
    if _shared_session is None:
        with _session_lock:
            if _shared_session is None:
                session = requests.Session()
                adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20)
                session.mount('https://', adapter)
                session.mount('http://', adapter)
                _shared_session = session
    return _shared_session


def is_public_ip(addr: str) -> bool:
    """Vrátí True jen pro veřejnou globálně routovatelnou IP adresu.

    Na rozdíl od výčtu `is_private or is_loopback ...` spolehlivě blokuje i
    RFC 6598 CGNAT / Tailscale (`100.64.0.0/10`, Alibaba metadata `100.100.100.200`)
    a IPv6-mapped IPv4 adresy (`::ffff:127.0.0.1`).
    """
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if not ip.is_global:
        return False
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
        return False
    return True


def is_safe_external_url(url: str, *, allow_http: bool = False) -> bool:
    """Validuje URL proti SSRF: povolené schéma + všechny DNS A/AAAA jsou veřejné IP."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False

    allowed_schemes = ('http', 'https') if allow_http else ('https',)
    if parsed.scheme.lower() not in allowed_schemes:
        return False
    host = parsed.hostname
    if not host:
        return False

    # Odmítnout zjevné lokální názvy dřív než se dotážeme DNS
    host_l = host.lower().rstrip('.')
    if host_l in ('localhost', 'localhost.localdomain') or host_l.endswith('.local'):
        return False

    # Pokud je host přímo IP literál, ověř bez DNS
    try:
        ipaddress.ip_address(host)
        return is_public_ip(host)
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False

    if not infos:
        return False

    for info in infos:
        addr = info[4][0]
        if not is_public_ip(addr):
            return False
    return True


def stream_download(
    url: str,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: int = 15,
    headers: Optional[Dict[str, str]] = None,
    allow_http: bool = False,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    http_get=None,
) -> Tuple[Optional[bytes], Optional[str], str, Optional[str]]:
    """Bezpečně stáhne URL s SSRF kontrolou na každém redirect hopu a byte limitem.

    Args:
        http_get: Volitelný callable (default `requests.get`) — umožňuje testy mockovat.

    Returns:
        (data_bytes, content_type, final_url, error_str)
    """
    getter = http_get or requests.get
    current_url = (url or '').strip()

    for _ in range(max_redirects + 1):
        if not is_safe_external_url(current_url, allow_http=allow_http):
            return None, None, current_url, 'Blocked unsafe or private URL'

        try:
            with getter(
                current_url,
                headers=headers,
                timeout=timeout,
                stream=True,
                allow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get('Location')
                    if not loc:
                        return None, None, current_url, f'HTTP {resp.status_code} without Location'
                    current_url = urljoin(current_url, loc)
                    continue

                if resp.status_code != 200:
                    return None, None, current_url, f'HTTP {resp.status_code}'

                ctype = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return None, None, current_url, f'Response exceeds {max_bytes} bytes'
                return bytes(buf), ctype, current_url, None
        except requests.RequestException as exc:
            return None, None, current_url, f'{type(exc).__name__}: {exc}'

    return None, None, current_url, 'Too many redirects'


def detect_image_mime(data: bytes) -> Optional[str]:
    """Rozpozná skutečný typ obrázku podle magic bytes (ne podle Content-Type hlavičky)."""
    if not data:
        return None
    if len(data) >= 3 and data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if len(data) >= 8 and data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if len(data) >= 6 and data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None
