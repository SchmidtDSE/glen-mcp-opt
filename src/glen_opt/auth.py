"""Named bearer tokens, as geo-query uses them.

Each caller holds its own token, so one can be revoked without rotating the others.
MCP_AUTH_TOKENS_DIR names a directory with one file per token, named for the caller:
a Kubernetes Secret mounted as a volume has exactly that shape. Without it the server
is open, as before; with it set but holding no tokens, the server refuses to start.
"""

from __future__ import annotations

import hmac
import json
import os
import sys

# Kubelet probes reach these without a token.
OPEN_PATHS = ("/healthz",)


def load_tokens(tokens_dir: str) -> dict[str, str]:
    """Return {name: token} from `tokens_dir`. Skips hidden entries (the `..data` links of a
    mounted Secret) and empty files. Never prints a token."""
    tokens: dict[str, str] = {}
    if not os.path.isdir(tokens_dir):
        print(f"MCP_AUTH_TOKENS_DIR {tokens_dir!r} is not a directory", file=sys.stderr)
        return tokens
    for name in sorted(os.listdir(tokens_dir)):
        path = os.path.join(tokens_dir, name)
        if name.startswith(".") or not os.path.isfile(path):
            continue
        try:
            with open(path) as f:
                token = f.read().strip()
        except OSError as e:
            print(f"MCP token {name!r} unreadable: {e.strerror}", file=sys.stderr)
            continue
        if token:
            tokens[name] = token
    return tokens


def match_token(supplied: str, tokens: dict[str, str]) -> str | None:
    """Name of the token equal to `supplied`, or None. Compares against every entry in
    constant time, without stopping at a match, so timing reveals nothing."""
    if not supplied:
        return None
    found = None
    for name, token in tokens.items():
        if hmac.compare_digest(supplied.encode(), token.encode()):
            found = name
    return found


class BearerAuth:
    """ASGI middleware: 401 unless the request carries one of the tokens."""

    def __init__(self, app, tokens: dict[str, str]):
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            return await self.app(scope, receive, send)
        auth = ""
        for k, v in scope.get("headers", []):
            if k == b"authorization":
                auth = v.decode("latin-1")
                break
        supplied = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
        if match_token(supplied, self.tokens) is None:
            body = json.dumps({"error": "Unauthorized"}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode()),
                                    (b"www-authenticate", b"Bearer")]})
            await send({"type": "http.response.body", "body": body})
            return
        return await self.app(scope, receive, send)


def tokens_from_env() -> dict[str, str]:
    """Tokens named by MCP_AUTH_TOKENS_DIR; {} when it is unset. Exits when it is set but
    yields no tokens, so a broken Secret never starts an open server."""
    tokens_dir = os.environ.get("MCP_AUTH_TOKENS_DIR", "").strip()
    if not tokens_dir:
        return {}
    tokens = load_tokens(tokens_dir)
    if not tokens:
        print("MCP_AUTH_TOKENS_DIR is set but no tokens were loaded; refusing to start without auth.",
              file=sys.stderr)
        sys.exit(1)
    return tokens
