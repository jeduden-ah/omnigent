"""How the server and its hosts name the one Forgejo that a token belongs to.

Imports only the standard library: git runs the credential helper on every operation.
"""

from __future__ import annotations

import re
from typing import TypeGuard

_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*(?::(?P<port>[1-9][0-9]{{0,4}}))?")


def is_forgejo_host(value: object) -> TypeGuard[str]:
    """Whether *value* is a lower-case ``host`` or ``host:port`` as git names it over HTTPS."""
    match = _HOST.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return False
    port = match["port"]
    # The default port means the same without it, and one spelling is easier to compare.
    return port is None or (int(port) <= 65535 and port != "443")
