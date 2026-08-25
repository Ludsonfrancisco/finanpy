"""A real HTTP server on localhost, so the client is tested over real HTTP.

Mocking the transport would prove the client calls a mock. This proves it
builds a request a server can read, and reads a response a server can send.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Headers(dict):
    """HTTP header names are case-insensitive; urllib normalises the casing."""

    def __init__(self, items):
        super().__init__({key.lower(): value for key, value in items})

    def __getitem__(self, key):
        return super().__getitem__(key.lower())

    def __contains__(self, key):
        return super().__contains__(key.lower())


class RecordedRequest:
    def __init__(self, method, path, headers, body):
        self.method = method
        self.path = path
        self.headers = Headers(headers.items())
        self.body = body


class FakePluggyServer:
    """Scripted responses per path, plus a log of what actually arrived."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        self._server = None
        self._thread = None

    @property
    def base_url(self):
        host, port = self._server.server_address
        return f'http://{host}:{port}'

    def __enter__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _respond(self, method):
                length = int(self.headers.get('Content-Length') or 0)
                body = self.rfile.read(length).decode('utf-8') if length else ''
                path = self.path.split('?')[0]
                outer.requests.append(
                    RecordedRequest(method, self.path, self.headers, body)
                )
                handler = outer.routes.get((method, path))
                if handler is None:
                    payload, status = {'message': 'not found'}, 404
                else:
                    payload, status = handler(outer, self)
                encoded = json.dumps(payload).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self):
                self._respond('POST')

            def do_GET(self):
                self._respond('GET')

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        return False


def json_route(payload, status=200):
    def handler(server, request):
        return payload, status

    return handler
