"""An isolated endpoint outage. Never modify the Mac or simulator network settings."""
import socketserver
import threading
import time


class _Health(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
        try:
            if self.request.recv(4096).startswith(b"GET "):
                self.request.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        except OSError:
            pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class Endpoint:
    def __init__(self):
        self.server = None
        self.thread = None
        self.port = 0
        self.observations = []
        self.online = False

    def _set(self, online):
        self.close()
        # A bound, non-listening socket may silently drop SYNs on macOS.
        # Close it fully so refusal is observable. Rebinding must succeed.
        self.online = False
        if not online:
            return
        self.server = _Server(("127.0.0.1", self.port), _Health, bind_and_activate=False)
        self.server.server_bind()
        self.port = self.server.server_address[1]
        self.server.server_activate()
        self.thread = threading.Thread(target=self.server.serve_forever, args=(.05,), daemon=True)
        self.thread.start()
        self.online = True

    def __enter__(self):
        try:
            self._set(True)
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.thread is not None and self.thread.is_alive():
            self.server.shutdown()
            self.thread.join()
        self.thread = None
        if self.server is not None:
            self.server.server_close()
            self.server = None

    def __exit__(self, *_):
        self.close()

    def observed(self, ui):
        response = ui.request(time.monotonic() + 8, "probeEndpoint")
        expected = "connected" if self.online else "refused"
        observed = "missing"
        if response:
            value = response.get("observation")
            observed = value if value in ("connected", "refused") and response.get("ok") is True else "unknown"
        self.observations.append(observed)
        return observed == expected

    def transition(self, ui, online):
        self.observations.clear()
        if self.online == online or not self.observed(ui):
            return False
        self._set(online)
        return self.observed(ui)
