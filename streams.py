"""
streams.py - ripresa degli stream, con lo stesso protocollo di llama-server.

L'interfaccia web di llama.cpp manda le richieste di chat in streaming con l'intestazione
X-Conversation-Id. Se la connessione si interrompe (rete, scheda del browser sospesa, pagina ricaricata)
chiede di riprendere lo stream dal punto in cui era arrivata:

  POST   /v1/streams/lookup        {"conversation_ids": [...]} -> stream esistenti, finiti o in corso
  GET    /v1/stream?conv_id=X&from=N  i byte dello stream da N in poi, poi quelli nuovi finché finisce
  DELETE /v1/stream?conv_id=X      annulla lo stream (tasto Stop)

Il proxy produce la risposta in background e ne conserva i byte (al massimo STREAM_MAX_BYTES, per
STREAM_TTL_SECONDS dopo la fine): il client la legge dal buffer, quindi può riprenderla, e se si
disconnette la risposta continua fino alla fine. A differenza di llama-server, l'annullamento
interrompe davvero la risposta (giri di tool compresi).
"""

import asyncio
import contextlib
import logging
import time

log = logging.getLogger("streams")

STREAM_TTL_SECONDS = 300            # stream finiti tenuti in memoria per 5 minuti
STREAM_MAX_BYTES = 4 * 1024 * 1024  # oltre, si scartano i byte più vecchi
STREAM_GC_SECONDS = 60
SEPARATOR = "::"                    # l'interfaccia usa "<conversazione>::<modello>" come chiave


class StreamSession:
    def __init__(self, key: str):
        self.key = key
        self.buffer = bytearray()
        self.dropped = 0  # byte più vecchi scartati (oltre STREAM_MAX_BYTES)
        self.started_at = int(time.time())
        self.completed_at = 0
        self.cancelled = False
        self.task: asyncio.Task | None = None
        self._changed = asyncio.Condition()

    @property
    def done(self) -> bool:
        return self.completed_at != 0

    @property
    def total(self) -> int:
        return self.dropped + len(self.buffer)

    async def write(self, data: bytes):
        async with self._changed:
            self.buffer += data
            if len(self.buffer) > STREAM_MAX_BYTES:
                cut = len(self.buffer) - STREAM_MAX_BYTES
                del self.buffer[:cut]
                self.dropped += cut
            self._changed.notify_all()

    async def finalize(self):
        async with self._changed:
            if not self.completed_at:
                self.completed_at = int(time.time())
            self._changed.notify_all()

    async def read(self, start: int):
        """Byte da `start` in poi, poi quelli nuovi man mano, finché lo stream finisce."""
        pos = start
        while True:
            async with self._changed:
                while pos >= self.total and not self.done:
                    await self._changed.wait()
                if pos < self.dropped:
                    return  # il client è rimasto troppo indietro: i byte non ci sono più
                data = bytes(self.buffer[pos - self.dropped:])
                finished = self.done
            if data:
                pos += len(data)
                yield data
            elif finished:
                return

    def info(self) -> dict:
        return {"conversation_id": self.key, "is_done": self.done, "total_bytes": self.total,
                "started_at": self.started_at, "completed_at": self.completed_at}


class StreamManager:
    def __init__(self):
        self.sessions: dict[str, StreamSession] = {}
        self._gc: asyncio.Task | None = None

    def start(self):
        self._gc = asyncio.create_task(self._gc_loop())

    async def stop(self):
        if self._gc:
            self._gc.cancel()
        for s in list(self.sessions.values()):
            await self.cancel(s.key)

    async def _gc_loop(self):
        while True:
            await asyncio.sleep(STREAM_GC_SECONDS)
            limit = time.time() - STREAM_TTL_SECONDS
            for key, s in list(self.sessions.items()):
                if s.done and s.completed_at <= limit:
                    self.sessions.pop(key, None)

    async def start_stream(self, key: str, source) -> StreamSession:
        """Produce `source` (generatore asincrono di stringhe SSE) in background dentro una nuova sessione.
        Una sessione con la stessa chiave viene sostituita (e annullata, se ancora in corso)."""
        if key in self.sessions:
            await self.cancel(key)
        session = StreamSession(key)
        self.sessions[key] = session

        async def produce():
            try:
                async for out in source:
                    if session.cancelled:
                        break
                    await session.write(out.encode() if isinstance(out, str) else out)
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                log.exception("stream %s interrotto da un errore", key)
            finally:
                with contextlib.suppress(Exception):
                    await source.aclose()  # chiude la risposta (salvataggio nel database compreso)
                await session.finalize()

        session.task = asyncio.create_task(produce())
        return session

    def get(self, key: str) -> StreamSession | None:
        return self.sessions.get(key)

    def lookup(self, ids: list[str]) -> list[dict]:
        out = []
        for rid in ids:
            for s in self.sessions.values():
                if s.key == rid or s.key.startswith(rid + SEPARATOR):
                    out.append(s.info())
        return out

    async def cancel(self, key: str):
        """Annulla e rimuove la sessione: la risposta si ferma e la parte prodotta viene salvata."""
        s = self.sessions.pop(key, None)
        if s is None:
            return
        s.cancelled = True
        if s.task and not s.task.done():
            s.task.cancel()
            with contextlib.suppress(BaseException):
                await s.task
        await s.finalize()
        log.info("stream %s annullato dal client", key)
