"""Probe the fnOS Unix socket without credentials or a TCP fallback."""
import http.client
import json
import socket
import sys
import time


def ready(path, route, timeout):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall(f"GET {route} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode("ascii"))
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            if response.status != 200:
                return False
            result = json.loads(response.read(4096))
            return isinstance(result, dict) and result.get("ok") is True


def main(path, route, timeout):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            if ready(path, route, min(remaining, 1.0)):
                return 0
        except (OSError, ValueError, http.client.HTTPException):
            pass
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    print("未收到观己健康检查成功响应：请检查 app.sock、包用户权限及运行日志。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2], float(sys.argv[3])))
