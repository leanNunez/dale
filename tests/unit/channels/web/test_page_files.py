"""The privacy page (O8 S8.1, O9 S9.6; DD41): served pre-rendered at `/privacidad` and
`/privacidad/` in demo mode, with the CSP, the retention days and the HTML-escaped contact, and no
redirect. The wording is the owner's to approve (gate 13c.3); these tests pin what it must state."""

import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from dale.channels.web.app import build_api, create_app
from dale.channels.web.conversations import InMemoryRegistry
from dale.channels.web.demo import NOTICE
from dale.channels.web.guard import AllowList, RequestGuard
from dale.channels.web.page import PageFiles
from tests.unit.channels.web.fakes import FakeBackend

PORT = 8000
SITE = f"http://127.0.0.1:{PORT}"
CONTACT = "privacidad@example.com"
TEMPLATE = "<p>{{retention_days}} dias, {{contact}}</p>"
SOURCE = Path(__file__).parents[4] / "apps" / "web" / "public" / "privacidad"
PATHS = ["/privacidad", "/privacidad/"]


def page_dir(tmp_path: Path, template: str = TEMPLATE) -> Path:
    (tmp_path / "privacidad").mkdir()
    (tmp_path / "privacidad" / "index.html").write_text(template, encoding="utf-8")
    (tmp_path / "index.html").write_text("<!doctype html><title>Dale</title>", encoding="utf-8")
    return tmp_path


def demo_client(page: Path, contact: str = CONTACT) -> TestClient:
    api = build_api(lambda: True, page, InMemoryRegistry(FakeBackend), NOTICE, contact=contact)
    return TestClient(RequestGuard(api, AllowList.loopback(PORT)), base_url=SITE)


@pytest.mark.parametrize("path", PATHS)
def test_privacy_page_is_served_with_the_csp_the_retention_and_the_contact(
    tmp_path: Path, path: str
) -> None:
    with demo_client(page_dir(tmp_path)) as c:
        for response in (c.get(path, follow_redirects=False), c.head(path, follow_redirects=False)):
            assert response.status_code == 200  # no redirect, whichever way it is spelled
            assert "script-src 'self'" in response.headers["content-security-policy"]
            assert response.headers["content-type"].startswith("text/html")
        body = c.get(path).text
    assert body == f"<p>{NOTICE.retention_days} dias, {CONTACT}</p>"


def test_the_contact_is_html_escaped(tmp_path: Path) -> None:
    hostile = '"><script>alert(1)</script>@example.com'
    with demo_client(page_dir(tmp_path), hostile) as c:
        body = c.get("/privacidad").text
    assert "<script>" not in body and "&lt;script&gt;" in body and "&quot;" in body


def test_the_file_path_of_the_page_is_rendered_too(tmp_path: Path) -> None:
    """`/privacidad/index.html` must not leak the placeholders either."""
    with demo_client(page_dir(tmp_path)) as c:
        body = c.get("/privacidad/index.html").text
    assert "{{" not in body and CONTACT in body


def test_other_files_and_the_main_page_are_served_as_before(tmp_path: Path) -> None:
    page = page_dir(tmp_path)
    (page / "privacidad" / "privacidad.css").write_text("body{}", encoding="utf-8")
    with demo_client(page) as c:
        css, main, post = c.get("/privacidad/privacidad.css"), c.get("/"), c.post("/privacidad")
    assert css.status_code == 200 and css.text == "body{}"
    assert main.status_code == 200 and "<title>Dale</title>" in main.text
    assert post.status_code in (403, 405)  # the guard or the mount, never a render


def test_create_app_hands_the_contact_to_the_page(tmp_path: Path) -> None:
    app = create_app(
        AllowList.loopback(PORT),
        lambda: True,
        page_dir(tmp_path),
        InMemoryRegistry(FakeBackend),
        NOTICE,
        b"k" * 32,
        contact=CONTACT,
    )
    with TestClient(app, base_url=SITE, client=("127.0.0.1", 1)) as c:
        response = c.get("/privacidad/", headers={"x-forwarded-for": "203.0.113.7"})
    assert response.status_code == 200 and CONTACT in response.text


def test_local_mode_serves_the_page_directory_as_before(tmp_path: Path) -> None:
    api = build_api(lambda: True, page_dir(tmp_path), InMemoryRegistry(FakeBackend))
    mount = next(r for r in api.routes if getattr(r, "name", None) == "page")
    assert not isinstance(getattr(mount, "app", None), PageFiles)
    with TestClient(RequestGuard(api, AllowList.loopback(PORT)), base_url=SITE) as c:
        assert c.get("/").status_code == 200
        assert c.get("/privacidad/").text == TEMPLATE  # nothing is rendered in local mode


def served_text() -> str:
    return (SOURCE / "index.html").read_text(encoding="utf-8")


def test_the_page_states_what_s8_1_and_s9_6_ask() -> None:
    text = re.sub(r"<[^>]+>", " ", served_text()).lower()
    text = " ".join(text.split())
    for needed in (
        "finalidad",  # the purpose of the storage
        "qué se guarda",  # what is stored
        "no se guardan la dirección ip ni el agente de usuario",
        "{{retention_days}} días",
        "{{contact}}",
        "referencia de la conversación",  # asked in a deletion request (S9.6)
        "huella con clave de tu dirección ip",  # the daily counters (task 17.2b)
        "se conservan hasta tres días",
        "reinicio nocturno",  # the nightly wipe
        "04:00 (hora de buenos aires)",
        "no se hacen copias de seguridad de las conversaciones",  # the backups
        "durante 14 días",
    ):
        assert needed in text, needed


def test_the_page_has_no_inline_style_or_script_and_one_stylesheet() -> None:
    html = served_text()
    assert not re.search(r"<style|<script|\sstyle\s*=|\son[a-z]+\s*=|javascript:", html, re.I)
    assert '<html lang="es">' in html
    assert re.findall(r'<link rel="stylesheet" href="([^"]+)"', html) == [
        "/privacidad/privacidad.css"
    ]
    assert (SOURCE / "privacidad.css").is_file()
    assert "@import" not in (SOURCE / "privacidad.css").read_text(encoding="utf-8")
