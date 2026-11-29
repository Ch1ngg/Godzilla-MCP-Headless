#!/usr/bin/env python3
"""共享修复回归：列表、God Mode、关闭语义和命令不重放。"""

import json
import os
import sqlite3
import tempfile
import threading

from session_reconnect_test import (
    PASSWORD, SECRET_KEY, PhpSessionHandler, TargetState, ThreadingHTTPServer,
)
from shell_config_test import start_mcp


class SharedHandler(PhpSessionHandler):
    def handle_method(self, parameters, session):
        method = parameters.get("methodName", b"").decode()
        if method == "g_close":
            self.server.state.close_calls += 1
            return b"ok"
        if method == "execCommand":
            command = parameters.get("cmdLine", b"").decode()
            if command == "fail-after-execute":
                self.server.state.commands += 1
                # 目标已执行，但不返回有效协议响应；MCP 不得再次执行。
                self.connection.close()
                return b""
        return super().handle_method(parameters, session)


def main():
    state = TargetState()
    state.close_calls = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), SharedHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d/shell.php" % server.server_port

    with tempfile.TemporaryDirectory(prefix="gz-mcp-shared-test-") as workdir:
        client = start_mcp(workdir)
        try:
            client.call("initialize", {})
            connected = client.tool("connect_shell", {
                "url": url, "password": PASSWORD, "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64", "save": True,
            })
            assert "连接成功" in connected, connected

            shells = json.loads(client.tool("list_shells", {}))
            assert len(shells) == 1, shells
            assert shells[0]["url"] == url and shells[0]["payload"] == "PhpDynamicPayload", shells
            resources = client.call("resources/list", {})["resources"]
            assert len(resources) == 1, resources
            assert resources[0]["name"] == url, resources
            assert resources[0]["description"] == "Payload: PhpDynamicPayload", resources

            before_blank = len(shells)
            try:
                client.tool("add_shell", {
                    "url": " ", "password": PASSWORD, "secretKey": SECRET_KEY,
                    "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64",
                })
                raise AssertionError("纯空白 URL 未被拒绝")
            except AssertionError as error:
                assert "不能为空或纯空白" in str(error), error
            assert len(json.loads(client.tool("list_shells", {}))) == before_blank

            normal_path = os.path.join(workdir, "normal.jsp")
            god_path = os.path.join(workdir, "god.jsp")
            base = {
                "cryption": "JAVA_AES_BASE64", "password": PASSWORD,
                "secretKey": SECRET_KEY, "outputPath": normal_path,
            }
            client.tool("generate_shell", base)
            db = sqlite3.connect(os.path.join(workdir, "data.db"))
            db.execute("INSERT OR REPLACE INTO seting(\"key\",\"value\") VALUES('godMode','true')")
            db.commit()
            db.close()
            base["outputPath"] = god_path
            client.tool("generate_shell", base)
            normal = open(normal_path, "rb").read()
            god = open(god_path, "rb").read()
            assert normal != god and b"\\u" in god, "God Mode 未生成 Unicode JSP"

            try:
                client.tool("exec_command", {"targetUrl": url, "command": "fail-after-execute"})
            except AssertionError:
                pass
            assert state.commands == 1, "响应失败后命令被重放: %d" % state.commands

            disconnected = client.tool("disconnect_shell", {"targetUrl": url})
            assert "断开并关闭" in disconnected, disconnected
            assert state.close_calls == 1, "未调用原生 g_close"
            print("PASS: 列表/God Mode/空白校验/g_close 正常；响应失败后命令未重放")
        except Exception:
            client.log.flush()
            client.log.seek(0)
            print(client.log.read())
            raise
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    main()
