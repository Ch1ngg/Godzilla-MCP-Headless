#!/usr/bin/env python3
"""回归：real_cmd 后台保活、跨帧解码、输出交付与终止清理。"""

import base64
import collections
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from session_reconnect_test import (
    PASSWORD, RESPONSE_MARK, SECRET_KEY, PhpSessionHandler, TargetState,
    ThreadingHTTPServer, parse_parameters, xor,
)
from shell_config_test import start_mcp


INITIAL_TEXT = "保活成功：中文跨帧✓\n"
WRITE_TEXT = "write-read-只交付一次\n"
FINAL_TEXT = "最后输出：终端结束\n"


def split_utf8(text):
    """制造一个首帧末尾只有半个中文 UTF-8 字符的三帧序列。"""
    data = text.encode("utf-8")
    cut = data.index("中".encode("utf-8")) + 1
    return collections.deque((data[:cut], data[cut:cut + 2], data[cut + 2:]))


def output_part(response):
    output = response.split("\n", 1)[1]
    if output in ("(无输出)", "(无新输出)"):
        return ""
    return output


class RealCmdState(TargetState):
    def __init__(self):
        super().__init__()
        self.start_count = 0
        self.stop_count = 0
        self.include_count = 0
        self.poll_count = 0
        self.active_starts = 0
        self.timeouts = 0

    def counts(self, run_id):
        with self.lock:
            run = self.runs[run_id]
            return {
                "polls": run["polls"],
                "writes": list(run["writes"]),
                "alive": run["alive"],
            }

    @property
    def runs(self):
        return self._runs

    def new_run(self):
        if not hasattr(self, "_runs"):
            self._runs = {}
        self.start_count += 1
        run_id = self.start_count
        run = {
            "id": run_id,
            "alive": True,
            "last_read": time.monotonic(),
            "frames": split_utf8(INITIAL_TEXT) if run_id == 1 else collections.deque(),
            "polls": 0,
            "writes": [],
            "stopped": threading.Event(),
        }
        self._runs[run_id] = run
        return run

    def close_all(self):
        with self.lock:
            if hasattr(self, "_runs"):
                for run in self._runs.values():
                    run["alive"] = False
                    run["stopped"].set()


class RealCmdHandler(PhpSessionHandler):
    def do_POST(self):
        # 与父类相同地使用官方 XOR/Base64 线格式，但把耗时 realCmd 调用
        # 放到全局状态锁之外；否则长 start 请求会阻塞所有保活请求。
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

        state = self.server.state
        initialized = False
        result = b""
        with state.lock:
            session = state.sessions.setdefault(
                session_id, {"initialized": False, "expired": False, "generation": 0})
            if session["expired"]:
                session["initialized"] = False
                session["expired"] = False
            if not session["initialized"]:
                if b"getBasicsInfo" in data:
                    state.generation += 1
                    session["initialized"] = True
                    session["generation"] = state.generation
            else:
                initialized = True
                parameters = parse_parameters(data)
        if initialized:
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
        if method == "includeCode":
            assert parameters.get("codeName") == b"plugin.RealCmd"
            assert b"function realCmd_Read" in parameters.get("binCode", b"")
            with self.server.state.lock:
                self.server.state.include_count += 1
            return b"ok"
        if method == "realCmd":
            assert parameters.get("codeName") == b"plugin.RealCmd"
            return self.handle_real_cmd(parameters, session)
        return super().handle_method(parameters, session)

    def handle_real_cmd(self, parameters, session):
        state = self.server.state
        action = parameters.get("action", b"").decode()
        if action == "start":
            if parameters.get("cmdLine") == b"/fail":
                return b"startup detail: proc_open unavailable"
            assert parameters.get("cmdLine") == b"/bin/sh"
            with state.lock:
                run = state.new_run()
                session["realCmdRun"] = run["id"]
                state.active_starts += 1
            try:
                # 真正的 realCmd_Start 在长请求里循环；超过五秒没有读取即判死。
                while True:
                    with state.lock:
                        if not run["alive"]:
                            break
                        if time.monotonic() - run["last_read"] > 5:
                            run["alive"] = False
                            state.timeouts += 1
                            break
                    run["stopped"].wait(0.05)
                with state.lock:
                    remaining = b"".join(run["frames"])
                    run["frames"].clear()
                return remaining + b"The process is dead"
            finally:
                with state.lock:
                    state.active_starts -= 1

        run_id = session.get("realCmdRun")
        assert run_id is not None
        with state.lock:
            run = state.runs[run_id]
            if action == "getResult":
                state.poll_count += 1
                run["polls"] += 1
                now = time.monotonic()
                if now - run["last_read"] > 5:
                    run["alive"] = False
                    state.timeouts += 1
                    run["stopped"].set()
                    return b"The process is dead"
                run["last_read"] = now
                if run_id == 2:
                    # 非 0x05 帧是终止响应，其最终输出也必须交给调用者。
                    run["alive"] = False
                    run["stopped"].set()
                    return FINAL_TEXT.encode("utf-8") + b"The process is dead"
                frame = run["frames"].popleft() if run["frames"] else b""
                return b"\x05" + frame
            if action == "processWriteData":
                assert run["alive"]
                written = parameters.get("processWriteData", b"")
                run["writes"].append(written)
                if run_id == 1 and len(run["writes"]) == 1:
                    output = WRITE_TEXT.encode("utf-8")
                    run["frames"].extend((output[:6], output[6:]))
                run["last_read"] = time.monotonic()
                frame = run["frames"].popleft() if run["frames"] else b""
                return b"\x05" + frame
            if action == "stop":
                state.stop_count += 1
                run["alive"] = False
                run["stopped"].set()
                return b"ok"
        raise AssertionError("未知 realCmd action: %s" % action)


def main():
    state = RealCmdState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), RealCmdHandler)
    server.state = state
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = "http://127.0.0.1:%d/shell.php" % server.server_port

    with tempfile.TemporaryDirectory(prefix="gz-mcp-real-cmd-test-") as workdir:
        client = start_mcp(workdir)
        try:
            client.call("initialize", {})
            connected = client.tool("connect_shell", {
                "url": url, "password": PASSWORD, "secretKey": SECRET_KEY,
                "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64",
            })
            assert "连接成功" in connected, connected

            started = client.tool("real_cmd", {
                "action": "start", "targetUrl": url, "cmd": "/bin/sh", "sleepMs": 50,
            })
            assert "✓ real_cmd 会话已建立" in started, started
            sid = started.split("sessionId: ", 1)[1].split("\n", 1)[0]
            assert state.active_starts == 1, "start 不是持续运行的长请求"

            try:
                client.tool("real_cmd", {
                    "action": "start", "targetUrl": url, "cmd": "/bin/sh", "sleepMs": 0,
                })
            except AssertionError as error:
                assert "该目标已有 real_cmd 会话" in str(error), error
            else:
                raise AssertionError("同目标第二个活动 start 未被拒绝")
            assert state.start_count == 1

            # 不调用 MCP read/write；只有后台 getResult 能阻止服务端五秒判死。
            time.sleep(6.2)
            first_run = state.counts(1)
            assert first_run["polls"] >= 5, first_run
            assert first_run["alive"] and state.timeouts == 0, first_run
            initial = client.tool("real_cmd", {
                "action": "read", "sessionId": sid, "timeoutMs": 0,
            })
            assert output_part(initial) == INITIAL_TEXT, repr(initial)
            duplicate = client.tool("real_cmd", {
                "action": "read", "sessionId": sid, "timeoutMs": 0,
            })
            assert output_part(duplicate) == "", duplicate

            written = client.tool("real_cmd", {
                "action": "write", "sessionId": sid, "data": "echo once\n",
            })
            read_back = client.tool("real_cmd", {
                "action": "read", "sessionId": sid, "timeoutMs": 1500,
            })
            assert output_part(written) + output_part(read_back) == WRITE_TEXT, (
                written, read_back)
            empty = client.tool("real_cmd", {
                "action": "read", "sessionId": sid, "timeoutMs": 0,
            })
            assert output_part(empty) == "", empty
            assert state.counts(1)["writes"] == [b"echo once\n"]

            stopped = client.tool("real_cmd", {"action": "stop", "sessionId": sid})
            assert stopped.startswith("✓ real_cmd 已停止"), stopped
            assert "The process is dead" not in stopped, stopped
            assert client.tool("real_cmd", {"action": "list"}) == "(无 real_cmd 会话)"

            # stop 后允许新会话；该会话用非 0x05 终止帧带回最后输出。
            second = client.tool("real_cmd", {
                "action": "start", "targetUrl": url, "cmd": "/bin/sh", "sleepMs": 50,
            })
            assert "✓ real_cmd 会话已建立" in second, second
            sid2 = second.split("sessionId: ", 1)[1].split("\n", 1)[0]
            terminated = client.tool("real_cmd", {
                "action": "read", "sessionId": sid2, "timeoutMs": 2000,
            })
            assert terminated.count(FINAL_TEXT) == 1, repr(terminated)
            assert "[会话已结束] 远端会话已结束" in terminated, terminated
            assert client.tool("real_cmd", {"action": "list"}) == "(无 real_cmd 会话)"

            failed = client.tool("real_cmd", {
                "action": "start", "targetUrl": url, "cmd": "/fail", "sleepMs": 50,
            })
            assert failed.startswith("✗ real_cmd 启动失败"), failed
            assert "startup detail: proc_open unavailable" in failed, failed

            third = client.tool("real_cmd", {
                "action": "start", "targetUrl": url, "cmd": "/bin/sh", "sleepMs": 50,
            })
            assert "✓ real_cmd 会话已建立" in third, third
            sid3 = third.split("sessionId: ", 1)[1].split("\n", 1)[0]
            client.tool("real_cmd", {"action": "stop", "sessionId": sid3})
            assert state.start_count == 3 and state.stop_count == 2
            assert state.include_count == 4
            print("PASS: real_cmd 六秒无人读取仍保活；跨帧中文完整；输出仅交付一次；终止输出保留；重复启动拒绝且 stop 正常清理")
        except Exception:
            client.log.flush()
            client.log.seek(0)
            sys.stderr.write(client.log.read())
            raise
        finally:
            state.close_all()
            client.close()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)


if __name__ == "__main__":
    main()
