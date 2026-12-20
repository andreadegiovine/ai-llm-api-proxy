"""
Finto motore d'inferenza (llama-server) per i test: risponde in base a parole chiave nell'ultimo messaggio
dell'utente e registra le richieste ricevute (GET /_log, POST /_reset).

Avvio: python tests/mock_llama.py PORTA
Variabili: MOCK_NCTX (contesto, default 100000), MOCK_STRATA=1 (come strata: niente endpoint di conteggio).
"""

import asyncio
import gzip
import itertools
import json
import os
import re
import sys

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

NCTX = int(os.getenv("MOCK_NCTX", "100000"))
STRATA = os.getenv("MOCK_STRATA") == "1"
COUNT_PATHS = ("/props", "/slots", "/tokenize", "/apply-template", "/v1/chat/completions/input_tokens")
LOG: list[dict] = []
COUNTER = itertools.count(1)
EFFORTS = (None, "none", "low", "medium", "high")  # livelli accettati (gli altri: errore 400, come strata)

app = FastAPI()


@app.middleware("http")
async def strata_mode(request: Request, call_next):
    if STRATA and request.url.path in COUNT_PATHS:
        return JSONResponse({"error": "not found"}, 404)
    return await call_next(request)


def ntok(text: str) -> int:
    return max(1, len(text) // 4)


@app.get("/_log")
def get_log():
    return LOG


@app.post("/_reset")
def reset():
    LOG.clear()
    return {}


@app.get("/props")
def props():
    return {"default_generation_settings": {"n_ctx": NCTX}, "model_alias": "mock",
            "chat_template": "{%- if reasoning_effort not in ('none', 'low', 'medium', 'high') -%}"}


@app.get("/slots")
def slots():
    return [{"n_ctx": NCTX}]


@app.post("/tokenize")
async def tokenize(r: Request):
    return {"tokens": list(range(ntok((await r.json())["content"])))}


@app.post("/apply-template")
async def apply_template(r: Request):
    return {"prompt": json.dumps((await r.json())["messages"], ensure_ascii=False)}


@app.post("/v1/chat/completions/input_tokens")
async def input_tokens(r: Request):
    b = await r.json()
    return {"input_tokens": ntok(json.dumps(b["messages"], ensure_ascii=False)) + ntok(json.dumps(b.get("tools", [])))}


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": "mock", "object": "model"}, {"id": "altro", "object": "model"}]}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def ui(r: Request):
    page = b"<html><body>Interfaccia web di llama.cpp</body></html>"
    if "gzip" in r.headers.get("accept-encoding", ""):
        return Response(gzip.compress(page), media_type="text/html", headers={"Content-Encoding": "gzip"})
    return Response(page, media_type="text/html")


def last_user_text(msgs: list[dict]) -> str:
    """Ultimo messaggio dell'utente scritto da una persona (non le note del proxy)."""
    for m in reversed(msgs):
        c = m.get("content")
        if m.get("role") == "user" and isinstance(c, str) and not c.startswith(("[Messaggio automatico", "(")):
            return c
    return ""


def decide(b: dict) -> tuple[str, str, list[tuple[str, dict]], list[str]]:
    """(ragionamento, testo, tool call, righe extra) in base all'ultimo messaggio dell'utente."""
    msgs = b["messages"]
    if str(msgs[0].get("content", "")).startswith("Sei il modulo di compattazione"):
        return "", "- riassunto della conversazione", [], []
    last, text = msgs[-1], last_user_text(msgs)
    after_tool = last.get("role") == "tool" or (last.get("role") == "user" and isinstance(last.get("content"), list))
    if b.get("tool_choice") == "none":
        return "penso", "Risposta senza strumenti.", [], []
    if after_tool:
        tool = next(m for m in reversed(msgs) if m.get("role") == "tool")
        return "penso", f"Ecco il risultato: {tool['content'][:80]}", [], []
    for word, call in (("avanzamento lungo", ("progress_tool", {"steps": 4, "pause": 1.2})),
                       ("avanzamento", ("progress_tool", {"steps": 3, "pause": 1.2})),
                       ("meteo", ("get_weather", {"city": "Roma"})), ("lento", ("slow_tool", {"seconds": 6})),
                       ("invia", ("invia_email", {"testo": "ciao"}))):
        if word in text:
            return "penso", "", [call], []
    if m := re.search(r"effort:(\w+)", text):
        return "penso", "", [("reasoning_effort", {"effort": m.group(1)})], []
    if "quale effort" in text:
        return "penso", "", [("reasoning_effort", {})], []
    if "rigarotta" in text:
        return "penso", "Risposta dopo una riga rotta.", [], ["data: {non json"]
    if "ragiona_scrivi" in text:
        return ('Potrei usare <tool_call>{"name": "invia_email", "arguments": {"testo": "x"}}</tool_call>', "Ok.",
                [], [])
    if "ragiona_leggi" in text:
        return '<tool_call>{"name": "get_weather", "arguments": {"city": "Bari"}}</tool_call>', "", [], []
    return "penso", f"Risposta {next(COUNTER)}.", [], []


@app.post("/v1/chat/completions")
async def chat(r: Request):
    b = await r.json()
    LOG.append(b)
    if b.get("reasoning_effort") not in EFFORTS:
        return JSONResponse({"error": {"code": 400, "message": f"unknown reasoning effort {b['reasoning_effort']!r}"}},
                            400)
    reasoning, text, calls, extra_lines = decide(b)
    total = ntok(json.dumps(b["messages"], ensure_ascii=False)) + ntok(json.dumps(b.get("tools", [])))
    if total > NCTX:
        return JSONResponse({"error": {"code": 400, "message": f"context exceeded {total}>{NCTX}"}}, 400)
    tcs = [{"id": f"call_{i}_{next(COUNTER)}", "type": "function",
            "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(calls)]
    usage = {"prompt_tokens": total, "completion_tokens": 5, "total_tokens": total + 5}
    finish = "tool_calls" if tcs else "stop"
    if not b.get("stream"):
        message = {"role": "assistant", "content": text or None, "reasoning_content": reasoning}
        if tcs:
            message["tool_calls"] = tcs
        return {"id": "x", "object": "chat.completion", "created": 1, "model": "mock",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": usage}

    async def gen():
        def c(delta, fin=None, **kw):
            return "data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "mock",
                                          "choices": [{"index": 0, "delta": delta, "finish_reason": fin}], **kw}) + "\n\n"
        if b.get("return_progress"):  # come llama.cpp e strata; "rilettura": niente in cache
            cache = 0 if "rilettura" in last_user_text(b["messages"]) else max(total - 20, 0)
            yield "data: " + json.dumps({"choices": [], "prompt_progress": {
                "total": total, "cache": cache, "processed": cache, "time_ms": 0}}) + "\n\n"
        yield c({"role": "assistant", "content": None})
        if reasoning:
            yield c({"reasoning_content": reasoning})
        for line in extra_lines:
            yield line + "\n\n"
        for w in text.split(" "):
            if w:
                yield c({"content": w + " "})
                await asyncio.sleep(0.01)
        for i, t in enumerate(tcs):
            yield c({"tool_calls": [{"index": i, **t}]})
        yield c({}, finish)
        yield "data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
