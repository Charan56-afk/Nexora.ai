import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", 8080))
OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Bypass system proxy for localhost Ollama; use default opener for cloud APIs
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _emit_ndjson_chunk(handler, content="", done=False):
    chunk = {"message": {"role": "assistant", "content": content}, "done": done}
    line = (json.dumps(chunk) + "\n").encode("utf-8")
    handler.wfile.write(line)
    handler.wfile.flush()


def _stream_gemini(handler, payload):
    messages = payload.get("messages", [])
    system_parts = []
    contents = []

    for m in messages:
        role = m.get("role", "user")
        text = m.get("content", "")
        if role == "system":
            if text:
                system_parts.append({"text": text})
            continue

        parts = []
        if text:
            parts.append({"text": text})
        for img_b64 in m.get("images", []):
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": img_b64}})
        if parts:
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})

    model_name = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:streamGenerateContent?alt=sse&key={GEMINI_API_KEY}"

    body = {
        "contents": contents,
        "generationConfig": {
            "temperature": payload.get("options", {}).get("temperature", 0.6),
            "maxOutputTokens": 2048,
        },
    }
    if system_parts:
        body["systemInstruction"] = {"parts": system_parts}

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=120) as resp:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.end_headers()

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                evt = json.loads(data_str)
                candidates = evt.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    text_out = "".join(p.get("text", "") for p in parts)
                    if text_out:
                        _emit_ndjson_chunk(handler, text_out, done=False)
            except json.JSONDecodeError:
                continue

        _emit_ndjson_chunk(handler, "", done=True)


def _stream_groq(handler, payload):
    messages = payload.get("messages", [])
    clean_msgs = []
    for m in messages:
        clean_msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})

    body = {
        "model": os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant"),
        "messages": clean_msgs,
        "stream": True,
        "temperature": payload.get("options", {}).get("temperature", 0.6),
        "max_tokens": 2048,
    }

    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {GROQ_API_KEY}",
        },
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=120) as resp:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.end_headers()

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            if not data_str:
                continue
            try:
                evt = json.loads(data_str)
                delta = evt.get("choices", [{}])[0].get("delta", {}).get("content", "")
                if delta:
                    _emit_ndjson_chunk(handler, delta, done=False)
            except json.JSONDecodeError:
                continue

        _emit_ndjson_chunk(handler, "", done=True)


class ChatHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def log_message(self, format, *args):
        pass

    def _send_json(self, status_code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/models":
            if GEMINI_API_KEY or GROQ_API_KEY:
                self._send_json(200, {"models": [{"name": "nexora-cloud", "size": 0}]})
                return
            try:
                req = urllib.request.Request(f"{OLLAMA_BASE}/api/tags", method="GET")
                with DIRECT_OPENER.open(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(
                    502,
                    {
                        "error": "Could not connect to Ollama. Make sure Ollama is running.",
                        "detail": str(exc),
                    },
                )
            return

        if self.path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        if self.path != "/api/chat":
            self._send_json(404, {"error": "Not found"})
            return

        content_length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_length)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        try:
            if GEMINI_API_KEY:
                _stream_gemini(self, payload)
                return
            if GROQ_API_KEY:
                _stream_groq(self, payload)
                return
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            self._send_json(exc.code, {"error": err_body})
            return
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._send_json(502, {"error": "Cloud engine request failed.", "detail": str(exc)})
            return

        ollama_payload = {
            "model": payload.get("model", "qwen2.5-coder:1.5b"),
            "messages": payload.get("messages", []),
            "stream": True,
            "keep_alive": payload.get("keep_alive", "15m"),
            "options": payload.get("options", {"num_ctx": 2048, "temperature": 0.6}),
        }
        if "think" in payload:
            ollama_payload["think"] = payload["think"]

        req = urllib.request.Request(
            f"{OLLAMA_BASE}/api/chat",
            data=json.dumps(ollama_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with DIRECT_OPENER.open(req, timeout=300) as resp:
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            self._send_json(exc.code, {"error": err_body})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self._send_json(
                502,
                {
                    "error": "Ollama request failed. Make sure Ollama is running.",
                    "detail": str(exc),
                },
            )


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    open_browser = "--open" in sys.argv
    local_url = f"http://127.0.0.1:{PORT}"
    lan_ip = get_local_ip()
    try:
        server = ThreadingHTTPServer((HOST, PORT), ChatHandler)
    except OSError:
        print(f"Nexora is already running at {local_url}")
        if open_browser:
            webbrowser.open(local_url)
        return

    mode = "Gemini Cloud" if GEMINI_API_KEY else ("Groq Cloud" if GROQ_API_KEY else "Local Ollama (Offline)")
    print(f"Nexora ({mode}) running at {local_url}")
    if lan_ip != "127.0.0.1":
        print(f"Phone / LAN access: http://{lan_ip}:{PORT}")
    print("Keep this window open while chatting. Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(local_url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
