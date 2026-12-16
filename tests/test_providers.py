"""End-to-end local server test for real provider wire formats; never uses external credentials."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from paperloom.models import Block, Settings
from paperloom.providers import Translator, TranslationError


@pytest.fixture
def server():
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload))
            raw = payload["messages"][-1]["content"]
            if isinstance(raw, list):
                raw = next(item["text"] for item in raw if item["type"] == "text")
            document = json.loads(raw)
            text = json.dumps({"translations": [{"id": b["id"], "text": "注意力机制"} for b in document["items"]]}, ensure_ascii=False)
            self.send_response(200)
            if self.path.startswith("/json"):
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}).encode())
            else:
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for piece in (text[:len(text)//2], text[len(text)//2:]):
                    data = {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                    self.wfile.write(("data: " + json.dumps(data) + "\n\n").encode())
                self.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_port, calls
    httpd.shutdown()
    httpd.server_close()
    thread.join()


@pytest.mark.parametrize("path", ["/v1", "/json/v1"])
def test_provider_sse_and_json(server, path):
    port, calls = server
    settings = Settings(base_url=f"http://127.0.0.1:{port}{path}", model="test", vision_enabled=False)
    result = Translator(settings).translate([Block("a", 0, (0, 0, 100, 50), "Attention")])
    assert result == {"a": "注意力机制"}
    assert calls[0][0].endswith("/chat/completions")
    assert calls[0][1]["stream"] is True


def test_invalid_json_is_repaired_automatically(monkeypatch):
    settings = Settings(base_url="http://127.0.0.1:1234", model="test")
    translator = Translator(settings)
    answers = iter(['{"translations":[]}', '{"translations":[{"id":"a","text":"注意力"}]}'])
    monkeypatch.setattr(translator, "_openai", lambda *args: next(answers))
    result = translator.translate([Block("a", 0, (0, 0, 100, 50), "Attention")])
    assert result == {"a": "注意力"}


def test_vision_coordinate_validation(monkeypatch):
    import pymupdf as fitz
    from paperloom.intelligence import analyze_page
    from paperloom.models import PageResult
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        translator = Translator(Settings(base_url="http://127.0.0.1:1234", model="test"))
        bad = {"regions": [{"bbox": [-10, 0, 40, 20], "source": "Label", "translation": "标签"}], "formulas": []}
        monkeypatch.setattr(translator, "request_json", lambda *args: bad)
        with pytest.raises(TranslationError):
            analyze_page(page, PageResult(0), translator)
