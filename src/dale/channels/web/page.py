"""The built page's static files (DD41): plain `StaticFiles`, except that the privacy page is
rendered when it is served. `PageFiles` answers `/privacidad`, `/privacidad/` and its file path
with 200 and no redirect (`StaticFiles` would send `/privacidad` to `/privacidad/`), after it
replaces each `{{name}}` of the template by its value, HTML-escaped. The values (the retention
days and the deletion contact) come from the host's settings, never from a tracked file. Demo
mode only: local mode mounts plain `StaticFiles`.
"""

import html
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import anyio
from fastapi.staticfiles import StaticFiles
from starlette.responses import HTMLResponse, Response
from starlette.types import Scope

PRIVACY_PATHS: Final = frozenset({"privacidad", "privacidad/index.html"})  # as `get_path` gives


class PageFiles(StaticFiles):
    def __init__(self, directory: Path, values: Mapping[str, str | int]) -> None:
        super().__init__(directory=directory, html=True)
        self.values = {f"{{{{{name}}}}}": html.escape(str(v)) for name, v in values.items()}

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path in PRIVACY_PATHS and scope["method"] in ("GET", "HEAD"):
            full_path, _ = await anyio.to_thread.run_sync(self.lookup_path, "privacidad/index.html")
            if full_path:
                text = await anyio.Path(full_path).read_text(encoding="utf-8")
                for placeholder, value in self.values.items():
                    text = text.replace(placeholder, value)
                return HTMLResponse(text)
        return await super().get_response(path, scope)
