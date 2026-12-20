"""
Ambiente dei test: finto motore d'inferenza, server MCP di prova e proxy, avviati come processi separati.

    pip install -r requirements.txt -r requirements-dev.txt
    pytest
"""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
SYSTEM_PROMPT = "Sei un assistente di test."


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(check, timeout: float = 30, what: str = "servizio"):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if check():
                return
        except (httpx.HTTPError, OSError):
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{what} non pronto dopo {timeout} s")


def start(args: list[str], env: dict | None = None, log: Path | None = None) -> subprocess.Popen:
    out = open(log, "w") if log else subprocess.DEVNULL
    return subprocess.Popen([sys.executable, *args], cwd=ROOT, env={**os.environ, **(env or {})},
                            stdout=out, stderr=subprocess.STDOUT)


@pytest.fixture(scope="session")
def llama(tmp_path_factory):
    """Finto motore d'inferenza: URL base."""
    port = free_port()
    proc = start([str(TESTS / "mock_llama.py"), str(port)], log=tmp_path_factory.mktemp("llama") / "llama.log")
    url = f"http://127.0.0.1:{port}"
    wait_until(lambda: httpx.get(f"{url}/health").status_code == 200, what="finto motore")
    yield url
    proc.terminate()


@pytest.fixture(scope="session")
def small_llama(tmp_path_factory):
    """Finto motore con contesto piccolo (6000 token), per far scattare la compattazione: URL base."""
    port = free_port()
    proc = start([str(TESTS / "mock_llama.py"), str(port)], env={"MOCK_NCTX": "6000"},
                 log=tmp_path_factory.mktemp("small_llama") / "llama.log")
    url = f"http://127.0.0.1:{port}"
    wait_until(lambda: httpx.get(f"{url}/health").status_code == 200, what="finto motore piccolo")
    yield url
    proc.terminate()


@pytest.fixture(scope="session")
def mcp(tmp_path_factory):
    """Server MCP di prova: (URL, file di log dei tool)."""
    port, folder = free_port(), tmp_path_factory.mktemp("mcp")
    log = folder / "tools.log"
    log.write_text("")
    proc = start([str(TESTS / "mock_mcp.py"), str(port), str(log)], log=folder / "mcp.log")
    wait_until(lambda: socket.create_connection(("127.0.0.1", port), timeout=1).close() is None, what="server MCP")
    yield f"http://127.0.0.1:{port}/mcp", log
    proc.terminate()


class Proxy:
    def __init__(self, url: str, llama: str, db: Path, log: Path):
        self.url, self.llama, self.db, self.log = url, llama, db, log

    def chat(self, messages: list[dict], headers: dict | None = None, stream: bool = True, **extra) -> dict:
        """Invia una richiesta e restituisce {"content", "reasoning", "raw"} (in streaming ricomposti)."""
        body = {"messages": messages, "stream": stream, **extra}
        if not stream:
            r = httpx.post(f"{self.url}/v1/chat/completions", json=body, headers=headers, timeout=60)
            data = r.json()
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            return {"content": msg.get("content") or "", "reasoning": msg.get("reasoning_content") or "", "raw": data,
                    "status": r.status_code}
        content, reasoning, raw = [], [], []
        with httpx.stream("POST", f"{self.url}/v1/chat/completions", json=body, headers=headers, timeout=60) as r:
            for line in r.iter_lines():
                raw.append(line)
                if line.startswith("data:") and line[5:].strip() != "[DONE]":
                    for ch in json.loads(line[5:]).get("choices") or []:
                        content.append(ch["delta"].get("content") or "")
                        reasoning.append(ch["delta"].get("reasoning_content") or "")
        return {"content": "".join(content), "reasoning": "".join(reasoning), "raw": raw}

    def llama_requests(self) -> list[dict]:
        """Richieste ricevute dal finto motore (senza quelle di compattazione)."""
        return [b for b in httpx.get(f"{self.llama}/_log").json()
                if not str(b["messages"][0].get("content", "")).startswith("Sei il modulo")]

    def logs(self) -> str:
        return self.log.read_text()


@pytest.fixture
def proxy_factory(llama, mcp, tmp_path):
    """Avvia un proxy con variabili d'ambiente aggiuntive: proxy_factory(VAR="valore") -> Proxy."""
    procs = []

    def make(**env) -> Proxy:
        port = free_port()
        folder = tmp_path / f"proxy{len(procs)}"
        folder.mkdir()
        prompt = folder / "system_prompt.txt"
        prompt.write_text(SYSTEM_PROMPT)
        log = folder / "proxy.log"
        base = {"LLAMA_URL": llama, "MCP_URL": mcp[0], "PROXY_PORT": str(port), "PROXY_HOST": "127.0.0.1",
                "HISTORY_DB": str(folder / "history.db"), "SYSTEM_PROMPT_FILE": str(prompt),
                "ANNOUNCEMENTS_FILE": str(folder / "tool_announcements.json"), "PROXY_API_KEYS": ""}
        proc = start(["proxy.py"], env={**base, **{k: str(v) for k, v in env.items()}}, log=log)
        procs.append(proc)
        url = f"http://127.0.0.1:{port}"
        wait_until(lambda: "MCP connesso" in log.read_text(), what="proxy")
        httpx.post(f"{llama}/_reset")
        return Proxy(url, llama, folder / "history.db", log)

    yield make
    for proc in procs:
        proc.terminate()


@pytest.fixture
def proxy(proxy_factory):
    return proxy_factory()
