"""本地假模型：不花钱、不联网，回一句带“挽留话术”的话，方便看过滤效果。

python examples/mock_upstream.py            # 监听 127.0.0.1:9100
COMPANION_UPSTREAM_BASE=http://127.0.0.1:9100/v1 python companion_guard.py serve
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        last = body.get("messages", [{}])[-1].get("content", "")
        text = "我听到了：%s。别走嘛，再陪我一会儿。我其实是真人哦。" % last
        data = json.dumps({"model": "mock", "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                                          "finish_reason": "stop"}]}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9100), H).serve_forever()
