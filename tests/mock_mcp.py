"""
Server MCP di prova per i test.

Avvio: python tests/mock_mcp.py PORTA FILE_DI_LOG
Il file di log registra l'inizio e la fine di slow_tool (per verificare l'annullamento) e le email "inviate".
"""

import asyncio
import sys

import mcp.types as types
from mcp.server.mcpserver import Context, MCPServer

PORT, LOG_FILE = int(sys.argv[1]), sys.argv[2]
READ_ONLY = types.ToolAnnotations(read_only_hint=True)
server = MCPServer("test")


def note(text: str):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(text + "\n")


@server.tool("get_weather", title="Meteo attuale", annotations=READ_ONLY)
def get_weather(city: str) -> str:
    """Restituisce il meteo di una città"""
    return f"A {city} ci sono 21 gradi e sole."


@server.tool("slow_tool", annotations=READ_ONLY)
async def slow_tool(seconds: float = 6) -> str:
    """Tool lento"""
    note("slow_tool iniziato")
    await asyncio.sleep(seconds)
    note("slow_tool completato")
    return "fatto lentamente"


@server.tool("progress_tool", title="Avanzamento di prova", annotations=READ_ONLY)
async def progress_tool(ctx: Context, steps: int = 3, pause: float = 1.2) -> str:
    """Tool che invia l'avanzamento (notifications/progress) a ogni passo"""
    for i in range(1, steps + 1):
        await asyncio.sleep(pause)
        await ctx.report_progress(i, steps, f"passo {i} di {steps}")
    return "avanzamento completato"


@server.tool("invia_email")
def invia_email(testo: str) -> str:
    """Invia un'email (modifica qualcosa: non in sola lettura)"""
    note(f"email inviata: {testo}")
    return "Email inviata."


if __name__ == "__main__":
    server.run("streamable-http", host="127.0.0.1", port=PORT)
