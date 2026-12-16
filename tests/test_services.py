"""Model discovery and connection probes verified against a local HTTP service."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from paperloom.models import Settings
from paperloom.providers import TranslationError
from paperloom.services import compatible_root, anthropic_root, discover_models, test_connection as probe


@pytest.fixture
def model_service():
    calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            calls.append((self.path,self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"vision-model"},{"id":"text-model"},{"id":"vision-model"}]}')
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path,body))
            assert body["max_tokens"] == 1024
            image=isinstance(body["messages"][-1]["content"],list)
            answer={"status":"ok",**({"digit":"7"} if image else {})}
            text=json.dumps(answer)
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices":[{"message":{"content":text},"finish_reason":"stop"}]}).encode())
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield server.server_port,calls
    server.shutdown();server.server_close();thread.join()


def test_discovery_uses_current_key_and_keeps_model_optional(model_service):
    port,calls=model_service
    settings=Settings(base_url=f"http://127.0.0.1:{port}/v1/chat/completions",api_key="test-key",model="")
    assert discover_models(settings)==["text-model","vision-model"]
    assert calls[0]==("/v1/models","Bearer test-key")


@pytest.mark.parametrize("vision",[False,True])
def test_connection_calls_selected_model_and_vision(model_service,vision):
    port,calls=model_service
    settings=Settings(base_url=f"http://127.0.0.1:{port}/v1",model="vision-model",vision_enabled=vision)
    assert "连接成功" in probe(settings)
    assert calls[0][1]["model"]=="vision-model"
    assert isinstance(calls[0][1]["messages"][-1]["content"],list)==vision


def test_endpoint_normalization():
    assert compatible_root("https://example.com/v1/chat/completions/")=="https://example.com/v1"
    assert anthropic_root("https://example.com/gateway/v1/messages")=="https://example.com/gateway"
