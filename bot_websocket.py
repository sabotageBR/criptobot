"""
Servidor WebSocket interno do bot — publica eventos pra clientes locais
(o dashboard, principalmente).

Roda em thread daemon com seu próprio event loop asyncio. Outras partes do
bot (síncronas) chamam `.broadcast(event_type, payload)` que é thread-safe.

Eventos publicados:
  • ticker   — preço/bid/ask em tempo real (mirror do WS Binance)
  • estado   — snapshot do estado interno do bot (cotas, BTC, PM, lucro…)
  • sinal    — última análise técnica (RSI, ATR, regime, ação…)
  • ciclo    — número/timestamp do ciclo atual
  • compra   — sempre que uma compra é executada
  • venda    — idem para vendas
  • saldo    — saldo real BRL/BTC na corretora (do último sync)

Cada conexão recebe um SNAPSHOT inicial com o último valor de cada tipo de
evento conhecido, depois passa a receber updates em stream.
"""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from logger import get_logger

log = get_logger("bot.ws_server")

HOST = "127.0.0.1"
PORT = 8765


class BotWebSocketServer:
    """Servidor WS local, único, broadcast-only. Read-only para clientes."""

    def __init__(self, host: str = HOST, port: int = PORT):
        self.host = host
        self.port = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._clientes: set = set()
        self._snapshot: dict[str, Any] = {}      # último valor de cada event_type
        self._lock = threading.Lock()
        self._pronto = threading.Event()
        self._rodando = False
        # Handler de comandos do cliente — assinado: handler(cmd: str, payload: dict)
        self._cmd_handler = None

    # ── API pública (síncrona, thread-safe) ────────────────────────────────────

    def start(self) -> None:
        if self._rodando:
            return
        self._rodando = True
        self._thread = threading.Thread(
            target=self._run, name="bot-ws-server", daemon=True,
        )
        self._thread.start()
        # Espera o loop ficar pronto pra evitar broadcast antes de start
        self._pronto.wait(timeout=3)

    def stop(self) -> None:
        self._rodando = False
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)

    def broadcast(self, event_type: str, payload: Any) -> None:
        """Atualiza snapshot e envia evento pra todos os clientes conectados.
        Pode ser chamado de qualquer thread.
        """
        with self._lock:
            self._snapshot[event_type] = payload
        if self._loop is None or not self._rodando:
            return
        msg = json.dumps({"type": event_type, "data": payload}, default=_json_default)
        try:
            asyncio.run_coroutine_threadsafe(self._enviar(msg), self._loop)
        except RuntimeError:
            pass  # loop fechando

    def num_clientes(self) -> int:
        return len(self._clientes)

    def set_command_handler(self, handler) -> None:
        """Registra handler para mensagens {"cmd": ..., ...} vindas de clientes.
        handler é chamado SINCRONAMENTE numa thread auxiliar (asyncio.to_thread),
        pode tocar config/estado sem se preocupar com event loop.
        """
        self._cmd_handler = handler

    # ── Internals — rodam no event loop dedicado ───────────────────────────────

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main())
        except Exception as exc:
            log.error("Servidor WS encerrado com erro: %s", exc)
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    async def _main(self) -> None:
        async with websockets.serve(self._handler, self.host, self.port):
            log.info("🌐 Servidor WS do bot ouvindo em ws://%s:%d", self.host, self.port)
            self._pronto.set()
            # Mantém o servidor vivo até stop() chamar loop.stop()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                pass

    async def _handler(self, ws) -> None:
        self._clientes.add(ws)
        client_addr = getattr(ws, "remote_address", "?")
        log.info("Cliente WS conectado: %s (total=%d)", client_addr, len(self._clientes))
        try:
            # Snapshot inicial: envia último valor conhecido de cada evento
            with self._lock:
                snap = dict(self._snapshot)
            if snap:
                await ws.send(json.dumps(
                    {"type": "snapshot", "data": snap}, default=_json_default,
                ))
            # Mensagens do cliente: aceita JSON {"cmd": "...", ...} e despacha
            # pro handler registrado (off-loop, via to_thread).
            async for msg in ws:
                try:
                    parsed = json.loads(msg)
                except Exception:
                    continue
                cmd = parsed.get("cmd")
                if not cmd or self._cmd_handler is None:
                    continue
                try:
                    await asyncio.to_thread(self._cmd_handler, cmd, parsed)
                except Exception as exc:
                    log.warning("Handler de comando WS falhou (%s): %s", cmd, exc)
        except ConnectionClosed:
            pass
        except Exception as exc:
            log.debug("Erro no handler do cliente WS %s: %s", client_addr, exc)
        finally:
            self._clientes.discard(ws)
            log.info("Cliente WS desconectado: %s (total=%d)",
                     client_addr, len(self._clientes))

    async def _enviar(self, msg: str) -> None:
        if not self._clientes:
            return
        mortos = []
        for c in list(self._clientes):
            try:
                await c.send(msg)
            except Exception:
                mortos.append(c)
        for d in mortos:
            self._clientes.discard(d)


def _json_default(obj: Any):
    """Serializador tolerante: datetime → iso, set → list, fallback → str."""
    from datetime import datetime
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, set):
        return list(obj)
    try:
        return str(obj)
    except Exception:
        return None


# Instância global — facilita acesso de qualquer parte do bot
_servidor: BotWebSocketServer | None = None


def iniciar(host: str = HOST, port: int = PORT) -> BotWebSocketServer:
    """Inicializa (idempotente) e retorna o servidor singleton."""
    global _servidor
    if _servidor is None:
        _servidor = BotWebSocketServer(host=host, port=port)
        _servidor.start()
    return _servidor


def parar() -> None:
    global _servidor
    if _servidor is not None:
        _servidor.stop()
        _servidor = None


def publicar(event_type: str, payload: Any) -> None:
    """Atalho global — no-op se servidor não iniciado."""
    if _servidor is not None:
        _servidor.broadcast(event_type, payload)


def registrar_handler(handler) -> None:
    """Atalho global pra registrar o handler de comandos vindos de clientes."""
    if _servidor is not None:
        _servidor.set_command_handler(handler)
