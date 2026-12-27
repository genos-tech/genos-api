"""Is the search alias there? (MIP-4109)

A node with security on answers `GET _alias/<name>`, with no index named, for the indices the
role may see (`do_not_fail_on_forbidden`). While it may see none, on a cluster that holds no
index yet, the answer is 403 instead of 404, and a rebuild from nothing stopped right there.
"""

from opensearchpy.exceptions import AuthorizationException


def alias_exists(client, alias, physical):
    """`indices.exists_alias(name=alias)` that also answers on a cluster with no index yet.

    Only a 403 is asked again, with our own index named. That answers 404 while the index is
    missing, and is still a 403 when the role may not see it, so a wrong role is not hidden.
    """
    try:
        return client.indices.exists_alias(name=alias)
    except AuthorizationException:
        return client.indices.exists_alias(name=alias, index=physical)
