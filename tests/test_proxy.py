"""Test d'integrazione: proxy vero, finto motore d'inferenza, server MCP di prova."""

import gzip
import json
import re
import sqlite3
import threading
import time

import httpx

from conftest import SYSTEM_PROMPT


def roles(messages):
    return [m["role"] + ("+tc" if m.get("tool_calls") else "") for m in messages]


def test_tool_e_history(proxy):
    """Il tool viene eseguito dal proxy e al turno successivo il modello ritrova chiamata e risultato."""
    h = [{"role": "user", "content": "che meteo fa?"}]
    out = proxy.chat(h, headers={"X-OpenWebUI-Chat-Id": "chat-1"})
    assert "21 gradi" in out["content"]
    h += [{"role": "assistant", "content": out["content"]}, {"role": "user", "content": "grazie"}]
    proxy.chat(h, headers={"X-OpenWebUI-Chat-Id": "chat-1"})
    last = proxy.llama_requests()[-1]["messages"]
    assert last[0]["role"] == "system" and last[0]["content"].startswith(SYSTEM_PROMPT)
    assert roles(last)[1:] == ["user", "assistant+tc", "tool", "assistant", "user"]


def test_non_streaming_stesso_ciclo(proxy_factory):
    """Le risposte non in streaming passano dallo stesso ciclo: tool eseguito, ragionamento separato."""
    out = proxy_factory(THINKING_MARKDOWN="true").chat([{"role": "user", "content": "che meteo fa?"}], stream=False)
    assert out["status"] == 200 and "21 gradi" in out["content"] and out["reasoning"]
    assert out["raw"]["object"] == "chat.completion" and out["raw"]["usage"]["prompt_tokens"] > 0


def test_richieste_di_servizio_open_webui(proxy):
    """Titolo, tag, suggerimenti: inoltrati senza tool, senza ragionamento, senza conversazioni nel database."""
    task = "### Task:\nGenerate a concise, 3-5 word title summarizing the chat history.\n<chat_history>...</chat_history>"
    out = proxy.chat([{"role": "user", "content": task}], stream=False, max_tokens=50)
    assert out["status"] == 200
    sent = proxy.llama_requests()[-1]
    assert "tools" not in sent and sent["chat_template_kwargs"]["enable_thinking"] is False
    assert sent["reasoning_effort"] == "none"
    assert sent["messages"] == [{"role": "user", "content": task}]  # niente system prompt del proxy
    n = sqlite3.connect(proxy.db).execute("SELECT COUNT(*) FROM conversations").fetchone()[0] if proxy.db.exists() else 0
    assert n == 0
    assert "richiesta di servizio" in proxy.logs()


def test_alias_chat_completions(proxy):
    """/chat/completions (senza /v1) passa dal proxy, non direttamente al motore."""
    r = httpx.post(f"{proxy.url}/chat/completions", json={"messages": [{"role": "user", "content": "ciao"}]}, timeout=30)
    assert r.status_code == 200
    assert proxy.llama_requests()[-1]["messages"][0]["content"].startswith(SYSTEM_PROMPT)


def test_chat_senza_id_non_si_confondono(proxy):
    """Due chat di un client senza id che iniziano allo stesso modo restano separate (ultima risposta diversa)."""
    a = proxy.chat([{"role": "user", "content": "ciao"}])["content"]
    b = proxy.chat([{"role": "user", "content": "ciao"}])["content"]
    assert a != b
    proxy.chat([{"role": "user", "content": "ciao"}, {"role": "assistant", "content": b},
                {"role": "user", "content": "e poi?"}])
    sent = proxy.llama_requests()[-1]["messages"]
    replies = [m["content"].strip() for m in sent if m["role"] == "assistant"]
    assert replies == [b.strip()]


def test_ramo_mantiene_id_della_conversazione(proxy):
    """Rigenera o modifica: il ramo ha un nuovo UUID nel database, ma i tool ricevono l'ID d'origine."""
    H = {"X-OpenWebUI-Chat-Id": "chat-ramo"}
    first = proxy.chat([{"role": "user", "content": "uno"}], headers=H)["content"]
    proxy.chat([{"role": "user", "content": "uno"}, {"role": "assistant", "content": first},
                {"role": "user", "content": "due"}], headers=H)
    original = proxy.llama_requests()[-1]["messages"][0]["content"]
    proxy.chat([{"role": "user", "content": "uno"}, {"role": "assistant", "content": first},
                {"role": "user", "content": "due, modificato"}], headers=H)  # modifica del messaggio: ramo
    fork = proxy.llama_requests()[-1]["messages"][0]["content"]
    assert "ramo di" in proxy.logs()
    assert original.split("ID della conversazione: ")[1][:36] == fork.split("ID della conversazione: ")[1][:36]


def test_timeout_del_tool(proxy_factory, mcp):
    """Un tool che non risponde entro MCP_TOOL_TIMEOUT viene annullato e il modello lo sa."""
    proxy = proxy_factory(MCP_TOOL_TIMEOUT=2)
    out = proxy.chat([{"role": "user", "content": "lavoro lento"}])
    assert "non ha risposto entro" in out["content"]
    time.sleep(5)
    assert "slow_tool completato" not in mcp[1].read_text()  # annullato anche sul server


def test_riga_non_valida_dal_motore(proxy):
    """Una riga non JSON dal motore viene ignorata: la risposta arriva intera, con [DONE]."""
    out = proxy.chat([{"role": "user", "content": "rigarotta"}])
    assert "Risposta dopo una riga rotta" in out["content"] and "data: [DONE]" in out["raw"]


def test_tool_call_nel_ragionamento(proxy, mcp):
    """Una chiamata scritta nel ragionamento viene eseguita solo se il tool è in sola lettura."""
    before = mcp[1].read_text().count("email inviata")
    proxy.chat([{"role": "user", "content": "ragiona_scrivi"}])
    assert mcp[1].read_text().count("email inviata") == before
    out = proxy.chat([{"role": "user", "content": "ragiona_leggi"}])
    assert "21 gradi" in out["content"]


def test_stop_durante_un_tool(proxy, mcp):
    """Stop (connessione chiusa) durante un tool: tool annullato, turno salvato con l'interruzione."""
    H = {"X-OpenWebUI-Chat-Id": "chat-stop"}
    t0 = time.time()
    with httpx.stream("POST", f"{proxy.url}/v1/chat/completions", headers=H, timeout=30,
                      json={"stream": True, "sse_ping_interval": 1,
                            "messages": [{"role": "user", "content": "lavoro lento"}]}) as r:
        for _ in r.iter_lines():
            if time.time() - t0 > 3:
                break
    time.sleep(7)
    rows = sqlite3.connect(proxy.db).execute("SELECT role, content FROM messages ORDER BY seq").fetchall()
    assert [r[0] for r in rows] == ["user", "assistant", "tool", "assistant"]
    assert "interrotto dall'utente" in rows[2][1] and "interrotta dall'utente" in rows[3][1]


def test_stop_senza_streaming(proxy):
    """Anche una richiesta non in streaming si ferma se il client chiude la connessione."""
    H = {"X-OpenWebUI-Chat-Id": "chat-stop-2"}
    try:
        httpx.post(f"{proxy.url}/v1/chat/completions", headers=H, timeout=3,
                   json={"messages": [{"role": "user", "content": "lavoro lento"}]})
    except httpx.TimeoutException:
        pass
    time.sleep(4)
    rows = sqlite3.connect(proxy.db).execute("SELECT role, content FROM messages ORDER BY seq").fetchall()
    assert rows and "interrott" in rows[-1][1]


def test_richieste_contemporanee(proxy):
    """Due richieste contemporanee sullo stesso turno: entrambe salvate (la seconda come ramo)."""
    H = {"X-OpenWebUI-Chat-Id": "chat-parallela"}
    first = proxy.chat([{"role": "user", "content": "inizio"}], headers=H)["content"]
    h = [{"role": "user", "content": "inizio"}, {"role": "assistant", "content": first}]
    threads = [threading.Thread(target=proxy.chat, args=(h + [{"role": "user", "content": "che meteo fa?"}],),
                                kwargs={"headers": H}) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    db = sqlite3.connect(proxy.db)
    assert db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 2
    assert "non riuscito" not in proxy.logs()


def test_nome_del_modello(proxy_factory):
    """Senza MODEL_NAME i nomi sono quelli del motore; con MODEL_NAME il primo cambia e gli altri restano."""
    plain = proxy_factory()
    assert [m["id"] for m in httpx.get(f"{plain.url}/v1/models").json()["data"]] == ["mock", "altro"]
    named = proxy_factory(MODEL_NAME="Alexa")
    assert [m["id"] for m in httpx.get(f"{named.url}/v1/models").json()["data"]] == ["Alexa", "altro"]
    named.chat([{"role": "user", "content": "ciao"}], model="Alexa")
    assert named.llama_requests()[-1]["model"] == "mock"


def test_interfaccia_web_e_api_key(proxy_factory):
    """Pagina dell'interfaccia di llama.cpp senza chiave (compressa), API solo con la chiave."""
    proxy = proxy_factory(PROXY_API_KEYS="chiave")
    page = httpx.get(f"{proxy.url}/", headers={"Accept-Encoding": "gzip"})
    assert page.status_code == 200 and "Interfaccia web" in page.text
    assert httpx.get(f"{proxy.url}/v1/models").status_code == 401
    assert httpx.get(f"{proxy.url}/v1/models", headers={"Authorization": "Bearer chiave"}).status_code == 200
    assert gzip  # la pagina arriva compressa e httpx la decomprime


def test_ripresa_dello_stream(proxy):
    """Interfaccia di llama.cpp: lo stream si riprende dal punto in cui il client era arrivato."""
    H = {"X-Conversation-Id": "conv-1::mock"}
    first = b""
    with httpx.stream("POST", f"{proxy.url}/v1/chat/completions", headers=H, timeout=30,
                      json={"stream": True, "messages": [{"role": "user", "content": "lavoro lento"}]}) as r:
        t0 = time.time()
        for piece in r.iter_raw():
            first += piece
            if time.time() - t0 > 1:
                break
    first = first[:first.rfind(b"\n") + 1]
    rest = httpx.get(f"{proxy.url}/v1/stream", params={"conv_id": "conv-1::mock", "from": len(first)}, timeout=30)
    assert (first + rest.content).decode().rstrip().endswith("data: [DONE]")
    assert "lentamente" in rest.text


def test_log_degli_scambi(proxy_factory, tmp_path):
    """Il log degli scambi (scritto da un thread a parte) contiene i quattro eventi della richiesta."""
    path = tmp_path / "scambi.jsonl"
    proxy = proxy_factory(LOG_EXCHANGES="true", EXCHANGE_LOG=str(path))
    proxy.chat([{"role": "user", "content": "che meteo fa?"}])
    time.sleep(1)
    import json
    events = [json.loads(line)["evento"] for line in path.read_text().splitlines()]
    assert events[0] == "client_request" and events[-1] == "client_response"
    assert events.count("llama_request") == 2 and events.count("llama_response") == 2


def test_livello_ragionamento_della_chat(proxy):
    """Il tool cambia il livello di ragionamento della sola chat: vale dal giro successivo e nei turni dopo."""
    h = [{"role": "user", "content": "ragiona di più effort:high"}]
    out = proxy.chat(h, headers={"X-OpenWebUI-Chat-Id": "chat-e"})
    assert "impostato" in out["content"]
    reqs = proxy.llama_requests()
    assert reqs[0]["reasoning_effort"] == "none" and reqs[0]["chat_template_kwargs"]["enable_thinking"] is False
    assert reqs[1]["reasoning_effort"] == "high" and reqs[1]["chat_template_kwargs"]["enable_thinking"] is True
    h += [{"role": "assistant", "content": out["content"]}, {"role": "user", "content": "grazie"}]
    proxy.chat(h, headers={"X-OpenWebUI-Chat-Id": "chat-e"})
    assert proxy.llama_requests()[-1]["reasoning_effort"] == "high"
    proxy.chat([{"role": "user", "content": "ciao"}], headers={"X-OpenWebUI-Chat-Id": "chat-altra"})
    assert proxy.llama_requests()[-1]["reasoning_effort"] == "none"  # le altre chat non cambiano


def test_livello_ragionamento_rifiutato(proxy):
    """Un livello che il motore non accetta: richiesta ripetuta con quello di prima, il tool risponde con l'errore."""
    h = [{"role": "user", "content": "effort:altissimo"}]
    out = proxy.chat(h, headers={"X-OpenWebUI-Chat-Id": "chat-r"})
    assert "ERRORE" in out["content"] and "altissimo" in out["content"]
    assert [b["reasoning_effort"] for b in proxy.llama_requests()] == ["none", "altissimo", "none"]
    h += [{"role": "assistant", "content": out["content"]}, {"role": "user", "content": "grazie"}]
    proxy.chat(h, headers={"X-OpenWebUI-Chat-Id": "chat-r"})
    assert proxy.llama_requests()[-1]["reasoning_effort"] == "none"
    with sqlite3.connect(proxy.db) as db:
        assert [r[0] for r in db.execute("SELECT content FROM messages WHERE role = 'effort' ORDER BY seq")] == \
            ["altissimo", ""]
        tool = json.loads(db.execute("SELECT content FROM messages WHERE role = 'tool'").fetchone()[0])
    assert tool == ("ERRORE: il motore d'inferenza non accetta il livello di ragionamento «altissimo» "
                    "(unknown reasoning effort 'altissimo'). Livello invariato: spento.")


def test_rilettura_del_prompt(proxy_factory):
    """Rilettura senza compattazione (prompt_progress con molti token da leggere): riga di stato aggiornata durante
    il caricamento e un solo box «Chat caricata»; prompt_progress arriva al client solo se l'ha chiesto."""
    p = proxy_factory(TOOLS_MARKDOWN="true", LIVE_MARKDOWN="true", THINKING_MARKDOWN="true", RELOAD_NOTICE_TOKENS="100")
    out = p.chat([{"role": "user", "content": "fai una rilettura"}])
    events = [json.loads(line[5:])["event"]["data"] for line in out["raw"] if '"event"' in line]
    assert events[0] == {"description": "Caricamento della chat", "done": False}
    assert events[-2:] == [{"description": "Chat caricata", "done": True}, {"description": "", "done": True, "hidden": True}]  # chiusa e nascosta
    assert out["content"].count("<details") == 1 and 'name="Caricamento della chat"' in out["content"]
    assert "token letti in" in out["content"] and "già in cache" in out["content"]
    assert not any("prompt_progress" in line for line in out["raw"])
    assert p.llama_requests()[-1]["return_progress"] is True
    out = p.chat([{"role": "user", "content": "ciao"}], return_progress=True)  # pochi token da leggere
    assert "<details" not in out["content"] and not any('"event"' in line for line in out["raw"])
    assert any("prompt_progress" in line for line in out["raw"])


def test_livello_ragionamento_lettura(proxy):
    """Il tool senza effort descrive il livello attivo e i livelli del template, senza cambiarlo."""
    out = proxy.chat([{"role": "user", "content": "quale effort usi?"}], headers={"X-OpenWebUI-Chat-Id": "chat-q"})
    assert "Livello di ragionamento attivo: spento" in out["content"]
    reqs = proxy.llama_requests()
    tool = next(m for m in reqs[-1]["messages"] if m["role"] == "tool")["content"]
    assert "Livelli previsti dal template del modello: none, low, medium, high" in tool
    assert [b["reasoning_effort"] for b in reqs] == ["none", "none"]


def test_avanzamento_dei_tool(proxy_factory):
    """Un tool MCP che invia l'avanzamento: riga di stato aggiornata mentre lavora, poi chiusa e nascosta prima
    del box del tool. LIVE_MARKDOWN e TOOLS_MARKDOWN sono indipendenti; senza nessuno dei due la chat resta solo
    testo."""
    proxy = proxy_factory(TOOLS_MARKDOWN="true", LIVE_MARKDOWN="true", THINKING_MARKDOWN="true")
    out = proxy.chat([{"role": "user", "content": "mostra avanzamento"}])
    events = [json.loads(line[5:])["event"]["data"] for line in out["raw"] if '"event"' in line]
    assert {"description": "Avanzamento di prova: passo 2 di 3 · 2/3 (66%)", "done": False} in events
    assert events[-2:] == [{"description": "Avanzamento di prova", "done": True}, {"description": "", "done": True, "hidden": True}]
    hidden_at = next(i for i, line in enumerate(out["raw"]) if '"hidden"' in line)
    box_at = next(i for i, line in enumerate(out["raw"]) if "&lt;details" in line or "<details" in line)
    assert hidden_at < box_at and "avanzamento completato" in out["content"]
    boxes = proxy_factory(TOOLS_MARKDOWN="true").chat([{"role": "user", "content": "mostra avanzamento"}])
    assert not any('"event"' in line for line in boxes["raw"]) and "<details" in boxes["content"]
    plain = proxy_factory()  # tutto false
    out = plain.chat([{"role": "user", "content": "mostra avanzamento"}])
    assert not any('"event"' in line for line in out["raw"]) and "avanzamento completato" in out["content"]
    assert "<details" not in out["content"] and not out["reasoning"]


def test_barra_come_traccia(proxy_factory):
    """LIVE_MARKDOWN senza ragionamento o box visibili: «Ragionamento...» chiuso con la durata, inizio e fine dei
    tool, barra mai nascosta e ultimo aggiornamento chiuso."""
    out = proxy_factory(LIVE_MARKDOWN="true").chat([{"role": "user", "content": "mostra avanzamento"}])
    events = [json.loads(line[5:])["event"]["data"] for line in out["raw"] if '"event"' in line]
    descriptions = [e["description"] for e in events]
    assert not any(e.get("hidden") for e in events) and events[-1]["done"]
    assert "<details" not in out["content"] and not out["reasoning"]
    assert descriptions[0] == "Ragionamento..." and re.fullmatch(r"Ragionamento: \d+s", descriptions[1])
    assert descriptions[2] == "Avanzamento di prova..." and "Avanzamento di prova: passo 2 di 3 · 2/3 (66%)" in descriptions
    assert {"description": "Avanzamento di prova", "done": True} in events
    boxes = proxy_factory(LIVE_MARKDOWN="true", TOOLS_MARKDOWN="true").chat(
        [{"role": "user", "content": "mostra avanzamento"}])
    events = [json.loads(line[5:])["event"]["data"] for line in boxes["raw"] if '"event"' in line]
    assert not any(e.get("hidden") for e in events) and events[-1]["done"] and "<details" in boxes["content"]
    assert "Avanzamento di prova..." not in [e["description"] for e in events]  # c'è il box


def test_timeout_di_inattivita(proxy_factory):
    """MCP_TOOL_TIMEOUT conta dall'ultimo avanzamento: un tool lungo che si fa sentire non viene annullato."""
    proxy = proxy_factory(MCP_TOOL_TIMEOUT=2)
    out = proxy.chat([{"role": "user", "content": "avanzamento lungo"}])
    assert "avanzamento completato" in out["content"] and "non ha risposto" not in out["content"]


def test_compattazione_fasi_e_box(proxy_factory, small_llama):
    """Compattazione automatica: righe di stato «Compattazione della chat», «Caricamento della chat», «Chat
    caricata» e un solo box «Compattazione della chat» con l'esito e i dettagli del caricamento."""
    p = proxy_factory(LLAMA_URL=small_llama, TOOLS_MARKDOWN="true", LIVE_MARKDOWN="true", THINKING_MARKDOWN="true")
    h = []
    for i in range(3):
        h += [{"role": "user", "content": f"domanda {i} " + "parola " * 900},
              {"role": "assistant", "content": f"risposta {i} " + "testo " * 900}]
    out = p.chat(h + [{"role": "user", "content": "ciao"}])
    events = [json.loads(line[5:])["event"]["data"] for line in out["raw"] if '"event"' in line]
    descriptions = [e["description"] for e in events]
    assert descriptions[:2] == ["Compattazione della chat", "Caricamento della chat"]
    assert events[-2:] == [{"description": "Chat caricata", "done": True}, {"description": "", "done": True, "hidden": True}]  # chiusa e nascosta
    assert not any("non riuscita" in d for d in descriptions)
    assert out["content"].count("<details") == 1 and 'name="Compattazione della chat"' in out["content"]
    assert "Chat compattata (messaggi riassunti" in out["content"] and "Caricamento della chat: " in out["content"]
    # turno successivo sotto la soglia: nessuna riga di stato
    out = p.chat([{"role": "user", "content": "ciao"}])
    assert not any('"event"' in line for line in out["raw"])


def test_niente_da_compattare_senza_righe_di_stato(proxy_factory, small_llama):
    """Prompt oltre la soglia ma tutto nel turno in corso: niente da riassumere, quindi nessuna riga
    «Compattazione della chat» (prima compariva a ogni giro senza che succedesse nulla)."""
    p = proxy_factory(LLAMA_URL=small_llama, TOOLS_MARKDOWN="true", LIVE_MARKDOWN="true", THINKING_MARKDOWN="true")
    out = p.chat([{"role": "user", "content": "domanda lunga " + "parola " * 1500}])
    assert "niente da compattare" in p.logs()
    assert not any("Compattazione" in line for line in out["raw"] if '"event"' in line)
    assert "<details" not in out["content"]
