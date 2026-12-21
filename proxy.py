"""
proxy.py - proxy OpenAI-compatibile davanti a llama.cpp (o a un altro motore d'inferenza compatibile).

- sostituisce i system prompt del client con il proprio;
- espone i tool del server MCP (più compact_memory e context_status) e li esegue lato proxy, ripetendo i
  giri di tool finché il modello dà la risposta finale;
- streaming reale token per token, anche tra un giro di tool e l'altro (le risposte non in streaming
  usano lo stesso ciclo e vengono ricomposte alla fine);
- salva ogni conversazione nel database history e compatta la memoria vicino al contesto massimo;
- inoltra al motore senza modifiche le richieste di servizio di Open WebUI (titoli, tag, suggerimenti);
- se PROXY_API_KEYS è impostata, accetta solo richieste con una API key valida.

La configurazione è in config.py (variabili da .env o dall'ambiente, vedi .env.example).
Avvio: python proxy.py
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import html
import itertools
import json
import logging
import queue
import re
import threading
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import config  # legge .env e controlla le variabili: va importato prima degli altri moduli del proxy

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from mcp import ClientSession
from mcp.client.sse import sse_client
from starlette.background import BackgroundTask

try:  # mcp >= 2
    from mcp.client.streamable_http import streamable_http_client as http_transport
except ImportError:  # mcp 1.x
    from mcp.client.streamable_http import streamablehttp_client as http_transport

import compact_tool
import file_refs
import progress
from announcements import AnnounceTracker, Announcer
from compact_tool import Compactor
from history import HistoryDB, Session
from streams import StreamManager

APP_DIR = config.APP_DIR
LLAMA_URL, LLAMA_API_KEY, LLAMA_READ_TIMEOUT = config.LLAMA_URL, config.LLAMA_API_KEY, config.LLAMA_READ_TIMEOUT
MCP_URL, MCP_TRANSPORT, MCP_TOOL_TIMEOUT = config.MCP_URL, config.MCP_TRANSPORT, config.MCP_TOOL_TIMEOUT
SYSTEM_PROMPT_FILE = config.SYSTEM_PROMPT_FILE
MAX_TOOL_ROUNDS, TOOL_REPEAT_LIMIT = config.MAX_TOOL_ROUNDS, config.TOOL_REPEAT_LIMIT
THINKING_MARKDOWN, SPLIT_THINKING = config.THINKING_MARKDOWN, config.SPLIT_THINKING
THINK = THINKING_MARKDOWN and SPLIT_THINKING  # ragionamenti come blocchi <think> separati nel testo
TOOLS_MARKDOWN, LIVE_MARKDOWN = config.TOOLS_MARKDOWN, config.LIVE_MARKDOWN
# barra degli aggiornamenti sempre visibile (mai nascosta) se ragionamento o box non si vedono: resta la traccia
KEEP_BAR = not (TOOLS_MARKDOWN and THINKING_MARKDOWN)
TOOL_ANNOUNCEMENTS, PROGRESS_PHRASES = config.TOOL_ANNOUNCEMENTS, config.PROGRESS_PHRASES
MODEL_NAME = config.MODEL_NAME
THINKING_LEVEL = config.THINKING_LEVEL
AUTO_COMPACT, ENABLE_COMPACT_TOOL, ENABLE_CONTEXT_TOOL = (config.AUTO_COMPACT, config.ENABLE_COMPACT_TOOL,
                                                          config.ENABLE_CONTEXT_TOOL)
ENABLE_THINKING_TOOL = config.ENABLE_THINKING_TOOL
RELOAD_NOTICE_TOKENS = config.RELOAD_NOTICE_TOKENS
PROXY_API_KEYS = config.PROXY_API_KEYS
TIMEZONE = config.TIMEZONE
ENABLE_PROXY_FEATURES = config.ENABLE_PROXY_FEATURES
ENABLE_HISTORY, HISTORY_DB = config.ENABLE_HISTORY, config.HISTORY_DB
LOG_EXCHANGES, EXCHANGE_LOG = config.LOG_EXCHANGES, config.EXCHANGE_LOG
ANNOUNCEMENTS_FILE = config.ANNOUNCEMENTS_FILE
HISTORY_CHAT_ID_HEADER = config.HISTORY_CHAT_ID_HEADER
TOOL_IMAGES, TOOL_AUDIO = config.TOOL_IMAGES, config.TOOL_AUDIO
KEEPALIVE_SECONDS = 15  # intervallo dei keepalive SSE se il client non chiede sse_ping_interval

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("proxy")
for _noisy in ("httpx", "httpx2", "mcp"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Righe di stato scritte dal proxy: vengono rimosse dalla cronologia prima di inviarla al modello.
COMPACT_NOTICE_RE = re.compile(r"^Memoria compattata \(\d+ → \d+ token su \d+\)$")
LIMIT_NOTICE_RE = re.compile(r"^(?:Limite di \d+ giri di strumenti raggiunto|Interrotta la ripetizione di \".*\")$")
LEGACY_STATUS_RE = re.compile(r"^(?:🔧 Uso .*|🗜️ Memoria compattata.*)$")  # formato delle versioni precedenti
# Ragionamenti e box dei tool rimandati dal client dentro il testo: non devono tornare al modello
# né finire nei riassunti.
DETAILS_BLOCK_RE = re.compile(
    r"<think>.*?(?:</think>\s*|\Z)|<details\s+type=\"(?:reasoning|tool_calls)\".*?(?:</details>\s*|\Z)", re.S)


def tool_title(t) -> str:
    """Nome leggibile di un tool MCP: `title`, poi `annotations.title`, infine il nome tecnico."""
    return getattr(t, "title", None) or getattr(getattr(t, "annotations", None), "title", None) or t.name


def load_system_prompt() -> str:
    for path in (Path(SYSTEM_PROMPT_FILE), APP_DIR / "system_prompt.example.txt"):
        if path.is_file():
            if path.name == "system_prompt.example.txt":
                log.warning("%s non trovato: uso il prompt di esempio %s", SYSTEM_PROMPT_FILE, path)
            return path.read_text(encoding="utf-8").strip()
    log.warning("system prompt non trovato in %s: nessun system prompt", SYSTEM_PROMPT_FILE)
    return ""


# ====================================================================== MCP
class McpBridge:
    """Connessione persistente al server MCP, con riconnessione automatica in background."""

    def __init__(self, url: str, transport: str):
        self.url, self.transport = url, transport
        self.session: ClientSession | None = None
        self.tools: list[dict] = []
        self.names: set[str] = set()
        self.file_args: dict[str, list[str]] = {}  # tool che aprono file -> argomenti con il percorso
        self.read_only: set[str] = set()  # tool in sola lettura per il server MCP (readOnlyHint)
        self.titles: dict[str, str] = {}
        # tutti i nomi e i titoli visti: servono a riconoscere le righe "Uso ..." nella cronologia
        self.labels: set[str] = {compact_tool.TOOL_NAME, compact_tool.TOOL_TITLE,
                                 compact_tool.CONTEXT_TOOL_NAME, compact_tool.CONTEXT_TOOL_TITLE,
                                 THINKING_TOOL_NAME, THINKING_TOOL_TITLE}
        self._ready = asyncio.Event()
        self._reset = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self):
        if self.url:
            self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    async def _run(self):
        while True:
            try:
                async with AsyncExitStack() as stack:
                    if self.transport == "sse":
                        streams = await stack.enter_async_context(sse_client(self.url))
                    else:
                        streams = await stack.enter_async_context(http_transport(self.url))
                    session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    self.tools = [{
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description or "",
                            "parameters": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
                                          or {"type": "object", "properties": {}},
                        },
                    } for t in tools]
                    self.names = {t.name for t in tools}
                    self.file_args = file_tool_args(tools)
                    self.read_only = {t.name for t in tools if is_read_only(t)}
                    self.titles = {t.name: tool_title(t) for t in tools}
                    self.labels |= self.names | set(self.titles.values())
                    self.session = session
                    self._reset.clear()
                    self._ready.set()
                    log.info("MCP connesso, tool: %s", sorted(self.names))
                    announcer = state.get("announcer") if TOOL_ANNOUNCEMENTS else None
                    if announcer:  # frasi per i tool che non le hanno ancora
                        announcer.schedule(self.url, [{"name": t.name, "title": tool_title(t),
                                                       "description": t.description or ""} for t in tools])
                    await self._reset.wait()
            except asyncio.CancelledError:
                raise
            except BaseException as e:  # noqa: BLE001  (include gli ExceptionGroup di anyio)
                self.session = None
                self._ready.clear()
                log.warning("MCP non raggiungibile (%s): riprovo tra 5s", e)
                await asyncio.sleep(5)
            self.session = None
            self._ready.clear()

    async def _wait_ready(self, timeout: float = 15) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
            return self.session is not None
        except asyncio.TimeoutError:
            return False

    async def call(self, name: str, args: dict, media: "ToolMedia", on_progress=None) -> str:
        """Esegue un tool e ne restituisce il risultato come testo, intero. Immagini e audio vengono raccolti
        in `media` e nel testo restano i riferimenti ([immagine 1], [audio 1]...).
        on_progress(progress, total, message): avanzamento inviato dal tool (notifications/progress di MCP), se
        il server lo invia. MCP_TOOL_TIMEOUT è un limite di inattività: ogni avanzamento azzera il conteggio."""
        if self.session is not None and name not in self.names:
            return f"ERRORE: il tool '{name}' non esiste. Tool disponibili: {', '.join(sorted(self.names))}"
        # al primo errore si riconnette; ripete la chiamata solo per i tool in sola lettura: un tool che
        # modifica qualcosa (es. invia un'email) potrebbe essere già stato eseguito dal server
        attempts = (1, 2) if name in self.read_only else (1,)
        for attempt in attempts:
            if not await self._wait_ready():
                return "ERRORE: server MCP non disponibile."
            session = self.session
            activity = [time.monotonic()]  # ultimo segno di vita del tool (inizio o avanzamento)

            async def tool_progress(value, total=None, message=None):
                activity[0] = time.monotonic()
                if on_progress is not None:
                    try:
                        on_progress(value, total, message)
                    except Exception:  # noqa: BLE001  l'avanzamento non deve mai far fallire il tool
                        log.debug("avanzamento del tool %s non mostrato", name, exc_info=True)

            try:
                call = session.call_tool(name, args, progress_callback=tool_progress)
                res = await (idle_timeout(call, MCP_TOOL_TIMEOUT, activity) if MCP_TOOL_TIMEOUT > 0 else call)
                break
            except asyncio.TimeoutError:  # la chiamata viene annullata: il server riceve notifications/cancelled
                log.warning("tool %s annullato: nessun segno di attività per %.0f s (MCP_TOOL_TIMEOUT)", name,
                            MCP_TOOL_TIMEOUT)
                return (f"ERRORE: lo strumento {name} non ha risposto entro {MCP_TOOL_TIMEOUT:.0f} secondi (né con il "
                        "risultato né con un aggiornamento) ed è stato annullato: l'operazione potrebbe essere stata "
                        "eseguita in tutto o in parte.")
            except Exception as e:  # noqa: BLE001
                if self.session is session:
                    self.session = None
                    self._ready.clear()
                    self._reset.set()
                if attempt == attempts[-1]:
                    log.warning("chiamata MCP a %s fallita (%s)", name, e)
                    if name in self.read_only:
                        return f"ERRORE durante l'esecuzione di {name}: {e}"
                    return (f"ERRORE: connessione al server MCP persa durante l'esecuzione di {name} ({e}). "
                            "L'operazione potrebbe essere stata eseguita o no: verifica prima di ripeterla.")
                log.warning("chiamata MCP fallita (%s): mi riconnetto e riprovo (tool in sola lettura)", e)
        contents = getattr(res, "content", None) or []
        start = len(media.parts)
        parts = [media.convert(c) for c in contents]
        media.locate(start, [c.text for c in contents if getattr(c, "type", "") == "text"], parts)
        structured = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
        if not parts and structured:
            parts.append(json.dumps(structured, ensure_ascii=False))
        is_error = getattr(res, "is_error", None) or getattr(res, "isError", False)
        return ("ERRORE: " if is_error else "") + ("\n".join(parts) or "(nessun output)")


async def idle_timeout(coro, limit: float, activity: list[float]):
    """Come asyncio.wait_for, ma il limite vale dall'ultima attività (activity[0], aggiornato dall'avanzamento
    del tool) invece che dall'inizio. Allo scadere, o se chi aspetta viene annullato (Stop), la chiamata viene
    annullata."""
    task = asyncio.ensure_future(coro)
    try:
        while True:
            remaining = limit - (time.monotonic() - activity[0])
            if remaining <= 0:
                raise asyncio.TimeoutError
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


def is_read_only(t) -> bool:
    ann = getattr(t, "annotations", None)
    return bool(getattr(ann, "read_only_hint", None) or getattr(ann, "readOnlyHint", None))


def file_tool_args(tools) -> dict[str, list[str]]:
    """Tool che aprono file: in sola lettura per il server MCP e con un argomento con il percorso."""
    out = {}
    for t in tools:
        if not is_read_only(t):
            continue
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
        if args := file_refs.path_args((schema.get("properties") or {}).keys()):
            out[t.name] = args
    return out


# Audio accettati da llama.cpp (input_audio): solo wav e mp3
AUDIO_FORMATS = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/vnd.wave": "wav",
                 "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mpeg3": "mp3", "audio/x-mpeg-3": "mp3"}
TEXT_MIMES = {"application/json", "application/xml", "application/yaml", "application/x-yaml", "application/toml",
              "application/javascript", "application/x-javascript", "application/sql", "application/csv",
              "application/x-sh", "application/x-httpd-php", "application/graphql", "application/ld+json"}


def _mime(obj) -> str:
    return (getattr(obj, "mime_type", None) or getattr(obj, "mimeType", None) or "").strip().lower()


def _is_text_mime(mime: str) -> bool:
    return mime.startswith("text/") or mime in TEXT_MIMES or mime.endswith(("+json", "+xml", "+yaml"))


class ToolMedia:
    """Converte in testo il contenuto restituito dai tool MCP e raccoglie immagini e audio, che arrivano al
    modello in un messaggio subito dopo i risultati. La numerazione ([immagine 1], [audio 1]...) è unica per
    tutti i tool dello stesso giro, così corrisponde all'ordine del messaggio."""

    def __init__(self):
        self.parts: list[dict] = []  # parti OpenAI: image_url / input_audio
        self.labels: list[str] = []  # per ogni parte: "immagine 1", "audio 1"...
        self.where: list[str | None] = []  # per ogni parte: percorso o URL del file, se noto
        self.shown: list[str] = []  # immagini (data URL) da mostrare all'utente nel box del tool
        self.images = 0
        self.audios = 0

    def _image(self, data: str, mime: str, label: str, where: str | None = None) -> str:
        self.shown.append(f"data:{mime or 'image/png'};base64,{data}")  # all'utente anche con TOOL_IMAGES=false
        if not TOOL_IMAGES:
            return f"[immagine{label.replace(':', '', 1)} non mostrata al modello]"
        self.images += 1
        self.parts.append({"type": "image_url", "image_url": {"url": f"data:{mime or 'image/png'};base64,{data}"}})
        self.labels.append(f"immagine {self.images}")
        self.where.append(where)
        return f"[immagine {self.images}{label}]"

    def _audio(self, data: str, mime: str, label: str) -> str:
        fmt = AUDIO_FORMATS.get(mime)
        if not TOOL_AUDIO or not fmt:
            why = "non inviato al modello" if fmt else f"in formato {mime or 'sconosciuto'}, non supportato"
            return f"[audio{label.replace(':', '', 1)} {why}]"
        self.audios += 1
        self.parts.append({"type": "input_audio", "input_audio": {"data": data, "format": fmt}})
        self.labels.append(f"audio {self.audios}")
        self.where.append(None)
        return f"[audio {self.audios}{label}]"

    def _blob(self, uri: str, mime: str, blob: str) -> str:
        label = f": {uri}"
        if mime.startswith("image/"):
            return self._image(blob, mime, label, where=uri or None)
        if mime.startswith("audio/"):
            return self._audio(blob, mime, label)
        try:
            raw = base64.b64decode(blob)
        except (ValueError, TypeError):
            raw = None
        if raw is not None and (_is_text_mime(mime) or not mime):
            try:
                text = raw.decode("utf-8")
                if "\x00" not in text:
                    return f"[risorsa {uri}{f' ({mime})' if mime else ''}]\n{text}"
            except UnicodeDecodeError:
                pass
        size = f", {len(raw)} byte" if raw is not None else ""
        return f"[file {uri} ({mime or 'tipo sconosciuto'}{size}): il modello non può leggerne il contenuto]"

    def convert(self, c) -> str:
        kind = getattr(c, "type", "")
        if kind == "text":
            return c.text
        if kind == "image" and getattr(c, "data", None):
            return self._image(c.data, _mime(c), "")
        if kind == "audio" and getattr(c, "data", None):
            return self._audio(c.data, _mime(c), "")
        if kind == "resource" and getattr(c, "resource", None) is not None:
            r = c.resource
            uri, mime = str(getattr(r, "uri", "") or ""), _mime(r)
            if getattr(r, "text", None) is not None:
                return f"[risorsa {uri}{f' ({mime})' if mime else ''}]\n{r.text}"
            if getattr(r, "blob", None):
                return self._blob(uri, mime, r.blob)
        if kind == "resource_link":
            name = getattr(c, "title", None) or getattr(c, "name", None) or ""
            info = ", ".join(x for x in (_mime(c), f"{c.size} byte" if getattr(c, "size", None) else "") if x)
            desc = getattr(c, "description", None)
            return (f"[collegamento a risorsa: {name} {getattr(c, 'uri', '')}"
                    f"{f' ({info})' if info else ''}{f' - {desc}' if desc else ''}]")
        return f"[contenuto di tipo '{kind}' non supportato]"

    def locate(self, start: int, texts: list[str], parts: list[str]):
        """Collega al suo file l'immagine restituita da un tool: se il tool ha restituito una sola immagine
        e il testo del risultato indica un solo percorso o URL d'immagine (es. screenshot salvato nel
        workspace, immagine aperta da un URL). Nei turni successivi l'immagine viene tolta dal prompt e
        resta il percorso, da cui il modello può riaprirla. `parts` sono i testi del risultato."""
        new = [i for i in range(start, len(self.parts)) if self.parts[i]["type"] == "image_url"]
        if len(new) != 1 or self.where[new[0]]:
            return
        found = list(dict.fromkeys(image_locations("\n".join(texts))))
        if len(found) != 1:
            return
        i = new[0]
        self.where[i] = found[0]
        marker = f"[{self.labels[i]}]"
        if marker in parts:
            parts[parts.index(marker)] = f"[{self.labels[i]}: {found[0]}]"

    def message(self) -> dict | None:
        """Messaggio con immagini e audio da aggiungere dopo i risultati dei tool (come fa Open WebUI).
        Ogni contenuto è preceduto dal suo riferimento ([immagine 1: percorso], [audio 1]...)."""
        if not self.parts:
            return None
        kinds = " e ".join(k for k, n in (("immagini", self.images), ("audio", self.audios)) if n)
        returned = "restituite" if not self.audios else "restituiti"
        content = [{"type": "text", "text": f"{MEDIA_MESSAGE_PREFIX} {kinds.capitalize()} {returned} dagli strumenti "
                                            "qui sopra, nell'ordine in cui compaiono nei risultati."}]
        for part, label, where in zip(self.parts, self.labels, self.where):
            content += [{"type": "text", "text": f"[{label}{f': {where}' if where else ''}]"}, part]
        return {"role": "user", "content": content}


MEDIA_MESSAGE_PREFIX = file_refs.MEDIA_MESSAGE_PREFIX
# Percorsi e URL d'immagine nel testo dei risultati: ![...](url) oppure parole che finiscono con un'estensione
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
IMAGE_PATH_RE = re.compile(r"[^\s()\[\]<>\"'`]+\.(?:png|jpe?g|gif|webp|bmp|svg)(?=$|[\s)\]>\"'`,;:]|\.(?:\s|$))", re.I)


def image_locations(text: str) -> list[str]:
    return MD_IMAGE_RE.findall(text) + [m.group(0) for m in IMAGE_PATH_RE.finditer(MD_IMAGE_RE.sub(" ", text))]


# ====================================================================== app
state: dict = {}


@asynccontextmanager
async def lifespan(app):
    headers = {"Authorization": f"Bearer {LLAMA_API_KEY}"} if LLAMA_API_KEY else {}
    # read: secondi senza dati dal motore oltre i quali la richiesta è considerata bloccata
    timeout = httpx.Timeout(connect=10, read=LLAMA_READ_TIMEOUT, write=120, pool=None)
    async with httpx.AsyncClient(base_url=LLAMA_URL, timeout=timeout, headers=headers) as http:
        state["announcer"] = Announcer(ANNOUNCEMENTS_FILE, http)
        state["progress_phrases"] = progress.load_phrases(config.PROGRESS_PHRASES_FILE)
        mcp = McpBridge(MCP_URL, MCP_TRANSPORT)
        if ENABLE_PROXY_FEATURES:
            mcp.start()
        log.info("al client: ragionamento %s, ragionamenti separati <think> %s, markdown dei tool %s, "
                 "aggiornamenti live %s, annunci dei tool %s, frasi di attesa %s%s",
                 *("sì" if x else "no" for x in (THINKING_MARKDOWN, THINK, TOOLS_MARKDOWN, LIVE_MARKDOWN,
                                                  TOOL_ANNOUNCEMENTS, PROGRESS_PHRASES)),
                 f", modello presentato come '{MODEL_NAME}'" if MODEL_NAME else "")
        log.info("funzioni del proxy %s; log degli scambi %s", "attive" if ENABLE_PROXY_FEATURES
                 else "disattivate (inoltro puro a llama.cpp)", EXCHANGE_LOG if LOG_EXCHANGES else "disattivato")
        history, purge = None, None
        if ENABLE_HISTORY:
            try:
                history = HistoryDB(HISTORY_DB, config.HISTORY_RETENTION_DAYS, user_key)
            except Exception as e:  # noqa: BLE001  senza database il proxy funziona comunque
                log.error("database history non disponibile (%s: %s): continuo senza history", HISTORY_DB, e)
        if history is not None and config.HISTORY_RETENTION_DAYS > 0:
            purge = asyncio.create_task(purge_history(history))
        streams = StreamManager()
        streams.start()
        state.update(http=http, mcp=mcp, compactor=Compactor(http), system_prompt=load_system_prompt(),
                     history=history, streams=streams)
        yield
        if purge:
            purge.cancel()
        await streams.stop()
        await mcp.stop()
        EXCHANGE_WRITER.stop()


async def purge_history(history: HistoryDB):
    """Elimina periodicamente le conversazioni non usate da più di HISTORY_RETENTION_DAYS giorni (il servizio
    può restare acceso per mesi: la pulizia solo all'avvio non basterebbe)."""
    while True:
        await asyncio.sleep(config.HISTORY_PURGE_HOURS * 3600)
        try:
            await asyncio.to_thread(history.purge, config.HISTORY_RETENTION_DAYS)
        except Exception:  # noqa: BLE001
            log.exception("pulizia del database history non riuscita")


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


STATIC_UI_RE = re.compile(r"^/(index\.html)?$|\.(html|js|mjs|css|svg|png|jpe?g|ico|webp|gif|woff2?|ttf|map|"
                          r"webmanifest)$", re.I)


def is_static_ui(request: Request) -> bool:
    """Pagine e file statici dell'interfaccia web di llama.cpp: si caricano senza API key (come fa
    llama.cpp); la chiave si inserisce poi nelle impostazioni dell'interfaccia e vale per le API."""
    return request.method in ("GET", "HEAD") and bool(STATIC_UI_RE.search(request.url.path))


@app.middleware("http")
async def check_api_key(request: Request, call_next):
    """Con PROXY_API_KEYS impostata, accetta solo `Authorization: Bearer <key>` (o `x-api-key`)."""
    if PROXY_API_KEYS and request.url.path != "/health" and not is_static_ui(request):
        auth = request.headers.get("authorization", "")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
        if not any(hmac.compare_digest(key.encode(), k.encode()) for k in PROXY_API_KEYS):
            return JSONResponse({"error": {"message": "API key mancante o non valida",
                                           "type": "invalid_request_error", "code": 401}}, status_code=401)
    return await call_next(request)


def sse(obj) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


DONE = "data: [DONE]\n\n"


def is_status_line(line: str, phrases: set[str]) -> bool:
    line = line.strip()
    if line in phrases or line in (COMPACT_START, COMPACT_RELOAD, COMPACT_LOADED, CHAT_RELOAD, CHAT_LOADED):
        return True
    if any(line in group for group in state.get("progress_phrases", {}).values()):  # frase di attesa
        return True
    if COMPACT_NOTICE_RE.match(line) or LIMIT_NOTICE_RE.match(line) or LEGACY_STATUS_RE.match(line):
        return True
    if not (line.startswith("Uso ") and line.endswith("...")):
        return False
    label = line[4:-3]  # formato delle versioni precedenti: Uso "titolo"... (o senza virgolette)
    if len(label) >= 2 and label[0] == label[-1] == '"':
        label = label[1:-1]
    return label in state["mcp"].labels


def strip_status(text: str) -> str:
    phrases = state["announcer"].known_phrases()
    lines = text.split("\n")
    kept = [ln for ln in lines if not is_status_line(ln, phrases)]
    if len(kept) == len(lines):
        return text
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")


def clean_history(messages: list[dict]) -> list[dict]:
    """Toglie le righe di stato del proxy dai messaggi assistant che il client reinvia."""
    out = []
    for m in messages:
        if m.get("role") == "assistant" and isinstance(m.get("content"), str):
            text = TEXT_TOOL_CALL_RE.sub("", DETAILS_BLOCK_RE.sub("", m["content"]))  # niente esempi sbagliati
            m = {**m, "content": strip_status(text)}
        out.append(m)
    return out


_CONFIGURED = object()


def apply_thinking(body: dict, setting=_CONFIGURED, client: tuple | None = None):
    """Ragionamento del modello secondo `setting` (di default THINKING_LEVEL), anche se il client chiede altro:
    False lo spegne, True lo accende, un livello (es. "high") lo accende con quell'effort, None ("auto") lascia
    i campi del client. enable_thinking è letto dai template Qwen e simili; reasoning_effort è il campo con cui
    llama.cpp e strata ricevono il livello ("none" = spento con qualunque template).
    client: (chat_template_kwargs, reasoning_effort) inviati dal client, da cui ripartire: a ogni giro il livello
    può cambiare (tool "Livello ragionamento")."""
    if setting is _CONFIGURED:
        setting = THINKING_LEVEL
    if client is not None:
        kwargs, effort = client
        body.pop("chat_template_kwargs", None)
        body.pop("reasoning_effort", None)
        if kwargs:
            body["chat_template_kwargs"] = dict(kwargs)
        if effort is not None:
            body["reasoning_effort"] = effort
    if setting is None:
        return
    on = setting is not False
    body["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}), "enable_thinking": on}
    if not on:
        body["reasoning_effort"] = "none"
    elif isinstance(setting, str):
        body["reasoning_effort"] = setting
    elif body.get("reasoning_effort") == "none":
        body.pop("reasoning_effort")


def chat_thinking(session: Session) -> bool | str | None:
    """Livello di ragionamento della chat: quello scelto con il tool, altrimenti THINKING_LEVEL."""
    return THINKING_LEVEL if session.effort is None else session.effort


THINKING_TOOL_NAME = "reasoning_effort"
THINKING_TOOL_TITLE = "Livello ragionamento"
THINKING_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": THINKING_TOOL_NAME,
        "description": (
            "Legge o cambia il livello di ragionamento (reasoning effort) del modello per questa sola chat. Senza "
            "`effort` restituisce il livello attivo e le opzioni disponibili; con `effort` lo cambia, da subito e "
            "per i messaggi successivi. Cambialo solo quando l'utente lo chiede (es. «ragiona di più», «rispondi "
            "senza ragionare», «imposta l'effort a high»)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "effort": {
                    "type": "string",
                    "description": (
                        "Facoltativo, solo per cambiarlo: «spento» per non ragionare, «acceso» per il livello del "
                        "motore, un livello di effort (es. low, medium, high, xhigh, max: quelli accettati "
                        "dipendono dal modello) oppure «predefinito» per tornare all'impostazione del proxy."
                    ),
                }
            },
        },
    },
}
THINKING_RESET_WORDS = ("predefinito", "default", "auto")
THINKING_WORDS = {"spento": "false", "disattivato": "false", "acceso": "true", "attivo": "true"}


def describe_thinking(setting: bool | str | None) -> str:
    if setting is None:
        return "deciso dal motore"
    if setting is False:
        return "spento"
    if setting is True:
        return "acceso (livello del motore)"
    return f"«{setting}»"


# Livelli scritti nel template del modello (chat_template di /props, llama.cpp e strata): i motori non pubblicano
# i livelli accettati, ma molti template li elencano, es. Qwen4 «reasoning_effort not in ('xhigh', 'high', ...)»
EFFORT_LIST_RE = re.compile(r"effort\w*\s+(?:not\s+)?in\s*[(\[]([^)\]]*)[)\]]")
EFFORT_DEFAULT_RES = (re.compile(r"effort\w*\s*\|\s*default\(\s*['\"]([\w-]+)['\"]"),
                      re.compile(r"effort\s*=\s*\w*effort\w*\s+if\s+[^%}]*?\belse\s+['\"]([\w-]+)['\"]"),
                      re.compile(r"if\s+(?:not\s+\w*effort\w*\s+is\s+defined|\w*effort\w*\s+is\s+(?:not\s+defined|undefined))"
                                 r"\s*-?%}\s*{%-?\s*set\s+\w*effort\w*\s*=\s*['\"]([\w-]+)['\"]"))
TEMPLATE_TTL = 300
_template_efforts: dict = {}


def efforts_in_template(source: str) -> tuple[list[str], str | None]:
    """(livelli elencati dal template, livello predefinito del template)."""
    levels: list[str] = []
    for m in EFFORT_LIST_RE.finditer(source or ""):
        for word in re.findall(r"['\"]([\w-]+)['\"]", m.group(1)):
            if word not in levels:
                levels.append(word)
    default = next((m.group(1) for r in EFFORT_DEFAULT_RES if (m := r.search(source or ""))), None)
    return levels, default


async def template_efforts() -> tuple[list[str], str | None]:
    """Livelli del template del modello caricato, letti da /props (in cache per TEMPLATE_TTL secondi)."""
    if time.monotonic() - _template_efforts.get("at", -TEMPLATE_TTL) < TEMPLATE_TTL:
        return _template_efforts["value"]
    value: tuple[list[str], str | None] = ([], None)
    try:
        r = await state["http"].get("/props", timeout=10)
        if r.status_code == 200:
            value = efforts_in_template(str(r.json().get("chat_template") or ""))
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.debug("template del modello non disponibile: %s", e)
    _template_efforts.update(at=time.monotonic(), value=value)
    return value


async def chat_thinking_tool(session: Session, args: dict, call_id: str) -> str:
    """Tool "Livello ragionamento": con `effort` cambia il livello della chat, senza lo descrive."""
    word = str(args.get("effort") or args.get("livello") or "").strip().lower()
    if word:
        return set_chat_thinking(session, word, call_id)
    current = chat_thinking(session)
    if session.effort is not None:
        source = "scelto per questa chat"
    elif THINKING_LEVEL is not None:
        source = "impostazione del proxy, THINKING_LEVEL"
    else:
        source = "THINKING_LEVEL=auto"
    lines = [f"Livello di ragionamento attivo: {describe_thinking(current)} ({source})."]
    if session.effort is not None:
        lines.append(f"Predefinito del proxy: {describe_thinking(THINKING_LEVEL)}.")
    levels, default = await template_efforts()
    if levels:
        lines.append("Livelli previsti dal template del modello: " + ", ".join(levels)
                     + (f" (predefinito del template: {default})" if default else "")
                     + ". Il motore può accettare anche altri nomi per gli stessi livelli.")
    else:
        lines.append("Il template del modello non elenca i livelli"
                     + (f" (predefinito del template: {default})" if default else "")
                     + ": si può provare un livello (es. low, medium, high); se il motore non lo accetta, il tool "
                       "restituisce l'errore.")
    lines.append("Opzioni per cambiarlo: spento, acceso, un livello di effort, predefinito.")
    return "\n".join(lines)


def set_chat_thinking(session: Session, word: str, call_id: str) -> str:
    """Livello per la sola chat in corso, salvato nella history. Il motore lo verifica alla richiesta successiva:
    se lo rifiuta, reject_chat_thinking lo annulla."""
    if word in THINKING_RESET_WORDS:
        new = None
    else:
        try:
            new = config.thinking_setting(THINKING_WORDS.get(word, word))
        except ValueError:
            return (f"ERRORE: «{word}» non è un livello valido: usa una sola parola (es. low, medium, high), "
                    "spento, acceso o predefinito.")
    previous = session.effort
    session.set_effort(new)
    session.effort_call = (call_id, previous)
    log.info("conversazione %s: livello di ragionamento %s", session.conv_id,
             describe_thinking(new) if new is not None else "predefinito")
    if new is None:
        return f"Livello di ragionamento della chat riportato al predefinito: {describe_thinking(THINKING_LEVEL)}."
    return f"Livello di ragionamento della chat impostato: {describe_thinking(new)}. Vale da subito."


def engine_error_text(failure: str) -> str:
    """Messaggio d'errore del motore, senza l'involucro JSON ({"error": {"message": ...}})."""
    try:
        data = json.loads(failure)
        err = data.get("error", data) if isinstance(data, dict) else data
        failure = str(err.get("message") or err) if isinstance(err, dict) else str(err)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return re.sub(r"\s+", " ", failure).strip()[:300]


def thinking_rejection(session: Session, failure: str) -> dict:
    """Il motore ha rifiutato la richiesta con il livello della chat: si riprova con quello di prima (se cambiato
    in questa risposta) o con quello predefinito. Se il livello era stato appena scelto con il tool, nella
    richiesta ripetuta il risultato del tool diventa l'errore del motore, così il modello lo riferisce."""
    level = session.effort
    call_id, previous = session.effort_call or (None, None)
    used = THINKING_LEVEL if previous is None else previous
    detail = engine_error_text(failure)
    return {
        "previous": previous, "setting": used, "call_id": call_id, "level": level, "detail": detail,
        "tool_text": (f"ERRORE: il motore d'inferenza non accetta il livello di ragionamento "
                      f"{describe_thinking(level)} ({detail}). Livello invariato: {describe_thinking(used)}."),
        "notice": (f"Il motore non accetta il livello di ragionamento {describe_thinking(level)}: uso "
                   f"{describe_thinking(used)}."),
    }


def with_tool_text(messages: list[dict], call_id: str | None, text: str) -> list[dict]:
    if not call_id:
        return messages
    return [{**m, "content": text} if m.get("role") == "tool" and m.get("tool_call_id") == call_id else m
            for m in messages]


def reject_chat_thinking(session: Session, rejection: dict):
    """La richiesta ripetuta è andata a buon fine: il livello rifiutato viene annullato (anche nella history)."""
    session.set_effort(rejection["previous"])
    session.effort_call = None
    log.warning("conversazione %s: il motore non accetta il livello di ragionamento %s: %s", session.conv_id,
                describe_thinking(rejection["level"]), rejection["detail"])
    for m in session.conv:
        if m.get("role") == "tool" and m.get("tool_call_id") == rejection["call_id"]:
            m["content"] = rejection["tool_text"]


def prepare_body(raw: dict):
    body = dict(raw)
    stream = bool(body.pop("stream", False))
    include_usage = bool((body.pop("stream_options", None) or {}).get("include_usage"))

    apply_thinking(body)
    # avanzamento della lettura del prompt (prompt_progress di llama.cpp e strata): serve a riconoscere quando
    # il motore rilegge la chat; al client arriva solo se l'aveva chiesto
    body["return_progress"] = True

    # Con le funzioni attive i tool li gestisce il proxy: quelli inviati dal client (es. i tool integrati di
    # Open WebUI) vengono scartati, insieme a un eventuale tool_choice riferito a uno di essi.
    if body.pop("tools", None):
        log.debug("tool del client scartati")
    if isinstance(body.get("tool_choice"), dict):
        body.pop("tool_choice")
    server_tools = list(state["mcp"].tools)
    if ENABLE_COMPACT_TOOL:
        server_tools.append(compact_tool.TOOL_SCHEMA)
    if ENABLE_CONTEXT_TOOL:
        server_tools.append(compact_tool.CONTEXT_TOOL_SCHEMA)
    if ENABLE_THINKING_TOOL and state.get("history") is not None:  # il livello si ricorda nella history
        server_tools.append(THINKING_TOOL_SCHEMA)
    if server_tools:
        body["tools"] = server_tools
    return body, stream, include_usage


def visible_text(msg: dict) -> str:
    """Testo che l'utente vede di un messaggio già ripulito, con gli spazi normalizzati."""
    return re.sub(r"\s+", " ", compact_tool.msg_text(msg)).strip()


def user_key(msg: dict) -> str:
    """Messaggio dell'utente normalizzato, per riconoscere la conversazione: testo con gli spazi normalizzati
    più un'impronta delle parti non testuali (immagini, file)."""
    key = visible_text(msg)
    content = msg.get("content")
    if isinstance(content, list):
        other = [p for p in content if isinstance(p, dict) and p.get("type") != "text"]
        if other:
            key += "|" + hashlib.sha1(json.dumps(other, sort_keys=True).encode()).hexdigest()[:16]
    return key


def client_chat_id(req: Request) -> str | None:
    """Id della chat inviato dal client: X-OpenWebUI-Chat-Id (Open WebUI, HISTORY_CHAT_ID_HEADER) oppure
    X-Conversation-Id (interfaccia web di llama.cpp, nella forma "<chat>::<modello>")."""
    if chat_id := req.headers.get(HISTORY_CHAT_ID_HEADER):
        return chat_id
    if conv := req.headers.get(STREAM_ID_HEADER):
        return "llamacpp:" + conv.split("::", 1)[0]
    return None


async def open_session(raw_messages: list[dict], chat_id: str | None) -> Session:
    """Sessione della richiesta: la conversazione viene riconosciuta dai messaggi dell'utente (più l'id della
    chat, se il client lo invia, altrimenti l'ultima risposta rimandata) e ricostruita dal database history.
    Senza memoria solo se il database non è disponibile o se l'ultimo messaggio non è dell'utente."""
    cleaned = [m for m in clean_history(raw_messages or []) if m.get("role") not in ("system", "developer")]
    history: HistoryDB | None = state["history"]
    if history is None or not cleaned or cleaned[-1].get("role") != "user":
        return Session(None, None, 0, messages=cleaned)
    keys = [user_key(m) for m in cleaned if m.get("role") == "user"]
    last_reply = next((visible_text(m) for m in reversed(cleaned[:-1])
                       if m.get("role") == "assistant" and not m.get("tool_calls")), None)
    return await asyncio.to_thread(history.open, keys, cleaned[:-1], cleaned[-1], chat_id, last_reply)


def save_session(session: Session):
    """Salva il turno nel database history (se la sessione ne ha uno). Versione immediata: per lo Stop,
    dove un'attesa verrebbe annullata insieme alla richiesta."""
    if session.db is None or session.saved:
        return
    try:
        session.save()
    except Exception:  # noqa: BLE001  il salvataggio non deve far fallire la risposta
        log.exception("salvataggio della conversazione %s non riuscito", session.conv_id)


async def save_session_async(session: Session):
    """Salva il turno in un thread: un turno grande (immagini, risultati lunghi) non blocca le altre richieste."""
    if session.db is None or session.saved:
        return
    await asyncio.to_thread(save_session, session)


def status_line(text: str) -> str:
    return f"{text}\n\n"


WEEKDAYS = ("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica")
MONTHS = ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
          "ottobre", "novembre", "dicembre")


def start_datetime_line(ts: float) -> str:
    """Data e ora di inizio della conversazione. Restano le stesse per tutta la conversazione (e nei suoi
    rami): il system prompt non cambia e llama.cpp può riusare la parte di prompt già elaborata."""
    try:
        tz = ZoneInfo(TIMEZONE)
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    dt = datetime.fromtimestamp(ts, tz)
    offset = dt.strftime("%z")
    return (f"Data e ora di inizio della conversazione: {WEEKDAYS[dt.weekday()]} {dt.day} {MONTHS[dt.month - 1]} "
            f"{dt.year}, {dt:%H:%M} ({TIMEZONE}, UTC{offset[:3]}:{offset[3:]}). Per la data e l'ora correnti usa "
            "sempre lo strumento apposito.")


def conversation_id_line(session: Session) -> str:
    """ID della conversazione nel database history, per i tool del server MCP che lo richiedono."""
    if session.db is None or not session.conv_id:
        return ""
    # ID della conversazione d'origine: resta lo stesso nei rami (Rigenera, modifica di un messaggio), così i
    # tool che lo usano (es. cartella di lavoro) ritrovano i file della conversazione
    return (f"ID della conversazione: {session.root_id}. Usalo quando uno strumento richiede l'ID della "
            "conversazione.")


def system_messages(session: Session) -> list[dict]:
    parts = (state["system_prompt"], start_datetime_line(session.started_at), conversation_id_line(session))
    return [{"role": "system", "content": "\n\n".join(x for x in parts if x)}]


def file_args() -> dict[str, list[str]]:
    mcp = state.get("mcp")
    return mcp.file_args if mcp else {}


def apply_file_refs(session: Session):
    """A ogni giro: alleggerimenti (file sostituiti dal percorso, risultati grandi accorciati) fino al limite
    deciso all'ultima compattazione. Il limite non cambia tra una compattazione e l'altra, quindi il prompt
    resta lo stesso e il motore riusa la cache."""
    if session.files_until <= 0:
        return
    limit = next((i for i, m in enumerate(session.conv)
                  if (s := session.seq_of(m)) is not None and s >= session.files_until), len(session.conv))
    file_refs.lighten_before(session.conv, file_args(), session.originals, limit)


def compact_files(session: Session) -> int:
    """Primo passo della compattazione, nei giri precedenti all'ultimo: file aperti sostituiti dal percorso
    (tranne gli ultimi FILE_KEEP_LAST) e risultati grandi dei tool accorciati; il nuovo limite viene salvato.
    Restituisce quanti risultati ha alleggerito."""
    boundary = file_refs.compaction_boundary(session.conv)
    if boundary is None:
        return 0
    session.set_files_until(session.seq_of(session.conv[boundary]))
    files, shortened = file_refs.lighten_before(session.conv, file_args(), session.originals, boundary)
    if files or shortened:
        log.info("compattazione: %d file aperti sostituiti dal percorso, %d risultati dei tool accorciati",
                 files, shortened)
    return files + shortened


async def prepare_round(body: dict, session: Session, on_compact=None) -> dict | None:
    """Messaggi per il prossimo giro: system prompt (con l'eventuale riassunto in coda), messaggi della
    sessione, eventuale nota temporanea. Compatta se il contesto si avvicina al massimo (on_compact viene
    chiamata quando la compattazione inizia)."""
    compactor: Compactor = state["compactor"]
    info = None
    apply_file_refs(session)
    if AUTO_COMPACT:
        working, info = await compactor.prepare(
            system_messages(session) + session.conv, body.get("tools"), model=body.get("model"),
            reserve=body.get("max_tokens") or body.get("max_completion_tokens"),
            summary=session.summary, use_cache=session.db is None and session.summary is None,
            shrink=lambda: compact_files(session), on_start=on_compact)
        session.apply_compaction(info, working)
        note_reload(session, info, box_pending=True)
    else:
        working = compactor.build(system_messages(session), session.summary, session.conv)
    body["messages"] = working + session.transient
    return info


COMPACT_START = "Compatto la chat..."
COMPACT_RELOAD = "Ricarico la chat compattata..."
COMPACT_LOADED = "Chat compattata caricata..."
CHAT_RELOAD = "Ricarico la chat..."
CHAT_LOADED = "Chat caricata..."
CHAT_RELOAD_TOOL_NAME = "chat_reload"  # finto tool «Caricamento della chat» (rilettura senza compattazione automatica)
CHAT_RELOAD_TOOL_TITLE = "Caricamento della chat"
COMPACT_STATUS = "Compattazione della chat"  # righe di stato (Open WebUI) delle fasi
RELOAD_STATUS = "Caricamento della chat"
LOADED_STATUS = "Chat caricata"
THINKING_STATUS = "Ragionamento"
RELOAD_STATUS_SECONDS = 2  # ogni quanto si aggiorna la riga di stato durante il caricamento
TOOL_PROGRESS_SECONDS = 1  # ... e durante un tool che invia l'avanzamento


def compaction_changed(info) -> bool:
    return bool(info and (info.get("compacted") or info.get("files_detached")))


def note_reload(session: Session, info, box_pending: bool = False):
    """Dopo una compattazione che ha cambiato il prompt il motore lo rilegge: lo si segnala al client.
    box_pending: compattazione automatica, il suo box arriva a caricamento finito con tutte le fasi."""
    if compaction_changed(info):
        session.reload_tokens = info.get("after") or 0
        session.reload_compaction = info if box_pending else None


def compact_box(info) -> str | None:
    """Compattazione automatica come box di un tool (TOOLS_MARKDOWN), con l'esito: come gli altri tool."""
    if not (TOOLS_MARKDOWN and info and (compaction_changed(info) or info.get("error"))):
        return None
    call = {"id": f"compact_{uuid.uuid4().hex[:12]}",
            "function": {"name": compact_tool.TOOL_NAME, "arguments": json.dumps({"automatica": True})}}
    return tool_box(call, Compactor.describe(info))


def duration(seconds: float) -> str:
    """45s, 1m 10s, 1h 2m."""
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    return f"{s // 3600}h {s % 3600 // 60}m"


def thousands(n: int) -> str:
    return f"{n:,}".replace(",", ".")


class Reload:
    """Il motore rilegge una parte lunga del prompt: dopo una compattazione (nota prima della richiesta, con i
    token stimati) oppure quando prompt_progress dice che i token da leggere superano RELOAD_NOTICE_TOKENS
    (es. livello di ragionamento cambiato, cache del motore usata da un'altra chat). Durante la lettura la riga
    di stato di Open WebUI mostra «Caricamento della chat», poi «Caricamento della chat: 22% (45s / 3m 25s)» e
    infine «Chat caricata»; alla fine un solo box con i dettagli: «Compattazione della chat» (compattazione
    automatica: tutte le fasi) oppure «Caricamento della chat» (rilettura senza compattazione, o dopo la
    compattazione chiesta dal modello, il cui box è già stato mostrato)."""

    def __init__(self, tokens: int, compacted: bool, exact: bool = False, compaction: dict | None = None):
        self.tokens, self.compacted, self.exact, self.compaction = tokens, compacted, exact, compaction
        self.total: int | None = None  # prompt intero e parte già in cache (da prompt_progress)
        self.cache: int | None = None
        self.read = 0  # token letti finora
        self.shown_at = 0.0
        self.shown_pct = -1

    def update(self, progress: dict):
        try:
            total, cache = int(progress["total"]), int(progress.get("cache") or 0)
            processed = int(progress.get("processed") or cache)
        except (KeyError, TypeError, ValueError):
            return
        self.total, self.cache, self.exact = total, cache, True
        self.tokens = max(total - cache, 0)
        self.read = min(max(processed - cache, 0), self.tokens)

    def percent(self) -> int:
        return int(self.read * 100 / self.tokens) if self.tokens else 0

    def label(self, elapsed: float) -> str:
        pct = self.percent()
        if pct <= 0:
            return f"{RELOAD_STATUS}: 0% ({duration(elapsed)})"
        return f"{RELOAD_STATUS}: {pct}% ({duration(elapsed)} / {duration(elapsed * 100 / pct)})"

    def due(self, now: float) -> bool:
        """Aggiornamento della riga di stato: al massimo ogni RELOAD_STATUS_SECONDS e solo se la % cambia."""
        if now - self.shown_at < RELOAD_STATUS_SECONDS or self.percent() == self.shown_pct:
            return False
        self.shown_at, self.shown_pct = now, self.percent()
        return True

    def final_label(self) -> str:
        return LOADED_STATUS

    def start_line(self) -> str:
        return COMPACT_RELOAD if self.compacted else CHAT_RELOAD

    def end_line(self) -> str:
        return COMPACT_LOADED if self.compacted else CHAT_LOADED

    def details(self, seconds: float) -> str:
        if not self.tokens:
            return f"{RELOAD_STATUS}: {duration(seconds)}."
        count = thousands(self.tokens) if self.exact else f"circa {thousands(self.tokens)}"
        speed = f", {self.tokens / seconds:.0f} token/s" if seconds > 0.5 else ""
        text = f"{RELOAD_STATUS}: {count} token letti in {duration(seconds)}{speed}."
        if self.total is not None:
            text += f" Prompt di {thousands(self.total)} token, {thousands(self.cache or 0)} già in cache."
        return text

    def box(self, seconds: float) -> str:
        """Box finale (TOOLS_MARKDOWN) con i dettagli di tutte le fasi."""
        if self.compaction is not None:
            call = {"id": f"compact_{uuid.uuid4().hex[:12]}",
                    "function": {"name": compact_tool.TOOL_NAME, "arguments": json.dumps({"automatica": True})}}
            return tool_box(call, Compactor.describe(self.compaction) + "\n" + self.details(seconds))
        call = {"id": f"reload_{uuid.uuid4().hex[:12]}", "function": {"name": CHAT_RELOAD_TOOL_NAME, "arguments": "{}"}}
        return tool_box(call, self.details(seconds))


def tokens_to_read(progress) -> int | None:
    """Token del prompt che il motore deve ancora elaborare (prompt_progress: total meno la parte in cache)."""
    if not isinstance(progress, dict):
        return None
    try:
        return max(int(progress["total"]) - int(progress.get("cache") or 0), 0)
    except (KeyError, TypeError, ValueError):
        return None


class ToolRun:
    """Stato dei tool di un giro, condiviso con chi li attende: serve a registrare i tool interrotti."""

    def __init__(self):
        self.results: list[str] = []  # risultati dei tool già conclusi, nell'ordine delle chiamate
        self.recorded = False          # chiamate e risultati già aggiunti alla sessione (Stop)
        self.progress: dict | None = None  # ultimo avanzamento inviato da un tool (notifications/progress)
        self.changed = asyncio.Event()     # nuovo avanzamento da mostrare
        self.shown: str | None = None      # tool di cui la riga di stato mostra l'avanzamento
        self.label: str | None = None      # tool del giro nella riga di stato (senza TOOLS_MARKDOWN)

    def on_progress(self, name: str):
        def update(value, total, message):
            self.progress = {"name": name, "progress": value, "total": total, "message": message}
            self.changed.set()
        return update


def progress_number(x) -> str:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return str(x)
    return thousands(int(x)) if x.is_integer() else f"{x:g}"


def tool_progress_label(p: dict) -> str:
    """Riga di stato di un tool che invia l'avanzamento: «Ricerca sul web: Scarico la pagina 3 · 3/10 (30%)»."""
    text = tool_display_name(p["name"])
    message = re.sub(r"\s+", " ", str(p.get("message") or "")).strip()[:200]
    if message:
        text += f": {message}"
    value, total = p.get("progress"), p.get("total")
    try:
        if total and float(total) > 0:
            pct = min(int(float(value) * 100 / float(total)), 100)
            text += f" · {progress_number(value)}/{progress_number(total)} ({pct}%)"
        elif not message and value is not None:
            text += f" · {progress_number(value)}"
    except (TypeError, ValueError):
        pass
    return text


TOOL_INTERRUPTED = ("ERRORE: strumento interrotto dall'utente (tasto Stop) prima di restituire il risultato: "
                    "l'operazione potrebbe essere stata eseguita in tutto o in parte.")
INTERRUPTED_NOTE = "(Risposta interrotta dall'utente con il tasto Stop: l'operazione non è stata completata.)"


TOOL_CANCELLED = ("ERRORE: esecuzione dello strumento annullata prima del risultato: l'operazione potrebbe "
                  "essere stata eseguita in tutto o in parte.")


def record_interrupted_tools(session: Session, assistant_msg: dict, calls: list[dict], run: ToolRun,
                             message: str = TOOL_INTERRUPTED):
    """Stop durante i tool: la chiamata resta nella cronologia, con i risultati dei tool già conclusi e
    l'interruzione per gli altri, così al turno successivo il modello sa cosa è stato fatto."""
    if run.recorded:
        return
    run.recorded = True
    session.add(assistant_msg)
    for i, c in enumerate(calls):
        session.add({"role": "tool", "tool_call_id": c["id"],
                     "content": run.results[i] if i < len(run.results) else message})
    log.info("tool interrotti dall'utente: %s", ", ".join(c["function"]["name"] for c in calls[len(run.results):]))


def mark_interrupted(session: Session):
    """Chiude il turno interrotto: testo parziale (se c'è) e una nota per il modello."""
    text = session.draft.strip()
    session.draft = ""
    session.add({"role": "assistant", "content": (text + "\n\n" if text else "") + INTERRUPTED_NOTE})


class ToolResults(list):
    """Risultati dei tool, nell'ordine delle chiamate; `images` = immagini restituite da ogni chiamata."""
    images: list[list[str]]


async def execute_server_tools(body: dict, session: Session, assistant_msg: dict, calls: list[dict],
                               run: ToolRun | None = None) -> ToolResults:
    """Esegue i tool lato proxy, aggiunge alla sessione la chiamata e i risultati
    e restituisce i risultati, nello stesso ordine delle chiamate."""
    compactor: Compactor = state["compactor"]
    model = body.get("model")
    run = run or ToolRun()
    results, media, images = run.results, ToolMedia(), []
    for c in calls:
        images.append([])
        name = c["function"]["name"]
        raw_args = c["function"].get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except (json.JSONDecodeError, TypeError, ValueError):
            results.append(f"ERRORE: argomenti non in JSON valido: {raw_args}")
            continue
        if name == compact_tool.TOOL_NAME:
            # compatta la conversazione *prima* della chiamata corrente
            working, info = await compactor.prepare(
                system_messages(session) + session.conv, body.get("tools"), model=model, force=True,
                focus=args.get("focus"), summary=session.summary, use_cache=False,
                shrink=lambda: compact_files(session))
            session.apply_compaction(info, working)
            note_reload(session, info)
            results.append(compactor.describe(info))
        elif name == THINKING_TOOL_NAME:
            results.append(await chat_thinking_tool(session, args, c["id"]))
        elif name == compact_tool.CONTEXT_TOOL_NAME:
            log.info("tool %s", name)
            openings, _ = file_refs.find_openings(session.conv, state["mcp"].file_args)
            intact = sum(1 for o in openings if id(o.msg) not in session.originals)
            extra = (f"Messaggi nel contesto: {len(session.conv)}. File aperti dai tool ancora interi: {intact} "
                     f"(alla prossima compattazione restano interi gli ultimi {file_refs.KEEP_LAST}, i precedenti "
                     f"diventano il loro percorso)."
                     if file_refs.KEEP_LAST >= 0 else f"Messaggi nel contesto: {len(session.conv)}.")
            results.append(await compactor.context_status(
                compactor.build(system_messages(session), session.summary, session.conv + [assistant_msg]),
                body.get("tools"), model, session.summary, extra))
        else:
            log.info("tool %s %s", name, raw_args)
            shown = len(media.shown)
            results.append(await state["mcp"].call(name, args, media, run.on_progress(name)))
            images[-1] = media.shown[shown:]
    results = await compactor.cap_tool_results(
        results, system_messages(session) + [assistant_msg], body.get("tools"), model,
        reserve=body.get("max_tokens") or body.get("max_completion_tokens"), media=len(media.parts))
    if run.recorded:  # Stop arrivato mentre si limitavano i risultati: già registrati
        out = ToolResults(results)
        out.images = images
        return out
    session.add(assistant_msg)
    for c, r in zip(calls, results):
        session.add({"role": "tool", "tool_call_id": c["id"], "content": r})
    if (msg := media.message()) is not None:
        session.add(msg)
    out = ToolResults(results)
    out.images = images
    return out


# Tool call scritte come testo (spesso dentro il ragionamento) invece che come tool call vere.
# Formati: XML dei modelli Qwen recenti e JSON stile Hermes.
#   <tool_call><function=nome><parameter=p>valore</parameter></function></tool_call>
#   <tool_call>{"name": "nome", "arguments": {...}}</tool_call>
TEXT_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|\Z)", re.S)
XML_FUNCTION_RE = re.compile(r"<function=([^>\s]+)>(.*?)(?:</function>|\Z)", re.S)
XML_PARAMETER_RE = re.compile(r"<parameter=([^>\s]+)>(.*?)</parameter>", re.S)


def extract_text_tool_calls(text: str, tools: list[dict]) -> list[dict]:
    """Ricava le tool call scritte come testo. Considera solo i tool esistenti, per non scambiare
    per una chiamata un esempio citato dal modello."""
    schemas = {(t.get("function") or {}).get("name"): ((t.get("function") or {}).get("parameters") or {})
               for t in tools or []}
    calls = []
    for block in TEXT_TOOL_CALL_RE.findall(text or ""):
        name, args = None, None
        if block.startswith("{"):
            try:
                obj = json.loads(block)
                name, args = obj.get("name"), obj.get("arguments", obj.get("parameters", {}))
                if isinstance(args, str):
                    args = json.loads(args)
            except (json.JSONDecodeError, AttributeError):
                continue
        elif m := XML_FUNCTION_RE.search(block):
            name, args = m.group(1), {}
            props = (schemas.get(name) or {}).get("properties") or {}
            for pname, pvalue in XML_PARAMETER_RE.findall(m.group(2)):
                value = pvalue.strip()
                if (props.get(pname) or {}).get("type", "string") != "string":
                    try:  # numeri, booleani, oggetti e liste
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        pass
                args[pname] = value
        if name in schemas and isinstance(args, dict):
            calls.append({"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                          "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
    return calls


def recover_text_tool_calls(reasoning: str, content: str, tools: list[dict]) -> list[dict]:
    """Chiamate scritte come testo: quelle nella risposta vengono eseguite; quelle nel ragionamento solo se il
    tool è in sola lettura, perché lì il modello può anche solo valutare un'azione senza volerla eseguire."""
    safe = state["mcp"].read_only | {compact_tool.CONTEXT_TOOL_NAME}
    from_reasoning = extract_text_tool_calls(reasoning, tools)
    skipped = [c["function"]["name"] for c in from_reasoning if c["function"]["name"] not in safe]
    if skipped:
        log.warning("tool call scritte nel ragionamento e non eseguite (il tool modifica qualcosa): %s",
                    ", ".join(skipped))
    calls = extract_text_tool_calls(content, tools) + [c for c in from_reasoning if c["function"]["name"] in safe]
    if calls:
        log.warning("il modello ha scritto %d tool call come testo (nel ragionamento o nella risposta) "
                    "invece che come tool call: le eseguo comunque (%s)", len(calls),
                    ", ".join(c["function"]["name"] for c in calls))
    return calls


def tool_box(call: dict, result: str, images: list[str] | None = None) -> str:
    """Box nativo di Open WebUI per un tool eseguito (argomenti in ingresso, risultato in uscita).
    Le immagini restituite dal tool vanno nell'attributo files, che Open WebUI mostra sotto il box
    (come quando esegue i tool da solo)."""
    raw_args = call["function"].get("arguments") or "{}"
    try:  # una sola riga: Open WebUI legge gli attributi riga per riga
        args = json.dumps(json.loads(raw_args) if isinstance(raw_args, str) else raw_args, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError, ValueError):
        args = json.dumps(raw_args, ensure_ascii=False)
    attrs = {
        "type": "tool_calls",
        "done": "true",
        "id": call["id"],
        "name": tool_display_name(call["function"]["name"]),
        "arguments": args,
        "result": json.dumps(result, ensure_ascii=False),
    }
    if images:
        attrs["files"] = json.dumps([{"type": "image", "url": u} for u in images])
    if result.startswith("ERRORE"):
        attrs["status"] = "failed"
    attr_text = " ".join(f'{k}="{html.escape(str(v), quote=True)}"' for k, v in attrs.items())
    return f"<details {attr_text}>\n<summary>Tool Executed</summary>\n</details>"


def tool_rounds():
    """Giri di tool di una risposta: illimitati con MAX_TOOL_ROUNDS=0."""
    return itertools.count() if MAX_TOOL_ROUNDS <= 0 else range(MAX_TOOL_ROUNDS)


def force_final_round(body: dict, session: Session, repeated: str | None = None) -> str:
    """Ultimo giro: niente più tool, e il modello sa perché. Senza questa nota il modello tende ad
    annunciare un'azione ("Procedo con l'invio!") che non può più eseguire.
    `repeated`: titolo del tool chiamato in loop; None = limite dei giri raggiunto."""
    body["tool_choice"] = "none"
    if repeated:
        reason = (f"Hai chiamato {TOOL_REPEAT_LIMIT} volte di seguito lo strumento \"{repeated}\" con gli stessi "
                  "argomenti, ottenendo sempre lo stesso risultato")
        ask = "Spiega all'utente cosa è successo, cosa hai ottenuto e cosa resta da fare, poi chiedi come procedere."
        log.warning("il modello ha ripetuto %d volte la stessa chiamata a %s con lo stesso risultato: "
                    "ultimo giro senza tool", TOOL_REPEAT_LIMIT, repeated)
        notice = f'Interrotta la ripetizione di "{repeated}"'
    else:
        rounds = MAX_TOOL_ROUNDS - 1
        reason = f"Hai raggiunto il limite di {rounds} giri di strumenti per questa risposta"
        ask = "Riassumi cosa hai fatto, i risultati ottenuti e cosa resta da fare, poi chiedi all'utente se vuole che tu continui."
        log.warning("raggiunto il limite di %d giri di strumenti (MAX_TOOL_ROUNDS=%d): ultimo giro senza tool",
                    rounds, MAX_TOOL_ROUNDS)
        notice = f"Limite di {rounds} giri di strumenti raggiunto"
    session.transient = [{"role": "user", "content": (
        f"[Messaggio automatico del proxy] {reason}: in questo turno non puoi usare altri strumenti. "
        f"Non annunciare azioni che non puoi eseguire. {ask}")}]
    return notice


class RepeatDetector:
    """Riconosce un loop: lo stesso giro di tool (stessi tool, argomenti e risultati) ripetuto
    TOOL_REPEAT_LIMIT volte di seguito. Il risultato conta: controllare più volte lo stato di un comando
    in background, con un risultato che cambia, non è un loop."""

    def __init__(self):
        self.last, self.count = None, 0

    def add(self, calls: list[dict], results: list[str]) -> str | None:
        """Restituisce il titolo del tool ripetuto se il loop è stato riconosciuto."""
        if TOOL_REPEAT_LIMIT <= 0:
            return None
        items = []
        for c, r in zip(calls, results):
            raw = c["function"].get("arguments") or "{}"
            try:
                args = json.dumps(json.loads(raw) if isinstance(raw, str) else raw, sort_keys=True, ensure_ascii=False)
            except (json.JSONDecodeError, TypeError, ValueError):
                args = str(raw)
            items.append([c["function"]["name"], args, hashlib.sha256(r.encode()).hexdigest()])
        signature = json.dumps(sorted(items), ensure_ascii=False)
        self.count = self.count + 1 if signature == self.last else 1
        self.last = signature
        return tool_display_name(calls[0]["function"]["name"]) if self.count >= TOOL_REPEAT_LIMIT else None


def assistant_tool_message(content: str, calls: list[dict], reasoning: str) -> dict:
    """Messaggio assistant con le tool call, da rimandare a llama.cpp nel giro successivo. Include il
    ragionamento fatto prima della chiamata, come fa Open WebUI con llama.cpp: i modelli "thinking"
    recenti contano di ritrovarlo tra un giro di tool e l'altro."""
    msg = {"role": "assistant", "content": content, "tool_calls": calls}
    if reasoning:
        msg["reasoning_content"] = reasoning
    return msg


def final_assistant_message(content: str, reasoning: str) -> dict:
    msg = {"role": "assistant", "content": content}
    if reasoning:
        msg["reasoning_content"] = reasoning
    return msg


def log_response_end(rounds: int, tools_done: int, finish: str | None, content: str, reasoning: str,
                     limit_hit: bool):
    """Riepilogo di ogni risposta, per capire perché un turno si è chiuso."""
    log.info("risposta conclusa: giri=%d, tool eseguiti=%d, finish_reason=%s, testo finale=%d caratteri, "
             "ragionamento finale=%d caratteri%s", rounds, tools_done, finish, len(content), len(reasoning),
             ", ultimo giro senza tool (limite dei giri o ripetizione)" if limit_hit else "")
    if finish == "tool_calls":
        log.warning("llama.cpp ha chiuso il giro con finish_reason=tool_calls ma senza tool call utilizzabili "
                    "(probabile tool call malformata o non riconosciuta dal parser). Fine del ragionamento: %r. "
                    "Fine del testo: %r", reasoning[-400:], content[-400:])
    elif finish == "length":
        log.warning("risposta troncata dal limite di token (finish_reason=length): aumenta max_tokens nel client "
                    "o -n/--n-predict in llama-server")
    log.debug("fine del testo finale: %r", content[-300:])


def tool_display_name(name: str) -> str:
    if name == compact_tool.TOOL_NAME:
        return compact_tool.TOOL_TITLE
    if name == CHAT_RELOAD_TOOL_NAME:
        return CHAT_RELOAD_TOOL_TITLE
    if name == compact_tool.CONTEXT_TOOL_NAME:
        return compact_tool.CONTEXT_TOOL_TITLE
    if name == THINKING_TOOL_NAME:
        return THINKING_TOOL_TITLE
    return state["mcp"].titles.get(name) or name


def announce_tracker() -> AnnounceTracker:
    """Annunci dei tool di una risposta: frase naturale, solo quando cambia il tool."""
    return AnnounceTracker(state["announcer"], MCP_URL, compact_tool.TOOL_NAME)


# ====================================================================== statistiche (token, velocità)
STANDARD_CHUNK_KEYS = {"id", "object", "created", "model", "choices", "usage", "timings"}


def merge_timings(a: dict | None, b: dict | None) -> dict | None:
    """Somma i `timings` di llama.cpp di due giri e ricalcola le velocità.
    `cache_n` viene ricavato in modo che `cache_n + prompt_n + predicted_n` resti il contesto
    reale dell'ultimo giro, che i client usano per mostrare l'occupazione del contesto."""
    if not a or not b:
        return dict(a or b) if (a or b) else None
    out = dict(b)
    for k in set(a) | set(b):
        summable = (k.endswith("_n") and k != "cache_n") or (k.endswith("_ms") and not k.endswith("per_token_ms"))
        if summable and isinstance(a.get(k, 0), (int, float)) and isinstance(b.get(k, 0), (int, float)):
            out[k] = a.get(k, 0) + b.get(k, 0)
    ctx = b.get("cache_n", 0) + b.get("prompt_n", 0) + b.get("predicted_n", 0)
    out["cache_n"] = max(0, ctx - out.get("prompt_n", 0) - out.get("predicted_n", 0))
    for p in ("prompt", "predicted"):
        n, ms = out.get(f"{p}_n", 0), out.get(f"{p}_ms", 0)
        out[f"{p}_per_token_ms"] = ms / n if n else 0
        out[f"{p}_per_second"] = 1000 * n / ms if ms else 0
    return out


class RunStats:
    """Raccoglie `usage` e `timings` di tutti i giri (tool compresi) di una risposta."""

    def __init__(self):
        self.prev_timings: dict | None = None
        self.prev_completion = 0
        self.round_timings: dict | None = None
        self.round_usage: dict | None = None

    def see(self, data: dict):
        if data.get("timings"):
            self.round_timings = data["timings"]
        if data.get("usage"):
            self.round_usage = data["usage"]

    def end_round(self):
        self.prev_timings = merge_timings(self.prev_timings, self.round_timings)
        self.prev_completion += (self.round_usage or {}).get("completion_tokens", 0)
        self.round_timings = self.round_usage = None

    def timings(self) -> dict | None:
        return merge_timings(self.prev_timings, self.round_timings)

    def usage(self) -> dict | None:
        """prompt_tokens = contesto dell'ultimo giro; completion_tokens = somma di tutti i giri."""
        if not self.round_usage and not self.prev_completion:
            return None
        u = dict(self.round_usage or {})
        u["completion_tokens"] = u.get("completion_tokens", 0) + self.prev_completion
        u["total_tokens"] = u.get("prompt_tokens", 0) + u["completion_tokens"]
        return u

    def fields(self) -> dict:
        return {k: v for k, v in (("usage", self.usage()), ("timings", self.timings())) if v}


# ====================================================================== /v1/chat/completions
# ====================================================================== log degli scambi
DATA_URL_RE = re.compile(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]{200,}")


def _shrink(obj):
    """Abbrevia le immagini in base64, per non far esplodere il file di log."""
    if isinstance(obj, str):
        return DATA_URL_RE.sub(lambda m: f"{m.group(0)[:48]}...[{len(m.group(0))} caratteri omessi]", obj)
    if isinstance(obj, list):
        return [_shrink(x) for x in obj]
    if isinstance(obj, dict):  # "data" = audio in base64 (input_audio)
        return {k: (f"{v[:48]}...[{len(v)} caratteri omessi]" if k == "data" and isinstance(v, str) and len(v) > 200
                    else _shrink(v)) for k, v in obj.items()}
    return obj


class ExchangeWriter:
    """Scrive il log degli scambi da un thread separato: la serializzazione e la scrittura di richieste grandi
    non bloccano le altre richieste."""

    def __init__(self, path: str):
        self.path, self.queue, self.thread = path, queue.Queue(), None

    def put(self, item):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="log-scambi", daemon=True)
            self.thread.start()
        self.queue.put(item)

    def stop(self):
        if self.thread is not None:
            self.queue.put(None)
            self.thread.join(timeout=5)

    def _run(self):
        while (item := self.queue.get()) is not None:
            event, request_id, data, ts = item
            try:
                line = json.dumps({"ts": ts, "request_id": request_id,
                                   "modalita": "avanzata" if ENABLE_PROXY_FEATURES else "inoltro", "evento": event,
                                   "dati": _shrink(data)}, ensure_ascii=False)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except (OSError, TypeError, ValueError) as e:
                log.error("impossibile scrivere il log degli scambi %s: %s", self.path, e)


EXCHANGE_WRITER = ExchangeWriter(EXCHANGE_LOG)


def log_exchange(event: str, request_id: str, data):
    """Una riga JSON per evento: client_request, llama_request, llama_response, client_response."""
    if LOG_EXCHANGES:
        # copia superficiale: il body della richiesta riceve una nuova lista di messaggi a ogni giro
        EXCHANGE_WRITER.put((event, request_id, dict(data) if isinstance(data, dict) else data,
                             time.strftime("%Y-%m-%d %H:%M:%S")))


class StreamAccumulator:
    """Ricompone una risposta in streaming (SSE) di llama.cpp: testo, ragionamento, tool call."""

    def __init__(self):
        self.content, self.reasoning, self.calls, self.finish, self.usage, self.errors = [], [], {}, None, None, []

    def feed(self, line: str):
        line = line.strip()
        if line.startswith("error:"):
            self.errors.append(line[6:].strip())
        if not line.startswith("data:") or line[5:].strip() == "[DONE]":
            return
        try:
            data = json.loads(line[5:])
        except json.JSONDecodeError:
            return
        if "error" in data:
            self.errors.append(data["error"])
        self.usage = data.get("usage") or self.usage
        for ch in data.get("choices") or []:
            delta = ch.get("delta") or {}
            self.finish = ch.get("finish_reason") or self.finish
            self.content.append(delta.get("content") or "")
            self.reasoning.append(delta.get("reasoning_content") or delta.get("reasoning") or "")
            for tc in delta.get("tool_calls") or []:
                slot = self.calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["name"] += fn.get("name") or ""
                slot["arguments"] += fn.get("arguments") or ""

    def result(self, status: int | None = None) -> dict:
        out = {"content": "".join(self.content), "reasoning_content": "".join(self.reasoning),
               "tool_calls": [self.calls[i] for i in sorted(self.calls)], "finish_reason": self.finish,
               "usage": self.usage}
        if status is not None:
            out["status"] = status
        if self.errors:
            out["errori"] = self.errors
        return out


async def forward_chat(raw: dict, request_id: str, conv_header: str | None = None):
    """Inoltro puro (ENABLE_PROXY_FEATURES=false): la richiesta va a llama.cpp senza modifiche e la risposta
    torna al client così com'è, anche in streaming."""
    http: httpx.AsyncClient = state["http"]
    log_exchange("llama_request", request_id, raw)
    if not raw.get("stream"):
        r = await http.post("/v1/chat/completions", json=raw)
        try:
            payload = r.json()
        except ValueError:
            payload = r.text
        log_exchange("llama_response", request_id, {"status": r.status_code, "risposta": payload})
        return Response(r.content, r.status_code, media_type=r.headers.get("content-type"))

    headers = {STREAM_ID_HEADER: conv_header} if conv_header else None  # ripresa dello stream gestita da llama.cpp
    r = await http.send(http.build_request("POST", "/v1/chat/completions", json=raw, headers=headers), stream=True)

    async def relay():
        acc, buf = StreamAccumulator(), b""
        try:
            async for piece in r.aiter_raw():
                yield piece
                buf += piece
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    acc.feed(line.decode("utf-8", "replace"))
        finally:
            await r.aclose()
            acc.feed(buf.decode("utf-8", "replace"))
            log_exchange("llama_response", request_id, acc.result(r.status_code))

    return StreamingResponse(relay(), status_code=r.status_code, media_type=r.headers.get("content-type"),
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Richieste di servizio di Open WebUI (titolo, tag, domande suggerite, query di ricerca, completamento,
# emoji, scelta dei tool): il prompt inizia con una di queste frasi. Non sono conversazioni dell'utente.
SERVICE_TASK_PREFIXES = ("### Task:", "Your task is to reflect the speaker's likely facial expression",
                         "Available Tools:")


def is_service_task(raw: dict) -> bool:
    """Richiesta di servizio di un client (es. Open WebUI genera titolo, tag e suggerimenti dopo ogni risposta):
    un solo messaggio dell'utente, nessuna risposta, e un messaggio che inizia con il prompt di un'attività."""
    msgs = [m for m in raw.get("messages") or [] if isinstance(m, dict)]
    if sum(1 for m in msgs if m.get("role") == "user") != 1 or any(m.get("role") == "assistant" for m in msgs):
        return False
    return any(compact_tool.msg_text(m).lstrip().startswith(SERVICE_TASK_PREFIXES) for m in msgs)


def service_body(raw: dict) -> dict:
    """Richiesta di servizio inoltrata al motore così com'è, senza tool e senza ragionamento: non serve, e con un
    motore a uno slot ogni token in più toglie dalla cache la conversazione vera."""
    body = {k: v for k, v in raw.items() if k not in ("tools", "tool_choice")}
    body["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}
    body["reasoning_effort"] = "none"
    return body


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat(req: Request):
    try:
        raw = await req.json()
    except ValueError:
        return llama_error(400, "il corpo della richiesta non è JSON valido")
    if not isinstance(raw, dict):
        return llama_error(400, "il corpo della richiesta deve essere un oggetto JSON")
    request_id = uuid.uuid4().hex[:12]
    log_exchange("client_request", request_id, raw)
    if not ENABLE_PROXY_FEATURES:
        return await forward_chat(raw, request_id, req.headers.get(STREAM_ID_HEADER))
    if MODEL_NAME and raw.get("model") == MODEL_NAME:  # nome presentato ai client -> modello del motore
        if real := await llama_model_id():
            raw["model"] = real
        else:
            raw.pop("model")
    if is_service_task(raw):
        log.info("richiesta di servizio del client (titolo, tag, suggerimenti...): inoltrata senza tool né history")
        return await forward_chat(service_body(raw), request_id)
    body, stream, include_usage = prepare_body(raw)
    session = await open_session(raw.get("messages") or [], client_chat_id(req))
    session.client_thinking = (raw.get("chat_template_kwargs"), raw.get("reasoning_effort"))
    session.client_progress = bool(raw.get("return_progress"))
    if stream:
        source = chat_stream(body, session, include_usage, request_id)
        if key := req.headers.get(STREAM_ID_HEADER):  # stream riprendibile (interfaccia web di llama.cpp)
            # la risposta viene prodotta in background nel buffer della sessione e il client la legge da lì
            source = (await state["streams"].start_stream(key, source)).read(0)
        return StreamingResponse(source, media_type="text/event-stream", headers=SSE_HEADERS)
    return await chat_once(req, body, session, request_id)


async def chat_once(req: Request, body: dict, session: Session, request_id: str):
    """Risposta non in streaming: lo stesso ciclo dello streaming (tool, compattazione, annunci, box), ricomposto
    alla fine in un'unica risposta. Se il client si disconnette il ciclo si ferma come con lo Stop."""
    task = asyncio.create_task(collect_stream(chat_stream(body, session, True, request_id, interactive=False)))
    watcher = asyncio.create_task(wait_disconnect(req))
    await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        watcher.cancel()
        return task.result()
    task.cancel()  # il client ha chiuso la connessione: come lo Stop
    with contextlib.suppress(BaseException):
        await task
    return Response(status_code=499)


async def wait_disconnect(req: Request):
    """Attende che il client chiuda la connessione (come fa Starlette per lo streaming: il controllo rapido
    is_disconnected() non la vede, perché a richiesta letta il server smette di ascoltare la connessione)."""
    while (await req.receive()).get("type") != "http.disconnect":
        pass


async def collect_stream(source) -> Response:
    """Ricompone in una risposta chat.completion gli eventi SSE prodotti da chat_stream."""
    content, reasoning, finish, extra, error = [], [], None, {}, None
    meta = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()), "model": MODEL_NAME or "llama.cpp"}
    async for out in source:
        for line in out.splitlines():
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            data = json.loads(line[5:])
            if "error" in data:
                error = data["error"]
                continue
            meta.update({k: data[k] for k in ("id", "created", "model") if k in data})
            extra.update({k: data[k] for k in ("usage", "timings") if data.get(k)})
            for ch in data.get("choices") or []:
                delta = ch.get("delta") or {}
                content.append(delta.get("content") or "")
                reasoning.append(delta.get("reasoning_content") or delta.get("reasoning") or "")
                finish = ch.get("finish_reason") or finish
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else None
        return JSONResponse({"error": error}, status_code=code if isinstance(code, int) and code >= 400 else 500)
    message = {"role": "assistant", "content": "".join(content)}
    if "".join(reasoning):
        message["reasoning_content"] = "".join(reasoning)
    return JSONResponse({**meta, "object": "chat.completion",
                         "choices": [{"index": 0, "message": message, "finish_reason": finish or "stop"}], **extra})


async def with_ticks(source, timeout):
    """Come `async for x in source`, ma restituisce None quando per timeout() secondi non arriva nulla:
    serve a scrivere le frasi di attesa e i keepalive mentre llama.cpp elabora senza inviare dati."""
    it = source.__aiter__()
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(it.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=timeout())
            if not done:
                yield None
                continue
            task, pending = pending, None
            try:
                item = task.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        if pending is not None:
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending


async def chat_stream(body, session: Session, include_usage, request_id: str = "", interactive: bool = True):
    """Streaming reale: inoltra i token man mano, trattiene le tool call, esegue i tool MCP
    e continua lo stesso flusso SSE con il giro successivo. A fine risposta, se il client si
    disconnette o preme Stop, e anche dopo un errore, il turno viene salvato nel database history.
    interactive=False (risposte non in streaming): niente frasi di attesa."""
    sent: list[str] = []  # testo inviato al client, per riconoscere la conversazione al turno successivo
    inner = _chat_stream(body, session, include_usage, sent, request_id, interactive)
    interrupted = False
    try:
        async for out in inner:
            yield out
    except (GeneratorExit, asyncio.CancelledError):  # Stop: client disconnesso o DELETE /v1/stream
        interrupted = True
        raise
    except Exception as e:  # noqa: BLE001  errore imprevisto: il client riceve un errore leggibile, non uno stream troncato
        log.exception("errore durante la risposta")
        yield sse({"error": {"message": f"errore interno del proxy: {e}", "code": 500}}) + DONE
    finally:
        if interrupted:
            with contextlib.suppress(BaseException):
                await inner.aclose()  # annulla il tool o la compattazione in corso e registra i tool interrotti
            if not session.saved:
                mark_interrupted(session)
                log.info("risposta interrotta dall'utente (Stop)")
            save_session(session)  # immediato: un'attesa qui verrebbe annullata insieme alla richiesta
        elif sent or session.pending[1:]:
            await save_session_async(session)
        log_exchange("client_response", request_id, {"content": "".join(sent), "interrotta": interrupted})


async def _chat_stream(body, session: Session, include_usage, sent: list[str], request_id: str = "",
                       interactive: bool = True):
    cid = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    model = body.get("model") or "llama.cpp"
    role_sent = False
    stats = RunStats()
    need_sep = False  # separa con una riga vuota il testo di giri diversi
    in_think = False  # SPLIT_THINKING=true: blocco <think> aperto
    reasoning_sent = False  # reasoning_content: separa i ragionamenti di giri diversi

    def open_think() -> str:
        nonlocal in_think, need_sep
        if in_think:
            return ""
        prefix = "\n\n" if need_sep else ""
        in_think, need_sep = True, False
        return prefix + "<think>\n"

    def close_think() -> str:
        nonlocal in_think, need_sep
        if not in_think:
            return ""
        in_think, need_sep = False, False
        return "\n</think>\n\n"

    # Keepalive SSE (": keepalive") quando al client non arriva nulla: con l'intervallo che chiede il client
    # (sse_ping_interval, es. 1 secondo l'interfaccia web di llama.cpp, che considera interrotto uno stream
    # silenzioso), altrimenti ogni KEEPALIVE_SECONDS. Evitano anche i timeout di client e reverse proxy.
    try:
        ping = float(body.get("sse_ping_interval") or 0)
    except (TypeError, ValueError):
        ping = 0
    ping = max(ping, 0.5) if ping > 0 else KEEPALIVE_SECONDS
    last_out = time.monotonic()

    def keepalive() -> str:
        """Keepalive se al client non arriva nulla da almeno `ping` secondi, altrimenti ""."""
        nonlocal last_out
        if time.monotonic() - last_out < ping - 0.05:
            return ""
        last_out = time.monotonic()
        return ": keepalive\n\n"

    def chunk(delta, finish=None, extra=None):
        nonlocal role_sent, last_out
        last_out = time.monotonic()
        if delta.get("content"):
            sent.append(delta["content"])
        if not role_sent:
            delta = {"role": "assistant", **delta}
            role_sent = True
        return sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": MODEL_NAME or model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **(extra or {})})

    def status_chunk(text):
        """Annunci dei tool e avvisi del proxy (TOOL_ANNOUNCEMENTS); "" se disattivati."""
        nonlocal need_sep
        if not TOOL_ANNOUNCEMENTS:
            return ""
        prefix = "\n\n" if need_sep else ""
        need_sep = False
        progress_timer.visible()
        return chunk({"content": prefix + status_line(text)})

    def progress_chunk(phrase):
        """Frase di attesa: fuori dal blocco <think> e mai attaccata a una riga del modello."""
        nonlocal need_sep
        prefix = close_think() or ("\n\n" if need_sep else "")
        need_sep = False
        return chunk({"content": prefix + status_line(phrase)})

    def tick_timeout() -> float:
        return max(min(progress_timer.wait(), ping - (time.monotonic() - last_out)), 0.05)

    async def waiting(task, phase, wake: asyncio.Event | None = None, run: ToolRun | None = None):
        """Mentre `task` lavora: frasi di attesa e keepalive SSE (evita timeout lato client/reverse proxy).
        `wake`: evento della compattazione che inizia, annunciata subito («Compatto la chat...»).
        `run`: tool in esecuzione; il loro avanzamento va nella riga di stato, al massimo ogni
        TOOL_PROGRESS_SECONDS."""
        announced = False
        pending, progress_at = False, -TOOL_PROGRESS_SECONDS
        while True:
            waiters, wake_wait, progress_wait = {task}, None, None
            if wake is not None and not announced:
                wake_wait = asyncio.ensure_future(wake.wait())
                waiters.add(wake_wait)
            if run is not None and not pending:
                progress_wait = asyncio.ensure_future(run.changed.wait())
                waiters.add(progress_wait)
            timeout = tick_timeout()
            if pending:
                timeout = max(min(timeout, TOOL_PROGRESS_SECONDS - (time.monotonic() - progress_at)), 0.05)
            done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for w in (wake_wait, progress_wait):
                if w is not None and not w.done():
                    w.cancel()
            if wake is not None and not announced and wake.is_set():
                announced = True
                if note := status_event(COMPACT_STATUS):
                    yield note
                if not TOOLS_MARKDOWN and (note := status_chunk(COMPACT_START)):
                    yield note
            if run is not None and run.changed.is_set():
                run.changed.clear()
                pending = True
            if task in done:
                label = run and (run.label or (run.shown and tool_display_name(run.shown)))
                if label and (note := status_event(label, done=True) + hide_bar()):
                    yield note  # barra chiusa e nascosta prima del box del tool
                return
            if pending and time.monotonic() - progress_at >= TOOL_PROGRESS_SECONDS and run.progress:
                pending, progress_at = False, time.monotonic()
                if note := status_event(tool_progress_label(run.progress)):
                    run.shown = run.progress["name"]
                    yield note
                continue
            if (wake_wait is not None and wake_wait in done) or (progress_wait is not None and progress_wait in done):
                continue
            if phrase := progress_timer.due(phase):
                yield progress_chunk(phrase)
            elif ka := keepalive():
                yield ka

    def status_event(description: str, done: bool = False) -> str:
        """Riga di stato sopra la risposta (evento "status" di Open WebUI, inoltrato dal campo `event` dei chunk):
        a differenza del testo si aggiorna. Gli altri client ignorano il campo. Solo con LIVE_MARKDOWN: senza, la
        chat resta testo semplice (es. da leggere a voce)."""
        nonlocal bar_visible, bar_last
        if not interactive or not LIVE_MARKDOWN:
            return ""
        bar_visible, bar_last = True, (description, done)
        return chunk({}, extra={"event": {"type": "status", "data": {"description": description, "done": done}}})

    def hide_bar() -> str:
        """Nasconde la barra degli aggiornamenti (prima di un box e a fine risposta): Open WebUI non la mostra se
        l'ultimo aggiornamento ha hidden=true. Con KEEP_BAR (ragionamento o box non visibili) la barra resta come
        traccia di quello che è successo: l'ultimo aggiornamento viene solo chiuso (done), senza animazione."""
        nonlocal bar_visible
        if not bar_visible:
            return ""
        if KEEP_BAR:
            description, done = bar_last
            return "" if done else status_event(description, done=True)
        bar_visible = False
        return chunk({}, extra={"event": {"type": "status", "data": {"description": "", "done": True,
                                                                       "hidden": True}}})

    def reload_start(reload: Reload) -> str:
        out = status_event(RELOAD_STATUS)
        reload.shown_at, reload.shown_pct = time.monotonic(), 0
        if not TOOLS_MARKDOWN:
            out += status_chunk(reload.start_line())
        return out

    def reload_end(reload: Reload, seconds: float) -> str:
        nonlocal need_sep
        out = status_event(reload.final_label(), done=True) + hide_bar()
        if TOOLS_MARKDOWN:
            out += chunk({"content": close_think() + ("\n\n" if need_sep else "") + reload.box(seconds) + "\n\n"})
            need_sep = False
            progress_timer.visible()
        else:
            out += status_chunk(reload.end_line())
        return out

    def error(msg, code=500):
        stopped = status_event(f"{RELOAD_STATUS} interrotto", done=True) if reload is not None else ""
        return stopped + sse({"error": {"message": msg, "code": code}}) + DONE

    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    tools_done, limit_hit = 0, False
    repeats, repeated = RepeatDetector(), None
    thinking_ok = _CONFIGURED  # livello di ragionamento già accettato dal motore in questa risposta
    reload: Reload | None = None  # rilettura del prompt in corso (riga di stato e box di fine caricamento)
    bar_visible = False  # barra degli aggiornamenti di Open WebUI visibile (da nascondere prima dei box e alla fine)
    bar_last = ("", True)  # ultimo aggiornamento inviato: descrizione e se è chiuso
    thinking_since: float | None = None  # ragionamento in corso (riga «Ragionamento...» senza THINKING_MARKDOWN)

    def thinking_end() -> str:
        """Fine del ragionamento: riga chiusa con la durata (senza THINKING_MARKDOWN il ragionamento non si vede)."""
        nonlocal thinking_since
        if thinking_since is None:
            return ""
        seconds, thinking_since = time.monotonic() - thinking_since, None
        return status_event(f"{THINKING_STATUS}: {duration(seconds)}", done=True)
    announce = announce_tracker()
    progress_timer = progress.Progress(state.get("progress_phrases") or {}
                                       if PROGRESS_PHRASES and interactive else {})

    for rnd in tool_rounds():
        if (repeated or MAX_TOOL_ROUNDS > 0 and rnd == MAX_TOOL_ROUNDS - 1) and body.get("tools") and not limit_hit:
            if note := status_chunk(force_final_round(body, session, repeated)):  # ultimo giro: risposta testuale
                yield note
            limit_hit = True

        phase = "risultati" if rnd else "attesa"  # fase per le frasi di attesa
        compact_started = asyncio.Event()
        prep = asyncio.create_task(prepare_round(body, session, on_compact=compact_started.set))  # compattazione?
        try:
            async for out in waiting(prep, phase, compact_started):
                yield out
        except (GeneratorExit, asyncio.CancelledError):  # Stop: anche la compattazione si ferma
            prep.cancel()
            raise
        # dopo una compattazione il motore rilegge il prompt: caricamento annunciato subito, un solo box quando ha
        # finito; senza compattazione la rilettura si riconosce dal primo prompt_progress del motore
        reload = None
        if session.reload_tokens is not None:
            reload = Reload(session.reload_tokens, compacted=True, compaction=session.reload_compaction)
            session.reload_tokens, session.reload_compaction = None, None
            if reload.compaction is not None and not compact_started.is_set() and (
                    note := status_event(COMPACT_STATUS)):  # compattazione senza riassunto (file alleggeriti)
                yield note
            if note := reload_start(reload):
                yield note
        else:
            if compact_started.is_set() and (note := status_event(f"{COMPACT_STATUS} non riuscita", done=True)
                                             + hide_bar()):
                yield note  # riassunto iniziato ma prompt invariato: errore (il box lo spiega)
            if box := compact_box(prep.result()):  # compattazione fallita o senza rilettura: subito
                yield chunk({"content": ("\n\n" if need_sep else "") + box + "\n\n"})
                need_sep = False
                progress_timer.visible()
        progress_seen = False
        text_parts: list[str] = []
        thought_parts: list[str] = []
        round_prompt_tokens = 0
        calls: dict[int, dict] = {}
        finish = None
        first_content = True
        first_thought = True
        try:
            apply_thinking(body, chat_thinking(session), session.client_thinking)  # il livello può cambiare
            log_exchange("llama_request", request_id, body)
            t_request = time.monotonic()
            async with AsyncExitStack() as responses:
                r = await responses.enter_async_context(
                    state["http"].stream("POST", "/v1/chat/completions", json=body))
                if r.status_code != 200:
                    failure = (await r.aread()).decode(errors="replace")
                    log_exchange("llama_response", request_id, {"status": r.status_code, "errore": failure})
                    if session.effort is not None and chat_thinking(session) != thinking_ok:
                        # livello scelto per la chat: si riprova con quello di prima; se così il motore accetta,
                        # era il livello a non andare bene
                        rejection = thinking_rejection(session, failure)
                        retry = dict(body)
                        apply_thinking(retry, rejection["setting"], session.client_thinking)
                        if (retry.get("reasoning_effort"), retry.get("chat_template_kwargs")) != (
                                body.get("reasoning_effort"), body.get("chat_template_kwargs")):
                            retry["messages"] = with_tool_text(body["messages"], rejection["call_id"],
                                                               rejection["tool_text"])
                            log_exchange("llama_request", request_id, retry)
                            r2 = await responses.enter_async_context(
                                state["http"].stream("POST", "/v1/chat/completions", json=retry))
                            if r2.status_code == 200:
                                reject_chat_thinking(session, rejection)
                                body.update(retry)
                                r = r2
                                if note := status_chunk(rejection["notice"]):
                                    yield note
                            else:
                                log_exchange("llama_response", request_id, {
                                    "status": r2.status_code, "errore": (await r2.aread()).decode(errors="replace")})
                if r.status_code != 200:
                    yield error(failure, r.status_code)
                    return
                thinking_ok = chat_thinking(session)  # livello accettato dal motore
                async for line in with_ticks(r.aiter_lines(), tick_timeout):
                    if phrase := progress_timer.due(phase):
                        yield progress_chunk(phrase)
                    if ka := keepalive():  # anche mentre llama.cpp invia dati che non arrivano al client
                        yield ka
                    if line is None:  # nessun dato da llama.cpp (es. elaborazione di un prompt lungo)
                        continue
                    if line.startswith("error:"):
                        yield error(line[6:].strip())
                        return
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        data = json.loads(payload)
                    except json.JSONDecodeError:
                        log.warning("riga non valida dal motore d'inferenza, ignorata: %r", payload[:200])
                        continue
                    if "error" in data:
                        yield sse(data) + DONE
                        return
                    stats.see(data)
                    if (data.get("usage") or {}).get("prompt_tokens"):
                        round_prompt_tokens = data["usage"]["prompt_tokens"]
                    model = data.get("model") or model
                    # campi extra di llama.cpp (es. prompt_progress); timings aggiornati se presenti
                    extra = {k: v for k, v in data.items() if k not in STANDARD_CHUNK_KEYS}
                    if data.get("timings"):
                        extra["timings"] = stats.timings()
                    if "prompt_progress" in data and not progress_seen:
                        progress_seen = True  # il primo dice quanto c'è da leggere
                        to_read = tokens_to_read(data["prompt_progress"])
                        if reload is None and to_read is not None and 0 < RELOAD_NOTICE_TOKENS <= to_read:
                            reload = Reload(to_read, compacted=False, exact=True)
                            log.info("il motore rilegge %d token del prompt", to_read)
                            if note := reload_start(reload):
                                yield note
                    if "prompt_progress" in data and reload is not None:  # avanzamento: riga di stato aggiornata
                        reload.update(data["prompt_progress"])
                        if reload.due(time.monotonic()) and (
                                note := status_event(reload.label(time.monotonic() - t_request))):
                            yield note
                    if not session.client_progress:  # chiesto dal proxy, non dal client
                        extra.pop("prompt_progress", None)
                    if "prompt_progress" in extra and not data.get("choices"):
                        yield chunk({}, extra=extra)
                    if reload is not None and any(  # primo token: il motore ha finito di rileggere il prompt
                            (c.get("delta") or {}).get(k) for c in data.get("choices") or []
                            for k in ("content", "reasoning_content", "reasoning", "tool_calls")):
                        if note := reload_end(reload, time.monotonic() - t_request):
                            yield note
                        reload = None
                    for ch in data.get("choices") or []:
                        delta = ch.get("delta") or {}
                        finish = ch.get("finish_reason") or finish
                        if not THINKING_MARKDOWN:  # ragionamento non visibile: inizio e durata nella barra
                            if delta.get("reasoning_content") or delta.get("reasoning"):
                                if thinking_since is None:
                                    thinking_since = time.monotonic()
                                    if note := status_event(f"{THINKING_STATUS}..."):
                                        yield note
                            elif (delta.get("content") or delta.get("tool_calls")) and (note := thinking_end()):
                                yield note
                        if delta.get("tool_calls"):
                            phase = "preparazione"
                        elif delta.get("reasoning_content") or delta.get("reasoning"):
                            phase = "ragionamento"
                        for tc in delta.get("tool_calls") or []:
                            slot = calls.setdefault(tc.get("index", 0), {
                                "id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            slot["function"]["name"] += fn.get("name") or ""
                            slot["function"]["arguments"] += fn.get("arguments") or ""
                        fwd = {k: v for k, v in delta.items() if k not in ("tool_calls", "role") and v not in (None, "")}
                        thought_parts.append(fwd.get("reasoning_content") or fwd.get("reasoning") or "")
                        out = ""
                        if THINK and (thought := fwd.pop("reasoning_content", None) or fwd.pop("reasoning", None)):
                            out += open_think() + thought  # ragionamento come <think> nel punto in cui avviene
                        elif not THINKING_MARKDOWN:  # ragionamento non inviato al client
                            fwd.pop("reasoning_content", None)
                            fwd.pop("reasoning", None)
                        elif fwd.get("reasoning_content"):
                            if first_thought and reasoning_sent:
                                fwd["reasoning_content"] = "\n\n" + fwd["reasoning_content"]
                            first_thought, reasoning_sent = False, True
                        if fwd.get("content"):
                            if in_think:
                                out += close_think()
                            elif first_content and need_sep:
                                out += "\n\n"
                            first_content = False
                            out += fwd["content"]
                            need_sep = True
                            progress_timer.visible()
                            text_parts.append(delta["content"])
                            session.draft = "".join(text_parts)  # salvato se il client si disconnette
                        if out:
                            fwd["content"] = out
                        if fwd or "prompt_progress" in extra:
                            yield chunk(fwd, extra=extra)
        except httpx.HTTPError as e:
            yield error(f"llama.cpp non raggiungibile: {e}", 502)
            return

        if closing := close_think():
            yield chunk({"content": closing})
        if note := thinking_end():
            yield note
        state["compactor"].calibrate(body["messages"], body.get("tools"), body.get("model"), round_prompt_tokens)

        log_exchange("llama_response", request_id, {
            "content": "".join(text_parts), "reasoning_content": "".join(thought_parts),
            "tool_calls": [{"id": c["id"], "name": c["function"]["name"], "arguments": c["function"]["arguments"]}
                           for c in (calls[i] for i in sorted(calls))], "finish_reason": finish})
        tool_calls = [calls[i] for i in sorted(calls)]
        if body.get("tool_choice") == "none":  # giro senza tool: eventuali chiamate vengono ignorate
            tool_calls = []
        elif not tool_calls and body.get("tools"):
            # il modello ha scritto la chiamata come testo (tipicamente nel ragionamento)
            tool_calls = recover_text_tool_calls("".join(thought_parts), "".join(text_parts), body["tools"])
            if tool_calls:
                text_parts = [TEXT_TOOL_CALL_RE.sub("", "".join(text_parts)).strip()]
        for c in tool_calls:
            c["id"] = c["id"] or f"call_{uuid.uuid4().hex[:24]}"
        server = tool_calls

        if not server:  # risposta finale
            log_response_end(rnd + 1, tools_done, finish, "".join(text_parts), "".join(thought_parts), limit_hit)
            session.add(final_assistant_message("".join(text_parts), "".join(thought_parts)))
            if finish == "tool_calls":
                finish = "stop"
            await save_session_async(session)  # prima della fine dello stream: il client può subito riprendere
            if hidden := hide_bar():  # fine risposta: la barra degli aggiornamenti non resta visibile
                yield hidden
            yield chunk({}, finish or "stop", extra=stats.fields())
            if include_usage and stats.usage():
                yield sse({"id": cid, "object": "chat.completion.chunk", "created": created,
                           "model": MODEL_NAME or model, "choices": [], **stats.fields()})
            yield DONE
            return

        stats.end_round()

        # tool lato proxy: avvisa in chat, esegui, poi nuovo giro nello stesso stream
        if phrase := announce.text(server):
            if note := status_chunk(phrase):
                yield note
        tools_done += len(server)
        assistant = assistant_tool_message("".join(text_parts), server, "".join(thought_parts))
        run = ToolRun()
        if not TOOLS_MARKDOWN:  # senza box: i tool compaiono nella barra (inizio e fine)
            run.label = ", ".join(dict.fromkeys(tool_display_name(c["function"]["name"]) for c in server))
            if note := status_event(f"{run.label}..."):
                yield note
        task = asyncio.create_task(execute_server_tools(body, session, assistant, server, run))
        try:
            async for out in waiting(task, "strumento", run=run):
                yield out
        except (GeneratorExit, asyncio.CancelledError):  # Stop durante i tool
            if not task.done():
                task.cancel()  # la chiamata MCP viene annullata: il server riceve notifications/cancelled
                record_interrupted_tools(session, assistant, server, run)
            raise
        if task.cancelled():  # annullato non dal client (es. dalla libreria MCP): resta nella cronologia
            record_interrupted_tools(session, assistant, server, run, TOOL_CANCELLED)
            yield error("esecuzione dei tool annullata")
            return
        if task.exception():
            log.error("errore nell'esecuzione dei tool", exc_info=task.exception())
            yield error(f"errore nell'esecuzione dei tool: {task.exception()}")
            return
        repeated = repeats.add(server, task.result())
        if TOOLS_MARKDOWN:
            res = task.result()
            boxes = "\n".join(tool_box(c, r, i) for c, r, i in zip(server, res, res.images))
            yield chunk({"content": ("\n\n" if need_sep else "") + boxes + "\n\n"})
            need_sep = False
            progress_timer.visible()


# ====================================================================== ripresa degli stream
STREAM_ID_HEADER = "X-Conversation-Id"
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def llama_error(status: int, message: str, kind: str = "invalid_request_error") -> JSONResponse:
    """Errore nello stesso formato di llama-server."""
    return JSONResponse({"error": {"code": status, "message": message, "type": kind}}, status_code=status)


@app.get("/v1/stream")
async def stream_get(req: Request):
    """Ripresa di uno stream (vedi streams.py): i byte da `from` in poi, poi quelli nuovi."""
    if not ENABLE_PROXY_FEATURES:
        return await passthrough("v1/stream", req)
    key = req.query_params.get("conv_id")
    if not key:
        return llama_error(400, "Missing conversation id in path")
    session = state["streams"].get(key)
    if session is None:
        return llama_error(404, "Stream not found or expired", "not_found_error")
    try:
        start = int(req.query_params.get("from") or 0)
        if start < 0:
            raise ValueError
    except ValueError:
        return llama_error(400, "Invalid 'from' offset")
    if start < session.dropped:
        return llama_error(400, "Stream offset lost, please restart")
    log.info("ripresa dello stream %s dal byte %d (%d byte disponibili, %s)", key, start, session.total,
             "finito" if session.done else "in corso")
    return StreamingResponse(session.read(start), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/v1/streams/lookup")
async def streams_lookup(req: Request):
    """Stream esistenti per le conversazioni indicate (finiti o in corso)."""
    if not ENABLE_PROXY_FEATURES:
        return await passthrough("v1/streams/lookup", req)
    try:
        body = await req.json()
    except ValueError as e:
        return llama_error(400, f"invalid body: {e}")
    ids = [i for i in (body.get("conversation_ids") or []) if isinstance(i, str) and i] \
        if isinstance(body, dict) and isinstance(body.get("conversation_ids"), list) else []
    return JSONResponse(state["streams"].lookup(ids))


@app.delete("/v1/stream")
async def stream_delete(req: Request):
    """Annulla uno stream (tasto Stop): la risposta si ferma e la parte prodotta viene salvata."""
    if not ENABLE_PROXY_FEATURES:
        return await passthrough("v1/stream", req)
    key = req.query_params.get("conv_id")
    if not key:
        return llama_error(400, "Missing conversation id in path")
    await state["streams"].cancel(key)
    return Response(status_code=204, media_type="application/json")


# ====================================================================== nome del modello
async def llama_model_id() -> str | None:
    """Id del modello di llama.cpp (il primo di /v1/models), letto una volta."""
    if not state.get("llama_model"):
        try:
            r = await state["http"].get("/v1/models")
            state["llama_model"] = r.json()["data"][0]["id"]
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
            log.warning("modello di llama.cpp non leggibile da /v1/models: %s", e)
            return None
    return state["llama_model"]


@app.get("/v1/models")
@app.get("/models")
async def models(req: Request):
    """Elenco dei modelli del motore. Senza MODEL_NAME i nomi sono quelli del motore; con MODEL_NAME il primo
    modello compare con quel nome e gli altri restano visibili."""
    r = await state["http"].get(req.url.path, params=req.query_params)
    if not (MODEL_NAME and ENABLE_PROXY_FEATURES) or r.status_code != 200:
        return Response(r.content, r.status_code, media_type=r.headers.get("content-type"))
    data = r.json()
    real = (data.get("data") or [{}])[0].get("id")
    state["llama_model"] = state.get("llama_model") or real
    # il primo modello (quello che il proxy usa) prende il nome scelto, gli altri restano com'erano
    if data.get("data"):
        data["data"] = [{**data["data"][0], "id": MODEL_NAME}] + data["data"][1:]
    if data.get("models"):  # formato stile Ollama di llama.cpp
        data["models"] = [{**data["models"][0], "name": MODEL_NAME, "model": MODEL_NAME}] + data["models"][1:]
    return JSONResponse(data)


@app.get("/props")
async def props(req: Request):
    """Proprietà di llama.cpp (usate dalla sua interfaccia web); con MODEL_NAME anche qui il nome scelto."""
    r = await state["http"].get("/props", params=req.query_params)
    if not (MODEL_NAME and ENABLE_PROXY_FEATURES) or r.status_code != 200:
        return Response(r.content, r.status_code, media_type=r.headers.get("content-type"))
    data = r.json()
    if "model_alias" in data:
        data["model_alias"] = MODEL_NAME
    return JSONResponse(data)


# ====================================================================== tutto il resto (es. interfaccia web di llama.cpp)
# Intestazioni passate tra client e llama.cpp: servono alle pagine dell'interfaccia web (compressione, cache)
FORWARD_REQUEST_HEADERS = ("content-type", "accept", "accept-encoding", "accept-language", "if-none-match",
                           "if-modified-since", "range", "cache-control")
FORWARD_RESPONSE_HEADERS = ("content-encoding", "cache-control", "etag", "last-modified", "content-disposition",
                            "accept-ranges", "content-range", "vary", "location")


@app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def passthrough(path: str, req: Request):
    http: httpx.AsyncClient = state["http"]
    headers = {k: v for k in FORWARD_REQUEST_HEADERS if (v := req.headers.get(k))}
    headers.setdefault("accept-encoding", "identity")
    upstream = http.build_request(req.method, "/" + path, params=req.query_params, content=await req.body(),
                                  headers=headers)
    r = await http.send(upstream, stream=True)
    return StreamingResponse(r.aiter_raw(), status_code=r.status_code, media_type=r.headers.get("content-type"),
                             headers={k: v for k in FORWARD_RESPONSE_HEADERS if (v := r.headers.get(k))},
                             background=BackgroundTask(r.aclose))


if __name__ == "__main__":
    import os

    import uvicorn

    for old, new in config.RENAMED_VARS.items():
        if os.getenv(old):
            log.warning("%s non è più usata, viene ignorata: ora si chiama %s (vedi README)", old, new)
    if not PROXY_API_KEYS:
        log.warning("PROXY_API_KEYS non impostata: il proxy accetta richieste da chiunque lo raggiunga")
    if not MCP_URL:
        log.warning("MCP_URL non impostata: nessun server MCP, il modello avrà solo i tool del proxy")
    uvicorn.run(app, host=config.PROXY_HOST, port=config.PROXY_PORT, proxy_headers=True,
                forwarded_allow_ips=config.FORWARDED_ALLOW_IPS)
