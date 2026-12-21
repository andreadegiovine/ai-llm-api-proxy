"""
compact_tool.py - compattazione della memoria per il proxy llama.cpp.

- Legge n_ctx da llama-server a runtime (GET /props, fallback GET /slots), con cache a tempo:
  se cambi modello o contesto non serve riavviare il proxy.
- Conta i token del prompt (POST /v1/chat/completions/input_tokens, fallback
  /apply-template + /tokenize, fallback stima sui caratteri).
- Quando il prompt si avvicina al contesto massimo, chiede allo stesso modello di
  riassumere i messaggi più vecchi e li sostituisce con il riassunto.
- Espone il tool "compact_memory", che il modello può chiamare di sua iniziativa.
- Tiene in cache i riassunti per prefisso di conversazione. I client reinviano tutta la
  cronologia a ogni turno: senza cache il riassunto verrebbe ricalcolato ogni volta.
"""

import contextlib
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict

import httpx

import config

log = logging.getLogger("compact")

THRESHOLD = config.COMPACT_THRESHOLD        # compatta oltre questa frazione di n_ctx
TARGET = config.COMPACT_TARGET              # dopo la compattazione resta sotto questa frazione
SUMMARY_TOKENS = config.COMPACT_SUMMARY_TOKENS  # lunghezza massima del riassunto
RESERVE_TOKENS = config.COMPACT_RESERVE_TOKENS  # spazio riservato alla risposta
# Limite ai risultati dei tool: None ("auto") = lo spazio libero nel contesto (vedi cap_tool_results),
# un numero = frazione fissa di n_ctx per ogni risultato, 0 = nessun limite
TOOL_RESULT_RATIO = config.MAX_TOOL_RESULT_RATIO
MEDIA_TOKENS = 1024  # stima dei token di un'immagine o di un audio dei tool
TRUNCATED_NOTE = ": il risultato supera lo spazio disponibile nel contesto del modello"
DEFAULT_N_CTX = config.DEFAULT_N_CTX  # usato solo se il motore non comunica n_ctx
N_CTX_TTL = config.N_CTX_TTL          # secondi di cache di n_ctx
CACHE_SIZE = config.COMPACT_CACHE_SIZE

TOOL_NAME = "compact_memory"
TOOL_TITLE = "Compattazione della chat"  # nome mostrato in chat (box del tool)

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Compatta la memoria della conversazione: riassume i messaggi più vecchi per liberare "
            "spazio nel contesto. Usalo quando la conversazione è molto lunga, quando i risultati "
            "dei tool occupano molto spazio, o quando l'utente chiede di fare spazio/ripartire "
            "mantenendo il filo del discorso."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "focus": {
                    "type": "string",
                    "description": "Informazioni da conservare con priorità nel riassunto (opzionale).",
                }
            },
        },
    },
}

CONTEXT_TOOL_NAME = "context_status"
CONTEXT_TOOL_TITLE = "Stato del contesto"

CONTEXT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": CONTEXT_TOOL_NAME,
        "description": (
            "Restituisce lo stato attuale del contesto (memoria di lavoro) della conversazione: token usati, "
            "contesto massimo, spazio libero, soglia della compattazione automatica e se una parte della "
            "conversazione è già stata riassunta. Usalo quando l'utente chiede quanta memoria o contesto resta, "
            "oppure prima di operazioni che produrranno risultati molto grandi."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}

SUMMARY_PROMPT = """Sei il modulo di compattazione della memoria di un assistente.
Ricevi un eventuale riassunto precedente e una porzione di conversazione.
Produci UN SOLO riassunto aggiornato che sostituirà quei messaggi.

Conserva:
- obiettivi, richieste e preferenze dell'utente;
- decisioni prese e motivazioni;
- fatti concreti: nomi, numeri, date, percorsi, comandi, configurazioni, codice rilevante;
- risultati importanti dei tool;
- questioni aperte e l'ULTIMA richiesta dell'utente ancora da soddisfare (indicala esplicitamente).

Elimina convenevoli e ripetizioni. Usa elenchi puntati e la lingua della conversazione.
Rispondi SOLO con il riassunto, senza introduzioni."""

SUMMARY_HEADER = ("[Messaggio automatico del proxy] Riassunto della parte precedente della conversazione "
                  "(memoria compattata): sostituisce i messaggi che non vedi più.")
# Immagini e audio in base64: nella stima dei token contano MEDIA_TOKENS, non la lunghezza del testo
_DATA_URL_RE = re.compile(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]+")
_AUDIO_DATA_RE = re.compile(r'"data": "[A-Za-z0-9+/=]{200,}"')
LABELS = {"user": "UTENTE", "assistant": "ASSISTENTE", "tool": "RISULTATO TOOL", "system": "SISTEMA"}


def msg_text(m: dict) -> str:
    """Testo di un messaggio OpenAI (gestisce content a parti e tool_calls)."""
    c = m.get("content")
    if isinstance(c, list):
        c = "\n".join(
            p.get("text", "") if p.get("type") == "text" else f"[{p.get('type', 'allegato')}]" for p in c
        )
    text = c or ""
    for tc in m.get("tool_calls") or []:
        f = tc.get("function") or {}
        text += f"\n[chiamata tool {f.get('name')}({f.get('arguments')})]"
    return text


def _prefix_hashes(conv: list[dict]) -> list[str]:
    """out[i] = hash dei messaggi conv[0..i]. Considera solo ruolo e testo (gli id cambiano)."""
    h, out = hashlib.sha256(), []
    for m in conv:
        h.update(json.dumps([m.get("role"), msg_text(m).strip()], ensure_ascii=False).encode())
        h.update(b"\x00")
        out.append(h.copy().hexdigest())
    return out


def _truncate(text: str, max_chars: int, note: str = "") -> str:
    """Tiene l'inizio e la fine del testo, togliendo la parte centrale."""
    if len(text) <= max_chars:
        return text
    half = max(max_chars, 0) // 2
    return f"{text[:half]}\n[... {len(text) - 2 * half} caratteri omessi{note} ...]\n{text[len(text) - half:]}"


def _share(sizes: list[int], budget: int) -> list[int]:
    """Divide il budget tra più risultati: quelli piccoli restano interi, i grandi si dividono il resto."""
    caps, remaining = [0] * len(sizes), budget
    order = sorted(range(len(sizes)), key=lambda i: sizes[i])
    for j, i in enumerate(order):
        caps[i] = min(sizes[i], remaining // (len(sizes) - j))
        remaining -= caps[i]
    return caps


class Compactor:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self._nctx: dict[str, tuple[int, float]] = {}
        self._summaries: OrderedDict[str, str] = OrderedDict()
        self._toklen: OrderedDict[str, int] = OrderedDict()
        self._input_tokens_ok: bool | None = None
        self._tokenize_ok: bool | None = None
        self._apply_template_ok: bool | None = None
        self._nctx_warned = False
        # Motori senza endpoint di conteggio (es. strata): i token si stimano dalla lunghezza del testo
        # (3 caratteri per token) e la stima si corregge con i token reali riportati dal motore (usage).
        self.estimate_ratio = 1.0
        self._calibrated = False
        self.estimating = False  # l'ultimo conteggio è una stima

    # ------------------------------------------------------------------ info dal server
    async def n_ctx(self, model: str | None = None) -> int:
        key = model or ""
        hit = self._nctx.get(key)
        if hit and time.time() - hit[1] < N_CTX_TTL:
            return hit[0]
        params = {"model": model} if model else None
        val = None
        try:
            r = await self.http.get("/props", params=params)
            if r.status_code == 200:
                val = (r.json().get("default_generation_settings") or {}).get("n_ctx")
            if not val:
                r = await self.http.get("/slots", params=params)
                if r.status_code == 200 and isinstance(r.json(), list) and r.json():
                    val = r.json()[0].get("n_ctx")
        except (httpx.HTTPError, ValueError) as e:
            log.warning("impossibile leggere n_ctx: %s", e)
        if not val:
            val = hit[0] if hit else DEFAULT_N_CTX
            if not hit and not self._nctx_warned:
                self._nctx_warned = True
                log.warning("il motore d'inferenza non comunica il contesto (né /props né /slots): uso "
                            "DEFAULT_N_CTX=%d. Se il contesto reale è diverso (es. strata avviato con --context 64k) "
                            "imposta DEFAULT_N_CTX, altrimenti compattazione e spazio per i risultati sono sbagliati",
                            DEFAULT_N_CTX)
        val = int(val)
        if not hit or hit[0] != val:
            log.info("n_ctx per modello '%s': %d", key or "default", val)
        self._nctx[key] = (val, time.time())
        return val

    async def tok_len(self, text: str, model: str | None = None) -> int:
        key = hashlib.sha1(text.encode()).hexdigest()
        if key in self._toklen:
            return self._toklen[key]
        n = None
        if self._tokenize_ok is not False:
            try:
                payload = {"content": text, **({"model": model} if model else {})}
                r = await self.http.post("/tokenize", json=payload)
                if r.status_code == 200:
                    n, self._tokenize_ok = len(r.json()["tokens"]), True
                elif r.status_code == 404:
                    self._tokenize_ok = False
            except (httpx.HTTPError, ValueError, KeyError):
                pass
        if n is None:  # stima: non va in cache, la correzione può cambiare
            return int((len(text) / 3 + 1) * self.estimate_ratio)
        self._toklen[key] = n
        if len(self._toklen) > 4096:
            self._toklen.popitem(last=False)
        return n

    async def count_tokens(self, messages, tools=None, model=None) -> int:
        payload = {"messages": messages, **({"tools": tools} if tools else {}), **({"model": model} if model else {})}
        self.estimating = False
        if self._input_tokens_ok is not False:
            try:
                r = await self.http.post("/v1/chat/completions/input_tokens", json=payload)
                if r.status_code == 200 and "input_tokens" in r.json():
                    self._input_tokens_ok = True
                    return int(r.json()["input_tokens"])
                if r.status_code in (404, 405):
                    self._input_tokens_ok = False
            except (httpx.HTTPError, ValueError):
                pass
        if self._apply_template_ok is not False and self._tokenize_ok is not False:
            try:
                r = await self.http.post("/apply-template", json={k: v for k, v in payload.items() if k != "tools"})
                if r.status_code == 200:
                    self._apply_template_ok = True
                    n = await self.tok_len(r.json()["prompt"], model)
                    if tools:
                        n += await self.tok_len(json.dumps(tools, ensure_ascii=False), model)
                    if self._tokenize_ok:
                        return n
                elif r.status_code in (404, 405):
                    self._apply_template_ok = False
            except (httpx.HTTPError, ValueError, KeyError):
                pass
        self.estimating = True
        text, media = self._raw_estimate(payload)
        return int(text * self.estimate_ratio) + media * MEDIA_TOKENS

    @staticmethod
    def _raw_estimate(payload) -> tuple[float, int]:
        """Stima grezza: (token del testo a 3 caratteri per token, numero di immagini e audio in base64)."""
        raw = json.dumps(payload, ensure_ascii=False)
        raw, images = _DATA_URL_RE.subn("", raw)
        raw, audios = _AUDIO_DATA_RE.subn('""', raw)
        return len(raw) / 3, images + audios

    def calibrate(self, messages, tools, model, prompt_tokens: int):
        """Corregge la stima dei token con i token reali del prompt riportati dal motore (usage.prompt_tokens),
        quando il motore non offre un endpoint per contarli (es. strata)."""
        if self._input_tokens_ok is True or self._tokenize_ok is True or not prompt_tokens:
            return
        payload = {"messages": messages, **({"tools": tools} if tools else {}), **({"model": model} if model else {})}
        raw, media = self._raw_estimate(payload)
        text_tokens = prompt_tokens - media * MEDIA_TOKENS
        if raw <= 0 or text_tokens <= 0:
            return
        ratio = min(max(text_tokens / raw, 0.2), 5.0)
        old = self.estimate_ratio
        self.estimate_ratio = ratio if not self._calibrated else 0.7 * old + 0.3 * ratio
        if not self._calibrated or abs(self.estimate_ratio - old) > 0.1 * old:
            log.info("stima dei token corretta con i token reali del motore: fattore %.2f (prompt di %d token)",
                     self.estimate_ratio, prompt_tokens)
        self._calibrated = True

    # ------------------------------------------------------------------ API usata dal proxy
    async def fit_tokens(self, text: str, max_tokens: int, model: str | None = None, note: str = "") -> str:
        """Accorcia il testo (tenendo inizio e fine) finché non supera max_tokens token reali."""
        tok = await self.tok_len(text, model)
        chars, out = len(text), text
        for _ in range(5):
            if tok <= max_tokens:
                return out
            chars = int(chars * max_tokens / tok * 0.95)
            out = _truncate(text, chars, note)
            tok = await self.tok_len(out, model)
        return out if tok <= max_tokens else _truncate(text, max_tokens // 2, note)

    async def cap_tool_results(self, texts: list[str], fixed_messages: list[dict], tools=None,
                               model: str | None = None, reserve=None, media: int = 0) -> list[str]:
        """Limita i risultati dei tool di un giro secondo MAX_TOOL_RESULT_RATIO.
        auto (default): i risultati si dividono lo spazio che resta sotto la soglia di compattazione dopo
        spazio per la risposta, system prompt e definizioni dei tool (fixed_messages, tools), riassunto
        massimo e immagini/audio. Al giro successivo la compattazione riassume tutto il resto e tiene interi
        la chiamata e i suoi risultati: il prompt entra nel contesto e resta spazio per la risposta."""
        if TOOL_RESULT_RATIO == 0 or not texts:
            return texts
        n_ctx = await self.n_ctx(model)
        sizes = [await self.tok_len(t, model) for t in texts]
        if TOOL_RESULT_RATIO is None:
            reserve = min(int(reserve or RESERVE_TOKENS), n_ctx // 4)
            fixed = await self.count_tokens(fixed_messages, tools, model)
            budget = (int(n_ctx * THRESHOLD) - reserve - fixed - SUMMARY_TOKENS - media * MEDIA_TOKENS
                      - 256 - 16 * len(texts))
            caps = _share(sizes, max(budget, 256))
        else:
            caps = [int(n_ctx * TOOL_RESULT_RATIO)] * len(texts)
        out = []
        for text, size, cap in zip(texts, sizes, caps):
            if size > cap:
                log.warning("risultato di un tool troncato: %d token, spazio disponibile %d (n_ctx %d)",
                            size, cap, n_ctx)
                text = await self.fit_tokens(text, cap, model, TRUNCATED_NOTE)
            out.append(text)
        return out

    async def prepare(self, messages, tools=None, model=None, reserve=None, force=False, focus=None,
                      summary=None, use_cache=True, shrink=None, on_start=None):
        """
        Ritorna (messages, info).
        1) applica il riassunto: quello passato in `summary` (es. letto dal database history),
           oppure quello in cache del prefisso più lungo già compattato (solo con use_cache=True);
        2) se il prompt supera la soglia (o force=True), riassume i messaggi vecchi.
        info["summary"] è il riassunto in vigore dopo la chiamata.
        shrink: funzione chiamata come primo passo della compattazione (es. file aperti sostituiti dal loro
        percorso, modificando i messaggi): restituisce quanti contenuti ha tolto. Se basta a scendere sotto
        la soglia, non serve nessun riassunto.
        In caso di errore restituisce i messaggi senza compattarli: la chat non si blocca.
        """
        n_ctx = await self.n_ctx(model)
        reserve = min(int(reserve or RESERVE_TOKENS), n_ctx // 4)
        limit = int(n_ctx * THRESHOLD) - reserve

        n_head = 0
        while n_head < len(messages) and messages[n_head].get("role") == "system":
            n_head += 1
        head, conv = messages[:n_head], messages[n_head:]
        hashes = _prefix_hashes(conv)

        k = 0
        for i in range(len(conv) - 1, -1, -1) if use_cache and summary is None else ():
            if hashes[i] in self._summaries:
                k, summary = i + 1, self._summaries[hashes[i]]
                self._summaries.move_to_end(hashes[i])
                break

        working = self._build(head, summary, conv[k:])
        before = await self.count_tokens(working, tools, model)
        info = {"compacted": False, "n_ctx": n_ctx, "before": before, "after": before, "summarized": 0,
                "cached_prefix": k, "summary": summary}
        if not force and before <= limit:
            return working, info

        if shrink and (detached := shrink()):
            working = self._build(head, summary, conv[k:])
            hashes = _prefix_hashes(conv)
            info["after"] = after = await self.count_tokens(working, tools, model)
            info["files_detached"] = detached
            if not force and after <= limit:
                log.info("compattazione: risultati dei tool alleggeriti, %d -> %d token (n_ctx %d) senza riassunto",
                         before, after, n_ctx)
                return working, info

        head_tokens = await self.tok_len(msg_text(head[0]), model) if head else 0
        # anche le definizioni dei tool occupano il contesto, a ogni richiesta
        tools_tokens = await self.tok_len(json.dumps(tools, ensure_ascii=False), model) if tools else 0
        tail_budget = max(int(n_ctx * TARGET) - reserve - SUMMARY_TOKENS - head_tokens - tools_tokens, 256)
        b = await self._choose_boundary(conv, k, tail_budget, model)
        if b <= k:
            log.warning("niente da compattare: i messaggi recenti da soli superano il budget (%d token)", before)
            return working, info

        if on_start:  # il riassunto inizia (es. per annunciarlo al client): solo se c'è davvero da compattare
            with contextlib.suppress(Exception):
                on_start()
        try:
            t0 = time.time()
            summary = await self._summarize(summary, conv[k:b], n_ctx, model, focus)
        except Exception as e:  # noqa: BLE001
            log.error("compattazione fallita: %s", e)
            info["error"] = str(e)
            return working, info

        if use_cache:
            self._summaries[hashes[b - 1]] = summary
            while len(self._summaries) > CACHE_SIZE:
                self._summaries.popitem(last=False)

        working = self._build(head, summary, conv[b:])
        after = await self.count_tokens(working, tools, model)
        info.update(compacted=True, after=after, summarized=b - k, summary=summary)
        log.info("memoria compattata: %d messaggi riassunti, %d -> %d token (n_ctx %d) in %.1fs",
                 b - k, before, after, n_ctx, time.time() - t0)
        return working, info

    async def context_status(self, messages, tools=None, model=None, summary=None, extra: str = "") -> str:
        """Testo per il tool context_status: occupazione del contesto per il prossimo giro."""
        n_ctx = await self.n_ctx(model)
        used = await self.count_tokens(messages, tools, model)
        threshold = int(n_ctx * THRESHOLD)
        lines = [
            f"Contesto usato: {used} token su {n_ctx} ({used * 100 / n_ctx:.0f}%), liberi {max(n_ctx - used, 0)} token.",
            f"Compattazione automatica oltre {THRESHOLD * 100:.0f}% ({threshold} token)"
            + (f": mancano {max(threshold - used, 0)} token." if config.AUTO_COMPACT
               else ": disattivata."),
            ("Parte della conversazione è già riassunta (memoria compattata)." if summary
             else "Nessuna parte della conversazione è stata ancora riassunta."),
        ]
        if extra:
            lines.append(extra)
        return "\n".join(lines)

    @staticmethod
    def describe(info: dict) -> str:
        files = info.get("files_detached") or 0
        files_text = (f"risultati dei tool alleggeriti (file sostituiti dal percorso, risultati grandi accorciati): "
                      f"{files}") if files else ""
        if info.get("error"):
            return f"Compattazione non riuscita: {info['error']}" + (f" ({files_text})." if files else "")
        if not info.get("compacted"):
            if files:
                return (f"Chat alleggerita ({files_text}): contesto da {info['before']} a {info['after']} "
                        f"token su {info['n_ctx']}.")
            return (f"Nessuna compattazione necessaria o possibile: contesto attuale {info['before']} "
                    f"token su {info['n_ctx']}.")
        return (f"Chat compattata (messaggi riassunti: {info['summarized']}"
                + (f"; {files_text}" if files else "")
                + f"): contesto da {info['before']} a {info['after']} token su {info['n_ctx']}. "
                  "Il riassunto è all'inizio della conversazione.")

    # ------------------------------------------------------------------ interni
    def build(self, head, summary, tail):
        return self._build(head, summary, tail)

    def _build(self, head, summary, tail):
        """Prompt con l'eventuale riassunto: in un messaggio subito dopo il system prompt, non dentro. Così system
        prompt e definizioni dei tool (che il template mette subito dopo) restano uguali dopo una compattazione
        e il motore d'inferenza non li rilegge."""
        if summary is None:
            return head + tail
        return head + [{"role": "user", "content": f"{SUMMARY_HEADER}\n\n{summary}"}] + tail

    async def _msg_tokens(self, m: dict, model) -> int:
        """Token che un messaggio occupa nel prompt, per la scelta del taglio: testo, chiamate ai tool,
        ragionamento (il proxy lo rimanda al motore e il template di molti modelli lo conserva, es. Qwen4) e
        allegati (MEDIA_TOKENS ciascuno). Il ragionamento non entra nei riassunti, ma nel prompt sì."""
        text = msg_text(m)
        if m.get("reasoning_content"):
            text += "\n" + str(m["reasoning_content"])
        c = m.get("content")
        media = sum(1 for p in c if isinstance(p, dict) and p.get("type") != "text") if isinstance(c, list) else 0
        return await self.tok_len(text, model) + media * MEDIA_TOKENS + 8

    async def _choose_boundary(self, conv, k, budget, model) -> int:
        """Indice b: conv[b:] resta intatto (messaggi recenti), conv[k:b] viene riassunto."""
        used, b = 0, len(conv)
        for i in range(len(conv) - 1, k - 1, -1):
            t = await self._msg_tokens(conv[i], model)
            if used + t > budget and b < len(conv):  # l'ultimo messaggio resta sempre
                break
            used, b = used + t, i
        # non separare un risultato di tool dalla chiamata che lo ha prodotto
        while k < b < len(conv) and conv[b].get("role") == "tool":
            b -= 1
        return b

    async def _summarize(self, prev, msgs, n_ctx, model, focus) -> str:
        chunk_budget = max(int(n_ctx * 0.6) - SUMMARY_TOKENS - 600, 512)
        max_chars = chunk_budget * 3
        chunks, cur, cur_tok = [], [], 0
        for m in msgs:
            label = f"{LABELS.get(m.get('role'), str(m.get('role')).upper())}: "
            line = label + _truncate(msg_text(m), max_chars)
            t = await self.tok_len(line, model)
            if t > chunk_budget:  # testo denso (JSON, codice): più token di quelli stimati dai caratteri
                line = label + await self.fit_tokens(msg_text(m), chunk_budget - 16, model)
                t = await self.tok_len(line, model)
            if cur and cur_tok + t > chunk_budget:
                chunks.append(cur)
                cur, cur_tok = [], 0
            cur.append(line)
            cur_tok += t
        if cur:
            chunks.append(cur)

        summary = prev
        for chunk in chunks:  # riassunto "a cascata": ogni blocco aggiorna il precedente
            summary = await self._summarize_chunk(summary, "\n\n".join(chunk), model, focus)
        return summary

    async def _summarize_chunk(self, prev, text, model, focus) -> str:
        user = f"RIASSUNTO PRECEDENTE:\n{prev}\n\n" if prev else ""
        user += f"MESSAGGI DA INTEGRARE:\n{text}"
        if focus:
            user += f"\n\nPRIORITÀ: conserva in particolare: {focus}"
        payload = {
            "messages": [{"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": user}],
            "max_tokens": SUMMARY_TOKENS,
            "temperature": 0.2,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},  # modelli "thinking" (es. Qwen3)
            "reasoning_effort": "none",  # llama.cpp e strata, con qualunque template
        }
        if model:
            payload["model"] = model
        r = await self.http.post("/v1/chat/completions", json=payload)
        r.raise_for_status()
        out = r.json()["choices"][0]["message"].get("content") or ""
        out = re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()
        if not out:
            raise RuntimeError("il modello ha restituito un riassunto vuoto")
        return out
