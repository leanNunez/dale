"""One local `route_path(scope)` (log D111): the path the router matches, that is the request path
with `root_path` stripped when it is a prefix, so the session layer and the request log read a
path as the router does and `src/` imports nothing private from Starlette."""

import re
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.testclient import TestClient
from starlette.types import Scope

from dale.channels.web.paths import route_path

SRC = Path(__file__).parents[4] / "src"
ID = "0a1b2c3d-0000-4000-8000-000000000001"
TEMPLATES = (
    "/v1/conversations",
    "/v1/conversations/{id}/messages",
    "/v1/contract",
    "/health",
    "/",
)
PATHS = (*(t.format(id=ID) for t in TEMPLATES), "/app.js")
ROOTS = ("", "/app", "/app/deep")


def probe(template: str) -> Route:
    def seen(request: Request) -> PlainTextResponse:
        return PlainTextResponse(route_path(request.scope))

    return Route(template, seen, methods=["GET"])


def router(asset: Path) -> TestClient:
    """The real router over the shape of the web host: parametrised routes, then the page mounted
    at `/`, which matches every other path."""
    routes: list[Any] = [probe(t) for t in TEMPLATES]
    routes.append(Mount("/", StaticFiles(directory=asset), name="page"))
    return Starlette(routes=routes)  # type: ignore[return-value]


@pytest.fixture
def page(tmp_path: Path) -> Path:
    (tmp_path / "app.js").write_text("console.log('dale')", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("path", PATHS)
def test_route_path_is_the_path_the_router_matched(page: Path, root: str, path: str) -> None:
    client = TestClient(router(page), root_path=root)  # type: ignore[arg-type]
    response = client.get(root + path)
    assert response.status_code == 200
    if path == "/app.js":  # served by the mount: found only because the router saw this path
        assert response.text == "console.log('dale')"
    else:
        assert response.text == path  # the matched route, not the prefixed request path


@pytest.mark.parametrize("root", ROOTS[1:])
def test_a_path_that_does_not_carry_the_root_path_is_routed_unchanged(
    page: Path, root: str
) -> None:
    client = TestClient(router(page), root_path=root)  # type: ignore[arg-type]
    response = client.get("/v1/contract")
    assert (response.status_code, response.text) == (200, "/v1/contract")


@pytest.mark.parametrize(
    ("root", "path", "expected"),
    [
        ("", "/v1/contract", "/v1/contract"),
        ("/app", "/app/v1/contract", "/v1/contract"),
        ("/app", "/app", ""),  # the root itself
        ("/app", "/app/", "/"),
        ("/app", "/apple/v1", "/apple/v1"),  # a prefix of the text, not of the path segments
        ("/app", "/other", "/other"),
        ("/app/deep", "/app/deep/health", "/health"),
    ],
)
def test_route_path_edges(root: str, path: str, expected: str) -> None:
    scope: Scope = {"type": "http", "path": path, "root_path": root}
    assert route_path(scope) == expected


def test_a_scope_with_no_root_path_key_is_read_as_the_request_path() -> None:
    assert route_path({"type": "http", "path": "/health"}) == "/health"


def test_the_source_imports_nothing_private_from_starlette() -> None:
    pattern = re.compile(r"^\s*(from|import)\s+starlette\._", re.MULTILINE)
    found = [str(p) for p in SRC.rglob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
    assert found == []
