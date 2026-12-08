#!/usr/bin/env python3
"""等待本地端口可连接，供 cmd/main 判断服务是否就绪。"""
import socket
import sys
import time

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
deadline = time.time() + float(sys.argv[2]) if len(sys.argv) > 2 else time.time() + 20

while time.time() < deadline:
    sock = socket.socket()
    sock.settimeout(1.0)
    try:
        sock.connect(("127.0.0.1", port))
        sock.close()
        sys.exit(0)
    except OSError:
        sock.close()
        time.sleep(0.5)
sys.exit(1)
