"""TLS trust for the official MOEX ISS endpoint."""

import logging
import os
import ssl
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import certifi

logger = logging.getLogger(__name__)
ISS_ORIGIN = "https://iss.moex.com:443"
_RU_CA = Path(__file__).resolve().parents[2] / "certs" / "russian_trusted_root_ca.pem"


@lru_cache(maxsize=1)
def _iss_context() -> ssl.SSLContext:
    context = ssl.create_default_context(
        cafile=os.environ.get("SSL_CERT_FILE") or certifi.where(),
        capath=os.environ.get("SSL_CERT_DIR"),
    )
    try:
        context.load_verify_locations(cafile=str(_RU_CA))
    except (OSError, ssl.SSLError) as exc:
        logger.warning("MOEX ISS CA unavailable; using default verification: %s", type(exc).__name__)
    return context


def iss_verify(url: str) -> bool | ssl.SSLContext:
    """Use the extra CA only for the official HTTPS origin."""
    target = urlsplit(url)
    if target.scheme == "https" and target.hostname == "iss.moex.com" and target.port in (None, 443):
        return _iss_context()
    return True
