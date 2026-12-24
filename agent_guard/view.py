import json
import sqlite3
import sys
import webbrowser
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import message
from .core import db
from .core.config import store_dir
from .team import LATEST

HOST = "127.0.0.1"
PORT = 47631
FILES = {"/": ("view.html", "text/html"), "/view.js": ("view.js", "text/javascript")}
QUERIES = {
    "goals": "SELECT * FROM goals ORDER BY id DESC",
    "tasks": "SELECT * FROM tasks ORDER BY id",
    "reviews": f"SELECT *, ({db.NEWEST} AND {LATEST.format('reviews')}) AS current FROM reviews ORDER BY id DESC",
    "feedback": "SELECT * FROM feedback ORDER BY id DESC",
    "agents": "SELECT * FROM agents ORDER BY last_seen DESC, name",
}


def snapshot() -> dict:
    uri = (store_dir() / "agent-guard.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        data = {key: [dict(row) for row in con.execute(sql)] for key, sql in QUERIES.items()}
        data["messages"] = []
        if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'").fetchone():
            rows = con.execute("SELECT * FROM messages ORDER BY id DESC LIMIT ?", (message.SHOWN,))
            data["messages"] = [dict(row, audience=message.audience(row)) for row in rows]
        return data


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get_all("Host") != [f"{HOST}:{self.server.server_port}"]:
            self.send_error(403)
            return
        if self.path == "/health":
            body, mime = b"agent-guard view", "text/plain"
        elif self.path == "/data":
            try:
                body, mime = json.dumps(snapshot()).encode(), "application/json"
            except sqlite3.Error:
                self.send_error(503)
                return
        elif self.path in FILES:
            name, mime = FILES[self.path]
            body = Path(__file__).with_name(name).read_bytes()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; connect-src 'self'; "
                         "style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"


def running() -> bool:
    try:
        with closing(HTTPConnection(HOST, PORT, timeout=2)) as conn:
            conn.request("GET", "/health")
            response = conn.getresponse()
            return response.status == 200 and response.read(32) == b"agent-guard view"
    except (OSError, HTTPException):
        return False


def main() -> int:
    url = f"http://{HOST}:{PORT}/"
    try:
        server = Server((HOST, PORT), Handler)
    except OSError as error:
        if not running():
            print(f"agent-guard: cannot start {url} ({error})", file=sys.stderr)
            return 1
        webbrowser.open(url)
        return 0
    with server:
        print(f"Guard activity at {url} (Ctrl+C to stop)", flush=True)
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
