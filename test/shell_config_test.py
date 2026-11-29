#!/usr/bin/env python3
"""回归：原生 Shell 配置经 MCP 生效，并在会话重建后保留。"""

import base64
import json
import os
import select
import socket
import socketserver
import sqlite3
import tempfile
import threading
import urllib.request

from session_reconnect_test import (
    McpClient, PASSWORD, SECRET_KEY, PhpSessionHandler, TargetState,
    ThreadingHTTPServer, find_gz_home, find_jar,
)


def read_exact(sock, length):
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("SOCKS5 连接提前关闭")
        data += chunk
    return data


class Socks5Handler(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = None
        try:
            version, method_count = read_exact(self.request, 2)
            assert version == 5
            methods = read_exact(self.request, method_count)
            assert 0 in methods
            self.request.sendall(b"\x05\x00")

            version, command, reserved, address_type = read_exact(self.request, 4)
            assert version == 5 and command == 1 and reserved == 0
            if address_type == 1:
                host = socket.inet_ntoa(read_exact(self.request, 4))
            elif address_type == 3:
                host = read_exact(self.request, read_exact(self.request, 1)[0]).decode()
            else:
                raise AssertionError("测试代理仅支持 IPv4/域名")
            port = int.from_bytes(read_exact(self.request, 2), "big")
            upstream = socket.create_connection((host, port), timeout=10)
            with self.server.lock:
                self.server.connections += 1
            self.request.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")

            sockets = (self.request, upstream)
            while True:
                readable, _, _ = select.select(sockets, (), (), 1)
                if not readable:
                    if self.server.stopping:
                        break
                    continue
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (upstream if source is self.request else self.request).sendall(data)
        finally:
            if upstream is not None:
                upstream.close()


class Socks5Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Socks5Handler)
        self.connections = 0
        self.lock = threading.Lock()
        self.stopping = False


def start_mcp(workdir):
    log_path = os.path.join(workdir, "mcp.log")
    command = [
        os.environ.get("JAVA", "java"), "-Dgodzilla.mcp.headless=true",
        "-Dapple.awt.UIElement=true", "-cp",
        find_jar() + os.pathsep + os.path.join(find_gz_home(), "godzilla.jar"),
        "shells.plugins.online.GodzillaMcpHeadlessBootstrap", "--stdio",
    ]
    return McpClient(command, workdir, log_path)


def main():
    target_state = TargetState()
    target_state.encoding = "gbk"
    target = ThreadingHTTPServer(("127.0.0.1", 0), PhpSessionHandler)
    target.state = target_state
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()

    proxy = Socks5Server()
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    proxy_thread.start()
    url = "http://127.0.0.1:%d/shell.php" % target.server_port

    with tempfile.TemporaryDirectory(prefix="gz-mcp-config-test-") as workdir:
        client = start_mcp(workdir)
        try:
            client.call("initialize", {})
            connected = client.tool("connect_shell", {
                "url": url, "password": PASSWORD, "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64",
                "encoding": "GBK", "headers": "X-MCP-Test: native-config",
                "connTimeout": 5000, "readTimeout": 5000,
                "proxyType": "SOCKS", "proxyHost": "127.0.0.1",
                "proxyPort": proxy.server_address[1],
                "remark": "connect-config", "groupId": "connect-group", "save": True,
            })
            assert "连接成功" in connected and "库写入: 成功" in connected, connected
            assert proxy.connections > 0, "connect_shell 未通过 SOCKS5 代理"
            assert target_state.requests, "目标未收到请求"
            assert all(headers.get("X-MCP-Test") == "native-config"
                       for _, headers in target_state.requests), "自定义请求头未生效"
            sessions = json.loads(client.tool("list_sessions", {}))
            assert sessions[0]["encoding"] == "GBK", sessions
            assert sessions[0]["proxyType"] == "SOCKS", sessions
            assert sessions[0]["proxyPort"] == proxy.server_address[1], sessions
            env = json.loads(client.tool("get_env_config", {}))
            assert "GBK" in env["encodings"] and "SOCKS" in env["proxies"], env

            output = base64.b64decode(client.tool("exec_command", {
                "targetUrl": url, "command": "echo 配置",
            })).decode()
            assert output == "exec#1;session#1;echo 配置", output

            before_reconnect = proxy.connections
            urllib.request.urlopen(
                "http://127.0.0.1:%d/expire" % target.server_port, timeout=5).read()
            tested = client.tool("test_connection", {"targetUrl": url})
            assert tested.startswith("✓"), tested
            assert proxy.connections > before_reconnect, "会话重建后丢失 SOCKS5 代理"
            assert all(headers.get("X-MCP-Test") == "native-config"
                       for _, headers in target_state.requests), "会话重建后丢失请求头"

            added = client.tool("add_shell", {
                "url": url, "password": PASSWORD, "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64",
                "encoding": "GB18030", "headers": "X-Add: yes",
                "reqLeft": "left=", "reqRight": "=right",
                "connTimeout": 1234, "readTimeout": 5678,
                "proxyType": "HTTP", "proxyHost": "proxy.local", "proxyPort": 8080,
                "remark": "add-config", "groupId": "add-group",
            })
            assert "Successfully added shell" in added, added

            db = sqlite3.connect(os.path.join(workdir, "data.db"))
            connect_row = db.execute(
                "SELECT encoding,headers,connTimeout,readTimeout,proxyType,proxyHost,proxyPort "
                "FROM shell WHERE remark='connect-config'").fetchone()
            assert connect_row is not None
            assert "X-MCP-Test: native-config" in connect_row[1], connect_row
            assert (connect_row[0],) + connect_row[2:] == (
                "GBK", 5000, 5000, "SOCKS", "127.0.0.1", str(proxy.server_address[1])), connect_row
            add_row = db.execute(
                "SELECT encoding,headers,reqLeft,reqRight,connTimeout,readTimeout,"
                "proxyType,proxyHost,proxyPort FROM shell WHERE remark='add-config'").fetchone()
            assert add_row is not None
            assert "X-Add: yes" in add_row[1], add_row
            assert (add_row[0],) + add_row[2:] == (
                "GB18030", "left=", "=right", 1234, 5678,
                "HTTP", "proxy.local", "8080"), add_row
            groups = [row[0] for row in db.execute(
                "SELECT value FROM shellEnv WHERE key='ENV_GROUP_ID'")]
            assert any("connect-group" in value for value in groups), groups
            assert any("add-group" in value for value in groups), groups
            db.close()
            print("PASS: 原生配置已持久化；GBK/请求头生效；SOCKS5 在会话重建后保留")
        except Exception:
            client.log.flush()
            client.log.seek(0)
            print(client.log.read())
            raise
        finally:
            client.close()
            proxy.stopping = True
            proxy.shutdown()
            proxy.server_close()
            target.shutdown()
            target.server_close()
            proxy_thread.join(timeout=5)
            target_thread.join(timeout=5)


if __name__ == "__main__":
    main()
