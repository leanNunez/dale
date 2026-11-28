"""The path a request is routed on (log D111): the request path with `root_path` stripped.

Starlette's router matches this path, not `scope["path"]`, which carries the prefix a proxy
mounts the app under. The session layer and the request log read a path the same way, so a
prefix can never hide a route from either of them. It is written here from the documented
semantics of the ASGI scope rather than imported from `starlette._utils`, a private module
(`test_paths.py` proves it equals what the router matches).
"""

from starlette.types import Scope


def route_path(scope: Scope) -> str:
    """`path` minus `root_path` when `root_path` is a prefix at a segment boundary, else `path`."""
    path: str = scope["path"]
    root: str = scope.get("root_path", "")
    if not root or not path.startswith(root):
        return path
    if path == root:
        return ""
    return path[len(root) :] if path[len(root)] == "/" else path
