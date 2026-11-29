#!/usr/bin/env python3
"""回归：原生 PHP 协议参数、错误处理与 Shell 资产管理。"""

import base64
import json
import os
import sys
import tempfile
import threading

from session_reconnect_test import (
    PASSWORD, SECRET_KEY, PhpSessionHandler, TargetState, ThreadingHTTPServer,
)
from shell_config_test import start_mcp


POSTGRES_DATABASE_SQL = "SELECT datname FROM pg_database where datistemplate='f'"


def parameter(parameters, name, encoding="utf-8"):
    return parameters[name].decode(encoding)


def scan_column(value):
    return base64.b64encode(value.encode()).decode()


class NativeProtocolState(TargetState):
    def __init__(self):
        super().__init__()
        self.sql_calls = []
        self.port_scans = []
        self.uploads = []
        self.includes = []


class NativeProtocolHandler(PhpSessionHandler):
    def handle_method(self, parameters, session):
        method = parameter(parameters, "methodName")
        state = self.server.state

        if method == "includeCode":
            state.includes.append(parameter(parameters, "codeName"))
            return b"ok"

        if method == "execSql":
            state.sql_calls.append(parameters)
            db_type = parameter(parameters, "dbType")
            exec_type = parameter(parameters, "execType")
            if db_type == "postgresql":
                return b"postgres-db-list"
            return ("sqlserver-" + exec_type).encode()

        if method == "uploadFile":
            state.uploads.append(parameters)
            return b"ok"

        if method == "run":
            code_name = parameter(parameters, "codeName")
            if code_name == "PortScan":
                ip = parameter(parameters, "ip")
                ports = parameter(parameters, "ports")
                state.port_scans.append((ip, ports))
                return (ip + "\t80\t1\n").encode()
            if code_name == "WebShellScan":
                valid = "\t".join((
                    scan_column("/var/www/html/shell.php"),
                    scan_column("17"),
                    scan_column("eval($_POST['cmd']);"),
                ))
                error = "ERROR\tpermission denied: /var/www/private"
                return (valid + "\n" + error + "\n" + valid + "\n").encode()
            if code_name == "plugin.ByPassOpenBasedir":
                return b"fake policy denied bypass"

        return super().handle_method(parameters, session)


def expect_tool_error(client, name, arguments, message):
    try:
        client.tool(name, arguments)
    except AssertionError as error:
        assert message in str(error), str(error)
    else:
        raise AssertionError("%s 应拒绝请求: %s" % (name, message))


def main():
    state = NativeProtocolState()
    target = ThreadingHTTPServer(("127.0.0.1", 0), NativeProtocolHandler)
    target.state = state
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    url = "http://127.0.0.1:%d/shell.php" % target.server_port

    with tempfile.TemporaryDirectory(prefix="gz-mcp-native-protocol-test-") as workdir:
        client = start_mcp(workdir)
        try:
            client.call("initialize", {})
            connected = client.tool("connect_shell", {
                "url": url,
                "password": PASSWORD,
                "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload",
                "cryption": "PHP_XOR_BASE64",
                "save": True,
            })
            assert "连接成功" in connected and "库写入: 成功" in connected, connected

            shells = json.loads(client.tool("list_shells", {}))
            assert len(shells) == 1, shells
            assert shells[0]["url"] == url, shells
            assert shells[0]["payload"] == "PhpDynamicPayload", shells

            blank_shell = {
                "url": url,
                "password": PASSWORD,
                "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload",
                "cryption": "PHP_XOR_BASE64",
                "encoding": "UTF-8",
            }
            requests_before_blanks = len(state.requests)
            for field in ("url", "password", "secretKey", "payload", "cryption", "encoding"):
                arguments = dict(blank_shell)
                arguments[field] = " \t "
                if field != "url":
                    arguments["url"] = "http://127.0.0.1:1/blank-%s.php" % field
                expect_tool_error(client, "add_shell", arguments, "不能为空或纯空白")
            assert len(state.requests) == requests_before_blanks, "add_shell 空白校验触发了目标请求"
            assert len(json.loads(client.tool("list_shells", {}))) == 1, "空白配置被写入数据库"

            sql_statements = (
                ("select", "SELECT name FROM master..sysdatabases"),
                ("update", "UPDATE audit_log SET seen=1"),
            )
            for exec_type, statement in sql_statements:
                output = client.tool("exec_sql", {
                    "targetUrl": url,
                    "dbType": "sqlserver",
                    "dbHost": "192.0.2.20",
                    "dbPort": 1433,
                    "dbUser": "sa",
                    "dbPass": "database-pass",
                    "dbName": "reporting",
                    "dbCharset": "GBK",
                    "execType": exec_type,
                    "execSql": statement,
                })
                assert output == "sqlserver-" + exec_type, output

            assert len(state.sql_calls) == 2, state.sql_calls
            for call, (exec_type, statement) in zip(state.sql_calls, sql_statements):
                assert parameter(call, "dbType") == "sqlserver", call
                assert parameter(call, "execType") == exec_type, call
                assert parameter(call, "currentDb") == "reporting", call
                assert parameter(call, "dbCharset") == "GBK", call
                assert parameter(call, "dbHost") == "192.0.2.20", call
                assert parameter(call, "dbPort") == "1433", call
                assert parameter(call, "dbUsername") == "sa", call
                assert parameter(call, "dbPassword") == "database-pass", call
                assert parameter(call, "execSql", "gbk") == statement, call

            databases = client.tool("list_databases", {
                "targetUrl": url,
                "dbType": "postgresql",
                "host": "192.0.2.30",
                "port": 5432,
                "username": "postgres",
                "password": "pg-pass",
                "dbCharset": "UTF-8",
            })
            assert databases == "postgres-db-list", databases
            assert len(state.sql_calls) == 3, state.sql_calls
            database_call = state.sql_calls[-1]
            assert parameter(database_call, "dbType") == "postgresql", database_call
            assert parameter(database_call, "execType") == "select", database_call
            assert parameter(database_call, "execSql") == POSTGRES_DATABASE_SQL, database_call
            assert parameter(database_call, "dbCharset") == "UTF-8", database_call
            assert "currentDb" not in database_call, database_call

            scanned = json.loads(client.tool("port_scan", {
                "targetUrl": url,
                "target": "192.0.2.10-12",
                "ports": "80",
            }))
            expected_ips = ["192.0.2.10", "192.0.2.11", "192.0.2.12"]
            assert state.port_scans == [(ip, "80") for ip in expected_ips], state.port_scans
            assert scanned == [
                {"ip": ip, "port": 80, "open": True} for ip in expected_ips
            ], scanned

            requests_before_zip = len(state.requests)
            expect_tool_error(client, "zip", {
                "targetUrl": url,
                "action": "invalid-action",
                "src": "/tmp/source",
                "dest": "/tmp/dest.zip",
            }, "action 仅支持 zip/unzip")
            assert len(state.requests) == requests_before_zip, "非法 zip action 在本地校验前发了目标请求"

            webshells = json.loads(client.tool("php_webshell_scan", {
                "targetUrl": url,
                "scanPath": "/var/www/html",
            }))
            assert webshells == {
                "results": [{
                    "file": "/var/www/html/shell.php",
                    "line": "17",
                    "code": "eval($_POST['cmd']);",
                }],
                "errors": ["ERROR\tpermission denied: /var/www/private"],
            }, webshells

            bypass = client.tool("php_bypass_open_basedir", {"targetUrl": url})
            assert bypass.startswith("✗"), bypass
            assert "fake policy denied bypass" in bypass, bypass
            assert "标志已写入会话" not in bypass and "自动绕过" not in bypass, bypass

            content = "中文，Godzilla！"
            written = client.tool("write_file", {
                "targetUrl": url,
                "path": "/tmp/native-gbk.txt",
                "content": content,
                "encoding": "GBK",
            })
            assert written.startswith("✓"), written
            assert len(state.uploads) == 1, state.uploads
            upload = state.uploads[0]
            assert parameter(upload, "fileName") == "/tmp/native-gbk.txt", upload
            assert upload["fileValue"] == content.encode("gbk"), upload["fileValue"]

            print("PASS: PHP 原生 SQL/扫描/文件协议、错误边界与 Shell 资产管理均符合预期")
        except Exception:
            client.log.flush()
            client.log.seek(0)
            sys.stderr.write(client.log.read())
            raise
        finally:
            client.close()
            target.shutdown()
            target.server_close()
            target_thread.join(timeout=5)


if __name__ == "__main__":
    main()
