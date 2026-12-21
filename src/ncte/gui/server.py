"""A small local HTTP server for the web UI.

Only for the person at this computer: it binds to 127.0.0.1, accepts only ``Host: 127.0.0.1/localhost`` (no DNS
rebinding) and requires a per-start random token on every API call (another web page in the same browser cannot
read or change the workspace). Requests are handled one at a time, so the SQLite connections need no locking; a
translation started from the page runs in a background thread with connections of its own (``runner``).
"""

from __future__ import annotations

import json
import secrets
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from ..errors import NCTEError
from . import actions, data, manage
from .runner import Runner

STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8")}


def _static(name: str) -> bytes:
    return resources.files("ncte.gui").joinpath("static", name).read_bytes()


class File:
    """A binary answer (the exported EPUB)."""

    def __init__(self, path: Path, ctype: str = "application/epub+zip"):
        self.path, self.ctype = path, ctype


class App:
    def __init__(self, ws: Any, token: str | None = None, *, runner: Runner | None = None,
                 env_path: Path | None = None):
        self.ws = ws
        self.token = token or secrets.token_urlsafe(24)
        self.runner = runner or Runner(ws.cfg)
        self.env_path = env_path or Path(".env")

    def book(self, ref: str) -> tuple[Any, Any]:
        return self.ws.open_book(ref)

    def get(self, path: str, q: dict[str, str]) -> Any:
        parts = [p for p in path.split("/") if p][1:]  # drop "api"
        if parts == ["library"]:
            return data.library(self.ws)
        if parts == ["settings"]:
            from ..config import AGY_AGENT_MODELS

            return {**manage.key_status(self.env_path, self.ws.cfg.openrouter.provider),
                    "agy_model": self.ws.cfg.openrouter.agy_agent_model,
                    "agy_models": [{"id": m, "label": lbl} for m, lbl in AGY_AGENT_MODELS],
                    "cross": manage.cross_status(self.ws.cfg)}
        if parts == ["balance"]:
            return manage.balance(self.runner.client_factory(self.ws.cfg))
        if len(parts) >= 3 and parts[0] == "book":
            conn, book = self.book(parts[1])
            what = parts[2]
            if what == "overview":
                return data.overview(conn, book)
            if what == "chapters":
                return data.chapters(conn, book)
            if what == "units":
                s, e = q.get("start"), q.get("end")
                return data.units(conn, book, start=int(s) if s else None, end=int(e) if e else None,
                                  filt=q.get("filter", "all"), limit=min(int(q.get("limit") or 400), 5000))
            if what == "story":
                return data.story(conn, book)
            if what == "characters":
                return data.characters(conn, book, series=q.get("series") == "1")
            if what == "glossary":
                return data.glossary(conn, book)
            if what == "style":
                return data.house_style(conn, book)
            if what == "terms":
                return data.term_definitions(conn, book)
            if what == "proposals":
                return data.proposals(conn, book, include_done=q.get("all") == "1")
            if what == "run":
                return self.runner.progress(self.ws, conn, book.id)
            if what == "official":
                from ..analysis.official import official_status

                return official_status(conn, book.id)
            if what == "download":
                return File(manage.exported_file(self.ws.cfg, book))
        raise KeyError(path)

    def upload(self, filename: str, body: bytes) -> Any:
        return manage.save_upload(self.ws, filename, body)

    def upload_official(self, book_id: str, filename: str, body: bytes) -> Any:
        conn, book = self.book(book_id)
        return manage.import_official_upload(conn, self.ws, book, filename, body)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        parts = [p for p in path.split("/") if p][1:]
        if parts == ["import"]:
            vol = body.get("volume")
            return manage.import_upload(self.ws, str(body.get("upload", "")), body.get("series") or None,
                                        float(vol) if vol not in (None, "") else None)
        if parts == ["settings", "provider"]:
            if self.runner.busy:
                raise NCTEError("請先暫停翻譯再切換連線方式")
            return manage.set_provider(self.env_path, self.ws.cfg, str(body.get("provider", "")))
        if parts == ["settings", "agy-model"]:
            if self.runner.busy:
                raise NCTEError("請先暫停翻譯再切換模型")
            return manage.set_agy_model(self.env_path, self.ws.cfg, str(body.get("model", "")))
        if parts == ["settings", "cross"]:
            if self.runner.busy:
                raise NCTEError("請先暫停翻譯再更改交叉校稿")
            return manage.set_cross(self.env_path, self.ws.cfg, body.get("model"))
        if parts == ["settings", "key"]:
            if self.runner.busy:
                raise NCTEError("請先暫停翻譯再更換金鑰")
            return manage.set_key(self.env_path, str(body.get("key", "")), self.ws.cfg.openrouter.provider)
        if parts == ["run", "pause"]:
            return {"pausing": self.runner.pause()}
        if len(parts) == 3 and parts[0] == "run" and parts[2] == "continue":
            b = body.get("budget")
            return {"run_id": self.runner.resume(self.ws, parts[1], float(b) if b else None)}
        if len(parts) == 3 and parts[0] == "book" and parts[2] in ("estimate", "start", "export"):
            if parts[2] == "estimate":
                return self.runner.estimate(self.ws, parts[1])
            if parts[2] == "start":
                return {"run_id": self.runner.start(self.ws, parts[1], read_only=bool(body.get("read_only")))}
            if self.runner.busy and self.runner.book_id == parts[1]:
                raise NCTEError("翻譯進行中，完成或暫停後再匯出")
            conn, book = self.book(parts[1])
            return manage.export(conn, self.ws.cfg, book)
        if len(parts) == 4 and parts[0] == "book" and parts[2] == "official" and parts[3] == "extract":
            if self.runner.busy:
                raise NCTEError("翻譯進行中，完成或暫停後再抽取官方譯名")
            from ..analysis.official import extract_official_naming, official_status

            conn, book = self.book(parts[1])
            if self.ws.cfg.openrouter.provider == "agy_agent" and self.runner.client != "fake":
                raise NCTEError("抽取官方譯名請先切換到 API／Claude／Codex 連線方式，或使用 `ncte official extract` 指令")
            client = self.runner.client_factory(self.ws.cfg)
            res = extract_official_naming(conn, self.ws.cfg, book, client, log=lambda _: None)
            return {**res, "status": official_status(conn, book.id)}
        if len(parts) >= 4 and parts[0] == "book":
            conn, book = self.book(parts[1])
            kind, ident = parts[2], parts[3]
            op = parts[4] if len(parts) > 4 else ""
            if kind == "units" and op == "edit":
                return actions.edit_unit(conn, book, ident, str(body.get("text", "")), pre=str(body.get("pre", "")),
                                         post=str(body.get("post", "")), reason=str(body.get("reason", "")))
            if kind == "units" and op == "revert":
                return actions.revert_unit(conn, book, ident)
            if kind == "units" and op == "drop-note":
                return actions.drop_note(conn, book, ident)
            if kind == "proposals" and ident == "accept-all":
                return actions.accept_all(conn, book)
            if kind == "proposals" and op == "apply":
                return actions.apply_rename(conn, book, int(ident), str(body.get("old", "")), str(body.get("new", "")))
            if kind == "proposals" and op == "preview":
                return actions.rename_preview(conn, book, int(ident), str(body.get("old", "")))
            if kind == "characters" and op == "gender":
                return actions.set_gender(conn, book, ident, str(body.get("gender", "")))
            if kind == "proposals" and op == "decide":
                return actions.decide(conn, book, int(ident), str(body.get("zh", "")))
        raise KeyError(path)


def make_handler(app: App, port: int) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "ncte-gui"
        # requests are served one at a time: a connection the browser opens ahead and never uses would otherwise
        # block every later request
        timeout = 3

        def log_message(self, fmt: str, *args: Any) -> None:  # keep the terminal quiet
            return

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: Any) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _guard(self) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                self._json(403, {"error": "forbidden host"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._guard():
                return
            url = urlparse(self.path)
            if url.path in STATIC:
                name, ctype = STATIC[url.path]
                body = _static(name)
                if name == "index.html":
                    body = body.replace(b"__NCTE_TOKEN__", app.token.encode())
                self._send(200, body, ctype)
                return
            if not url.path.startswith("/api/"):
                self._json(404, {"error": "not found"})
                return
            self._api(lambda: app.get(url.path, {k: v[0] for k, v in parse_qs(url.query).items()}))

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard():
                return
            url = urlparse(self.path)
            if url.path == "/api/upload":  # raw EPUB bytes; the file name travels in a header
                n = int(self.headers.get("Content-Length") or 0)
                if n > manage.MAX_UPLOAD:
                    self._json(413, {"error": "檔案太大"})
                    return
                raw = self.rfile.read(n) if n else b""
                self._api(lambda: app.upload(unquote(self.headers.get("X-Filename", "")), raw))
                return
            path_parts = [p for p in url.path.split("/") if p]
            if len(path_parts) == 5 and path_parts[:2] == ["api", "book"] and path_parts[3:] == ["official", "import"]:
                n = int(self.headers.get("Content-Length") or 0)
                if n > manage.MAX_UPLOAD:
                    self._json(413, {"error": "檔案太大"})
                    return
                raw = self.rfile.read(n) if n else b""
                self._api(lambda: app.upload_official(path_parts[2], unquote(self.headers.get("X-Filename", "")), raw))
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except ValueError:
                self._json(400, {"error": "invalid JSON"})
                return
            self._api(lambda: app.post(url.path, body))

        def _api(self, fn: Any) -> None:
            if not secrets.compare_digest(self.headers.get("X-NCTE-Token", ""), app.token):
                self._json(403, {"error": "missing or wrong token"})
                return
            try:
                out = fn()
                if isinstance(out, File):
                    self.send_response(200)
                    body = out.path.read_bytes()
                    self.send_header("Content-Type", out.ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(out.path.name)}")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._json(200, out)
            except KeyError as exc:
                self._json(404, {"error": f"not found: {exc}"})
            except (NCTEError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:  # report instead of dropping the connection
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    return Handler


def serve(ws: Any, *, port: int = 8780, open_browser: bool = True) -> None:
    app = App(ws)
    httpd = HTTPServer(("127.0.0.1", port), make_handler(app, port))
    url = f"http://127.0.0.1:{port}/"
    print(f"NCTE GUI: {url}  (only this computer can open it; Ctrl+C to stop)")
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        if app.runner.busy:
            print("translation stopped; it continues from where it was when you press 繼續 next time")
    finally:
        httpd.server_close()
