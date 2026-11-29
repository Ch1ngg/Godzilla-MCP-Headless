#!/usr/bin/env python3
"""回归：大文件上传/下载的分块边界、严格响应与空文件处理。"""

import os
import tempfile
import threading

from session_reconnect_test import (
    PASSWORD, SECRET_KEY, PhpSessionHandler, TargetState, ThreadingHTTPServer,
)
from shell_config_test import start_mcp

CHUNK_SIZE = 1024 * 1024


def binary_data(size, shift=0):
    pattern = bytes(range(256))
    return (pattern * ((size + 255) // 256))[shift:shift + size]


class BigFileState(TargetState):
    def __init__(self):
        super().__init__()
        self.upload_replies = {}
        self.upload_requests = []
        self.download_files = {}
        self.download_overrides = {}
        self.size_requests = []
        self.download_requests = []
        self.simple_uploads = []


class BigFileHandler(PhpSessionHandler):
    def handle_method(self, parameters, session):
        method = parameters.get("methodName", b"").decode()
        state = self.server.state
        if method == "uploadFile":
            state.simple_uploads.append((parameters["fileName"], parameters["fileValue"]))
            return b"ok"
        if method == "bigFileUpload":
            remote = parameters["fileName"].decode(state.encoding)
            position = int(parameters["position"])
            contents = parameters["fileContents"]
            state.upload_requests.append((remote, position, contents))
            return state.upload_replies.get(remote, b"missing upload response")
        if method == "bigFileDownload":
            remote = parameters["fileName"].decode(state.encoding)
            mode = parameters.get("mode", b"").decode()
            if mode == "fileSize":
                state.size_requests.append(remote)
                return str(len(state.download_files[remote])).encode()
            if mode == "read":
                position = int(parameters["position"])
                read_size = int(parameters["readByteNum"])
                state.download_requests.append((remote, position, read_size))
                if remote in state.download_overrides:
                    return state.download_overrides[remote]
                return state.download_files[remote][position:position + read_size]
        return super().handle_method(parameters, session)


def connect(client, url):
    client.call("initialize", {})
    connected = client.tool("connect_shell", {
        "url": url, "password": PASSWORD, "secretKey": SECRET_KEY,
        "payload": "PhpDynamicPayload", "cryption": "PHP_XOR_BASE64",
    })
    assert "连接成功" in connected, connected


def expect_tool_failure(client, tool, arguments, expected):
    try:
        result = client.tool(tool, arguments)
    except AssertionError as error:
        detail = str(error)
        assert expected in detail, detail
        return detail
    raise AssertionError("%s 错误地报告成功: %s" % (tool, result))


def upload_requests(state, remote):
    return [request for request in state.upload_requests if request[0] == remote]


def download_requests(state, remote):
    return [request for request in state.download_requests if request[0] == remote]


def check_upload(client, state, url, local, remote, expected):
    state.upload_replies[remote] = b"ok"
    result = client.tool("big_file_upload", {
        "targetUrl": url, "localPath": local, "remotePath": remote,
    })
    assert result.startswith("✓ 上传完成") and ("(%d bytes)" % len(expected)) in result, result
    requests = upload_requests(state, remote)
    expected_positions = list(range(0, len(expected), CHUNK_SIZE))
    assert [request[1] for request in requests] == expected_positions, requests
    assert b"".join(request[2] for request in requests) == expected
    assert [len(request[2]) for request in requests] == [
        min(CHUNK_SIZE, len(expected) - position) for position in expected_positions
    ]


def check_download(client, state, url, remote, local, expected):
    state.download_files[remote] = expected
    result = client.tool("download_file", {
        "targetUrl": url, "remotePath": remote, "localPath": local,
    })
    assert result.startswith("✓ 已下载") and ("(%d bytes)" % len(expected)) in result, result
    with open(local, "rb") as downloaded:
        assert downloaded.read() == expected
    requests = download_requests(state, remote)
    expected_positions = list(range(0, len(expected), CHUNK_SIZE))
    assert [(request[1], request[2]) for request in requests] == [
        (position, CHUNK_SIZE) for position in expected_positions
    ], requests


def main():
    state = BigFileState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), BigFileHandler)
    server.state = state
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = "http://127.0.0.1:%d/shell.php" % server.server_port

    with tempfile.TemporaryDirectory(prefix="gz-mcp-big-file-test-") as workdir:
        small_upload = binary_data(8193)
        large_upload = binary_data(CHUNK_SIZE + 257, 31)
        small_path = os.path.join(workdir, "small-upload.bin")
        large_path = os.path.join(workdir, "large-upload.bin")
        with open(small_path, "wb") as output:
            output.write(small_upload)
        with open(large_path, "wb") as output:
            output.write(large_upload)

        client = start_mcp(workdir)
        try:
            connect(client, url)

            check_upload(client, state, url, small_path, "/tmp/upload-small.bin", small_upload)
            check_upload(client, state, url, large_path, "/tmp/upload-large.bin", large_upload)
            assert len(upload_requests(state, "/tmp/upload-small.bin")) == 1
            assert len(upload_requests(state, "/tmp/upload-large.bin")) == 2

            empty_upload = os.path.join(workdir, "empty-upload.bin")
            open(empty_upload, "wb").close()
            empty_result = client.tool("big_file_upload", {
                "targetUrl": url, "localPath": empty_upload,
                "remotePath": "/tmp/upload-empty-file.bin",
            })
            assert "(0 bytes)" in empty_result, empty_result
            assert state.simple_uploads[-1] == (b"/tmp/upload-empty-file.bin", b""), state.simple_uploads
            assert upload_requests(state, "/tmp/upload-empty-file.bin") == []

            for remote, reply in (
                    ("/tmp/upload-empty-response.bin", b""),
                    ("/tmp/upload-error-response.bin", b"error"),
                    ("/tmp/upload-non-strict-ok.bin", b"OK")):
                state.upload_replies[remote] = reply
                expect_tool_failure(client, "big_file_upload", {
                    "targetUrl": url, "localPath": small_path, "remotePath": remote,
                }, "分块上传失败")
                requests = upload_requests(state, remote)
                assert len(requests) == 1, requests
                assert requests[0][1] == 0 and requests[0][2] == small_upload, requests

            small_download = binary_data(6145, 7)
            large_download = binary_data(CHUNK_SIZE + 173, 101)
            check_download(client, state, url, "/tmp/download-small.bin",
                           os.path.join(workdir, "small-download.bin"), small_download)
            check_download(client, state, url, "/tmp/download-large.bin",
                           os.path.join(workdir, "large-download.bin"), large_download)
            assert len(download_requests(state, "/tmp/download-small.bin")) == 1
            assert len(download_requests(state, "/tmp/download-large.bin")) == 2

            for remote, reply in (
                    ("/tmp/download-short-chunk.bin", small_download[:-1]),
                    ("/tmp/download-empty-chunk.bin", b"")):
                state.download_files[remote] = small_download
                state.download_overrides[remote] = reply
                local = os.path.join(workdir, remote.rsplit("/", 1)[1])
                expect_tool_failure(client, "download_file", {
                    "targetUrl": url, "remotePath": remote, "localPath": local,
                }, "分块下载长度不符")
                assert len(download_requests(state, remote)) == 1

            empty_remote = "/tmp/download-empty-file.bin"
            empty_local = os.path.join(workdir, "empty-download.bin")
            check_download(client, state, url, empty_remote, empty_local, b"")
            assert download_requests(state, empty_remote) == []
            assert state.size_requests.count(empty_remote) == 1

            assert all(position >= 0 for _, position, _ in state.upload_requests)
            assert all(position >= 0 for _, position, _ in state.download_requests)
            print("PASS: 上传偏移/内容/严格 ok 正确；下载完整分块、短块/空块拒绝及空文件零块请求正确")
        except Exception:
            client.log.flush()
            client.log.seek(0)
            print(client.log.read())
            raise
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)


if __name__ == "__main__":
    main()
