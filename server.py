#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
文本收集器 HTTP 服务 (SVD 架构 + SSE 实时同步)
启动: python server.py
访问: http://localhost:9954?text=你的内容

项目结构:
  server.py    - 服务层 (Service)
  index.html   - 视图层 (View)
  data.txt     - 数据层 (Data)
"""

import os
import sys
import json
import uuid
import time
import socket
import select
import threading
import socketserver
from urllib.parse import parse_qs, urlparse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import http.client

# === 配置 ===
# PORT = 9954
PORT = int(os.environ.get("PORT", 9954))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(SCRIPT_DIR, "data.txt")
HTML_FILE = os.path.join(SCRIPT_DIR, "index.html")

# SSE 客户端队列
sse_clients = []
sse_lock = threading.Lock()

# 数据文件操作锁（防止多线程读-修改-写竞争）
data_lock = threading.Lock()


def ensure_data_file():
    """确保数据文件存在"""
    if not os.path.exists(DATA_FILE):
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            f.write("")

def clear_deleted_data():
    """清除所有已删除的条目行
    如果在遍历读取的文件中的某一行所在行中包含 '"d": true'，则清除该行
    否则保留该行并继续读取下一行，直到最后
    """
    with data_lock:
        # 先读取原文件内容
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except FileNotFoundError:
            lines = []

        # 重新打开文件写入过滤后的内容
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            for line in lines:
                if '"d": true' not in line:
                    f.write(line)
            

def get_local_ips():
    """获取本机可用的局域网 IPv4 地址列表"""
    ips = set()
    try:
        # 方法 1：通过 UDP 连接获取默认路由对应的本地 IP
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.2)
            s.connect(("223.5.5.5", 53))
            ip = s.getsockname()[0]
            if not ip.startswith("127."):
                ips.add(ip)
        finally:
            s.close()
    except Exception:
        pass

    try:
        # 方法 2：遍历所有接口
        hostname = socket.gethostname()
        for addr in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = addr[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except Exception:
        pass
    return sorted(ips)


def read_data(include_deleted=False):
    """读取数据文件，返回列表 [{id, text, time, updated_time, is_md}]"""
    ensure_data_file()
    lines = []
    with data_lock:
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    raw = line.rstrip("\n")
                    if not raw.strip():
                        continue
                    item = None
                    # 新格式：单行 JSON
                    if raw.startswith("{"):
                        try:
                            obj = json.loads(raw)
                            item_id = obj.get("i", "")
                            if not item_id:
                                item_id = str(uuid.uuid4())[:12]
                            created = int(obj.get("t", 0))
                            updated = int(obj.get("u", created))
                            is_md = bool(obj.get("m", False))
                            is_deleted = bool(obj.get("d", False))
                            text = obj.get("x", "")
                            item = {"id": item_id, "text": text, "time": created,
                                    "updated_time": updated, "is_md": is_md, "is_deleted": is_deleted}
                        except Exception:
                            pass
                    else:
                        # 旧格式兼容：timestamp|text
                        parts = raw.split("|", 1)
                        if len(parts) == 2:
                            ts_str, text = parts
                            try:
                                ts = int(ts_str)
                            except ValueError:
                                ts = 0
                            item = {"id": ts_str, "text": text, "time": ts,
                                    "updated_time": ts, "is_md": False, "is_deleted": False}
                        else:
                            # 异常行
                            item = {"id": str(uuid.uuid4())[:12], "text": raw, "time": 0,
                                    "updated_time": 0, "is_md": False, "is_deleted": False}
                    if item and (include_deleted or not item["is_deleted"]):
                        lines.append(item)
        except Exception:
            pass
    return lines


def append_data(text, is_md=False):
    """追加一条文本到数据文件"""
    ensure_data_file()
    timestamp = int(time.time() * 1000)
    item_id = str(uuid.uuid4())[:12]
    line = json.dumps({"t": timestamp, "u": timestamp, "i": item_id, "m": is_md, "x": text, "d": False}, ensure_ascii=False)
    with data_lock:
        with open(DATA_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return {"id": item_id, "text": text, "time": timestamp, "updated_time": timestamp, "is_md": is_md}


def edit_data(item_id, new_text, is_md=False, client_updated_time=None):
    """
    编辑指定 id 的数据。
    返回 {"ok": True} / {"ok": False, "error": "not_found|conflict"}
    client_updated_time: 客户端读取时的 updated_time，用于乐观锁冲突检测
    """
    ensure_data_file()
    result = {"ok": False, "error": "not_found"}
    new_lines = []
    with data_lock:
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    raw = line.rstrip("\n")
                    if not raw.strip():
                        new_lines.append(raw)
                        continue
                    # 新格式
                    if raw.startswith("{"):
                        try:
                            obj = json.loads(raw)
                            cur_id = obj.get("i", "")
                            if cur_id == item_id:
                                current_updated = int(obj.get("u", obj.get("t", 0)))
                                # 乐观锁：1 秒内数据已被他人修改
                                if (client_updated_time is not None and
                                        current_updated != client_updated_time):
                                    return {"ok": False, "error": "conflict"}
                                now = int(time.time() * 1000)
                                obj["x"] = new_text
                                obj["m"] = is_md
                                obj["u"] = now
                                new_lines.append(json.dumps(obj, ensure_ascii=False))
                                result = {"ok": True}
                                continue
                        except Exception:
                            pass
                    else:
                        # 旧格式：timestamp|text，用 timestamp 作为 id
                        parts = raw.split("|", 1)
                        if len(parts) == 2:
                            ts_str, _ = parts
                            if ts_str == item_id:
                                timestamp = int(ts_str) if ts_str.isdigit() else int(time.time() * 1000)
                                now = int(time.time() * 1000)
                                new_lines.append(json.dumps(
                                    {"t": timestamp, "u": now, "i": item_id, "m": is_md, "x": new_text, "d": False},
                                    ensure_ascii=False
                                ))
                                result = {"ok": True}
                                continue
                    new_lines.append(raw)
            if result["ok"]:
                with open(DATA_FILE, "w", encoding="utf-8") as f:
                    for ln in new_lines:
                        f.write(ln + "\n")
        except Exception:
            return {"ok": False, "error": "exception"}
    return result


def delete_data(item_id):
    """软删除指定 id 的数据，标记 d=True，保留原始记录"""
    ensure_data_file()
    deleted = False
    new_lines = []
    with data_lock:
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    raw = line.rstrip("\n")
                    if not raw.strip():
                        new_lines.append(raw)
                        continue
                    # 新格式
                    if raw.startswith("{"):
                        try:
                            obj = json.loads(raw)
                            if obj.get("i", "") == item_id:
                                now = int(time.time() * 1000)
                                obj["d"] = True
                                obj["u"] = now
                                new_lines.append(json.dumps(obj, ensure_ascii=False))
                                deleted = True
                                continue
                        except Exception:
                            pass
                    else:
                        # 旧格式：迁移为软删除的新格式
                        parts = raw.split("|", 1)
                        if len(parts) == 2 and parts[0] == item_id:
                            timestamp = int(parts[0]) if parts[0].isdigit() else int(time.time() * 1000)
                            now = int(time.time() * 1000)
                            new_lines.append(json.dumps(
                                {"t": timestamp, "u": now, "i": item_id, "m": False, "x": parts[1], "d": True},
                                ensure_ascii=False
                            ))
                            deleted = True
                            continue
                    new_lines.append(raw)
            if deleted:
                with open(DATA_FILE, "w", encoding="utf-8") as f:
                    for ln in new_lines:
                        f.write(ln + "\n")
        except Exception:
            return False
    return deleted


def broadcast_update():
    """向所有 SSE 客户端广播最新数据"""
    data = read_data()
    payload = json.dumps(data, ensure_ascii=False)
    msg = f"data: {payload}\n\n".encode("utf-8")
    dead = []
    with sse_lock:
        for client in sse_clients:
            try:
                client.wfile.write(msg)
                client.wfile.flush()
            except Exception:
                dead.append(client)
        for d in dead:
            if d in sse_clients:
                sse_clients.remove(d)


def is_browser_request(headers):
    """判断是否为浏览器请求"""
    ua = headers.get("User-Agent", "").lower()
    accept = headers.get("Accept", "").lower()
    if "curl" in ua or "wget" in ua or "httpie" in ua or "python-requests" in ua:
        return False
    if "text/html" in accept:
        return True
    if not accept or "application/json" in accept:
        return False
    return True


def read_html():
    """读取 HTML 模板"""
    if os.path.exists(HTML_FILE):
        with open(HTML_FILE, "r", encoding="utf-8") as f:
            return f.read()
    return """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Text Collector</title></head>
<body><h1>index.html not found</h1></body></html>"""


class UTF8HTTPRequestHandler(BaseHTTPRequestHandler):
    """
    修复 curl 中文 URL 编码问题的 Handler
    核心：重写 parse_request，用 latin-1 解码请求行，
    并正确处理 path 中的非 ASCII 字节（转回 bytes 后用 UTF-8 解码）
    """

    def handle_one_request(self):
        """重写 handle_one_request，在解析请求行前做 latin-1 解码"""
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ''
                self.request_version = ''
                self.command = ''
                self.send_error(414)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            mname = 'do_' + self.command
            if not hasattr(self, mname):
                self.send_error(
                    501,
                    "Unsupported method (%r)" % self.command)
                return
            method = getattr(self, mname)
            method()
            self.wfile.flush()
        except socketserver.socket.timeout as e:
            self.log_error("Request timed out: %r", e)
            self.close_connection = True
            return

    def parse_request(self):
        """
        重写 parse_request：
        1. 用 latin-1 解码请求行（保留所有字节）
        2. 找到最后一个 " HTTP/" 来正确分割 path 和 version
        3. path 中的非 ASCII 字符（原始 UTF-8 字节）会被正确保留
        """
        self.command = None
        self.request_version = version = self.default_request_version
        self.close_connection = True

        # 用 latin-1 解码，保留所有字节
        requestline = str(self.raw_requestline, 'iso-8859-1')
        requestline = requestline.rstrip('\r\n')
        self.requestline = requestline

        if not requestline:
            return False

        # 分割 command 和剩余部分
        first_space = requestline.find(' ')
        if first_space == -1:
            self.send_error(400, "Bad request syntax (%r)" % requestline)
            return False

        self.command = requestline[:first_space]
        rest = requestline[first_space + 1:]

        # 找到最后一个 " HTTP/" 来分割 path 和 version
        http_pos = rest.rfind(' HTTP/')
        if http_pos != -1:
            path_raw = rest[:http_pos]
            version = rest[http_pos + 1:]
        elif len(rest.split()) == 1 and self.command == 'GET':
            # HTTP/0.9 风格
            path_raw = rest
            version = "HTTP/0.9"
            self.close_connection = True
        else:
            self.send_error(400, "Bad request syntax (%r)" % requestline)
            return False

        # 将 path 从 latin-1 编码转回 bytes，再用 UTF-8 解码
        # 这样 curl 发送的原始 UTF-8 字节就能正确解码为中文
        try:
            path_bytes = path_raw.encode('iso-8859-1')
            self.path = path_bytes.decode('utf-8')
        except UnicodeDecodeError:
            # 如果 UTF-8 解码失败，回退到 latin-1（浏览器 percent-encoded URL）
            self.path = path_raw

        # 验证 version
        try:
            if not version.startswith('HTTP/'):
                raise ValueError
            base_version_number = version.split('/', 1)[1]
            version_number = base_version_number.split(".")
            if len(version_number) != 2:
                raise ValueError

            # Python 3.10 新增：检查是否全为数字
            if any(not component.isdigit() for component in version_number):
                raise ValueError("non digit in http version")
            if any(len(component) > 10 for component in version_number):
                raise ValueError("unreasonable length http version")

            version_number = int(version_number[0]), int(version_number[1])
        except (ValueError, IndexError):
            self.send_error(400, "Bad request version (%r)" % version)
            return False

        if version_number >= (1, 1) and self.protocol_version >= "HTTP/1.1":
            self.close_connection = False
        if version_number >= (2, 0):
            self.send_error(505, "Invalid HTTP Version (%s)" % base_version_number)
            return False

        self.request_version = version

        # 使用 http.client.parse_headers 解析 headers（兼容 Python 3.10）
        try:
            self.headers = http.client.parse_headers(self.rfile, _class=self.MessageClass)
        except http.client.LineTooLong as err:
            self.send_error(431, "Line too long", str(err))
            return False
        except http.client.HTTPException as err:
            self.send_error(431, "Too many headers", str(err))
            return False

        # 处理 Connection header
        conntype = self.headers.get('Connection', "")
        if conntype.lower() == 'close':
            self.close_connection = True
        elif conntype.lower() == 'keep-alive' and self.protocol_version >= "HTTP/1.1":
            self.close_connection = False

        # 处理 Expect: 100-continue
        expect = self.headers.get('Expect', "")
        if (expect.lower() == "100-continue" and
                self.protocol_version >= "HTTP/1.1" and
                self.request_version >= "HTTP/1.1"):
            if not self.handle_expect_100():
                return False

        return True

    def _read_json_body(self):
        """读取并解析 POST 请求体"""
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length <= 0:
            return {}
        body = self.rfile.read(content_length).decode("utf-8")
        return json.loads(body)

    def _send_json(self, status, data):
        """发送 JSON 响应"""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def do_OPTIONS(self):
        """处理跨域预检请求"""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path

        # 1. API: 获取数据 (JSON)
        if path == "/api/data":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            data = read_data()
            self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            return

        # 2. SSE 实时推送
        if path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            # 发送初始数据
            data = read_data()
            payload = json.dumps(data, ensure_ascii=False)
            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
            self.wfile.flush()
            with sse_lock:
                sse_clients.append(self)
            # 保持连接
            try:
                while True:
                    # 使用 select 检测客户端是否已关闭，1 秒超时同时作为心跳间隔
                    readable, _, _ = select.select([self.connection], [], [], 1.0)
                    if readable:
                        # 客户端关闭连接时 socket 可读，直接结束循环
                        break
                    self.wfile.write(b":heartbeat\n\n")
                    self.wfile.flush()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                pass
            finally:
                with sse_lock:
                    if self in sse_clients:
                        sse_clients.remove(self)
            return

        # 3. API: 清除已删除数据
        if path == "/api/clear_deleted":
            clear_deleted_data()
            broadcast_update()
            self._send_json(200, {"ok": True})
            return
        
        
        # 4. 根路由 /
        if path == "/" or path == "":
            text_values = query.get("text", [])
            if text_values:
                text = text_values[0].strip()
                if text:
                    append_data(text)
                    broadcast_update()

            if is_browser_request(self.headers):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(read_html().encode("utf-8"))
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                lines = read_data()
                if not lines:
                    self.wfile.write(b"(empty)\n")
                else:
                    for i, item in enumerate(lines, 1):
                        self.wfile.write(f"{i:03d} | {item['text']}\n".encode("utf-8"))
            return

        # 5. 404
        self.send_response(404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        try:
            self.wfile.write(b"404 Not Found\n")
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception:
            self._send_json(400, {"ok": False, "error": "Invalid JSON"})
            return

        if path == "/api/add":
            text = body.get("text", "").strip()
            is_md = bool(body.get("is_md", False))
            if not text:
                self._send_json(400, {"ok": False, "error": "Missing text"})
                return
            item = append_data(text, is_md)
            broadcast_update()
            self._send_json(200, {"ok": True, "item": item})
            return

        if path == "/api/edit":
            item_id = body.get("id", "").strip()
            text = body.get("text", "").strip()
            is_md = bool(body.get("is_md", False))
            client_updated_time = body.get("updated_time")
            if client_updated_time is not None:
                try:
                    client_updated_time = int(client_updated_time)
                except (ValueError, TypeError):
                    client_updated_time = None
            if not item_id:
                self._send_json(400, {"ok": False, "error": "Missing id"})
                return
            result = edit_data(item_id, text, is_md, client_updated_time)
            if result["ok"]:
                broadcast_update()
                self._send_json(200, {"ok": True})
            elif result.get("error") == "conflict":
                self._send_json(409, {"ok": False, "error": "conflict"})
            else:
                self._send_json(404, {"ok": False, "error": "Item not found"})
            return

        if path == "/api/delete":
            item_id = body.get("id", "").strip()
            if not item_id:
                self._send_json(400, {"ok": False, "error": "Missing id"})
                return
            if delete_data(item_id):
                broadcast_update()
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"ok": False, "error": "Item not found"})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def log_message(self, format, *args):
        print(f"[{self.log_date_time_string()}] {args[0]}")


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """抑制常见的客户端主动断开异常，避免刷屏"""

    def handle_error(self, request, client_address):
        cls, _, _ = sys.exc_info()
        if cls and issubclass(cls, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


if __name__ == "__main__":
    ensure_data_file()
    server = QuietThreadingHTTPServer(("0.0.0.0", PORT), UTF8HTTPRequestHandler)
    local_ips = get_local_ips()
    print(f"🚀 服务已启动，监听端口: {PORT}")
    print(f"   本机访问: http://localhost:{PORT}")
    for ip in local_ips:
        print(f"   局域网访问: http://{ip}:{PORT}")
    print(f"   curl 访问: curl \"http://localhost:{PORT}?text=hello\"")
    print(f"   数据文件: {DATA_FILE}")
    print("   按 Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 服务已停止")
        server.shutdown()
