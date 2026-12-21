"""Test delle singole parti (senza processi): database history, compattazione, configurazione."""

import json
import os
import subprocess
import sys

import pytest

os.environ.setdefault("LLAMA_URL", "http://127.0.0.1:9")

from conftest import ROOT  # noqa: E402
from compact_tool import Compactor, MEDIA_TOKENS  # noqa: E402
from history import HistoryDB  # noqa: E402


def key(m):
    return m["content"]


def test_salvataggio_contemporaneo_diventa_ramo(tmp_path):
    """Due sessioni aperte sullo stesso turno: la seconda a salvare diventa un ramo, nessuna va persa."""
    db = HistoryDB(str(tmp_path / "h.db"), 0, key)
    s = db.open(["ciao"], [], {"role": "user", "content": "ciao"}, "chat")
    s.add({"role": "assistant", "content": "risposta"})
    db.save(s)
    a = db.open(["ciao", "uno"], [{"role": "user", "content": "ciao"}, {"role": "assistant", "content": "risposta"}],
                {"role": "user", "content": "uno"}, "chat")
    b = db.open(["ciao", "uno"], [{"role": "user", "content": "ciao"}, {"role": "assistant", "content": "risposta"}],
                {"role": "user", "content": "uno"}, "chat")
    a.add({"role": "assistant", "content": "A"})
    b.add({"role": "assistant", "content": "B"})
    db.save(a)
    db.save(b)
    assert a.conv_id != b.conv_id and b.fork_from == (a.conv_id, a.turn - 1)
    assert db.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 2
    seqs = [r[0] for r in db.db.execute("SELECT seq FROM messages WHERE conversation_id = ? ORDER BY seq", (b.conv_id,))]
    assert seqs == list(range(len(seqs)))  # numeri assegnati al salvataggio, senza buchi né doppioni


def test_ramo_mantiene_id_origine(tmp_path):
    db = HistoryDB(str(tmp_path / "h.db"), 0, key)
    s = db.open(["a"], [], {"role": "user", "content": "a"}, "chat")
    s.add({"role": "assistant", "content": "x"})
    db.save(s)
    t = db.open(["a", "b"], [{"role": "user", "content": "a"}], {"role": "user", "content": "b"}, "chat")
    t.add({"role": "assistant", "content": "y"})
    db.save(t)
    fork = db.open(["a", "c"], [{"role": "user", "content": "a"}], {"role": "user", "content": "c"}, "chat")
    assert fork.conv_id != s.conv_id and fork.root_id == s.conv_id


def test_pulizia(tmp_path):
    db = HistoryDB(str(tmp_path / "h.db"), 0, key)
    s = db.open(["a"], [], {"role": "user", "content": "a"}, None)
    db.save(s)
    db.db.execute("UPDATE conversations SET updated_at = 0")
    assert db.purge(1) == 1
    assert db.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_riassunto_dopo_il_system_prompt():
    """Il riassunto non tocca il system prompt (che resta in cache): è un messaggio subito dopo."""
    c = Compactor(None)
    head = [{"role": "system", "content": "prompt"}]
    tail = [{"role": "assistant", "content": "ok"}]
    out = c.build(head, "riassunto", tail)
    assert out[0] == head[0] and out[1]["role"] == "user" and "riassunto" in out[1]["content"] and out[2] == tail[0]


def test_stima_con_immagini():
    """Nella stima un'immagine in base64 vale MEDIA_TOKENS, non la lunghezza del base64."""
    image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 300000}}]}
    text, media = Compactor._raw_estimate({"messages": [image]})
    assert media == 1 and text < 200
    assert MEDIA_TOKENS > 0


def test_configurazione_non_valida():
    """Un valore non valido ferma l'avvio con un messaggio che nomina la variabile."""
    env = {**os.environ, "LLAMA_URL": "http://x:1", "COMPACT_THRESHOLD": "molto", "MAX_TOOL_ROUNDS": "-3"}
    r = subprocess.run([sys.executable, "-c", "import config"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "COMPACT_THRESHOLD" in r.stderr and "MAX_TOOL_ROUNDS" in r.stderr


def test_llama_url_obbligatoria():
    env = {k: v for k, v in os.environ.items() if k != "LLAMA_URL"}
    r = subprocess.run([sys.executable, "-c", "import config"], cwd=ROOT, env={**env, "LLAMA_URL": ""},
                       capture_output=True, text=True)
    assert r.returncode != 0 and "LLAMA_URL" in r.stderr


@pytest.mark.parametrize("text,expected", [
    ("### Task:\nGenerate a concise title", True),
    ("Your task is to reflect the speaker's likely facial expression through a fitting emoji.", True),
    ("Ciao, come stai?", False),
])
def test_riconoscimento_richieste_di_servizio(text, expected):
    import proxy
    assert proxy.is_service_task({"messages": [{"role": "user", "content": text}]}) is expected
    # con una conversazione già avviata non è una richiesta di servizio
    assert proxy.is_service_task({"messages": [{"role": "assistant", "content": "x"},
                                               {"role": "user", "content": text}]}) is False
    assert json  # usato dagli altri test


@pytest.mark.parametrize("value,expected", [("", False), ("false", False), ("none", False), ("true", True),
                                            ("auto", None), ("high", "high"), ("XHigh", "xhigh")])
def test_enable_thinking_valori(value, expected):
    env = {**os.environ, "LLAMA_URL": "http://x:1", "ENABLE_THINKING": value}
    r = subprocess.run([sys.executable, "-c", "import config; print(repr(config.ENABLE_THINKING))"], cwd=ROOT,
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == repr(expected)


def test_enable_thinking_non_valido():
    env = {**os.environ, "LLAMA_URL": "http://x:1", "ENABLE_THINKING": "molto alto"}
    r = subprocess.run([sys.executable, "-c", "import config"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "ENABLE_THINKING" in r.stderr


@pytest.mark.parametrize("setting,client,expected", [
    (False, {}, {"enable_thinking": False, "reasoning_effort": "none"}),
    ("high", {"reasoning_effort": "low"}, {"enable_thinking": True, "reasoning_effort": "high"}),
    (True, {"reasoning_effort": "none"}, {"enable_thinking": True, "reasoning_effort": None}),
    (None, {"reasoning_effort": "low"}, {"enable_thinking": None, "reasoning_effort": "low"}),
])
def test_apply_thinking(monkeypatch, setting, client, expected):
    import proxy
    monkeypatch.setattr(proxy, "ENABLE_THINKING", setting)
    body = dict(client)
    proxy.apply_thinking(body)
    assert (body.get("chat_template_kwargs") or {}).get("enable_thinking") == expected["enable_thinking"]
    assert body.get("reasoning_effort") == expected["reasoning_effort"]


@pytest.mark.parametrize("value,expected", [("off", False), ("None", False), ("on", True), ("auto", None),
                                            ("max", "max")])
def test_thinking_setting(value, expected):
    import config
    assert config.thinking_setting(value) == expected


def test_apply_thinking_riparte_dal_client():
    """A ogni giro il livello si ricalcola dai campi del client: tornando ad "auto" ritornano quelli."""
    import proxy
    client = ({"altro": 1}, "low")
    body = {}
    proxy.apply_thinking(body, "high", client)
    assert body["reasoning_effort"] == "high" and body["chat_template_kwargs"] == {"altro": 1, "enable_thinking": True}
    proxy.apply_thinking(body, None, client)
    assert body["reasoning_effort"] == "low" and body["chat_template_kwargs"] == {"altro": 1}


def test_livello_della_chat_nella_history(tmp_path):
    """Il livello scelto per la chat si salva con il turno, vale nei turni dopo e nei rami da quel punto in poi."""
    db = HistoryDB(str(tmp_path / "h.db"), 0, key)
    s = db.open(["a"], [], {"role": "user", "content": "a"}, "chat")
    s.set_effort("high")
    s.add({"role": "assistant", "content": "A"})
    db.save(s)
    first = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "A"}]
    s2 = db.open(["a", "b"], first, {"role": "user", "content": "b"}, "chat")
    assert s2.effort == "high" and [m["role"] for m in s2.conv] == ["user", "assistant", "user"]
    s2.set_effort(False)
    s2.add({"role": "assistant", "content": "B"})
    db.save(s2)
    s3 = db.open(["a", "b", "c"], first + [{"role": "user", "content": "b"}, {"role": "assistant", "content": "B"}],
                 {"role": "user", "content": "c"}, "chat")
    assert s3.effort is False
    fork = db.open(["a", "x"], first, {"role": "user", "content": "x"}, "chat")  # modifica del secondo messaggio
    assert fork.fork_from and fork.effort == "high"


def test_livelli_nel_template():
    import proxy
    assert proxy.efforts_in_template("{%- set effort = reasoning_effort if reasoning_effort is not none else 'high' -%}"
                                     "{%- if reasoning_effort not in ('xhigh', 'high', 'low', 'off') -%}") == \
        (["xhigh", "high", "low", "off"], "high")
    assert proxy.efforts_in_template("{%- if reasoning_effort is not defined %}{%- set reasoning_effort = 'medium' %}") == \
        ([], "medium")
    assert proxy.efforts_in_template("") == ([], None)


def test_caricamento_chat():
    """Riga di stato «Caricamento della chat: 22% (45s / 3m 25s)» e dettagli del box di fine caricamento."""
    import proxy
    r = proxy.Reload(5000, compacted=True)
    assert r.label(3) == "Caricamento della chat: 0% (3s)"
    r.update({"total": 42000, "cache": 2000, "processed": 10800})
    assert r.tokens == 40000 and r.percent() == 22
    assert r.label(45) == "Caricamento della chat: 22% (45s / 3m 25s)"
    assert r.final_label() == "Chat caricata"
    assert r.details(130) == ("Caricamento della chat: 40.000 token letti in 2m 10s, 308 token/s. Prompt di 42.000 token, "
                              "2.000 già in cache.")
    assert proxy.duration(3725) == "1h 2m"
    assert r.due(100.0) and not r.due(101.0)  # al massimo ogni 2 secondi
    box = proxy.Reload(5000, compacted=True, compaction={"compacted": True, "summarized": 40, "before": 90000, "after": 5000, "n_ctx": 100000}).box(10)
    assert 'name="Compattazione della chat"' in box and "circa 5.000 token letti" in box


def test_taglio_conta_il_ragionamento():
    """Nella scelta del taglio conta anche il ragionamento rimandato al motore: con ragionamenti lunghi si tengono
    meno messaggi recenti (prima si contava solo il testo visibile)."""
    import asyncio
    c = Compactor(None)
    c._tokenize_ok = False  # stima dai caratteri, senza motore
    conv = []
    for i in range(6):
        conv += [{"role": "user", "content": f"domanda {i}"},
                 {"role": "assistant", "content": f"risposta {i}", "reasoning_content": "pensiero " * 300}]
    plain = [{k: v for k, v in m.items() if k != "reasoning_content"} for m in conv]
    with_reasoning = asyncio.run(c._choose_boundary(conv, 0, 2500, None))
    without = asyncio.run(c._choose_boundary(plain, 0, 2500, None))
    assert without == 0 and with_reasoning >= 6  # il budget basta per tutto il testo, non per i ragionamenti
