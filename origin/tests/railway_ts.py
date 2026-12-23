"""Reads the variables each service declares in a `.railway/railway.ts` (MIP-3450).

A variable is `preserve()` (its value lives in Railway) or a quoted text that holds a reference,
`"${{service.NAME}}"`. A reference contains `}`, so a pattern that stops at the first `}` or that
looks for `preserve()` only misses variables without failing. Every test reads the file through here.
"""

import re

_BODY = r'(?:"[^"\n]*"|//[^\n]*|[^"}])*'
_ENTRY = re.compile(r'//[^\n]*|\b([A-Z][A-Z0-9_]*):\s*("[^"\n]*"|[^,\n]+)')


def env_values(source: str, service_name: str) -> dict[str, str]:
    """Variable name to how it is written, for the `env` of `service("<service_name>", {...})`."""
    start = source.index(f'service("{service_name}"')
    nxt = source.find("service(", start + 1)
    block = source[start : nxt if nxt != -1 else len(source)]
    env = re.search(rf"\benv:\s*\{{({_BODY})\}}", block)
    assert env, f"{service_name} has no env block"
    return {m[1]: m[2].strip() for m in _ENTRY.finditer(env[1]) if m[1]}


def service_names(source: str) -> list[str]:
    return re.findall(r'= service\("([a-z0-9-]+)"', source)
