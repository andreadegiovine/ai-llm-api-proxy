"""
config.py - configurazione di ai-llm-api-proxy, letta una volta all'avvio.

Le variabili si leggono dall'ambiente e da .env nella cartella del proxy (vedi .env.example); quelle già
presenti nell'ambiente (es. impostate dal servizio systemd) hanno la precedenza. Ogni valore viene
controllato: se uno non è valido il proxy non parte e il messaggio dice quale variabile correggere.
"""

import os
import re
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

try:
    from dotenv import load_dotenv

    load_dotenv(APP_DIR / ".env")  # le variabili già presenti nell'ambiente hanno la precedenza
except ImportError:
    pass

_errors: list[str] = []
_TRUE, _FALSE = ("1", "true", "yes", "on"), ("0", "false", "no", "off")


def _raw(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def text(name: str, default: str = "") -> str:
    return _raw(name, default)


def boolean(name: str, default: bool) -> bool:
    value = _raw(name).lower()
    if not value:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    _errors.append(f"{name}={value!r}: valori ammessi true/false (o 1/0)")
    return default


def integer(name: str, default: int, minimum: int | None = None) -> int:
    value = _raw(name)
    if not value:
        return default
    try:
        n = int(value)
    except ValueError:
        _errors.append(f"{name}={value!r}: deve essere un numero intero")
        return default
    if minimum is not None and n < minimum:
        _errors.append(f"{name}={n}: deve essere almeno {minimum}")
        return default
    return n


def number(name: str, default: float, minimum: float | None = None, maximum: float | None = None) -> float:
    value = _raw(name)
    if not value:
        return default
    try:
        n = float(value)
    except ValueError:
        _errors.append(f"{name}={value!r}: deve essere un numero (es. 0.8)")
        return default
    if (minimum is not None and n < minimum) or (maximum is not None and n > maximum):
        _errors.append(f"{name}={n}: deve essere tra {minimum} e {maximum}")
        return default
    return n


def url(name: str, required: bool = False) -> str:
    value = _raw(name).rstrip("/")
    if not value:
        if required:
            _errors.append(f"{name} non impostata: indica l'indirizzo, es. http://192.168.1.10:8080")
        return ""
    if not value.startswith(("http://", "https://")):
        _errors.append(f"{name}={value!r}: deve iniziare con http:// o https://")
    return value


# ---------------------------------------------------------------- motore d'inferenza (llama.cpp, strata...)
LLAMA_URL = url("LLAMA_URL", required=True)
LLAMA_API_KEY = text("LLAMA_API_KEY")
# Secondi senza dati dal motore oltre i quali la richiesta viene considerata bloccata
LLAMA_READ_TIMEOUT = number("LLAMA_READ_TIMEOUT", 900, minimum=10)

# ---------------------------------------------------------------- server MCP
MCP_URL = url("MCP_URL")  # vuoto = nessun server MCP
MCP_TRANSPORT = text("MCP_TRANSPORT", "http").lower()
if MCP_TRANSPORT not in ("http", "sse"):
    _errors.append(f"MCP_TRANSPORT={MCP_TRANSPORT!r}: valori ammessi http o sse")
# Secondi senza segni di attività (risultato o avanzamento) dopo cui un tool viene annullato (0 = nessun limite)
MCP_TOOL_TIMEOUT = number("MCP_TOOL_TIMEOUT", 600, minimum=0)

# ---------------------------------------------------------------- server del proxy
PROXY_HOST = text("PROXY_HOST", "0.0.0.0")
PROXY_PORT = integer("PROXY_PORT", 8081, minimum=1)
PROXY_API_KEYS = [k.strip() for k in _raw("PROXY_API_KEYS").split(",") if k.strip()]
FORWARDED_ALLOW_IPS = text("FORWARDED_ALLOW_IPS", "127.0.0.1")
LOG_LEVEL = text("LOG_LEVEL", "INFO").upper()
ENABLE_PROXY_FEATURES = boolean("ENABLE_PROXY_FEATURES", True)

# ---------------------------------------------------------------- comportamento
SYSTEM_PROMPT_FILE = text("SYSTEM_PROMPT_FILE") or str(APP_DIR / "system_prompt.txt")
MAX_TOOL_ROUNDS = integer("MAX_TOOL_ROUNDS", 0, minimum=0)      # 0 = nessun limite ai giri di tool
TOOL_REPEAT_LIMIT = integer("TOOL_REPEAT_LIMIT", 3, minimum=0)  # stessa chiamata e stesso risultato N volte
# Ragionamento del modello: False (default), True, un livello di effort (es. "high") o None ("auto": decidono
# motore, template o client)
EFFORT_RE = re.compile(r"[a-z][a-z0-9_-]{0,19}")


def thinking_setting(value: str) -> bool | str | None:
    """false/none/off -> False, true/on -> True, auto -> None, altra parola -> livello di effort (stringa).
    ValueError se il valore non è una parola valida. Usata anche dal tool che cambia il livello di una chat."""
    value = value.strip().lower()
    if not value or value in _FALSE or value == "none":
        return False
    if value == "auto":
        return None
    if value in _TRUE:
        return True
    if EFFORT_RE.fullmatch(value):
        return value
    raise ValueError(value)


try:
    THINKING_LEVEL: bool | str | None = thinking_setting(_raw("THINKING_LEVEL"))
except ValueError:
    THINKING_LEVEL = False
    _errors.append(f"THINKING_LEVEL={_raw('THINKING_LEVEL')!r}: valori ammessi false, true, auto o un livello di "
                   "effort (es. low, medium, high)")
TIMEZONE = text("TIMEZONE", "Europe/Rome")
# Nome del modello presentato ai client al posto di quello del motore (vuoto = quello del motore)
MODEL_NAME = text("MODEL_NAME")

# Cosa vede il client, attivabile singolarmente (di default solo il testo della risposta)
THINKING_MARKDOWN = boolean("THINKING_MARKDOWN", False)
SPLIT_THINKING = boolean("SPLIT_THINKING", False)
TOOLS_MARKDOWN = boolean("TOOLS_MARKDOWN", False)
LIVE_MARKDOWN = boolean("LIVE_MARKDOWN", False)
TOOL_ANNOUNCEMENTS = boolean("TOOL_ANNOUNCEMENTS", False)
PROGRESS_PHRASES = boolean("PROGRESS_PHRASES", False)
PROGRESS_FIRST_SECONDS = number("PROGRESS_FIRST_SECONDS", 10, minimum=0)
PROGRESS_EVERY_SECONDS = number("PROGRESS_EVERY_SECONDS", 20, minimum=1)
PROGRESS_PHRASES_FILE = text("PROGRESS_PHRASES_FILE")
# Variabili rinominate: vecchio nome -> nuovo
RENAMED_VARS = {"SEND_CHAT_MARKDOWN": "TOOLS_MARKDOWN e SPLIT_THINKING", "SHOW_THINKING": "THINKING_MARKDOWN",
                "SHOW_TOOL_ANNOUNCEMENTS": "TOOL_ANNOUNCEMENTS", "SHOW_PROGRESS_PHRASES": "PROGRESS_PHRASES",
                "TOOL_STATUS": "TOOL_ANNOUNCEMENTS", "REASONING_FORMAT": "THINKING_MARKDOWN e SPLIT_THINKING",
                "THINKING": "THINKING_MARKDOWN", "CHAT_MARKDOWN": "TOOLS_MARKDOWN e LIVE_MARKDOWN",
                "ENABLE_THINKING": "THINKING_LEVEL"}

# ---------------------------------------------------------------- database history
ENABLE_HISTORY = boolean("ENABLE_HISTORY", True)
HISTORY_DB = text("HISTORY_DB") or str(APP_DIR / "history.db")
HISTORY_RETENTION_DAYS = integer("HISTORY_RETENTION_DAYS", 90, minimum=0)
HISTORY_PURGE_HOURS = number("HISTORY_PURGE_HOURS", 24, minimum=1)  # ogni quante ore eliminare le vecchie
HISTORY_CHAT_ID_HEADER = text("HISTORY_CHAT_ID_HEADER", "X-OpenWebUI-Chat-Id")
TOOL_IMAGES = boolean("TOOL_IMAGES", True)
TOOL_AUDIO = boolean("TOOL_AUDIO", True)
FILE_KEEP_LAST = integer("FILE_KEEP_LAST", 3, minimum=-1)
LOG_EXCHANGES = boolean("LOG_EXCHANGES", False)
EXCHANGE_LOG = text("EXCHANGE_LOG") or str(
    Path(HISTORY_DB).parent / f"exchanges-{'avanzata' if ENABLE_PROXY_FEATURES else 'inoltro'}.jsonl")

# ---------------------------------------------------------------- annunci dei tool
ANNOUNCEMENTS_FILE = text("ANNOUNCEMENTS_FILE") or str(Path(HISTORY_DB).parent / "tool_announcements.json")
ANNOUNCEMENTS_THINKING = boolean("ANNOUNCEMENTS_THINKING", False)

# ---------------------------------------------------------------- compattazione della memoria
AUTO_COMPACT = boolean("AUTO_COMPACT", True)
ENABLE_COMPACT_TOOL = boolean("ENABLE_COMPACT_TOOL", True)
ENABLE_CONTEXT_TOOL = boolean("ENABLE_CONTEXT_TOOL", True)
# tool "Livello ragionamento": mostra o cambia il livello della sola chat in corso (richiede la history)
ENABLE_THINKING_TOOL = boolean("ENABLE_THINKING_TOOL", True)
COMPACT_THRESHOLD = number("COMPACT_THRESHOLD", 0.80, minimum=0.1, maximum=0.99)
COMPACT_TARGET = number("COMPACT_TARGET", 0.50, minimum=0.05, maximum=0.95)
COMPACT_SUMMARY_TOKENS = integer("COMPACT_SUMMARY_TOKENS", 1024, minimum=64)
COMPACT_RESERVE_TOKENS = integer("COMPACT_RESERVE_TOKENS", 2048, minimum=0)
COMPACT_TOOL_RESULT_TOKENS = integer("COMPACT_TOOL_RESULT_TOKENS", 1500, minimum=0)
_ratio = _raw("MAX_TOOL_RESULT_RATIO", "auto").lower() or "auto"
MAX_TOOL_RESULT_RATIO = None if _ratio == "auto" else number("MAX_TOOL_RESULT_RATIO", 0, minimum=0, maximum=1)
DEFAULT_N_CTX = integer("DEFAULT_N_CTX", 8192, minimum=512)
N_CTX_TTL = integer("N_CTX_TTL", 60, minimum=1)
COMPACT_CACHE_SIZE = integer("COMPACT_CACHE_SIZE", 256, minimum=1)
# Riga di stato «Caricamento della chat: …%» e box «Caricamento della chat» quando il motore deve leggere almeno questi token
# del prompt (dato prompt_progress del motore). 0 = solo dopo una compattazione
RELOAD_NOTICE_TOKENS = integer("RELOAD_NOTICE_TOKENS", 10000, minimum=0)

if COMPACT_TARGET >= COMPACT_THRESHOLD:
    _errors.append(f"COMPACT_TARGET ({COMPACT_TARGET}) deve essere minore di COMPACT_THRESHOLD ({COMPACT_THRESHOLD})")

if _errors:
    sys.exit("Configurazione non valida (correggi .env o /etc/llm-proxy/llm-proxy.env):\n  - "
             + "\n  - ".join(_errors))
