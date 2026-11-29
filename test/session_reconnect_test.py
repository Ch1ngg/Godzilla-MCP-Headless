#!/usr/bin/env python3
"""回归：PHP 会话失效后，同一 MCP 进程自动重建会话且不重放命令。"""

import base64
import glob
import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PASSWORD = "pass123"
SECRET_KEY = "0123456789abcdef"
XOR_KEY = hashlib.md5(SECRET_KEY.encode()).hexdigest()[:16].encode()
RESPONSE_MARK = hashlib.md5(PASSWORD.encode() + XOR_KEY).hexdigest()


def xor(data):
    return bytes(value ^ XOR_KEY[(index + 1) & 15] for index, value in enumerate(data))


def parse_parameters(data):
    result = {}
    key = bytearray()
    index = 0
    while index < len(data):
        if data[index] == 2:
            length = int.from_bytes(data[index + 1:index + 5], "little", signed=True)
            value = data[index + 5:index + 5 + length]
            result[key.decode()] = value
            key.clear()
            index += 5 + length
        else:
            key.append(data[index])
            index += 1
    return result


class TargetState:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.generation = 0
        self.commands = 0
        self.requests = []
        self.encoding = "utf-8"

    def expire_all(self):
        with self.lock:
            for session in self.sessions.values():
                session["expired"] = True


class PhpSessionHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/expire":
            self.server.state.expire_all()
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    def do_POST(self):
        if self.path != "/shell.php":
            self.send_error(404)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.state.requests.append((body, dict(self.headers)))
        form = urllib.parse.parse_qs(body.decode())
        encrypted = form.get(PASSWORD, [""])[0]
        data = xor(base64.b64decode(encrypted))
        cookies = self.headers.get("Cookie", "")
        session_id = None
        for item in cookies.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name == "PHPSESSID":
                session_id = value
                break
        if session_id is None:
            session_id = uuid.uuid4().hex

        with self.server.state.lock:
            session = self.server.state.sessions.setdefault(
                session_id, {"initialized": False, "expired": False, "generation": 0})
            if session["expired"]:
                session["initialized"] = False
                session["expired"] = False

            result = b""
            if not session["initialized"]:
                if b"getBasicsInfo" in data:
                    self.server.state.generation += 1
                    session["initialized"] = True
                    session["generation"] = self.server.state.generation
            else:
                parameters = parse_parameters(data)
                result = self.handle_method(parameters, session)

        response = b""
        if result:
            response = (RESPONSE_MARK[:16].encode()
                        + base64.b64encode(xor(result))
                        + RESPONSE_MARK[16:].encode())
        self.send_response(200)
        self.send_header("Set-Cookie", "PHPSESSID=%s; Path=/" % session_id)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def handle_method(self, parameters, session):
        method = parameters.get("methodName", b"").decode()
        if method == "test":
            return b"ok"
        if method == "getBasicsInfo":
            return (
                "FileRoot : /\n"
                "CurrentDir : /tmp\n"
                "OsInfo : Linux test\n"
                "CurrentUser : session-user\n"
                "ProcessArch : x64\n"
                "canCallGzipDecode : 0\n"
                "canCallGzipEncode : 0\n"
                "systempdir : /tmp/\n"
            ).encode()
        if method == "execCommand":
            self.server.state.commands += 1
            command = parameters.get("cmdLine", b"").decode(self.server.state.encoding)
            return ("exec#%d;session#%d;%s" % (
                self.server.state.commands, session["generation"], command)).encode(self.server.state.encoding)
        if not method:
            return b"methodName Is Null"
        return b"function not exist"

    def log_message(self, fmt, *args):
        pass


class McpClient:
    def __init__(self, command, workdir, log_path):
        self.log = open(log_path, "w+")
        self.process = subprocess.Popen(
            command, cwd=workdir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.log, text=True, bufsize=1)
        self.responses = queue.Queue()
        self.reader = threading.Thread(target=self._read_stdout, daemon=True)
        self.reader.start()
        self.next_id = 1

    def _read_stdout(self):
        for line in self.process.stdout:
            self.responses.put(line)

    def call(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        request = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        line = self.responses.get(timeout=60)
        response = json.loads(line)
        if "error" in response:
            raise AssertionError("MCP error: %s" % response["error"])
        return response["result"]

    def tool(self, name, arguments):
        result = self.call("tools/call", {"name": name, "arguments": arguments})
        return result["content"][0]["text"]

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            self.process.wait(timeout=15)
        self.process.stdout.close()
        self.log.close()


def find_jar():
    if os.environ.get("MCP_JAR"):
        return os.environ["MCP_JAR"]
    for pattern in ("dist/godzilla-mcp-*.jar", "target/godzilla-mcp-*.jar"):
        found = sorted(glob.glob(os.path.join(REPO, pattern)))
        if found:
            return found[-1]
    raise RuntimeError("未找到 MCP JAR，请先构建或设置 MCP_JAR")


def find_gz_home():
    if os.environ.get("GZ_HOME"):
        return os.environ["GZ_HOME"]
    for directory in (os.path.join(REPO, "godzilla"), os.path.expanduser("~/Godzilla")):
        if os.path.isfile(os.path.join(directory, "godzilla.jar")):
            return directory
    raise RuntimeError("未找到 godzilla.jar，请设置 GZ_HOME")


def main():
    state = TargetState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), PhpSessionHandler)
    server.state = state
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = "http://127.0.0.1:%d/shell.php" % server.server_port

    with tempfile.TemporaryDirectory(prefix="gz-mcp-session-test-") as workdir:
        log_path = os.path.join(workdir, "mcp.log")
        command = [
            os.environ.get("JAVA", "java"), "-Dgodzilla.mcp.headless=true",
            "-Dapple.awt.UIElement=true", "-cp",
            find_jar() + os.pathsep + os.path.join(find_gz_home(), "godzilla.jar"),
            "shells.plugins.online.GodzillaMcpHeadlessBootstrap", "--stdio",
        ]
        client = McpClient(command, workdir, log_path)
        try:
            client.call("initialize", {})
            connected = client.tool("connect_shell", {
                "url": url, "password": PASSWORD, "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64",
            })
            assert "连接成功" in connected, connected

            first = base64.b64decode(client.tool("exec_command", {
                "targetUrl": url, "command": "echo first",
            })).decode()
            assert "exec#1;session#1;echo first" == first, first

            urllib.request.urlopen(url.rsplit("/shell.php", 1)[0] + "/expire", timeout=5).read()
            tested = client.tool("test_connection", {"targetUrl": url})
            assert tested.startswith("✓") and "session-user" in tested, tested
            assert state.commands == 1, "探活/重连重复执行了命令"

            urllib.request.urlopen(url.rsplit("/shell.php", 1)[0] + "/expire", timeout=5).read()
            second = base64.b64decode(client.tool("exec_command", {
                "targetUrl": url, "command": "echo second",
            })).decode()
            assert "exec#2;session#3;echo second" == second, second
            assert state.commands == 2, "过期恢复导致命令重放"
            print("PASS: 同一 MCP 进程两次会话失效均自动恢复；命令各执行一次")
        except Exception:
            client.log.flush()
            client.log.seek(0)
            sys.stderr.write(client.log.read())
            raise
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)


if __name__ == "__main__":
    main()
